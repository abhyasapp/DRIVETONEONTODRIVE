#!/usr/bin/env python3
"""
merge_gk_sections.py
--------------------
The gk level used to have two artificial chapters:

    "1" General Awareness
    "2" Management

Both are replaced by ONE CHAPTER PER GK SECTION -- the topic folders of
<layer>/gk/ in Drive. Their books, source files, subtopics, exported
question files and classified questions move to the matching section
chapter, so nothing is lost.

Chapter keys become:

    "1"  .. "20"   the gk sections, in the same order as the layer
    "21"           IQ (was "3"; empty, kept as its own chapter)

Subtopics are renumbered inside their new chapter (11.1, 11.2, ...) so the
app's "<code> <title>" labels and the generator's Mixed/Original prefixes
stay consistent.

Usage:
    python -m scripts.merge_gk_sections --dry-run
    python -m scripts.merge_gk_sections --apply

Both flags print the full plan; only --apply writes.
"""

import json
import re
import sys

from utils.db import connect as db_connect

LEVEL_KEY = "gk"

# ---------------------------------------------------------------------------
# gk sections (Drive: <layer>/gk/<section>/<ABHYAS|Gorkhapatra>/*.json)
# ---------------------------------------------------------------------------
SECTION_ORDER = [
    "Civil Service Act and Regulations",
    "Constitution of Nepal",
    "Corruption Prevention Act",
    "Current Periodic Plan of Nepal",
    "Functional Scope of Public Services",
    "Geographical Diversity and Climate",
    "Local Government Operation Act",
    "Major Events and Current Affairs",
    "Major Natural Resources of Nepal",
    "Modern History of Nepal",
    "Physical Socio-Cultural and Economic Geography",
    "Public Procurement Act 2063",
    "Public Service Charter",
    "Sudurpaschim Special",
    "Sustainable Development and Climate Change",
    "UNO SAARC BIMSTEC",
    "Concept Objective and Public Policy",
    "Fundamentals of Management",
    "Governance System and Government",
    "Government Planning Budgeting and Accounting",
]
SECTIONS = {str(i): name for i, name in enumerate(SECTION_ORDER, 1)}

OLD_CHAPTER_KEYS = ("1", "2")          # General Awareness, Management
IQ_OLD, IQ_NEW = "3", "21"


def norm(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())


# book_name (normalized) -> section key
BOOK_SECTION = {
    "civil service act":                        "1",   # Civil Service Act and Regulations
    "constituion":                              "2",   # Constitution of Nepal
    "functional scope of public service":       "5",
    "major natural resources":                  "9",
    "nepal physical and socio":                 "11",
    "periodic plan":                            "4",
    "public policy":                            "17",
    "public service charter":                   "13",
    "sustainable development":                  "15",  # two books differ only in trailing space
    "international affairs":                    "16",
    "planning and management":                  "18",
    "asoj gorkhapatra_mcq_1-20_english":        "8",
    "gorkhapatra_asoj21_mcq_1-17_en":           "8",
}

# (old chapter key, old subtopic code) -> section key
SUBTOPIC_SECTION = {
    ("1", "1.1"):     "11",  # GEO&DEMO
    ("1", "1.2"):     "9",   # NAT RESOURCES
    ("1", "1.3"):     "4",   # PERIODIC PLAN
    ("1", "1.4"):     "15",  # SUST DEV&ENV
    ("1", "1.5"):     "8",   # SCIENCE & TECH   (current affairs catch-all)
    ("1", "1.6"):     "8",   # PUBLIC HEALTH
    ("1", "1.7"):     "2",   # CONSTITUTION
    ("1", "1.8"):     "16",  # INTL AFFAIRS
    ("1", "1.9"):     "16",  # REGIONAL ORGS
    ("1", "1.10"):    "8",   # CURRENT AFFAIRS
    ("1", "mixedqn"): "8",
    ("2", "2.1"):     "18",  # OFFICE MGMT
    ("2", "2.2"):     "1",   # CIVIL SERVICE ACT
    ("2", "2.3"):     "19",  # FEDERAL MINISTRY
    ("2", "2.4"):     "19",  # CONSTITUTIONAL BODIES
    ("2", "2.5"):     "20",  # BUDGET & ACCOUNTING
    ("2", "2.6"):     "5",   # SERVICE DELIVERY
    ("2", "2.7"):     "19",  # GOVERNANCE
    ("2", "2.8"):     "13",  # PUBLIC CHARTER
    ("2", "2.9"):     "18",  # MGMT FUNDAMENTALS
    ("2", "2.10"):    "17",  # HUMAN VALUES
    ("2", "mixedqn"): "18",
}


def code_int(code):
    try:
        return int(code.split(".")[-1])
    except (ValueError, AttributeError):
        return 10 ** 6


def build_plan(cur):
    cur.execute("SELECT id FROM levels WHERE level_key = %s", (LEVEL_KEY,))
    row = cur.fetchone()
    if not row:
        sys.exit("ERROR: gk level not found")
    level_id = row[0]

    cur.execute("SELECT chapter_key, id, chapter_name FROM chapters WHERE level_id = %s",
                (level_id,))
    chapters = {k: (cid, name) for k, cid, name in cur.fetchall()}

    # --- books -------------------------------------------------------------
    # Empty books (no files) are leftovers of older layouts: they are simply
    # dropped, otherwise the same generic name ('GATE') would be recreated in
    # every section.
    cur.execute("""SELECT b.id, c.chapter_key, b.book_name, count(f.id)
                   FROM books b JOIN chapters c ON c.id = b.chapter_id
                   LEFT JOIN files f ON f.book_id = b.id
                   WHERE c.level_id = %s
                   GROUP BY b.id, c.chapter_key, b.book_name
                   ORDER BY c.chapter_key, b.book_name""",
                (level_id,))
    books = cur.fetchall()

    # --- subtopics ---------------------------------------------------------
    cur.execute("""SELECT s.id, c.chapter_key, s.code, s.title
                   FROM subtopics s JOIN chapters c ON c.id = s.chapter_id
                   WHERE c.level_id = %s ORDER BY c.chapter_key, s.code""",
                (level_id,))
    subtopics = cur.fetchall()

    # --- IQ subtopics ------------------------------------------------------
    cur.execute("""SELECT s.id, s.code FROM subtopics s
                   JOIN chapters c ON c.id = s.chapter_id
                   WHERE c.level_id = %s AND c.chapter_key = %s
                   ORDER BY s.code""", (level_id, IQ_OLD))
    iq_subtopics = cur.fetchall()

    errors = []

    book_moves, empty_books = [], []
    for book_id, old_key, name, n_files in books:
        if old_key not in OLD_CHAPTER_KEYS:
            continue                      # already in another chapter
        if not n_files:
            empty_books.append((book_id, old_key, name))
            continue
        target = BOOK_SECTION.get(norm(name))
        if not target:
            errors.append(f"unmapped book in chapter {old_key}: {name!r}")
            continue
        book_moves.append((book_id, old_key, target, name))

    sub_moves = []
    for sub_id, old_key, code, title in subtopics:
        if old_key not in OLD_CHAPTER_KEYS:
            continue
        target = SUBTOPIC_SECTION.get((old_key, code))
        if not target:
            errors.append(f"unmapped subtopic {old_key}/{code} {title!r}")
            continue
        sub_moves.append((sub_id, old_key, code, title, target))

    # Final codes: sequential inside each target chapter, original order.
    by_target = {}
    for move in sub_moves:
        by_target.setdefault(move[4], []).append(move)
    ordered = []
    for target in sorted(by_target, key=lambda k: int(k)):
        rows = sorted(by_target[target],
                      key=lambda m: (code_int(m[2]), m[2]))
        n = 0
        for sub_id, old_key, code, title, _t in rows:
            if code == "mixedqn":
                new_code = "mixedqn"
            else:
                n += 1
                new_code = f"{target}.{n}"
            ordered.append((sub_id, old_key, code, title, target, new_code))

    iq_moves = []
    for i, (sub_id, code) in enumerate(
            [r for r in iq_subtopics if r[1] != "mixedqn"], 1):
        iq_moves.append((sub_id, code, f"{IQ_NEW}.{i}"))
    iq_moves += [(sub_id, code, "mixedqn")
                 for sub_id, code in iq_subtopics if code == "mixedqn"]

    # Any gk book/subtopic left in the old chapters after the moves?
    moved_books = {m[0] for m in book_moves}
    moved_subs = {m[0] for m in ordered}
    dropped = {b for b, k, n in empty_books}
    leftover_books = [(b, k) for b, k, _name, n in books
                      if k in OLD_CHAPTER_KEYS and b not in moved_books
                      and b not in dropped]
    leftover_subs = [(s, k) for s, k, c, t in subtopics
                     if k in OLD_CHAPTER_KEYS and s not in moved_subs]
    if leftover_books:
        errors.append(f"{len(leftover_books)} book(s) would stay behind")
    if leftover_subs:
        errors.append(f"{len(leftover_subs)} subtopic(s) would stay behind")

    # Other tables that carry a chapter id
    cur.execute("""SELECT count(*) FROM dedupe_review_candidates
                   WHERE chapter_id IN (SELECT id FROM chapters
                                        WHERE level_id = %s)""", (level_id,))
    review_rows = cur.fetchone()[0]
    cur.execute("""SELECT count(*) FROM correction_source_aliases_v2
                   WHERE chapter_id IN (SELECT id FROM chapters
                                        WHERE level_id = %s)""", (level_id,))
    alias_rows = cur.fetchone()[0]

    return {
        "level_id": level_id,
        "chapters": chapters,
        "book_moves": book_moves,
        "empty_books": empty_books,
        "sub_moves": ordered,
        "iq_moves": iq_moves,
        "errors": errors,
        "review_rows": review_rows,
        "alias_rows": alias_rows,
    }


def print_plan(plan):
    print(f"gk level id {plan['level_id']}")
    print("existing chapters: " +
          ", ".join(f"{k}={v[1]}" for k, v in sorted(plan["chapters"].items(),
                                                    key=lambda kv: (len(kv[0]), kv[0]))))
    print(f"\n{'=' * 70}\nSECTIONS (new chapter keys)\n{'=' * 70}")
    for key, name in SECTIONS.items():
        mark = " (reused)" if key in plan["chapters"] else ""
        print(f"  {key:>2}  {name}{mark}")
    print(f"  {IQ_NEW:>2}  IQ  (was key {IQ_OLD})")

    print(f"\n{'=' * 70}\nBOOKS  ({len(plan['book_moves'])} move, "
          f"{len(plan['empty_books'])} empty)\n{'=' * 70}")
    for book_id, old_key, target, name in plan["book_moves"]:
        print(f"  {old_key} -> {target:>2}  {name!r}")
    for book_id, old_key, name in plan["empty_books"]:
        print(f"  {old_key} -> drop  {name!r} (no files)")

    print(f"\n{'=' * 70}\nSUBTOPICS  ({len(plan['sub_moves'])})\n{'=' * 70}")
    for sub_id, old_key, code, title, target, new_code in plan["sub_moves"]:
        print(f"  {old_key}/{code:<8} -> {new_code:<8}  {title}")

    print(f"\nIQ subtopics: {plan['iq_moves']}")
    print(f"rows in dedupe_review_candidates: {plan['review_rows']}")
    print(f"rows in correction_source_aliases_v2: {plan['alias_rows']}")

    if plan["errors"]:
        print("\nERRORS:")
        for e in plan["errors"]:
            print(f"  - {e}")


def apply(plan, conn, cur):
    if plan["errors"]:
        sys.exit("refusing to apply: fix the errors above first")

    level_id = plan["level_id"]

    # 1) IQ chapter -> key "21"
    if IQ_NEW in plan["chapters"]:
        sys.exit(f"refusing to apply: chapter key {IQ_NEW} already exists")
    cur.execute("""UPDATE chapters SET chapter_key = %s, chapter_name = 'IQ'
                   WHERE level_id = %s AND chapter_key = %s""",
                (IQ_NEW, level_id, IQ_OLD))

    # 2) sections
    for key, name in SECTIONS.items():
        cur.execute("""INSERT INTO chapters (level_id, chapter_key, chapter_name)
                       VALUES (%s, %s, %s)
                       ON CONFLICT (level_id, chapter_key)
                       DO UPDATE SET chapter_name = EXCLUDED.chapter_name""",
                    (level_id, key, name))
    cur.execute("SELECT chapter_key, id FROM chapters WHERE level_id = %s", (level_id,))
    chapter_ids = dict(cur.fetchall())

    # 3) books
    for book_id, old_key, name in plan["empty_books"]:
        cur.execute("DELETE FROM books WHERE id = %s AND NOT EXISTS "
                    "(SELECT 1 FROM files WHERE book_id = %s)", (book_id, book_id))
    for book_id, old_key, target, name in plan["book_moves"]:
        cur.execute("""SELECT id FROM books WHERE chapter_id = %s AND lower(btrim(book_name)) = %s""",
                    (chapter_ids[target], norm(name)))
        hit = cur.fetchone()
        collision = None
        if hit and hit[0] != book_id:
            # Only fold two books together when their files do not overlap;
            # duplicates such as the two "Sustainable Development" books are
            # kept side by side and left for the sync/dedupe to resolve.
            cur.execute("""SELECT 1 FROM files a JOIN files b ON b.subtopic = a.subtopic
                           WHERE a.book_id = %s AND b.book_id = %s LIMIT 1""",
                        (hit[0], book_id))
            collision = cur.fetchone()
        if hit and hit[0] != book_id and not collision:
            cur.execute("UPDATE files SET book_id = %s WHERE book_id = %s",
                        (hit[0], book_id))
            cur.execute("DELETE FROM books WHERE id = %s", (book_id,))
        else:
            cur.execute("UPDATE books SET chapter_id = %s WHERE id = %s",
                        (chapter_ids[target], book_id))

    # 4) subtopics: temp codes first so unique(chapter_id, code) can't trip
    for sub_id, old_key, code, title, target, new_code in plan["sub_moves"]:
        cur.execute("UPDATE subtopics SET code = %s WHERE id = %s",
                    (f"tmp{int(sub_id)}", sub_id))
    for sub_id, old_key, code, title, target, new_code in plan["sub_moves"]:
        cur.execute("SELECT id FROM subtopics WHERE chapter_id = %s AND code = %s",
                    (chapter_ids[target], new_code))
        hit = cur.fetchone()
        if hit and hit[0] != sub_id:
            cur.execute("UPDATE export_files SET subtopic_id = %s WHERE subtopic_id = %s",
                        (hit[0], sub_id))
            cur.execute("""UPDATE question_subtopics SET subtopic_id = %s
                           WHERE subtopic_id = %s
                             AND NOT EXISTS (SELECT 1 FROM question_subtopics x
                                             WHERE x.question_id = question_subtopics.question_id
                                               AND x.subtopic_id = %s)""",
                        (hit[0], sub_id, hit[0]))
            cur.execute("DELETE FROM subtopics WHERE id = %s", (sub_id,))
        else:
            cur.execute("UPDATE subtopics SET chapter_id = %s, code = %s WHERE id = %s",
                        (chapter_ids[target], new_code, sub_id))

    # 5) IQ subtopics renumbered
    for sub_id, old_code, new_code in plan["iq_moves"]:
        cur.execute("UPDATE subtopics SET code = %s WHERE id = %s",
                    (new_code, sub_id))

    # 6) pending duplicate reviews follow their question's (new) chapter
    cur.execute("""UPDATE dedupe_review_candidates d
                   SET chapter_id = (
                       SELECT c2.id FROM questions q
                       JOIN files f  ON f.id = q.file_ref_id
                       JOIN books b  ON b.id = f.book_id
                       JOIN chapters c2 ON c2.id = b.chapter_id
                       WHERE q.id = d.q1_id)
                   WHERE d.chapter_id IN (SELECT id FROM chapters
                                          WHERE level_id = %s)
                     AND EXISTS (SELECT 1 FROM questions q
                                 JOIN files f ON f.id = q.file_ref_id
                                 JOIN books b ON b.id = f.book_id
                                 JOIN chapters c2 ON c2.id = b.chapter_id
                                 WHERE q.id = d.q1_id AND c2.level_id = %s
                                   AND c2.id <> d.chapter_id)""",
                (level_id, level_id))

    # 7) the two old chapters are now sections "1" and "2" -- nothing to delete
    allowed = [m for m in plan["book_moves"] if m[2] in OLD_CHAPTER_KEYS]
    cur.execute("""SELECT count(*) FROM books b JOIN chapters c ON c.id = b.chapter_id
                   WHERE c.level_id = %s AND c.chapter_key IN ('1','2')""", (level_id,))
    if cur.fetchone()[0] != len(allowed):
        sys.exit("unexpected book count after the move - rolling back")

    conn.commit()


def write_keywords(plan, path="config/gk_keywords.json"):
    """Re-key the classifier hints to the new chapters/codes."""
    raw = json.load(open(path, encoding="utf-8"))
    new = {}

    sub_map = {(m[1], m[2]): (m[4], m[5]) for m in plan["sub_moves"]}
    iq_map = {(IQ_OLD, m[1]): (IQ_NEW, m[2]) for m in plan["iq_moves"]}

    for ch_key, subs in raw.items():
        for full_key, words in subs.items():
            code = full_key.split()[0]
            title = full_key.split(" ", 1)[1] if " " in full_key else code
            target = sub_map.get((ch_key, code)) or iq_map.get((ch_key, code))
            if not target:
                print(f"  [WARN] keyword set {ch_key}/{code} has no target; dropped")
                continue
            new_ch, new_code = target
            new.setdefault(new_ch, {})[f"{new_code} {title}"] = words

    ordered = {k: new[k] for k in sorted(new, key=lambda x: (len(x), x))}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(ordered, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"  wrote {path}: " +
          ", ".join(f"ch {k} ({len(v)})" for k, v in ordered.items()))


def main():
    apply_changes = "--apply" in sys.argv
    if not apply_changes and "--dry-run" not in sys.argv:
        sys.exit(__doc__)

    conn = db_connect()
    cur = conn.cursor()
    plan = build_plan(cur)
    print_plan(plan)

    if not apply_changes:
        print("\n[DRY-RUN] nothing written. Re-run with --apply.")
        return

    print(f"\n{'=' * 70}\nAPPLYING\n{'=' * 70}")
    apply(plan, conn, cur)
    print("  chapters/books/subtopics updated")
    write_keywords(plan)
    print("done")


if __name__ == "__main__":
    main()
