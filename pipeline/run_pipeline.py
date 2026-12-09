#!/usr/bin/env python3
"""
run_pipeline.py  (v6.5 - strict failure reporting, v9 dedupe)
-------------------------------------------------------------------
Daily pipeline: sync -> corrections -> dedupe -> classify -> export -> upload -> chapters

Steps (12):
   1. sync         sync_any_level.py all
   2. corrections  apply_corrections.py --apply --retry-backlog
   3. dedupe       dedupe_exact.py --apply --quiet
   4. kw_l5        classify_any_level.py level5   / run in
   5. kw_l7        classify_any_level.py level7    |  parallel
   6. kw_gk        classify_any_level.py gk       /
   7. gemini       classify_with_gemini.py all
   8. qn_ids       assign_stable_qn_ids.py
   9. export       export_any_level.py all
  10. upload       upload_any_level.py all --workers 6
  11. chapters     generate_chapters_data.py (Drive tree + Neon subtopics)
  12. chapters_up  upload_chapters_data.py

Behaviour:
  * Exit code is NON-ZERO if pre-flight fails or a FATAL_STEPS member
    (sync / corrections / dedupe / export / upload / chapters / chapters_up)
    fails. Non-fatal failures (kw_*, gemini) are logged in the SUMMARY but do
    not turn the run red.
  * --quiet still prints the last lines of any failing step (tracebacks).
  * Optional steps are skipped cleanly when their script is missing.
  * UTF-8 safe.
  * Each step is its own subprocess -- one failure doesn't stop the rest.
  * Dedupe failure STOPS the pipeline.
  * Streams every line to terminal AND today's log.
"""

import argparse
import collections
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from datetime import date, datetime

try:
    import ctypes
except ImportError:  # pragma: no cover
    ctypes = None

try:
    import psycopg2
except ImportError:
    psycopg2 = None

from dotenv import load_dotenv

# ════════════════════════════════════════════════════════════════════════
# Paths + .env (loaded from the script directory, not the CWD)
# ════════════════════════════════════════════════════════════════════════

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(PROJECT, ".env"))

LOG_DIR = os.path.join(PROJECT, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, f"pipeline_{date.today().isoformat()}.log")


def prune_old_logs(log_dir=LOG_DIR, keep_days=30):
    cutoff = time.time() - keep_days * 86400
    try:
        for name in os.listdir(log_dir):
            if not (name.startswith("pipeline_") and name.endswith(".log")):
                continue
            path = os.path.join(log_dir, name)
            try:
                if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError:
                pass
    except OSError:
        pass


# ════════════════════════════════════════════════════════════════════════
# Python interpreter
# ════════════════════════════════════════════════════════════════════════

def find_python():
    if sys.platform.startswith("win"):
        cands = [
            os.path.join(PROJECT, "venv", "Scripts", "python.exe"),
            os.path.join(PROJECT, ".venv", "Scripts", "python.exe"),
        ]
    else:
        cands = [
            os.path.join(PROJECT, "venv", "bin", "python"),
            os.path.join(PROJECT, ".venv", "bin", "python"),
        ]
    for c in cands:
        if os.path.isfile(c):
            return c
    return sys.executable


VENV_PY = find_python()


# ════════════════════════════════════════════════════════════════════════
# Step definitions
# ════════════════════════════════════════════════════════════════════════

def _env_int(name, default):
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


# Gemini can be very slow on a big backlog. Locally the default is 8h; in CI set
# GEMINI_STEP_TIMEOUT (seconds) below the job timeout so the later steps
# (export / upload / chapters) still get to run.
GEMINI_TIMEOUT = _env_int("GEMINI_STEP_TIMEOUT", 28800)

# Default layout: every subtopic is cut into files of MAX_PER_FILE (50)
# questions in order and the LAST file takes the remainder (137 -> 50/50/37).
# EXPORT_STABLE_PARTS=1 switches to hash-assigned parts, which keep a question
# in the same file across runs but are UNEVEN and can exceed 50 per file
# (100 questions -> 45/55), so it is opt-in.
EXPORT_EXTRA = (["--stable-parts"] if os.getenv("EXPORT_STABLE_PARTS", "0") == "1"
                else [])

# Optional wall-clock budget for the whole run (seconds). In CI set it a bit
# below the job timeout: the elastic Gemini step is then shortened so that
# export / upload / chapters always get time to finish.
PIPELINE_BUDGET = _env_int("PIPELINE_BUDGET_SECONDS", 0)
BUDGET_RESERVE_AFTER_GEMINI = 1500   # qn_ids + export + upload + chapters

STEPS = [
    # Versioned schema changes (migrations/NNN_*.sql), applied once each.
    # Fatal: every later step assumes the schema is current.
    ("migrate",     "Apply schema migrations",
     "utils.migrate", [],                                       120),
    ("sync",        "Sync from Drive",
     "sync.sync_any_level", ["all"],                        1800),
    ("corrections", "Apply corrections to Neon",
     "sync.apply_corrections", ["--apply", "--retry-backlog"], 600),
    # v7 dedupe: no --no-near flag (removed in v7, run near-diff via --samples)
    ("dedupe",      "Exact dedupe (content identity, per chapter, v9)",
     "dedupe.dedupe_exact", ["--apply", "--quiet"],           900),
    # Pull reports from the Apps Script backend, close those whose question was
    # corrected (after dedupe, so merged duplicates resolve to the survivor),
    # and push resolutions back so the app stops showing them as open.
    # Non-fatal: a backend hiccup must not stop questions from publishing.
    ("reports",     "Sync reported questions (pull, close, push back)",
     "sync.sync_reports", [],                                 600),
    ("kw_l5",       "Keyword classify level5",
     "classify.classify_any_level", ["level5"],                  600),
    ("kw_l7",       "Keyword classify level7",
     "classify.classify_any_level", ["level7"],                  600),
    ("kw_gk",       "Keyword classify gk",
     "classify.classify_any_level", ["gk"],                      600),
    # --retry-deferred lets a question the model could not place during an
    # outage be retried on a later run; without it the 'deferred' rows were
    # skipped forever and stayed in mixedqn permanently.
    ("gemini",      "Gemini classify",
     "classify.classify_with_gemini", ["all", "--retry-deferred"],
                                                       GEMINI_TIMEOUT),
    # Runs after classification/dedupe (it keys off the export layout) and
    # before export. Without it in the pipeline, a question synced since the
    # last manual run had no public id, so the export carried public_qn: null.
    ("qn_ids",      "Assign stable public qn ids",
     "export.assign_stable_qn_ids", [],                        600),
    ("export",      "Export to JSON (50 per file, remainder last)",
     "export.export_any_level", ["all"] + EXPORT_EXTRA,        900),
    ("upload",      "Upload JSON to Drive",
     "upload.upload_any_level", ["all", "--workers", "6"],    1800),
    ("chapters",    "Generate chapters-data",
     "export.generate_chapters_data", [],                      300),
    ("chapters_up", "Upload chapters-data",
     "upload.upload_chapters_data", [],                        300),
]

# Steps whose names start with this run in parallel with each other.
PARALLEL_PREFIX = "kw_"

# Only these step failures turn the run red (exit 1). Other failures are
# logged in the SUMMARY but do not fail CI.
#   - sync / corrections: if they fail, export would publish stale Neon
#     data while Drive and the app appear to have updated. Fail closed.
#   - dedupe: pool integrity. If we ship an un-deduped pool, downstream
#     classify/export operate on garbage.
#   - export: if export fails but upload succeeds, Drive keeps serving
#     yesterday's questions — silent divergence. Must fail loudly.
#   - upload: if Drive upload fails, the app keeps serving yesterday's
#     JSON while Neon moved on — silent divergence. Must fail loudly.
#   - chapters / chapters_up: chapters-data.js is the app's index of every
#     exported part. If it is not regenerated and uploaded, the app keeps an
#     index that points at old parts while the parts themselves moved on.
# Add "sync" here if you want a Drive outage to red the run (arguably
# correct: with sync failed, the pipeline re-exports stale Neon data).
FATAL_STEPS = {"migrate", "sync", "corrections", "dedupe", "export", "upload",
               "chapters", "chapters_up"}

# A failed sync is worth one retry before the run stops; corrections retries
# its own HTTP calls internally. Keep the fatal set above for everything that
# must not silently publish stale content.
RETRY_ONCE_STEPS = {"sync"}

# Steps that must NOT be retried automatically.
NO_RETRY_STEPS = {"gemini", "upload", "corrections"}

# Steps skipped when the script isn't present.
OPTIONAL_STEPS = set()   # step names that may be skipped if their script is absent

ALL_STEP_NAMES = [s[0] for s in STEPS]

# Which steps need which kind of credentials.
DB_STEPS = {"migrate", "sync", "corrections", "dedupe", "reports", "kw_l5", "kw_l7", "kw_gk",
            "gemini", "qn_ids", "export", "chapters", "chapters_up"}
DRIVE_STEPS = {"sync", "upload", "chapters_up"}

# Lines we still print in --quiet mode (headers + totals).
QUIET_KEEP = ("Pipeline ", "Total", "Done", "FAILED", "ERROR",
              "OK --", "Wrote ", "===")


# ════════════════════════════════════════════════════════════════════════
# Active-process registry
# ════════════════════════════════════════════════════════════════════════

_active_procs = set()
_active_procs_lock = threading.Lock()


# ════════════════════════════════════════════════════════════════════════
# Logging
# ════════════════════════════════════════════════════════════════════════

_log_lock = threading.Lock()


def log(fh, msg, prefix=None):
    ts = datetime.now().strftime("%H:%M:%S")
    head = f"[{ts}]"
    if prefix:
        head += f" [{prefix}]"
    line = f"{head} {msg}"
    with _log_lock:
        print(line, flush=True)
        if fh is not None:
            try:
                fh.write(line + "\n")
                fh.flush()
            except Exception:
                pass


# ════════════════════════════════════════════════════════════════════════
# Process helpers
# ════════════════════════════════════════════════════════════════════════

def _windows_graceful_break(pid):
    if ctypes is None or not hasattr(ctypes, "windll"):
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GenerateConsoleCtrlEvent(1, pid)
        return True
    except Exception:
        return False


def kill_tree(proc):
    if proc is None or proc.poll() is not None:
        return

    if sys.platform.startswith("win"):
        _windows_graceful_break(proc.pid)
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if proc.poll() is not None:
                return
            time.sleep(0.2)

        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
            )
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        return

    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass

    deadline = time.time() + 3.0
    while time.time() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.2)

    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _pump(proc, q):
    try:
        for line in proc.stdout:
            q.put(line)
    except Exception:
        pass
    finally:
        q.put(None)


def module_exists(dotted):
    """True if `python -m <dotted>` can find the module (no import executed
    for the leaf; the parent package is resolved from PROJECT)."""
    path = os.path.join(PROJECT, *dotted.split(".")) + ".py"
    return os.path.isfile(path)


TAIL_LINES = 40


def run_step(name, label, script, args, timeout, fh, quiet=False):
    # `script` is a dotted module path like "sync.sync_any_level".
    # subprocess.Popen runs it with cwd=PROJECT so the package is importable.
    if not module_exists(script):
        log(fh, f"  ! script not found: {script}", prefix=name)
        return False, 0.0, "missing script"

    tail = collections.deque(maxlen=TAIL_LINES)
    cmd = [VENV_PY, "-u", "-m", script] + args
    log(fh, f"  $ {' '.join(cmd)}", prefix=name)

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"

    popen_kwargs = {}
    if sys.platform.startswith("win"):
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    started = time.time()
    deadline = started + timeout if timeout else None

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=PROJECT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            **popen_kwargs,
        )
    except Exception as e:
        log(fh, f"  ! error launching: {e}", prefix=name)
        return False, 0.0, "launch failed"

    with _active_procs_lock:
        _active_procs.add(proc)

    q = queue.Queue()
    threading.Thread(target=_pump, args=(proc, q), daemon=True).start()

    eof = False
    killed = False
    last_activity = time.time()

    try:
        while not eof:
            now = time.time()

            if deadline and now > deadline and not killed:
                log(fh, f"  ! exceeded {timeout}s -- killing tree", prefix=name)
                kill_tree(proc)
                killed = True
                last_activity = now

            try:
                line = q.get(timeout=0.5)
            except queue.Empty:
                if proc.poll() is not None and (time.time() - last_activity) > 5.0:
                    break
                continue

            if line is None:
                eof = True
                break

            last_activity = time.time()
            tail.append(line.rstrip("\n\r"))

            if not quiet:
                log(fh, line.rstrip("\n\r"), prefix=name)
            elif line.strip().startswith(QUIET_KEEP):
                log(fh, line.rstrip("\n\r"), prefix=name)

        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    finally:
        with _active_procs_lock:
            _active_procs.discard(proc)

    elapsed = time.time() - started
    rc = proc.returncode if proc else -1
    ok = (rc == 0) and not killed

    # In --quiet mode the traceback would otherwise be lost: dump the tail.
    if quiet and not ok and tail:
        log(fh, f"  --- last {len(tail)} lines of {name} ---", prefix=name)
        for t in tail:
            log(fh, f"  | {t}", prefix=name)
        log(fh, "  --- end ---", prefix=name)

    return ok, elapsed, ("killed" if killed else f"exit {rc}")


# ════════════════════════════════════════════════════════════════════════
# Pre-flight checks
# ════════════════════════════════════════════════════════════════════════

def preflight(step_names):
    problems = []

    needs_db = bool(set(step_names) & DB_STEPS)
    needs_drive = bool(set(step_names) & DRIVE_STEPS)

    if needs_db and not os.getenv("DATABASE_URL"):
        problems.append("DATABASE_URL not set in .env")

    if "corrections" in set(step_names):
        for key in ("ABHYAS_APPS_SCRIPT_URL", "ABHYAS_SYNC_KEY"):
            if not os.getenv(key):
                problems.append(f"{key} not set in .env (needed by corrections)")

    # Only `sync` (Drive -> DB) reads with the service account; upload and
    # chapters_up use OAuth. Demanding one when the other is selected used
    # to block runs that legitimately have no sync credentials.
    if "sync" in set(step_names) and not os.path.exists(
            os.path.join(PROJECT, "service-account.json")):
        problems.append("service-account.json missing")

    if "gemini" in set(step_names) and not (
            os.getenv("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY_2")):
        problems.append("GEMINI_API_KEY not set (or run with --skip-gemini)")

    if needs_drive:
        # Drive upload auth: JSON token in env (CI) OR local pickle file.
        if not os.getenv("GDRIVE_OAUTH_TOKEN") and not os.path.exists(
                os.path.join(PROJECT, "oauth-token.pickle")):
            problems.append("no Drive OAuth: set GDRIVE_OAUTH_TOKEN or create "
                            "oauth-token.pickle (run upload once interactively)")

    if needs_db and psycopg2 is not None and os.getenv("DATABASE_URL"):
        # Neon (and other serverless Postgres) may need a while to wake up,
        # so retry a few times with a generous timeout.
        last_err = None
        for attempt in range(1, 5):
            try:
                conn = psycopg2.connect(os.getenv("DATABASE_URL"),
                                        connect_timeout=30)
                conn.close()
                last_err = None
                break
            except Exception as e:
                last_err = e
                time.sleep(5 * attempt)
        if last_err is not None:
            problems.append(f"DB connect failed after 4 tries: {last_err}")

    return problems


# ════════════════════════════════════════════════════════════════════════
# Conditional skip logic
# ════════════════════════════════════════════════════════════════════════

def mixedqn_count():
    if psycopg2 is None or not os.getenv("DATABASE_URL"):
        return None
    try:
        conn = psycopg2.connect(os.getenv("DATABASE_URL"), connect_timeout=10)
        cur = conn.cursor()
        # Deferred rows are included on purpose: the gemini step runs with
        # --retry-deferred, so a backlog of only-deferred rows still needs the
        # step to run. Counting them out skipped exactly the rows worth retrying.
        cur.execute("""
            SELECT COUNT(DISTINCT qs.question_id)
            FROM question_subtopics qs
            JOIN subtopics s ON s.id = qs.subtopic_id
            WHERE s.code = 'mixedqn'
        """)
        n = cur.fetchone()[0]
        cur.close()
        conn.close()
        return n
    except Exception:
        return None


# ════════════════════════════════════════════════════════════════════════
# Argparse
# ════════════════════════════════════════════════════════════════════════

def parse_args():
    p = argparse.ArgumentParser(
        description="Daily pipeline for ABHYAS",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Step names:\n  " + ", ".join(ALL_STEP_NAMES),
    )
    p.add_argument("--only", default=None,
                   help="Comma-separated step names to run exclusively.")
    p.add_argument("--skip", default=None,
                   help="Comma-separated step names to skip.")
    p.add_argument("--from-step", default=None,
                   help="Start from this step name onward.")
    p.add_argument("--skip-gemini", action="store_true",
                   help="Alias for --skip gemini.")
    p.add_argument("--serial", action="store_true",
                   help="Disable parallel kw_* execution.")
    p.add_argument("--quiet", action="store_true",
                   help="Log only headers + summary lines from steps.")
    p.add_argument("--dry-run", action="store_true",
                   help="Print the plan and exit without running anything.")
    p.add_argument("--list", action="store_true",
                   help="List available step names and exit.")
    return p.parse_args()


# ════════════════════════════════════════════════════════════════════════
# Step selection
# ════════════════════════════════════════════════════════════════════════

def _parse_csv(s):
    if not s:
        return set()
    return {x.strip() for x in s.split(",") if x.strip()}


def _reject_unknown(names, label):
    bad = names - set(ALL_STEP_NAMES)
    if bad:
        print(f"Unknown step name(s) for {label}: {', '.join(sorted(bad))}")
        print("Known:", ", ".join(ALL_STEP_NAMES))
        sys.exit(1)


def select_steps(args):
    wanted = _parse_csv(args.only) if args.only else None
    if wanted is not None:
        _reject_unknown(wanted, "--only")

    skip = _parse_csv(args.skip)
    if skip:
        _reject_unknown(skip, "--skip")
    if args.skip_gemini:
        skip.add("gemini")

    from_idx = 0
    if args.from_step:
        if args.from_step not in ALL_STEP_NAMES:
            print(f"Unknown step: {args.from_step}")
            print("Known:", ", ".join(ALL_STEP_NAMES))
            sys.exit(1)
        from_idx = ALL_STEP_NAMES.index(args.from_step)

    selected = []
    for i, step in enumerate(STEPS):
        name = step[0]
        if i < from_idx:
            continue
        if wanted is not None and name not in wanted:
            continue
        if name in skip:
            continue
        selected.append(step)
    return selected


def group_parallel(steps, allow_parallel):
    if not allow_parallel:
        return [("single", s) for s in steps]

    runs = []
    buf = []
    for s in steps:
        if s[0].startswith(PARALLEL_PREFIX):
            buf.append(s)
        else:
            if buf:
                runs.append(("parallel", buf))
                buf = []
            runs.append(("single", s))
    if buf:
        runs.append(("parallel", buf))
    return runs


# ════════════════════════════════════════════════════════════════════════
# Parallel runner
# ════════════════════════════════════════════════════════════════════════

def run_parallel(group, fh, quiet):
    results = [None] * len(group)

    def _worker(idx, step):
        name, label, script, args, timeout = step
        try:
            ok, elapsed, note = run_step(name, label, script, args,
                                         timeout, fh, quiet)
            if (not ok
                    and (name not in FATAL_STEPS or name in RETRY_ONCE_STEPS)
                    and name not in NO_RETRY_STEPS
                    and note != "missing script"):
                log(fh, f"  retrying {name} after {note} ...", prefix=name)
                ok2, elapsed2, note = run_step(name, label, script, args,
                                               timeout, fh, quiet)
                ok = ok2
                elapsed += elapsed2
            results[idx] = (step, ok, elapsed, note)
        except Exception as e:
            results[idx] = (step, False, 0.0, f"exception: {e}")

    threads = []
    for i, s in enumerate(group):
        t = threading.Thread(target=_worker, args=(i, s), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()
    return results


def collect_warnings(results):
    """Steps that did not stop the run but did not do their job either."""
    out = []
    for name, ok, _elapsed, note in results:
        if name in FATAL_STEPS:
            continue
        if not ok:
            out.append((name, f"failed: {note}"))
        elif "budget" in str(note):
            out.append((name, f"skipped, {note}"))
    return out


def write_warnings(results, log_dir=None):
    """Non-fatal problems must not decay silently: put them on the run page as
    annotations and in logs/warnings.txt, which the workflow turns into an
    issue. Returns the warnings (empty list leaves no file behind)."""
    warnings = collect_warnings(results)
    path = os.path.join(log_dir or LOG_DIR, "warnings.txt")
    if not warnings:
        if os.path.exists(path):
            os.remove(path)
        return warnings
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for name, text in warnings:
            fh.write(f"- `{name}` {text}\n")
    if os.getenv("GITHUB_ACTIONS"):
        for name, text in warnings:
            one_line = " ".join(str(text).split())[:300]
            print(f"::warning title=Pipeline step {name}::{one_line}")
    return warnings


def write_ci_summary(results, aborted):
    """Render the run in GitHub Actions without another dependency."""
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if not path:
        return
    failed = [r for r in results if not r[1]]
    overall = "ABORTED" if aborted else ("FAILED" if failed else "OK")
    lines = [
        "## Abhyas daily pipeline",
        "",
        f"**Result:** {overall}  ",
        f"**Finished:** {datetime.now():%Y-%m-%d %H:%M:%S}  ",
        "",
        "| Step | Status | Time | Note |",
        "|---|---:|---:|---|",
    ]
    for name, ok, elapsed, note in results:
        safe_note = str(note).replace("|", "\\|")
        lines.append(f"| `{name}` | {'OK' if ok else 'FAILED'} | {elapsed:.1f}s | {safe_note} |")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except Exception:
        pass


# ════════════════════════════════════════════════════════════════════════
# Main
# ════════════════════════════════════════════════════════════════════════

def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    def _on_signal(signum, frame):
        try:
            print(f"\n[!] signal {signum} -- killing all running steps ...",
                  flush=True)
        except Exception:
            pass
        with _active_procs_lock:
            procs = list(_active_procs)
        for p in procs:
            try:
                kill_tree(p)
            except Exception:
                pass
        sys.exit(130)

    signal.signal(signal.SIGINT, _on_signal)
    try:
        signal.signal(signal.SIGTERM, _on_signal)
    except Exception:
        pass

    args = parse_args()

    if args.list:
        print("Available step names:")
        for name, label, script, sa, t in STEPS:
            print(f"  {name:<12}  {label}  [{script}]")
        return

    selected = select_steps(args)
    if not selected:
        print("No steps selected.")
        return

    selected_names = [s[0] for s in selected]
    runs = group_parallel(selected, allow_parallel=not args.serial)

    if args.dry_run:
        print("DRY-RUN -- nothing will execute.\n")
        for kind, payload in runs:
            if kind == "single":
                print(f"  {payload[0]}")
            else:
                names = [s[0] for s in payload]
                print(f"  {' + '.join(names)}   (parallel)")
        return

    prune_old_logs()
    with open(LOG_FILE, "a", encoding="utf-8") as fh:
        log(fh, "=" * 66)
        log(fh, f"Pipeline start -- {datetime.now():%Y-%m-%d %H:%M:%S}")
        log(fh, f"Python: {VENV_PY}")
        log(fh, f"Steps:  {selected_names}")
        log(fh, f"Mode:   {'serial' if args.serial else 'parallel kw_*'}"
                f"{' quiet' if args.quiet else ''}")
        log(fh, "=" * 66)

        problems = preflight(selected_names)
        if problems:
            log(fh, "Pre-flight failed:")
            for p in problems:
                log(fh, f"  - {p}")
            log(fh, "Fix the above and retry.")
            sys.exit(2)
        log(fh, "Pre-flight OK")

        results = []
        aborted = False
        aborted_by = None
        run_started = time.time()
        skip_gemini_check_done = False

        for kind, payload in runs:
            if kind == "single":
                name, label, script, sa, timeout = payload

                if name == "gemini" and not skip_gemini_check_done:
                    n = mixedqn_count()
                    skip_gemini_check_done = True
                    if n == 0:
                        log(fh, "  (skipped -- no mixedqn rows left to classify)",
                            prefix="gemini")
                        results.append((name, True, 0.0, "skipped"))
                        continue

                if name == "gemini" and PIPELINE_BUDGET:
                    left = PIPELINE_BUDGET - (time.time() - run_started) \
                        - BUDGET_RESERVE_AFTER_GEMINI
                    if left < 300:
                        log(fh, f"  (skipped -- only {max(int(left), 0)}s of the "
                                f"run budget left; later steps keep priority)",
                            prefix="gemini")
                        results.append((name, True, 0.0, "skipped (budget)"))
                        continue
                    timeout = int(min(timeout, left))

                log(fh, "-" * 60)
                log(fh, f">> {name}  --  {label}")
                log(fh, "-" * 60)

                if name in OPTIONAL_STEPS and not module_exists(script):
                    log(fh, f"  (skipped -- optional script {script} not found)",
                        prefix=name)
                    results.append((name, True, 0.0, "skipped (missing)"))
                    continue

                ok, elapsed, note = run_step(name, label, script, sa,
                                             timeout, fh, args.quiet)

                if (not ok
                        and (name not in FATAL_STEPS or name in RETRY_ONCE_STEPS)
                        and name not in NO_RETRY_STEPS
                        and note != "missing script"):
                    log(fh, f"  retrying {name} after {note} ...", prefix=name)
                    ok, elapsed2, note = run_step(name, label, script, sa,
                                                  timeout, fh, args.quiet)
                    elapsed += elapsed2

                results.append((name, ok, elapsed, note))
                log(fh, f"  -> {'OK' if ok else 'FAILED'}  ({elapsed:.1f}s)",
                    prefix=name)

                if not ok and name in FATAL_STEPS:
                    log(fh, f"  !! {name} failed -- stopping pipeline.")
                    aborted = True
                    aborted_by = name
                    break

            else:
                names = [s[0] for s in payload]
                log(fh, "-" * 60)
                log(fh, f">> {' + '.join(names)}  (parallel)")
                log(fh, "-" * 60)

                group_results = run_parallel(payload, fh, args.quiet)
                for step, ok, elapsed, note in group_results:
                    if step is None:
                        continue
                    name = step[0]
                    results.append((name, ok, elapsed, note))
                    log(fh, f"  -> {'OK' if ok else 'FAILED'}  ({elapsed:.1f}s)",
                        prefix=name)

        log(fh, "")
        log(fh, "=" * 66)
        log(fh, "SUMMARY")
        log(fh, "=" * 66)
        log(fh, f"  {'step':<14}{'status':<10}{'time':>10}   note")
        for name, ok, elapsed, note in results:
            status = "OK" if ok else "FAILED"
            log(fh, f"  {name:<14}{status:<10}{elapsed:>9.1f}s   {note}")

        failed = [r for r in results if not r[1]]
        log(fh, "")
        if aborted:
            log(fh, f"Pipeline ABORTED after {len(results)} step(s).")
        elif failed:
            log(fh, f"{len(failed)} step(s) failed.")
        else:
            log(fh, "All steps OK.")
        log(fh, f"Log: {LOG_FILE}")
        log(fh, "=" * 66)

    write_ci_summary(results, aborted)
    write_warnings(results)

    # Non-zero exit so CI (GitHub Actions / Task Scheduler) notices failures.
    # Only failures in FATAL_STEPS turn the run red. Non-fatal failures
    # (kw_*, gemini, chapters) are already summarized above; they do not fail CI.
    # 0 ok | 1 a fatal step failed | 2 pre-flight failed | 3 dedupe aborted
    if aborted:
        sys.exit(3 if aborted_by == "dedupe" else 1)
    # Non-fatal failures (kw_*, gemini) are in the SUMMARY but do not fail CI.


if __name__ == "__main__":
    main()