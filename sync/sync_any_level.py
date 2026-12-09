"""
sync_any_level.py  (v7)
-----------------------
Robust incremental Google Drive → Neon sync.

Changes in v7 — ONE source folder, per-level subfolders:
  • Every level is read from its own subfolder of the uniform layer
    (DRIVE_TARGET_ID, 13rZVtUQ-yiJqWKAfogdV2WHfkOXSDb7Y):

        <layer>/level5/<chapter>/<book>/<file>.json
        <layer>/level7/<chapter>/<book>/<file>.json
        <layer>/gk/<topic>/<ABHYAS|Gorkhapatra>/<file>.json

    The legacy per-level roots (188sR9OY…, 1vErXjvx…, 1yQi7ms…) are no
    longer read. Override the layer root with DRIVE_TARGET_ID.

  • LAKSHYA is never ingested. A folder named "LAKSHYA" (any case) is
    skipped at any depth, so the exametix-derived bank files never reach
    the DB — the app gets them from lakshya_file_ids.json instead.

  • Book = the Drive book folder, subtopic = the JSON file stem:
        level5  "D Prasad" / "Sunil Shah" / "RK Shrestha"
        level7  the same, plus "D Prasad Book 1" / "D Prasad Book 2"
        gk      "ABHYAS" / "Gorkhapatra"

  • Each gk section folder is its own DB chapter: gk/<section>/ maps to
    chapter key 1..20 in the same order as folders in LEVEL_CONFIG below.
    The old "General Awareness" / "Management" chapters are gone; IQ is
    chapter 21. The iq/ subfolder is not synced: it holds only LAKSHYA
    files and has no level row in the DB.

Changes in v6.1:
  • GK: added "Current Affairs" folder mapping (was warning as unmapped).
    Mapped to chapter "1" because gk_keywords.json has 3 chapters and
    chapter 1 already contains subtopic "1.10 CURRENT AFFAIRS". The
    classifier sorts the folder's contents into that subtopic.

Changes in v6:
  • New per-level flag `use_file_as_book` (default False).
      - level5 / level7: False → direct files go to `default_book`,
                                 subfolders are books (unchanged).
      - gk:             True  → a direct JSON file becomes its own
                                 book (file stem = book name);
                                 files inside a subfolder use the
                                 subfolder name as the book name.
    This makes GK show meaningful names in the app
    ("Constitution", "Citizen Charter", "INTERNATIONAL AFFAIRS", …)
    instead of a single generic "GATE" book.

  • GK folder_map now points to the new chapter folders:
        "chapter 1: gk"          → "1"
        "chapter 2: management"  → "2"
        "chapter 3: iq"          → "3"
  • GK root_file_map is empty — all files live inside chapter folders.

  • Path-fallback for rotated Drive file_ids: if a Drive file_id is not
    in the DB but its (chapter, book, subtopic) matches an existing row,
    it is treated as a change of that row instead of a new file. This
    prevents the "1 new / 1 stale prune" loop on files whose upload
    replaced them with a fresh Drive id.

Unchanged from earlier versions:
  • Moved files keep their old DB row until the new copy is safely in.
  • Progress logging inside walk_level — one line per chapter folder.
  • Case- and whitespace-insensitive book-name comparison.
  • Deleted Drive files removed from DB.
  • canonical_id cleared before question deletion.
  • md5Checksum primary, modifiedTime fallback.
  • Drive client cached per worker thread.
  • Batched commits (default 25 files).
  • Hard timeout on Drive API calls.
  • --dry-run / --workers / --batch flags.

Usage:
    python sync_any_level.py all
    python sync_any_level.py level5
    python sync_any_level.py gk
    python sync_any_level.py all --dry-run
    python sync_any_level.py level5 --workers 8 --batch 50
"""

import io
import os
import re
import sys
import json
import threading
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

from psycopg2.extras import Json, execute_values

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from googleapiclient.errors import HttpError

from dotenv import load_dotenv

from config.settings import DRIVE_TARGET_ID
from utils.db import connect as db_connect
from dedupe.content_identity import (
    IDENTITY_VERSION, identity as content_identity, legacy_identity,
    source_question_key, source_location_key, compute_quality_score,
)
from dedupe.source_aliases import ensure_correction_source_alias_schema


# ============================================================================
# CONFIG
# ============================================================================

load_dotenv()

SERVICE_ACCOUNT_FILE = "service-account.json"
SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

DEFAULT_WORKERS   = 6
DEFAULT_BATCH     = 25
DRIVE_TIMEOUT     = 60
MAX_WALK_DEPTH    = 6

STRIP_IMAGES_FROM_RAW = True


# ============================================================================
# LEVEL CONFIGURATION
# ============================================================================

# The whole uniform layer lives in ONE Drive folder:
#
#   <LAYER_ROOT>/level5/<chapter>/<book>/<file>.json
#   <LAYER_ROOT>/level7/<chapter>/<book>/<file>.json
#   <LAYER_ROOT>/gk/<topic>/<ABHYAS|Gorkhapatra>/<file>.json
#
# Nothing outside it is read. `subroot` is the level's folder inside it.
LAYER_ROOT = DRIVE_TARGET_ID

# Folders that are never read from, at any depth. LAKSHYA holds the
# exametix-derived bank; those files are handed to the app through
# lakshya_file_ids.json, so ingesting them here would duplicate questions.
NEVER_FETCH_FOLDERS = {"lakshya"}

LEVEL_CONFIG = {

    "level5": {
        # level5/<chapter>/<book>/*.json   (no LAKSHYA folder for level5)
        "subroot": "level5",
        "folder_map": {
            "Surveying":                           "1",
            "Construction Materials":              "2",
            "Mechanics of Materials and Structures": "3",
            "Hydraulics":                          "4",
            "Soil Mechanics":                      "5",
            "Structural Design":                   "6",
            "Building Construction Technology":    "7",
            "Water Supply and Sanitation":         "8",
            "Irrigation Engineering":              "9",
            "Highway Engineering":                 "10",
            "Estimating and Costing":              "11",
            "Construction Management":             "12",
            "Airport Engineering":                 "13",
        },
        "default_book": "DPARSAD",       # only for JSON sitting loose in a chapter
        "use_subfolder_as_book": True,   # book folder = book
        "use_file_as_book":      False,
        "root_file_map": {},
    },

    "level7": {
        # level7/<chapter>/<book>/*.json   (LAKSHYA skipped)
        "subroot": "level7",
        "folder_map": {
            "Structural Engineering":  "1",
            "Engineering Survey":      "2",
            "Construction Materials":  "3",
            "Concrete Technology":     "4",
            "Geotechnical Engineering": "5",
            "Construction Management":  "6",
            "Estimating and Costing":   "7",
            "Engineering Drawing":      "8",
            "Engineering Economics":    "9",
            "Professional Practices":   "10",
        },
        "default_book": "DPARSAD",
        "use_subfolder_as_book": True,
        "use_file_as_book":      False,
        "root_file_map": {},
    },

    "gk": {
        # gk/<section>/<ABHYAS|Gorkhapatra>/*.json   (LAKSHYA skipped)
        #
        # One DB chapter per gk section, keys 1..20:
        #   "1"  Civil Service Act and Regulations
        #   ...
        #   "20" Government Planning Budgeting and Accounting
        #   "21" IQ (no Drive files yet)
        # Created by scripts/merge_gk_sections.py.
        "subroot": "gk",
        "folder_map": {
            "Civil Service Act and Regulations":             "1",
            "Constitution of Nepal":                         "2",
            "Corruption Prevention Act":                     "3",
            "Current Periodic Plan of Nepal":                "4",
            "Functional Scope of Public Services":           "5",
            "Geographical Diversity and Climate":            "6",
            "Local Government Operation Act":                "7",
            "Major Events and Current Affairs":              "8",
            "Major Natural Resources of Nepal":              "9",
            "Modern History of Nepal":                       "10",
            "Physical Socio-Cultural and Economic Geography": "11",
            "Public Procurement Act 2063":                   "12",
            "Public Service Charter":                        "13",
            "Sudurpaschim Special":                          "14",
            "Sustainable Development and Climate Change":    "15",
            "UNO SAARC BIMSTEC":                             "16",
            "Concept Objective and Public Policy":           "17",
            "Fundamentals of Management":                    "18",
            "Governance System and Government":              "19",
            "Government Planning Budgeting and Accounting":  "20",
        },
        "default_book": "ABHYAS",        # only for JSON sitting loose in a topic
        "use_subfolder_as_book": True,   # ABHYAS / Gorkhapatra = book
        "use_file_as_book":      False,
        "root_file_map": {},
    },

    "iq": {
        # iq/<chapter>/<book>/*.json
        #
        # Only used by the chapters-data generator (export/generate_chapters_data)
        # so the layer's iq/ folder can contribute books. There is no `iq` row
        # in levels, and `sync_any_level all` does not sync it: its folder holds
        # LAKSHYA only today, which is never fetched. Chapter keys fall back to
        # the Drive folder name until rows exist.
        "subroot": "iq",
        "folder_map": {},
        "default_book": "ABHYAS",
        "use_subfolder_as_book": True,
        "use_file_as_book":      False,
        "root_file_map": {},
    },
}


# ============================================================================
# PARSING CONSTANTS
# ============================================================================

DATA_URI_RE = re.compile(r"^data:([\w/+.-]+);base64,(.+)$", re.DOTALL)
QNUM_RE     = re.compile(r"^\s*(\d+)\s*[\.\)]\s*(.*)$", re.DOTALL)
BAD_ESCAPE  = re.compile(r"\\(?![\\\"/bfnrtu])")

IMAGE_KEYS = [
    "figure", "image", "img", "picture", "pic",
    "images", "imgs", "diagram", "image_url",
]
EXPLAIN_KEYS = ["explanation", "explain", "reason", "solution"]


# ============================================================================
# SMALL HELPERS
# ============================================================================

def norm_name(s):
    """Case- and whitespace-insensitive key for matching Drive names."""
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def with_timeout(fn, timeout):
    result = {"value": None, "error": None, "done": False}

    def _run():
        try:
            result["value"] = fn()
        except BaseException as e:
            result["error"] = e
        finally:
            result["done"] = True

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout)
    if not result["done"]:
        raise TimeoutError(f"operation timed out after {timeout}s")
    if result["error"]:
        raise result["error"]
    return result["value"]


# ============================================================================
# GOOGLE DRIVE
# ============================================================================

_drive_cache = {}
_drive_lock = threading.Lock()


def make_drive():
    # Production uses the service account; local runs fall back to the shared
    # OAuth token so a read-only dry run does not require a downloaded key.
    if os.path.exists(SERVICE_ACCOUNT_FILE):
        creds = service_account.Credentials.from_service_account_file(
            SERVICE_ACCOUNT_FILE, scopes=SCOPES
        )
    else:
        from utils.drive_auth import get_credentials
        creds = get_credentials()
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def thread_drive():
    tid = threading.get_ident()
    with _drive_lock:
        if tid not in _drive_cache:
            _drive_cache[tid] = make_drive()
        return _drive_cache[tid]


def is_folder(item):
    return item["mimeType"] == "application/vnd.google-apps.folder"


def list_children(drive, folder_id):
    items, token = [], None
    while True:
        def _call():
            return drive.files().list(
                q=f"'{folder_id}' in parents and trashed = false",
                fields=("nextPageToken, files(id, name, mimeType, "
                        "modifiedTime, md5Checksum)"),
                pageSize=200,
                pageToken=token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ).execute(num_retries=3)

        response = with_timeout(_call, DRIVE_TIMEOUT)
        items.extend(response.get("files", []))
        token = response.get("nextPageToken")
        if not token:
            break
    return items


def is_never_fetch(folder_name):
    """LAKSHYA (and anything else in NEVER_FETCH_FOLDERS) is ignored."""
    return norm_name(folder_name) in NEVER_FETCH_FOLDERS


def walk_json_recursive(drive, folder_id, prefix="", depth=0):
    if depth > MAX_WALK_DEPTH:
        print(f"    [WARN] max walk depth {MAX_WALK_DEPTH} reached at "
              f"folder {folder_id}")
        return

    for item in list_children(drive, folder_id):
        if is_folder(item):
            if is_never_fetch(item["name"]):
                print(f"        [skip] {item['name']!r} (never fetched)")
                continue
            sub_prefix = (prefix + item["name"] + "/") if prefix \
                         else (item["name"] + "/")
            yield from walk_json_recursive(drive, item["id"], sub_prefix, depth + 1)
        elif item["name"].lower().endswith(".json"):
            stem = item["name"][:-5]
            yield item, prefix + stem


_layer_root_children = {}
_layer_root_lock = threading.Lock()


def layer_root_children(drive):
    """List the layer root once per run instead of once per level."""
    tid = threading.get_ident()
    with _layer_root_lock:
        if tid not in _layer_root_children:
            _layer_root_children[tid] = list_children(drive, LAYER_ROOT)
        return _layer_root_children[tid]


def resolve_level_root(drive, level_key):
    """Locate the level's subfolder inside the single layer root."""
    cfg = LEVEL_CONFIG[level_key]
    wanted = norm_name(cfg["subroot"])
    print(f"    layer root {LAYER_ROOT}: looking for {cfg['subroot']!r} ...")
    for item in layer_root_children(drive):
        if is_folder(item) and norm_name(item["name"]) == wanted:
            print(f"    level root: {item['name']!r} [{item['id']}]")
            return item["id"]
    raise SystemExit(f"ERROR {level_key}: subfolder {cfg['subroot']!r} not "
                     f"found in layer root {LAYER_ROOT}")


def walk_level(drive, level_key):
    """
    Yield one dict per JSON file, read only from
    <LAYER_ROOT>/<subroot>/<chapter>/<book>/…

    Behaviour is driven by three per-level flags:

      use_subfolder_as_book = True  (level5, level7, gk)
          Each subfolder inside a chapter folder becomes a `book`:
          "D Prasad", "Sunil Shah", "RK Shrestha" for level5/level7,
          "ABHYAS" / "Gorkhapatra" for gk. Subtopic is the file's relative
          path inside that book folder (normally just the file stem).

      use_file_as_book = True  (unused now)
          A direct JSON file becomes its own book: book = subtopic = stem.

      use_file_as_book = False  (all current levels)
          A JSON sitting loose in the chapter folder is placed under
          `default_book`, subtopic = file stem.

    A folder named LAKSHYA (any case, any depth) is never read.
    """
    cfg = LEVEL_CONFIG[level_key]
    norm_folder_map = {norm_name(k): v for k, v in cfg["folder_map"].items()}
    norm_root_map   = {norm_name(k): v for k, v in cfg.get("root_file_map", {}).items()}
    default_book    = cfg["default_book"]
    use_subfolder_as_book = cfg.get("use_subfolder_as_book", True)
    use_file_as_book      = cfg.get("use_file_as_book", False)

    root_id = resolve_level_root(drive, level_key)
    root_children = list_children(drive, root_id)

    folders_at_root = [x for x in root_children if is_folder(x)]
    files_at_root   = [x for x in root_children if not is_folder(x)]
    print(f"    root: {len(folders_at_root)} folder(s), "
          f"{len(files_at_root)} file(s)")

    for idx, item in enumerate(root_children, 1):
        # ------------------------------------------------------------------
        # Chapter folder
        # ------------------------------------------------------------------
        if is_folder(item):
            if is_never_fetch(item["name"]):
                print(f"    [skip] {item['name']!r} (never fetched)")
                continue
            ch_key = norm_folder_map.get(norm_name(item["name"]))
            if not ch_key:
                print(f"    [WARN] unmapped chapter folder: {item['name']!r}")
                continue

            print(f"    [{idx}/{len(root_children)}] chapter "
                  f"{item['name']!r} → ch_key={ch_key}")

            subs = list_children(drive, item["id"])
            direct = [x for x in subs
                      if not is_folder(x) and x["name"].lower().endswith(".json")]
            subfolders = [x for x in subs
                          if is_folder(x) and not is_never_fetch(x["name"])]
            # LAKSHYA folders are never fetched, so there is no point walking
            # them just to count their files: that was one Drive list call per
            # folder per run. Report the skip and move on.
            skipped = [x for x in subs if is_folder(x) and is_never_fetch(x["name"])]
            for x in skipped:
                print(f"        [skip] {x['name']!r}: not fetched")

            print(f"        {len(direct)} direct JSON, "
                  f"{len(subfolders)} subfolder(s)")

            # -- direct JSON files inside the chapter folder -----------------
            for f in direct:
                stem = f["name"][:-5]
                if use_file_as_book:
                    # GK: file stem is its own book
                    book     = stem
                    subtopic = stem
                else:
                    # level5 / level7: direct files fall under default_book
                    book     = default_book
                    subtopic = stem
                yield {
                    "chapter_key": ch_key,
                    "book":        book,
                    "subtopic":    subtopic,
                    "file_id":     f["id"],
                    "modified_time": f.get("modifiedTime"),
                    "md5":           f.get("md5Checksum"),
                }

            # -- files inside subfolders ------------------------------------
            for folder in subfolders:
                if use_subfolder_as_book:
                    # subfolder name = book (level5, level7, gk)
                    book = folder["name"]
                    n_files = 0
                    for f, subtopic in walk_json_recursive(drive, folder["id"]):
                        n_files += 1
                        yield {
                            "chapter_key": ch_key,
                            "book":        book,
                            "subtopic":    subtopic,
                            "file_id":     f["id"],
                            "modified_time": f.get("modifiedTime"),
                            "md5":           f.get("md5Checksum"),
                        }
                    print(f"        book {book!r}: {n_files} JSON file(s)")
                else:
                    # flatten (unused for current levels, kept for completeness)
                    n_files = 0
                    for f, subtopic in walk_json_recursive(
                        drive, folder["id"], prefix=folder["name"] + "/"
                    ):
                        n_files += 1
                        yield {
                            "chapter_key": ch_key,
                            "book":        default_book,
                            "subtopic":    subtopic,
                            "file_id":     f["id"],
                            "modified_time": f.get("modifiedTime"),
                            "md5":           f.get("md5Checksum"),
                        }
                    print(f"        subfolder {folder['name']!r}: "
                          f"{n_files} JSON file(s) (flattened)")

        # ------------------------------------------------------------------
        # Root JSON (only for levels that use root_file_map)
        # ------------------------------------------------------------------
        elif item["name"].lower().endswith(".json"):
            ch_key = norm_root_map.get(norm_name(item["name"]))
            if not ch_key:
                print(f"    [WARN] unmapped root JSON: {item['name']!r}")
                continue
            yield {
                "chapter_key": ch_key,
                "book":        default_book,
                "subtopic":    item["name"][:-5],
                "file_id":     item["id"],
                "modified_time": item.get("modifiedTime"),
                "md5":           item.get("md5Checksum"),
            }

    # Additive chapter roots (for content that lives outside the main tree).
    # `flatten` uses the JSON file stem as the subtopic instead of its folder
    # path, which keeps names readable for a single-folder book.
    for extra in cfg.get("extra_roots", []):
        print(f"    listing extra root: {extra['root']} ...")
        n = 0
        for f, subtopic in walk_json_recursive(drive, extra["root"]):
            if extra.get("flatten"):
                subtopic = f["name"][:-5]
            n += 1
            yield {
                "chapter_key": extra["chapter_key"],
                "book":        extra.get("book") or default_book,
                "subtopic":    subtopic,
                "file_id":     f["id"],
                "modified_time": f.get("modifiedTime"),
                "md5":           f.get("md5Checksum"),
            }
        print(f"      extra root: {n} JSON file(s)")


def download_parse(drive, file_id):
    def _do():
        request = drive.files().get_media(fileId=file_id)
        fh = io.BytesIO()
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        fh.seek(0)
        return fh.read().decode("utf-8")

    text = with_timeout(_do, DRIVE_TIMEOUT * 3)
    return parse_json_lenient(text)


# ============================================================================
# TIMESTAMPS / CHANGE DETECTION
# ============================================================================

def normalize_timestamp(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def timestamps_differ(old_value, new_value, tolerance_seconds=1):
    old_dt = normalize_timestamp(old_value)
    new_dt = normalize_timestamp(new_value)
    if old_dt is None or new_dt is None:
        return old_dt != new_dt
    return abs((new_dt - old_dt).total_seconds()) > tolerance_seconds


def content_changed(db_md5, db_mtime, drive_md5, drive_mtime):
    if db_md5 and drive_md5:
        return db_md5 != drive_md5
    return timestamps_differ(db_mtime, drive_mtime)


# ============================================================================
# JSON PARSING
# ============================================================================

def extract_num_text(raw):
    raw = str(raw).strip()
    m = QNUM_RE.match(raw)
    if m:
        return int(m.group(1)), m.group(2).strip()
    return None, raw


def split_data_uri(value):
    if not isinstance(value, str):
        return None, None
    s = value.strip()
    m = DATA_URI_RE.match(s)
    if m:
        return m.group(1), m.group(2)
    if len(s) > 200 and re.match(r"^[A-Za-z0-9+/=\s]+$", s):
        head = s[:20]
        if head.startswith("iVBOR"): return "image/png", s
        if head.startswith("/9j/"):  return "image/jpeg", s
        return "application/octet-stream", s
    return None, None


def parse_json_lenient(text):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return json.loads(BAD_ESCAPE.sub(r"\\\\", text))


# ============================================================================
# SCHEMA
# ============================================================================

def ensure_schema(cur, conn):
    stmts = [
        "ALTER TABLE files ADD COLUMN IF NOT EXISTS drive_modified_time TIMESTAMPTZ",
        "ALTER TABLE files ADD COLUMN IF NOT EXISTS drive_md5 TEXT",
        "ALTER TABLE files ADD COLUMN IF NOT EXISTS last_synced_at TIMESTAMPTZ",
        "CREATE INDEX IF NOT EXISTS idx_files_file_id ON files(file_id)",
        "ALTER TABLE questions ADD COLUMN IF NOT EXISTS identity_key TEXT",
        "ALTER TABLE questions ADD COLUMN IF NOT EXISTS identity_version SMALLINT",
        "ALTER TABLE questions ADD COLUMN IF NOT EXISTS source_identity TEXT",
        "ALTER TABLE questions ADD COLUMN IF NOT EXISTS source_question_key TEXT",
        "ALTER TABLE questions ADD COLUMN IF NOT EXISTS corrected_at TIMESTAMPTZ",
        "ALTER TABLE questions ADD COLUMN IF NOT EXISTS quality_score REAL DEFAULT 0",
    ]
    for s in stmts:
        cur.execute(s)
    ensure_correction_source_alias_schema(cur)
    conn.commit()


# ============================================================================
# DB HELPERS
# ============================================================================

def delete_questions_for_file(cur, file_ref_id):
    cur.execute("""
        UPDATE questions SET canonical_id = NULL
        WHERE canonical_id IN (
            SELECT id FROM questions WHERE file_ref_id = %s
        )
    """, (file_ref_id,))
    cur.execute("""
        DELETE FROM question_subtopics
        WHERE question_id IN (
            SELECT id FROM questions WHERE file_ref_id = %s
        )
    """, (file_ref_id,))
    cur.execute("""
        DELETE FROM question_images
        WHERE question_id IN (
            SELECT id FROM questions WHERE file_ref_id = %s
        )
    """, (file_ref_id,))
    cur.execute("DELETE FROM questions WHERE file_ref_id = %s", (file_ref_id,))


def hard_delete_file(cur, file_ref_id):
    delete_questions_for_file(cur, file_ref_id)
    cur.execute("DELETE FROM files WHERE id = %s", (file_ref_id,))


def ensure_book(cur, chapter_id, book_name):
    # Match case-insensitively so a renamed book folder ("RK SHRESTHA" ->
    # "RK Shrestha") reuses the existing row instead of creating a duplicate.
    cur.execute("""
        SELECT id FROM books
        WHERE chapter_id = %s AND lower(btrim(book_name)) = lower(btrim(%s))
        ORDER BY (SELECT COUNT(*) FROM files f WHERE f.book_id = books.id) DESC,
                 id
        LIMIT 1
    """, (chapter_id, book_name))
    row = cur.fetchone()
    if row:
        cur.execute("UPDATE books SET book_name = %s WHERE id = %s",
                    (book_name, row[0]))
        return row[0]
    cur.execute("""
        INSERT INTO books (chapter_id, book_name)
        VALUES (%s, %s)
        RETURNING id
    """, (chapter_id, book_name))
    return cur.fetchone()[0]


def ensure_file(cur, book_id, subtopic, drive_file_id, mtime, md5):
    """
    Upsert a files row. last_synced_at only advances when the file's
    content actually changed on Drive — otherwise it's preserved.
    """
    cur.execute("""
        INSERT INTO files
            (book_id, subtopic, file_id, drive_modified_time, drive_md5,
             last_synced_at)
        VALUES (%s, %s, %s, %s, %s, NOW())
        ON CONFLICT (book_id, subtopic)
        DO UPDATE SET
            file_id             = EXCLUDED.file_id,
            drive_modified_time = EXCLUDED.drive_modified_time,
            drive_md5           = EXCLUDED.drive_md5,
            last_synced_at      = CASE
                WHEN files.drive_md5 IS DISTINCT FROM EXCLUDED.drive_md5
                THEN NOW()
                ELSE files.last_synced_at
            END
        RETURNING id
    """, (book_id, subtopic, drive_file_id, mtime, md5))
    return cur.fetchone()[0]


def _strip_images_from_raw(item):
    if not STRIP_IMAGES_FROM_RAW:
        return item
    clean, n = {}, 0
    for k, v in item.items():
        if k.lower() in IMAGE_KEYS:
            vals = v if isinstance(v, list) else [v]
            for val in vals:
                mime, b64 = split_data_uri(val)
                if mime and b64:
                    n += 1
            clean[k] = None
        else:
            clean[k] = v
    if n:
        clean["_images_stripped"] = n
    return clean


def insert_questions(cur, file_ref_id, data):
    if isinstance(data, dict):
        for key in ("questions", "data", "items"):
            if key in data and isinstance(data[key], list):
                data = data[key]
                break
        else:
            raise ValueError("dict without question list")
    if not isinstance(data, list):
        raise ValueError("not a list")

    q_rows = []
    for item in data:
        if not isinstance(item, dict):
            continue

        q_num, q_text = extract_num_text(item.get("q", ""))
        options = item.get("options", []) or []
        correct_idx = item.get("correct")
        if not isinstance(correct_idx, int) or not (0 <= correct_idx < len(options)):
            correct_idx = None
        correct_txt = options[correct_idx] if correct_idx is not None else None

        explain = next(
            (item[k] for k in EXPLAIN_KEYS if k in item and item[k]), None
        )

        images = []
        for key in item.keys():
            if key.lower() not in IMAGE_KEYS:
                continue
            values = item[key] if isinstance(item[key], list) else [item[key]]
            for value in values:
                mime, b64 = split_data_uri(value)
                if mime and b64:
                    images.append((mime, b64))

        raw_clean = _strip_images_from_raw(item)

        q_rows.append({
            "file_ref_id": file_ref_id, "question_number": q_num,
            "question_text": q_text, "options": options,
            "correct_index": correct_idx, "correct_text": correct_txt,
            "explanation": explain, "raw": Json(raw_clean), "images": images,
            "identity_key": content_identity(q_text, options),
            "source_question_key": source_question_key(q_num, q_text, options),
            "source_identity": content_identity(q_text, options),
            "source_location": None,
            "quality_score": compute_quality_score(explain, options, len(q_text)),
            "corrected_at": None,
        })

    if not q_rows:
        raise ValueError("source file contains no valid question objects; preserving existing rows")

    cur.execute("""
        SELECT c.id FROM files f JOIN books b ON b.id=f.book_id
        JOIN chapters c ON c.id=b.chapter_id WHERE f.id=%s
    """, (file_ref_id,))
    chapter_row = cur.fetchone()
    if not chapter_row:
        raise ValueError(f"file {file_ref_id} has no chapter")
    chapter_id = chapter_row[0]
    cur.execute("""SELECT b.book_name,f.subtopic FROM files f
        JOIN books b ON b.id=f.book_id WHERE f.id=%s""", (file_ref_id,))
    source_path = cur.fetchone()
    if not source_path:
        raise ValueError(f"file {file_ref_id} has no source location")
    source_location = source_location_key(*source_path)
    cur.execute("""SELECT alias_id,source_identity,source_number,question_text,options,
        correct_index,correct_text,explanation,identity_key,quality_score,corrected_at
        FROM correction_source_aliases_v2
        WHERE chapter_id=%s AND source_location=%s
        ORDER BY corrected_at DESC,alias_id DESC""", (chapter_id, source_location))
    aliases_by_source = {}
    for alias_row in cur.fetchall():

        # Numbered source questions remain identifiable when their wording or
        # options change. Source identity is also indexed as a fallback when a
        # later import changes the printed question number.
        alias_record = (alias_row[1],) + alias_row[3:]
        if alias_row[2]:
            aliases_by_source.setdefault(("n", str(alias_row[2])), alias_record)
        if alias_row[1]:
            aliases_by_source.setdefault(("i", alias_row[1]), alias_record)

    # Adopted edits predating correction_source_aliases lived in a transient-ID
    # table. Read those legacy rows once and migrate them into this same stable
    # source-key map; the table is optional on older databases.
    cur.execute("SELECT to_regclass('review_correction_overrides')")
    if cur.fetchone()[0]:
        cur.execute("""SELECT q.question_number,q.source_question_key,q.raw,
                o.source_identity,o.question_text,o.options,o.correct_index,
                o.correct_text,o.explanation,o.updated_at
            FROM review_correction_overrides o
            JOIN questions q ON q.id=o.question_id
            WHERE q.file_ref_id=%s
            ORDER BY o.updated_at DESC,o.question_id DESC""", (file_ref_id,))
        for old in cur.fetchall():
            number, source_key, raw, source_id, text, options, correct_index, correct_text, explanation, updated_at = old
            raw = raw if isinstance(raw, dict) else {}
            source_number = str(number or "")
            if not source_number and source_key and source_key.startswith("n:"):
                source_number = source_key[2:]
            options = options or []
            identity_alias = (
                source_id, text, options, correct_index, correct_text, explanation,
                content_identity(text, options),
                compute_quality_score(explanation, options, len(str(text or ""))),
                updated_at,
            )
            for alias_key in (("n", source_number), ("i", source_id)):
                if alias_key[1]:
                    aliases_by_source.setdefault(alias_key, identity_alias)

    for row in q_rows:
        row["source_location"] = source_location
        source_number = str(row["question_number"] or "")
        source_ids = (row["source_identity"], legacy_identity(row["question_text"], row["options"]))
        alias_record = aliases_by_source.get(("n", source_number)) if source_number else None
        if alias_record is None:
            alias_record = next((aliases_by_source.get(("i", source_id))
                                 for source_id in dict.fromkeys(source_ids)
                                 if aliases_by_source.get(("i", source_id))), None)
        alias_values = alias_record[1:] if alias_record else None
        if alias_values:
            (row["question_text"], row["options"], row["correct_index"],
             row["correct_text"], row["explanation"], row["identity_key"],
             row["quality_score"], row["corrected_at"]) = alias_values
            row["identity_key"] = content_identity(row["question_text"], row["options"])
    cur.execute("""SELECT id,source_question_key,corrected_at,question_number,raw,
        source_identity,question_text,options,correct_index,correct_text,explanation,
        quality_score,identity_key FROM questions WHERE file_ref_id=%s ORDER BY id""", (file_ref_id,))


    existing = cur.fetchall()
    by_source = {}
    old_keys = {}
    for existing_row in existing:
        old_id, source_key, corrected_at, old_num, old_raw, old_source_identity = existing_row[:6]
        old_raw = old_raw if isinstance(old_raw, dict) else {}
        old_num_from_raw, old_text = extract_num_text(old_raw.get("q", ""))
        old_text = old_text or ""
        old_num = old_num if old_num is not None else old_num_from_raw
        old_options = old_raw.get("options") or []
        source_key = source_key or source_question_key(old_num, old_text, old_options)
        if old_num is not None:
            old_source_key = source_question_key(old_num, old_text, old_options)
            if old_source_key != source_key:
                by_source.setdefault(old_source_key, []).append(old_id)
        old_keys[old_id] = source_key
        by_source.setdefault(source_key, []).append(old_id)

    cur.execute("SELECT to_regclass('dedupe_source_tombstones')")
    tombstone_table_exists = cur.fetchone()[0] is not None
    tombstoned_sources = set()
    if tombstone_table_exists:
        cur.execute("""SELECT source_question_key,identity_key
            FROM dedupe_source_tombstones WHERE file_ref_id=%s""", (file_ref_id,))
        tombstoned_sources = {(str(source_key), str(identity_key))
                              for source_key, identity_key in cur.fetchall()}

    row_ids = []
    insert_rows = []
    insert_positions = []
    matched_existing = set()
    for row in q_rows:
        # An exact duplicate can be one of several repeated rows sharing the
        # same number-based source key. Keep the existing keeper matched first;
        # tombstones are only consulted when this imported item would otherwise
        # be recreated as a new row.
        matches = [qid for qid in by_source.get(row["source_question_key"], [])
                   if qid not in matched_existing]
        if not matches:
            old_key = source_question_key(
                row["question_number"], row["question_text"], row["options"])
            matches = [qid for qid in by_source.get(old_key, [])
                       if qid not in matched_existing]
        tombstone_key = (row["source_question_key"], row["identity_key"])
        source_tombstone_key = (row["source_question_key"], row["source_identity"])
        tombstone_source = (tombstone_key in tombstoned_sources
                            or source_tombstone_key in tombstoned_sources)
        if not matches and tombstone_source:
            row_ids.append(None)
            continue
        if tombstone_table_exists and not tombstone_source:
            cur.execute("""DELETE FROM dedupe_source_tombstones
                WHERE file_ref_id=%s AND source_question_key=%s
                  AND identity_key<>%s""",
                (file_ref_id,row["source_question_key"],row["identity_key"]))
        # For unnumbered rows the content hash is the identity; numbered rows
        # use their stable source number even when the content has changed.
        if len(matches) > 1:
            raise ValueError(f"ambiguous existing source identity {row['source_question_key']!r}")
        if matches:
            qid = matches[0]
            matched_existing.add(qid)
            old_row = next((existing_row for existing_row in existing if existing_row[0] == qid), None)
            old_raw = old_row[4] if old_row and isinstance(old_row[4], dict) else {}
            old_text = extract_num_text(old_raw.get("q", ""))[1] or ""
            was_manually_corrected = old_row is not None and old_row[2] is not None
            if row["corrected_at"] is not None:
                # An adopted correction alias is authoritative even if source text
                # changed since the correction; do not let an old Drive revision
                # replace the already-reviewed content.
                cur.execute("""UPDATE questions SET file_ref_id=%s,question_number=%s,
                    raw=%s,source_question_key=%s,source_identity=COALESCE(source_identity,%s),
                    question_text=%s,options=%s,correct_index=%s,correct_text=%s,
                    explanation=%s,identity_key=%s,quality_score=%s,identity_version=%s,
                    corrected_at=%s WHERE id=%s""",
                    (file_ref_id,row["question_number"],row["raw"],row["source_question_key"],
                     row["source_identity"],row["question_text"],Json(row["options"]),
                     row["correct_index"],row["correct_text"],row["explanation"],
                     row["identity_key"],row["quality_score"],IDENTITY_VERSION,
                     row["corrected_at"],qid))
            else:
                same_source = (old_text == row["question_text"]
                               and (old_raw.get("options") or []) == row["options"])
                preserve_existing = was_manually_corrected and same_source
                if preserve_existing:
                    qtext, options, correct_index, correct_text, explanation = old_row[6:11]
                    quality = old_row[11]
                    identity_key = old_row[12] or row["identity_key"]
                    cur.execute("""UPDATE questions SET file_ref_id=%s,question_number=%s,
                        raw=%s,source_question_key=%s,source_identity=COALESCE(source_identity,%s),
                        identity_key=%s,quality_score=%s,identity_version=%s
                        WHERE id=%s""", (file_ref_id,row["question_number"],row["raw"],
                        row["source_question_key"],row["source_identity"],
                        identity_key,quality or row["quality_score"],IDENTITY_VERSION,qid))
                    row["question_text"], row["options"] = qtext, options
                    row["correct_index"], row["correct_text"] = correct_index, correct_text
                    row["explanation"], row["identity_key"] = explanation, identity_key
                    row["quality_score"] = quality or row["quality_score"]
                    row["corrected_at"] = old_row[2]
                else:
                    cur.execute("""UPDATE questions SET file_ref_id=%s,question_number=%s,
                        raw=%s,source_question_key=%s,source_identity=%s,
                        question_text=%s,options=%s,correct_index=%s,correct_text=%s,
                        explanation=COALESCE(%s,explanation),identity_key=%s,
                        quality_score=%s,identity_version=%s,corrected_at=NULL
                        WHERE id=%s""", (file_ref_id,row["question_number"],row["raw"],
                        row["source_question_key"],row["source_identity"],
                        row["question_text"],Json(row["options"]),
                        row["correct_index"],row["correct_text"],row["explanation"],
                        row["identity_key"],row["quality_score"],IDENTITY_VERSION,qid))
            row_ids.append(qid)
        else:
            row_ids.append(None)
            insert_positions.append(len(row_ids)-1)
            insert_rows.append(row)

    # Do not interpret an empty/invalid source file as an intentional delete.
    # An explicit empty question list may delete; malformed files are rejected above.
    current_old_ids = {row[0] for row in existing}
    stale_ids = list(current_old_ids - matched_existing - {qid for qid in row_ids if qid is not None})
    if stale_ids:
        cur.execute("UPDATE questions SET canonical_id=NULL WHERE canonical_id=ANY(%s)",
                    (stale_ids,))
        cur.execute("DELETE FROM question_subtopics WHERE question_id=ANY(%s)", (stale_ids,))
        cur.execute("DELETE FROM question_images WHERE question_id=ANY(%s)", (stale_ids,))
        cur.execute("DELETE FROM questions WHERE id=ANY(%s)", (stale_ids,))

    if insert_rows:
        values = [(row["file_ref_id"],row["question_number"],row["question_text"],
            Json(row["options"]),row["correct_index"],row["correct_text"],
            row["explanation"],row["raw"],row["identity_key"],
            row["source_question_key"],row["source_identity"],
            row["quality_score"],row["corrected_at"],IDENTITY_VERSION)
            for row in insert_rows]
        result = execute_values(cur,"""INSERT INTO questions
            (file_ref_id,question_number,question_text,options,correct_index,
             correct_text,explanation,raw,identity_key,source_question_key,
             source_identity,quality_score,corrected_at,identity_version) VALUES %s RETURNING id""",values,
            template="(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",page_size=500,fetch=True)
        for position, inserted in zip(insert_positions, result):
            row_ids[position] = inserted[0]

    image_rows = []
    image_refresh_ids = []
    for qid, row in zip(row_ids, q_rows):
        if qid is None:
            continue
        for pos, (mime, b64) in enumerate(row["images"]):
            image_rows.append((qid,mime,b64,pos))
        if row["images"] or row["corrected_at"] is None or not any(
                existing_row[0] == qid and existing_row[2] is not None for existing_row in existing):
            image_refresh_ids.append(qid)
    if image_refresh_ids:
        cur.execute("DELETE FROM question_images WHERE question_id=ANY(%s)", (image_refresh_ids,))
    if image_rows:

        execute_values(cur,"""INSERT INTO question_images
            (question_id,mime_type,data_base64,position) VALUES %s""",
            image_rows,template="(%s,%s,%s,%s)",page_size=500)
    return len(q_rows),len(image_rows)



# ============================================================================
# DOWNLOAD TASK
# ============================================================================

def download_task(entry):
    try:
        drive = thread_drive()
        data = download_parse(drive, entry["file_id"])
        return entry, data, None
    except HttpError as e:
        return entry, None, f"HTTP {getattr(e, 'status_code', '?')}: {e}"
    except TimeoutError as e:
        return entry, None, f"timeout: {e}"
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        return entry, None, f"parse error: {e}"


# ============================================================================
# SYNC ONE LEVEL
# ============================================================================

def delete_guard_problem(deleted, known, env=None):
    """Return a message when this run would hard-delete too much, else None."""
    env = os.environ if env is None else env
    if not deleted or env.get("SYNC_ALLOW_MASS_DELETE") == "1":
        return None
    max_pct = float(env.get("SYNC_MAX_DELETE_PCT", "10"))
    max_abs = int(env.get("SYNC_MAX_DELETE_FILES", "25"))
    share = 100.0 * deleted / max(known, 1)
    if deleted > max_abs or share > max_pct:
        return (f"{deleted} of {known} known files ({share:.0f}%) are missing "
                f"from Drive - more than the safety limit (>{max_abs} files or "
                f">{max_pct:g}%). Nothing was deleted. Check for a renamed or "
                f"unshared folder; if the removal is intended, re-run with "
                f"SYNC_ALLOW_MASS_DELETE=1.")
    return None


def sync_level(level_key, workers=DEFAULT_WORKERS, batch_size=DEFAULT_BATCH,
               dry_run=False):
    print(f"\n=== Syncing {level_key} ===")

    conn = db_connect()
    cur = conn.cursor()
    # A dry run is read-only: no schema DDL, no writes.
    if not dry_run:
        ensure_schema(cur, conn)

    cur.execute("SELECT id FROM levels WHERE level_key = %s", (level_key,))
    row = cur.fetchone()
    if not row:
        print("  ERROR: level not found")
        cur.close(); conn.close()
        return
    level_id = row[0]

    cur.execute("""
        SELECT f.id, f.file_id, f.book_id, f.subtopic,
               f.drive_modified_time, f.drive_md5,
               b.book_name, c.chapter_key
        FROM files f
        JOIN books b    ON b.id = f.book_id
        JOIN chapters c ON c.id = b.chapter_id
        WHERE c.level_id = %s
    """, (level_id,))
    known = {}
    for (file_ref_id, drive_id, book_id, subtopic, mtime, md5,
         book_name, chapter_key) in cur.fetchall():
        known[drive_id] = {
            "file_ref_id": file_ref_id,
            "book_id":     book_id,
            "book_name":   book_name,
            "chapter_key": chapter_key,
            "subtopic":    subtopic,
            "mtime":       mtime,
            "md5":         md5,
        }

    # Secondary index used when a Drive file_id was rotated by re-upload.
    known_by_path = {}
    for db in known.values():
        path_key = (db["chapter_key"],
                    norm_name(db["book_name"]),
                    db["subtopic"])
        known_by_path[path_key] = db

    cur.execute("SELECT chapter_key, id FROM chapters WHERE level_id = %s",
                (level_id,))
    chapter_ids = dict(cur.fetchall())

    print("  scanning Drive ...")
    drive = make_drive()

    live = []
    matched_refs = set()
    to_add, to_move, to_change = [], [], []

    for entry in walk_level(drive, level_key):
        live.append(entry)
        fid = entry["file_id"]
        db = known.get(fid)

        if db is None:
            # Try to match by (chapter, book, subtopic) — handles a
            # rotated Drive file_id from a re-upload.
            path_key = (entry["chapter_key"],
                        norm_name(entry["book"]),
                        entry["subtopic"])
            db = known_by_path.get(path_key)
            if db is not None and db["file_ref_id"] in matched_refs:
                print(f"    [WARN] duplicate Drive file for {path_key} "
                      f"({fid}) - skipped; keep only one copy in Drive")
                continue
            if db is not None:
                matched_refs.add(db["file_ref_id"])
                to_change.append((entry, db))
                continue
            to_add.append(entry)
            continue

        matched_refs.add(db["file_ref_id"])

        same_location = (
            db["chapter_key"] == entry["chapter_key"]
            and norm_name(db["book_name"]) == norm_name(entry["book"])
            and db["subtopic"] == entry["subtopic"]
        )
        if not same_location:
            to_move.append((entry, db))
            continue

        if content_changed(db["md5"], db["mtime"],
                           entry["md5"], entry["modified_time"]):
            to_change.append((entry, db))

    deleted_refs = [
        db["file_ref_id"] for db in known.values()
        if db["file_ref_id"] not in matched_refs
    ]

    moved_old_ref_by_drive_id = {
        e["file_id"]: db["file_ref_id"] for e, db in to_move
    }

    print(f"  {len(to_add)} new | "
          f"{len(to_change)} changed | "
          f"{len(to_move)} moved | "
          f"{len(deleted_refs)} deleted from Drive")

    if dry_run:
        print("\n  [DRY-RUN] No changes will be applied.\n")
        for entry in to_add:
            print(f"    + {entry['chapter_key']} / {entry['book']} / "
                  f"{entry['subtopic']}")
        for entry, db in to_change:
            print(f"    ~ {entry['chapter_key']} / {entry['book']} / "
                  f"{entry['subtopic']}")
        for entry, db in to_move:
            print(f"    > {db['chapter_key']}/{db['book_name']}/{db['subtopic']}"
                  f"  →  {entry['chapter_key']}/{entry['book']}/{entry['subtopic']}")
        for ref in deleted_refs:
            print(f"    - files.id = {ref}")
        cur.close(); conn.close()
        return

    if not (to_add or to_change or to_move or deleted_refs):
        print(f"  {level_key}: already up to date")
        cur.close(); conn.close()
        return

    # A partial listing (renamed/unmapped chapter folder, permission change,
    # depth cap, Drive hiccup) looks exactly like "everything was deleted".
    # A genuine reorganization always brings new files along, so only run the
    # guard when nothing was added - that is the partial-listing signature.
    if deleted_refs and not to_add:
        problem = delete_guard_problem(len(deleted_refs), len(known))
        if problem:
            cur.close(); conn.close()
            raise SystemExit(f"ABORT {level_key}: {problem}")

    for ref in deleted_refs:
        hard_delete_file(cur, ref)
    conn.commit()

    to_download = to_add + [e for e, _ in to_move] + [e for e, _ in to_change]

    results = []
    if to_download:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(download_task, e) for e in to_download]
            done = 0
            for fut in as_completed(futures):
                results.append(fut.result())
                done += 1
                if done % 20 == 0 or done == len(to_download):
                    print(f"    downloaded {done}/{len(to_download)}")

    total_q = total_img = 0
    successful = 0
    failures = []
    pending_since_commit = 0

    for idx, (entry, data, err) in enumerate(results, 1):
        label = f"{entry['chapter_key']}/{entry['book']}/{entry['subtopic']}"

        if err:
            print(f"    [ERROR] {label}: {err}")
            failures.append((label, err))
            continue

        chapter_id = chapter_ids.get(entry["chapter_key"])
        if not chapter_id:
            print(f"    [WARN] unknown chapter {entry['chapter_key']} — "
                  f"skipping {label}")
            failures.append((label, "unknown chapter"))
            continue

        try:
            book_id = ensure_book(cur, chapter_id, entry["book"])
            file_ref_id = ensure_file(
                cur, book_id, entry["subtopic"],
                entry["file_id"], entry["modified_time"], entry["md5"],
            )
            q, img = insert_questions(cur, file_ref_id, data)

            old_ref = moved_old_ref_by_drive_id.get(entry["file_id"])
            if old_ref is not None and old_ref != file_ref_id:
                hard_delete_file(cur, old_ref)

            total_q += q
            total_img += img
            successful += 1
            pending_since_commit += 1

            if pending_since_commit >= batch_size:
                conn.commit()
                pending_since_commit = 0

            print(f"    [{idx}/{len(results)}] {label}: {q} q, {img} img")

        except Exception as exc:
            conn.rollback()
            pending_since_commit = 0
            print(f"    [ERROR] insert {label}: {exc}")
            failures.append((label, str(exc)))

    if pending_since_commit:
        conn.commit()

    print()
    print(f"  {level_key}: "
          f"{len(to_add)} new, {len(to_change)} changed, "
          f"{len(to_move)} moved, {len(deleted_refs)} deleted")
    print(f"  {level_key}: {total_q} questions, {total_img} images synced")
    print(f"  {level_key}: {successful}/{len(to_download)} files processed, "
          f"{len(failures)} failures")
    for label, err in failures:
        print(f"    ! {label}: {err}")

    cur.close()
    conn.close()


# ============================================================================
# MAIN
# ============================================================================

def parse_args(argv):
    if len(argv) < 2:
        print("Usage: python sync_any_level.py <level_key|all> "
              "[--dry-run] [--workers N] [--batch N]")
        sys.exit(1)

    target = argv[1].lower()
    dry_run = "--dry-run" in argv
    workers = DEFAULT_WORKERS
    batch   = DEFAULT_BATCH

    if "--workers" in argv:
        i = argv.index("--workers")
        if i + 1 < len(argv):
            workers = int(argv[i + 1])
    if "--batch" in argv:
        i = argv.index("--batch")
        if i + 1 < len(argv):
            batch = int(argv[i + 1])

    if target == "all":
        levels = ["level5", "level7", "gk"]
    elif target in LEVEL_CONFIG:
        levels = [target]
    else:
        print(f"ERROR: unknown level '{target}'")
        print("Available: level5, level7, gk, all")
        sys.exit(1)

    return levels, workers, batch, dry_run


def main():
    levels, workers, batch, dry_run = parse_args(sys.argv)
    failed = []
    for level in levels:
        try:
            sync_level(level, workers=workers, batch_size=batch, dry_run=dry_run)
        except Exception as exc:
            print(f"\nERROR syncing {level}: {exc}")
            failed.append(level)
    if failed:
        print("FAILED levels: " + ", ".join(failed))
        sys.exit(1)


if __name__ == "__main__":
    main()
