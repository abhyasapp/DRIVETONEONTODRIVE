# Abhyas daily pipeline

migrate -> Drive -> Neon (sync) -> corrections -> dedupe -> reports -> keyword + Gemini
classify -> export JSON -> upload to Drive -> chapters-data.js -> upload.

Corrections now carry a stable `qid`; `sync/apply_corrections.py` resolves that
Neon question id first (following canonical reassignments) and only falls back
to the old before-text/identity matcher when the id is absent or stale.

The daily pipeline also retries `correction_backlog` rows after the Drive sync.
A correction whose source file was missing is therefore applied automatically
once that file reaches Neon, without editing the backend watermark. The retry is
bounded per run (`--backlog-limit`, default 100) and respects `--level`.

```
.github/workflows/ci.yml              offline tests (pyflakes, unittest, PGlite SQL, JS parity) on every PR
.github/workflows/daily_pipeline.yml   CI schedule + manual run
.github/workflows/apply_admin_corrections.yml  qn-id corrections from the backend, applied + published
.github/actions/                       shared setup (python deps, credential files) for workflows
apps_script/ reference copy of the backend's admin-reports module + the contract
pipeline/    run_pipeline.py (orchestrator), requirements.txt, run_daily.cmd
sync/        sync_any_level, apply_corrections, sync_reports, admin_apply
migrations/  versioned Postgres schema migrations (applied by utils.migrate)
dedupe/      dedupe_exact (pipeline), near_candidates (fuzzy review queue),
             content_identity, merge_questions, source_aliases
             scope: duplicates are grouped per CHAPTER (same identity_key
             inside one chapter), never across chapters/levels.
             policy: every copy that agrees with a sibling is merged, even
             inside a group where other copies disagree on the answer;
             only copies with no agreeing sibling are kept.
             near-duplicates (fuzzy): tools/near_duplicates.sql
classify/    classify_any_level (keywords), classify_with_gemini (LLM)
             keyword scoring lives in classify/keyword_match.py and is shared by
             both, so they cannot drift apart: keywords are normalized exactly
             like the question text ("young's modulus", "r.c.c" now match),
             stopword-only keywords ("is", "it") are dropped, and a keyword
             nested inside a matched phrase ("stress" in "principal stress")
             scores once, by the specificity of the phrase that contains it.
             The LLM step runs with --retry-deferred, so a question deferred
             during an outage is retried instead of staying in mixedqn forever.
export/      export_any_level, generate_chapters_data (+ compatibility shim
             generate_chapters_data_all), assign_stable_qn_ids
             every exported question carries `id` = questions.id, so reports
             and corrections stay stable even when parts are renumbered, and
             `public_qn` = the readable stable id (LCCCSSSFQQQQ). The `qn_ids`
             step fills that id before export; `--public-qn` additionally moves
             it into `id` for a future client migration. With `--public-qn` the
             export refuses to run (non-zero exit, previous export untouched)
             if any question still lacks a public id, because falling back to
             the internal DB id would hand the app an identity that changes on
             the next re-export. Without the flag it only warns.
upload/      upload_any_level, upload_chapters_data
             safety: the prune pass is skipped for a level whenever any
             local file cannot be mapped to a DB subtopic, so good Drive
             files are never trashed on a partial/late classification.
             failures: any level or file error makes the script exit non-zero.
utils/       migrate (versioned schema), db (Neon retry), drive_auth (OAuth),
             backend (HTTP client), common (retry, hashes), admin_sql (helpers),
             extract_token
config/      settings.py (Drive parent, paths) + keyword JSONs
review/      dashboard.py + dashboard.html + duplicate_reviews.py (local reviewer)
             admin_functions.sql + identity.js + sqlsplit.js (used by console)
index.html   hosted admin console (static SPA; server.js serves it locally)
scripts/     one-off maintenance scripts (e.g. merge_gk_sections.py)
tools/       cleanup_drive, near_duplicates.sql   (manual helpers)
tests/       smoke.py + unittest suites        (offline, run in CI)
             node suites: identity parity, apps script, admin SQL, reported SQL
             (the SQL suites need PGlite: npm install --no-save @electric-sql/pglite)
             all of them run in CI before the pipeline starts
RUNBOOK.md   what to do when a run fails, how to re-run, routine care
SECRETS.md   GitHub Actions secrets setup and token extraction
bootstrap/   one-time scripts for building a new database (not used by the pipeline)
```

## Run

```bash
pip install -r pipeline/requirements.txt
python tests/smoke.py                          # offline sanity check
python -m pipeline.run_pipeline --list         # step names
python -m pipeline.run_pipeline --dry-run
python -m pipeline.run_pipeline --only export,upload
python -m pipeline.run_pipeline --skip-gemini
python -m unittest tests.test_corrections tests.test_apply_corrections_qid # qid + backlog retry checks
python -m unittest tests.test_hardening tests.test_reports_sync           # guards, pagination, reports sync
node tests/test_apps_script.mjs                                           # Apps Script module
TEST_DATABASE_URL=postgresql://u:pw@127.0.0.1/db python -m unittest tests.test_postgres_e2e   # real Postgres, local only (CI runs it in a service container)
```

Correction-only runs:

```bash
python -m sync.apply_corrections                         # dry run, current watermark
python -m sync.apply_corrections --apply                 # apply new corrections
python -m sync.apply_corrections --apply --retry-backlog # also retry queued rows
python -m sync.apply_corrections --apply --force --retry-backlog # full scan
```

`--retry-backlog` prints a reason breakdown after applying, so a missing Drive
file, a stale qid or an ambiguous text match is visible in the workflow log
instead of silently sitting in the table.
Corrections with an empty or out-of-range answer index are queued as
`invalid_after_options` / `invalid_after_correct_index`; they are never applied
with a blank answer.

Exit codes: `0` ok, `1` a fatal step failed, `2` pre-flight failed, `3` dedupe aborted.
FATAL steps (turn the whole run red, and stop before later steps): `sync`,
`corrections`, `dedupe`, `export`, `upload`, `chapters`, `chapters_up`. A failed Drive sync or correction
pass must never publish stale Neon/Drive content, so those now fail closed.
`sync` gets one automatic retry; correction HTTP calls retry transient
timeouts, `429` and `5xx` with backoff.
Every Actions run also writes a step table to the job summary.
Export splits each subtopic into parts of 50 questions in order and only the
last part carries the remainder (137 questions -> 50 / 50 / 37).
`--stable-parts` assigns each question to a part by a hash of its DB id
instead, which keeps unchanged questions in the same file across runs.

## Correct a question by qn id (admin)

Three entry points, one behaviour: the question is rewritten, a source alias is
stored so the next Drive sync cannot restore the old text, the event is logged
in `applied_corrections`, and a before/after snapshot goes to
`admin_corrections` - on every path, because the console, the CLI and the
backend-triggered workflow all call the same SQL function. Both the numeric `questions.id` and the public qn id
(`50011.110001`, case-insensitive) work, and ids that were merged away resolve
to the surviving question.

- **Console** — Questions tab -> *Correct by qn id* -> edit -> Save. Saving is
  one atomic call to `abhyas_apply_correction(...)` (click *Install / refresh
  helpers* once after pulling this version; the console prompts when outdated).
- **SQL** — `SELECT abhyas_apply_correction(ref, question, options::jsonb,
  correct_index, explanation, identity_key, source_identity, quality,
  source_location, source_number, note, actor)`; identity keys come from
  `review/identity.js`. An app admin backend can call this over Neon's HTTP
  endpoint with a scoped role.
- **CLI** — `python -m sync.admin_apply fixes.json [--apply]` (dry run by
  default); the JSON format is documented in the script header. It calls the
  same SQL function, so its corrections show up in *Recent corrections* and can
  be undone from the console; an identical resubmission is a no-op.

Every console correction can be undone from *Recent corrections (undo)*:
`abhyas_revert_correction(audit_id)` restores the previous text, answer, identity
and source alias. It only undoes the newest un-reverted correction of a question
and refuses if the question changed since.

The local reviewer (`review/dashboard.py`) now refuses non-loopback `Host`
headers and any cross-site or non-JSON POST (DNS-rebinding / CSRF protection).

The corrected text reaches students at the next export. To publish sooner, run
the workflow manually with `only` = `qn_ids,export,upload,chapters,chapters_up`.

## Reported questions: one loop

```
app report -> backend -> [pipeline: reports step] -> Neon reported_questions
                                  ^                        |
   resolvereports (push-back) ----+---- close when the question is corrected
```

- `sync.sync_reports` (pipeline step `reports`, non-fatal, runs after dedupe)
  pulls new and changed reports (a full re-read every 7 days catches status
  changes the backend might not flag), closes every open report whose question
  - or a duplicate merged into it - was corrected after the report was filed,
  and pushes each resolution back so the app stops showing it as open.
- A change made here (console Resolve/Reopen, a correction, an undo) is marked
  `backend_dirty` and survives a pull until the backend acknowledges it.
- Correcting from the console (Reported tab -> *Fix question*) closes the
  report in the same transaction; *Undo* reopens exactly those reports.
- The backend side ships with the backend repo (`gas/admin-reports.gs`, or
  `handlers/pipeline.ts` on Supabase); see `apps_script/README.md` for the contract.

### Correct from the backend (no console)

The backend's `admincorrect` action validates a qn-id correction and starts the
*Apply admin corrections* workflow (`workflow_dispatch`), which runs
`python -m sync.admin_apply`, re-exports and uploads, and pushes the closed
reports back. The workflow waits for a running daily pipeline instead of
overlapping it, and installs the SQL functions itself if they are missing.

## Safety limits (all overridable)

| Guard | Default | Override |
|---|---|---|
| Sync refuses to hard-delete files missing from Drive | >25 files or >10% | `SYNC_ALLOW_MASS_DELETE=1`, `SYNC_MAX_DELETE_FILES`, `SYNC_MAX_DELETE_PCT` |
| Dedupe refuses an unusually large merge | >500 merges or >5% of live questions (exit 3) | `DEDUPE_ALLOW_LARGE=1`, `DEDUPE_MAX_MERGES`, `DEDUPE_MAX_MERGE_PCT` |
| Corrections fetch is paginated; watermark never passes unread items | 500/page, 50 pages | - |
| One failing correction stays in `correction_backlog` and no longer blocks the run | - | `CORRECTIONS_STRICT=1` |
| Export layout: files of 50 questions per subtopic, remainder in the last file | on | `EXPORT_STABLE_PARTS=1` switches to hash-assigned parts (uneven, can exceed 50) |
| Gemini shortened to fit the run budget | `PIPELINE_BUDGET_SECONDS=9900` in CI | - |
| `chapters-data.js` validated, written atomically, uploaded in place (same Drive id) | - | - |

## Question identity

Four keys, each with exactly one job. They are not interchangeable.

| Key | Type | What it is | Used by |
|---|---|---|---|
| `questions.id` | bigint PK | Internal row id | `reported_questions.qid` (BIGINT), audit/snapshots (`dedup_deletions`, `review_deletions`), subtopic and image links, console edit/delete |
| `questions.stable_qn_id` | text, unique | Readable public id `LCCCSSSFQQQQ` (level, chapter, subtopic, file, sequence) | Exported as `public_qn`; assigned by `qn_ids` after classification, reused when a correction rewrites a question |
| `questions.identity_key` | text | sha256 of canonical question text + sorted canonical options, scoped to one chapter | Exact dedupe, and the merge guards in `review/admin_functions.sql` |
| `questions.source_question_key` | text | `n:<printed question number>`, else `i:<content hash>` | Drive sync and corrections: finds the same source item after renumbering or edits (`source_identity` + `correction_source_aliases_v2` carry the pre-edit identity) |

Because `reported_questions.qid` is a BIGINT and the app sends the exported
`id` back, `id` stays the numeric internal id: a public id there would arrive as
a string, fail the integer cast, and silently null out the report's question
link. The public id therefore travels as its own field, `public_qn`.

`--public-qn` on the exporter swaps `id` to the public string when a client is
ready for that migration; until then it is opt-in only.

## Hosted admin console (`index.html`)

`https://abhyasapp.github.io/DRIVETONEONTODRIVE/` is the pipeline homepage and the
duplicate-review console. Pages serves it as a static file, so there is no server:
the page talks to Neon's HTTPS SQL endpoint (`https://<project-host>/sql`) straight
from your browser.

- **Overview** — live counts, reducible duplicates, level and classification breakdown.
- **Verify** — structural checks (unanswered, out-of-range answer index, empty options).
- **Exact duplicates** — identical identity inside one chapter; merge the copies that
  share one answer in a single click.
- **Near duplicates** — the fuzzy queue: side-by-side compare, edit, merge, delete,
  reject, and **Merge all agreeing** — one audited sweep that merges every pending pair
  whose two copies already resolve to the same answer, in chunks, leaving unanswered and
  conflicting pairs for a human. A chapter picker lists every chapter holding pending
  pairs with its own counts — `221 pending · 92 can merge now · 129 need an edit` — so
  one chapter can be finished before moving on; the queue filter (all / answers agree /
  conflicts only) then narrows that chapter further.
- **Questions** — search (including exact DB id), filter (level, chapter,
  unanswered / duplicate members / human-corrected), sort, edit with live
  report-impact preview, delete, inspect **Recent corrections** (filter/note
  search/CSV export/undo), and triage **Incoming correction backlog** items.
- **Reported** — triage student reports with Snapshot-vs-Live diffs, filter by
  link health or triage state, relink orphaned reports via merge history
  (`dedup_deletions`), prefill fixes from a student's chosen answer, batch
  resolve/reopen, and run **Reconcile corrected**.
- **Pipeline history** — the six most recent workflow runs with result and duration, plus a
  link to the full run log and the `pipeline-logs-<run_id>` artifact (7-day retention).

One-time setup per database: paste the Neon connection string, then **Install / refresh
helpers** (`node server.js` also serves the console locally on port 3000). That
creates the audit tables (`dedup_deletions`, `dedupe_source_tombstones`,
`dedupe_review_candidates`) plus the `abhyas_*` SQL helpers. The string is kept
in `sessionStorage` only — never in git, localStorage or a URL — and is wiped by
**Disconnect** or closing the tab.

Safety built into `review/admin_functions.sql` (enforced in Postgres, not the page):

- a merge refuses pairs from different chapters, pairs where either answer is missing,
  and pairs whose correct answers disagree;
- "disagree" is decided by `abhyas_answers_equivalent`, so a source typo is not a
  disagreement: `Gnatt chart` / `Gantt chart` and `all the above` / `all of the above`
  merge, while `increase` / `decrease`, `2-3%` / `3-4%`, and `2/5mr²` / `2/5mr` never do.
  Digits, signs and non-ASCII symbols must match exactly and the letters must start and
  end the same, which is what keeps the rule safe. The same logic lives in
  `dedupe/content_identity.py` and `review/identity.js`; the three stay in parity.
- a merge a **reviewer clicks by hand** is allowed a little further: `abhyas_answers_mergeable`
  accepts answers that are at least 80% alike (`MERGE_SIMILARITY`) while still requiring
  the same first and last character, so `2-3% of estmated amount` / `2-3% of estimated
  amount` (94%) merge, but `increase` / `decrease` (87% alike, opposite meaning) do not.
  The console shows the percentage on the pair and writes it into the candidate's review
  note. The unattended sweeps — `abhyas_merge_agreeing_candidates` and the pipeline's
  exact-group merge — keep using the strict typo rule, so nothing merges at 80% without
  a person pressing the button.
- `abhyas_merge_agreeing_candidates(limit, dry_run)` applies the same rules to the whole
  queue: the two answer keys are compared in SQL, the keeper is the human-corrected copy
  (then higher quality score, then older id), a refusal is recorded on the candidate, and
  `dry_run` reports what would merge without touching a row;
- the deleted row is snapshotted into `dedup_deletions` and the source location into
  `dedupe_source_tombstones`, so a later Drive sync of the same file resolves the old
  question to the keeper instead of resurrecting it;
- editing recomputes `identity_key` / `source_identity` with `review/identity.js`,
  a line-by-line port of `dedupe/content_identity.py`, so a corrected question is not
  imported as "new" on the next cron run.

Console checks (Node, no database server needed — PGlite is a WASM Postgres):

```bash
node tests/test_console_identity.mjs   # JS identity == Python identity (126 vectors)
node tests/test_apps_script.mjs        # Apps Script contract checks
node tests/test_admin_sql.mjs          # SQL helpers + console queries on PGlite
node tests/test_reported_sql.mjs       # Reported triage + reconciliation SQL on PGlite
```

Notes: use a Neon role scoped to this one database — anyone holding the string can read
and write. Non-Neon hosts (`localhost`, other providers) are only supported by the local
reviewer (`python review/dashboard.py`), which connects with `DATABASE_URL`.

Secrets: see `SECRETS.md`. Optional env: `DRIVE_PARENT_ID`, `GEMINI_STEP_TIMEOUT`.
