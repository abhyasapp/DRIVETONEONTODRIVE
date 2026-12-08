#!/usr/bin/env python3
"""
generate_chapters_data.py  (v9)
------------------------------
Builds abhyas_export/chapters-data.js.

The tree is:

    level7 / level5 / gk / iq
      └ chapter          <- Drive: <layer>/<level>/<chapter folder>
         ├ subtopic ...  <- Neon: subtopics + export_files (classified parts)
         └ book ...      <- Drive: <chapter>/<book folder>/<file>.json

Drive is the backbone: the same uniform layer the sync reads
(DRIVE_TARGET_ID, 13rZVtUQ-yiJqWKAfogdV2WHfkOXSDb7Y) decides which levels,
chapters, books and files exist. Neon only ADDS the subtopics (and the
mixed-question parts) to the chapters it knows about.

Inside a chapter the order is always:

    1. numbered subtopics from Neon, by code   "3.1 STRUCTURAL ANALYSIS"
    2. "Mixed Questions" from Neon (mixedqn)   "3.7 Mixed Questions"
    3. books from Drive, alphabetically        "D Prasad" -> {"1-100": fid}
    4. "LAKSHYA BANK" (only when LAKSHYA_FILE_IDS is set)

A chapter that exists in Neon but has no Drive folder is appended after the
Drive chapters so its subtopics are never lost. A Drive chapter folder with no
folder_map entry is kept (keyed by its folder name) and reported.

Usage:
    python -m export.generate_chapters_data
    python -m export.generate_chapters_data --dry-run
    python -m export.generate_chapters_data --levels level7,gk
    python -m export.generate_chapters_data --no-drive      # DB-only build
"""

import argparse
import json
import os
import re
import tempfile

from dotenv import load_dotenv

from utils.db import connect as db_connect
from sync.sync_any_level import (
    LAYER_ROOT, LEVEL_CONFIG, is_folder, list_children, make_drive, norm_name,
)

load_dotenv()

LEVELS = ["level7", "level5", "gk", "iq"]

OUT_PATH = os.path.join("abhyas_export", "chapters-data.js")

_RANGE_RE = re.compile(r"(\d+)\s*(?:-|to|_)\s*(\d+)\b")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def order_key(ch_key):
    """Sort chapters numerically when possible."""
    try:
        return (0, [int(p) for p in str(ch_key).split(".")])
    except ValueError:
        return (1, str(ch_key))


def code_key(code):
    try:
        return (0, [int(p) for p in code.split(".")])
    except ValueError:
        return (1, code)


def next_two_prefixes(real_codes):
    """Codes Mixed Questions / LAKSHYA BANK should use after the real ones."""
    parsed = []
    for c in real_codes:
        try:
            parsed.append([int(p) for p in c.split(".")])
        except ValueError:
            continue
    if not parsed:
        return None, None
    prefix = parsed[0][:-1]
    max_last = max(p[-1] for p in parsed)
    if not prefix:
        return str(max_last + 1), str(max_last + 2)
    return (".".join(str(x) for x in prefix + [max_last + 1]),
            ".".join(str(x) for x in prefix + [max_last + 2]))


def next_prefix(real_codes, offset):
    """Code N+offset for the given real subtopic codes (or None)."""
    parsed = []
    for c in real_codes:
        try:
            parsed.append([int(p) for p in c.split(".")])
        except ValueError:
            continue
    if not parsed:
        return None
    prefix = parsed[0][:-1]
    max_last = max(p[-1] for p in parsed)
    if not prefix:
        return str(max_last + offset)
    return ".".join(str(x) for x in prefix + [max_last + offset])


def range_of(s):
    m = _RANGE_RE.search(s or "")
    return f"{m.group(1)}-{m.group(2)}" if m else None


def file_label(level_key, subtopic):
    """Leaf label inside a book: the question range for L5/L7, the stem for gk/iq."""
    stem = (subtopic or "").rsplit("/", 1)[-1].strip()
    if stem.lower().endswith(".json"):
        stem = stem[:-5]
    if level_key in ("level5", "level7"):
        return range_of(stem) or stem or "Unknown"
    return stem or "Unknown"


def walk_json_all(drive, folder_id, prefix="", depth=0):
    """
    Recursive JSON walk that KEEPS every folder, LAKSHYA included.

    The sync skips LAKSHYA because those files must never reach Neon. The
    chapter index is different: the app shows the LAKSHYA books too, so this
    walker keeps them.
    """
    if depth > 6:
        print(f"    [WARN] max walk depth 6 reached at folder {folder_id}")
        return
    for item in list_children(drive, folder_id):
        if is_folder(item):
            sub = f"{prefix}{item['name']}/"
            yield from walk_json_all(drive, item["id"], sub, depth + 1)
        elif item["name"].lower().endswith(".json"):
            yield item, prefix + item["name"][:-5]


def dedupe(items):
    """[(label, fid)] -> keep the first entry per fid, sorted by label."""
    seen, out = set(), []
    for label, fid in sorted(items, key=lambda t: (t[0] or "").lower()):
        if not fid or fid in seen:
            continue
        seen.add(fid)
        out.append((label, fid))
    return out


# ---------------------------------------------------------------------------
# Drive
# ---------------------------------------------------------------------------

def find_subroot(drive, subroot):
    wanted = norm_name(subroot)
    for item in list_children(drive, LAYER_ROOT):
        if is_folder(item) and norm_name(item["name"]) == wanted:
            return item
    return None


def build_drive_level(drive, level_key):
    """
    Walk <layer>/<level>/ the same way the sync does and return

        chapters: {chapter_key: {"folder": name, "books": {book: [(label, fid)]}}}
        unmapped: [(folder_name, chapter_key)]

    Every folder is kept, LAKSHYA included: the chapter index shows the LAKSHYA
    books as their own book. Only the sync skips LAKSHYA (it never reaches Neon).
    Also works on an old per-level root: pass its id as LAYER_ROOT/DRIVE_TARGET_ID.
    """
    cfg = LEVEL_CONFIG.get(level_key) or {}
    folder_map = {norm_name(k): v for k, v in (cfg.get("folder_map") or {}).items()}
    default_book = cfg.get("default_book") or "ABHYAS"
    use_subfolder_as_book = cfg.get("use_subfolder_as_book", True)

    subroot = find_subroot(drive, cfg.get("subroot") or level_key)
    if subroot is None:
        print(f"  [WARN] {level_key}: folder {cfg.get('subroot') or level_key!r} "
              f"not found in the layer - level will have no books")
        return {}, []

    chapters, unmapped = {}, []
    for folder in sorted(list_children(drive, subroot["id"]),
                         key=lambda f: f["name"].lower()):
        if not is_folder(folder):
            continue

        key = folder_map.get(norm_name(folder["name"]))
        if key is None:
            key = folder["name"]
            # A level with no folder_map at all (iq) is expected to take its
            # chapter keys from the Drive folder names; only report drift for
            # levels that do have a mapping.
            if folder_map:
                unmapped.append((folder["name"], key))

        entry = chapters.setdefault(key, {"folder": folder["name"], "books": {}})

        for child in list_children(drive, folder["id"]):
            if is_folder(child):
                if use_subfolder_as_book:
                    leaves = entry["books"].setdefault(child["name"], [])
                    for f, subtopic in walk_json_all(drive, child["id"]):
                        leaves.append((file_label(level_key, subtopic), f["id"]))
                else:
                    leaves = entry["books"].setdefault(default_book, [])
                    for f, subtopic in walk_json_all(
                            drive, child["id"], prefix=child["name"] + "/"):
                        leaves.append((file_label(level_key, subtopic), f["id"]))
            elif child["name"].lower().endswith(".json"):
                leaves = entry["books"].setdefault(default_book, [])
                leaves.append((file_label(level_key, child["name"][:-5]), child["id"]))

    for entry in chapters.values():
        entry["books"] = {b: leaves for b, leaves in entry["books"].items() if leaves}
    return chapters, unmapped


# ---------------------------------------------------------------------------
# Neon
# ---------------------------------------------------------------------------

def load_db(cur):
    db = {"labels": {}, "chapter_names": {}, "subtopics": {},
          "classified": {}, "mixed": {}}

    cur.execute("SELECT level_key, label FROM levels")
    db["labels"] = dict(cur.fetchall())

    cur.execute("""
        SELECT l.level_key, c.chapter_key, c.chapter_name
        FROM chapters c JOIN levels l ON l.id = c.level_id
    """)
    for lv, ch, name in cur.fetchall():
        db["chapter_names"][(lv, ch)] = name

    cur.execute("""
        SELECT l.level_key, c.chapter_key, s.code, s.title
        FROM subtopics s
        JOIN chapters c ON c.id = s.chapter_id
        JOIN levels l   ON l.id = c.level_id
        ORDER BY s.code
    """)
    for lv, ch, code, title in cur.fetchall():
        db["subtopics"].setdefault((lv, ch), []).append((code, title))

    cur.execute("""
        SELECT l.level_key, c.chapter_key, s.code, ef.part_number, ef.drive_file_id
        FROM export_files ef
        JOIN subtopics s ON s.id = ef.subtopic_id
        JOIN chapters c  ON c.id = s.chapter_id
        JOIN levels l    ON l.id = c.level_id
        WHERE s.code <> 'mixedqn'
        ORDER BY ef.part_number
    """)
    for lv, ch, code, part, fid in cur.fetchall():
        db["classified"].setdefault((lv, ch, code), []).append((part, fid))

    cur.execute("""
        SELECT l.level_key, c.chapter_key, ef.part_number, ef.drive_file_id
        FROM export_files ef
        JOIN subtopics s ON s.id = ef.subtopic_id
        JOIN chapters c  ON c.id = s.chapter_id
        JOIN levels l    ON l.id = c.level_id
        WHERE s.code = 'mixedqn'
        ORDER BY ef.part_number
    """)
    for lv, ch, part, fid in cur.fetchall():
        db["mixed"].setdefault((lv, ch), []).append((part, fid))

    return db


# ---------------------------------------------------------------------------
# compose
# ---------------------------------------------------------------------------

def build(level_keys, use_drive):
    conn = db_connect()
    cur = conn.cursor()
    db = load_db(cur)
    cur.close()
    conn.close()

    drive = make_drive() if use_drive else None

    CH_NAMES, LEVEL_LABELS, DRIVE, SUB_KINDS = {}, {}, {}, {}
    unmapped_all = {}

    for level_key in level_keys:
        drive_chapters, unmapped = (({}, []) if drive is None
                                    else build_drive_level(drive, level_key))
        unmapped_all[level_key] = unmapped

        LEVEL_LABELS[level_key] = (db["labels"].get(level_key)
                                   or ("IQ" if level_key == "iq" else level_key))
        CH_NAMES[level_key], DRIVE[level_key], SUB_KINDS[level_key] = {}, {}, {}

        db_only = sorted({ch for (lv, ch) in db["chapter_names"] if lv == level_key},
                         key=order_key)
        ordered = sorted(drive_chapters, key=lambda k: order_key(k))
        ordered += [ch for ch in db_only if ch not in drive_chapters]

        for ch_key in ordered:
            entry = drive_chapters.get(ch_key, {"folder": None, "books": {}})
            name = (db["chapter_names"].get((level_key, ch_key))
                    or entry["folder"] or ch_key)
            CH_NAMES[level_key][ch_key] = name
            chapter = {}
            kinds = {}

            subs = db["subtopics"].get((level_key, ch_key), [])
            real_codes = [c for c, _t in subs if c != "mixedqn"]

            # 1) numbered subtopics from Neon
            for code, title in sorted(subs, key=lambda t: code_key(t[0])):
                if code == "mixedqn":
                    continue
                parts = db["classified"].get((level_key, ch_key, code))
                if not parts:
                    continue
                label = f"{code} {title}"
                if len(parts) == 1 and parts[0][0] == 1:
                    chapter[label] = {"All": parts[0][1]}
                else:
                    chapter[label] = {f"part {p}": fid for p, fid in parts}
                kinds[label] = "subtopic"

            # 2) mixed questions from Neon
            mixed = db["mixed"].get((level_key, ch_key))
            if mixed:
                mp, _op = next_two_prefixes(real_codes)
                label = "Mixed Questions" if mp is None else f"{mp} Mixed Questions"
                chapter[label] = {f"part {p}": fid for p, fid in mixed}
                kinds[label] = "mixed"

            # 3) books from Drive
            for book in sorted(entry["books"], key=lambda s: s.lower()):
                leaves = dedupe(entry["books"][book])
                if not leaves:
                    continue
                bucket, seen_labels = {}, set()
                for file_label_, fid in leaves:
                    label = file_label_
                    if label in seen_labels:
                        n = 2
                        while f"{file_label_} ({n})" in seen_labels:
                            n += 1
                        label = f"{file_label_} ({n})"
                    seen_labels.add(label)
                    bucket[label] = fid
                key = book
                if key in chapter:
                    key = f"{book} (book)"
                chapter[key] = bucket
                kinds[key] = "book"

            # 4) LAKSHYA bank (only when the environment provides the map)
            lakshya = LAKSHYA_MAP.get(level_key, {}).get(ch_key) if LAKSHYA_MAP else None
            if lakshya:
                offset = 3 if any(v == "book" for v in kinds.values()) else 2
                code = next_prefix(real_codes, offset)
                label = "LAKSHYA BANK" if code is None else f"{code} LAKSHYA BANK"
                bucket, seen = {}, set()
                for stem, fid in sorted(lakshya.items(), key=lambda x: x[0].lower()):
                    if not fid or fid in seen:
                        continue
                    seen.add(fid)
                    leaf, n = stem, 2
                    while leaf in bucket:
                        leaf = f"{stem} ({n})"
                        n += 1
                    bucket[leaf] = fid
                if bucket:
                    chapter[label] = bucket
                    kinds[label] = "subtopic"

            DRIVE[level_key][ch_key] = chapter
            SUB_KINDS[level_key][ch_key] = kinds

    return CH_NAMES, LEVEL_LABELS, DRIVE, SUB_KINDS, unmapped_all


def load_lakshya_map():
    path = os.getenv("LAKSHYA_FILE_IDS", "").strip()
    if not path or not os.path.exists(path):
        return {}
    try:
        raw = json.load(open(path, encoding="utf-8"))
    except Exception as exc:                      # malformed map: keep going
        print(f"  [WARN] LAKSHYA_FILE_IDS unreadable ({exc}) - skipping bank")
        return {}
    out = {}
    for level_key, files in raw.items():
        if level_key == "iq":
            continue                              # folded into gk below
        out[level_key] = files
    gk = {}
    for source in ("gk", "iq"):
        for ch_key, files in (raw.get(source) or {}).items():
            target = gk.setdefault("21" if source == "iq" else "1", {})
            target.update(files)
    if gk:
        out["gk"] = gk
    return out


LAKSHYA_MAP = load_lakshya_map()


# ---------------------------------------------------------------------------
# emit
# ---------------------------------------------------------------------------

def to_js(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2)


CHAPTERDATA_BLOCK = r"""
/* ----------------------------------------------------------------------
   CHAPTERDATA -- accessor API used by app.js / objective.js / admin.html.
   Signatures unchanged from the previous version; refs now also carry
   `kind` ("subtopic" | "mixed" | "book") so source books shipped straight
   from Drive are never mistaken for classified subtopics.
   ---------------------------------------------------------------------- */
(function(){
'use strict';

function _levels(){ return Object.keys(LEVEL_LABELS); }
function levelLabel(lv){ return LEVEL_LABELS[lv] || lv; }
function chapters(lv){ return CH_NAMES[lv] || {}; }
function chapterName(lv, ch){
  return (CH_NAMES[lv] && CH_NAMES[lv][String(ch)]) || `Chapter ${ch}`;
}
function books(lv, ch){
  return (DRIVE[lv] && DRIVE[lv][String(ch)]) || {};
}
function files(lv, ch, sub){
  return books(lv, ch)[sub] || {};
}
function kindOf(lv, ch, sub){
  return ((SUB_KINDS[lv] || {})[String(ch)] || {})[sub] || 'subtopic';
}

function chapterFileRefs(lv, ch){
  const out     = [];
  const chSubs  = books(lv, ch);
  const chLabel = chapterName(lv, ch);
  Object.keys(chSubs).forEach(subLabel => {
    const fm = chSubs[subLabel] || {};
    Object.keys(fm).forEach(fileLabel => {
      const fid = fm[fileLabel];
      if (!fid) return;
      out.push({
        lv:       String(lv),
        ch:       String(ch),
        book:     subLabel,
        subtopic: fileLabel,
        fid:      String(fid),
        kind:     kindOf(lv, ch, subLabel),
        key:      `${lv}_${ch}_${subLabel}_${fileLabel}`,
        name:     `${chLabel} -- ${subLabel} -- ${fileLabel}`
      });
    });
  });
  return out;
}

function allFileRefs(){
  const out = [];
  _levels().forEach(lv => {
    Object.keys(CH_NAMES[lv] || {}).forEach(ch => {
      out.push(...chapterFileRefs(lv, ch));
    });
  });
  return out;
}

function fileCount(lv, ch, sub){
  if (!lv){
    let t = 0;
    _levels().forEach(l => {
      Object.keys(CH_NAMES[l] || {}).forEach(c => {
        t += chapterFileRefs(l, c).length;
      });
    });
    return t;
  }
  if (!ch){
    let t = 0;
    Object.keys(CH_NAMES[lv] || {}).forEach(c => {
      t += chapterFileRefs(lv, c).length;
    });
    return t;
  }
  if (!sub) return chapterFileRefs(lv, ch).length;
  return Object.values(files(lv, ch, sub) || {}).filter(Boolean).length;
}

if (typeof window !== 'undefined') {
  window.CH_NAMES      = CH_NAMES;
  window.LEVEL_LABELS  = LEVEL_LABELS;
  window.DRIVE         = DRIVE;
  window.SUB_KINDS     = SUB_KINDS;
  window.ChapterData = {
    levels: _levels, levelLabel, chapters, chapterName,
    books, files, kindOf, chapterFileRefs, allFileRefs, fileCount
  };
}
})();
"""


def build_js(CH_NAMES, LEVEL_LABELS, DRIVE, SUB_KINDS):
    return (
        "/* ----------------------------------------------------------------------\n"
        "   CHAPTERS-DATA.JS -- ABHYAS AUTO-GENERATED\n"
        "   ======================================================================\n"
        "   level -> chapter -> entry, where an entry is either a Neon subtopic\n"
        "   (\"3.1 STRUCTURAL ANALYSIS\", leaves 'All' / 'part N') or a Drive book\n"
        "   (\"D Prasad\", leaves = that book's source files).\n"
        "\n"
        "   Drive (the sync layer) decides levels, chapters, books and files;\n"
        "   Neon adds the classified subtopics and the mixed-question parts.\n"
        "   Every subtopic/book leaf carries a `kind` through ChapterData.\n"
        "   ---------------------------------------------------------------------- */\n"
        "\nconst CH_NAMES = "     + to_js(CH_NAMES)     + ";\n"
        "\nconst LEVEL_LABELS = " + to_js(LEVEL_LABELS) + ";\n"
        "\nconst DRIVE = "        + to_js(DRIVE)        + ";\n"
        "\nconst SUB_KINDS = "    + to_js(SUB_KINDS)    + ";\n"
        + CHAPTERDATA_BLOCK
    )


def main():
    ap = argparse.ArgumentParser(description="Build chapters-data.js")
    ap.add_argument("--levels", default=",".join(LEVELS),
                    help="comma separated subset of " + ",".join(LEVELS))
    ap.add_argument("--no-drive", action="store_true",
                    help="build from Neon only (no Drive walk)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the tree summary, write nothing")
    args = ap.parse_args()

    level_keys = [lv.strip() for lv in args.levels.split(",") if lv.strip()]
    unknown = [lv for lv in level_keys if lv not in LEVELS]
    if unknown:
        raise SystemExit(f"unknown level(s): {', '.join(unknown)}")

    CH_NAMES, LEVEL_LABELS, DRIVE, SUB_KINDS, unmapped = build(
        level_keys, use_drive=not args.no_drive)

    for lv in level_keys:
        n_ch = len(DRIVE[lv])
        n_sub = n_mixed = n_book = n_leaves = 0
        for ch in DRIVE[lv]:
            for label, leaves in DRIVE[lv][ch].items():
                kind = SUB_KINDS[lv][ch].get(label, "subtopic")
                if kind == "book":
                    n_book += 1
                elif kind == "mixed":
                    n_mixed += 1
                else:
                    n_sub += 1
                n_leaves += len(leaves)
        print(f"  {lv}: {n_ch} chapters, {n_sub} subtopics, {n_mixed} mixed, "
              f"{n_book} books, {n_leaves} leaves")
        for folder, key in unmapped.get(lv, []):
            print(f"    [WARN] Drive chapter folder {folder!r} has no folder_map "
                  f"entry - kept as chapter key {key!r}")

    if not DRIVE or not any(DRIVE[lv] for lv in DRIVE):
        raise SystemExit("ERROR: no chapters found - refusing to write "
                         "chapters-data.js")

    js = build_js(CH_NAMES, LEVEL_LABELS, DRIVE, SUB_KINDS)
    for marker in ("const DRIVE", "const CH_NAMES", "const SUB_KINDS", "ChapterData"):
        if marker not in js:
            raise SystemExit(f"ERROR: generated script lacks '{marker}' - "
                             f"refusing to overwrite chapters-data.js")

    if args.dry_run:
        print("[DRY-RUN] nothing written.")
        return

    os.makedirs("abhyas_export", exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir="abhyas_export", suffix=".js.tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(js)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, OUT_PATH)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

    print(f"Wrote {OUT_PATH}")


if __name__ == "__main__":
    main()
