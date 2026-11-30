#Human labels for close-out files: "this PDF is the warranty + the FLW".
#
#A label is the APM's answer to "what's in this file?", and it beats the
#filename guess (doc_types.py) everywhere. It lives HERE, in our own sqlite
#file, not in Procore — Procore has nowhere to put per-file tags. What we do
#write to Procore is the item's Received field, and only ADDING options, only
#from the explicit "Save label + mark received" button (see routes/closeout.py).
#
#Un-tagging a file (saving a smaller list) only changes this table. It never
#un-ticks anything in Procore.
#
#Same shape as sub_chaser/verdict_cache.py: plain sqlite, WAL, a connection per
#call inside closing(), writes serialized by a lock. The file and table are
#created on first use. *.db / *.db-* are gitignored.
#
#If the file can't be opened (read-only folder, disk full, corrupt file...)
#every public function raises LabelsUnavailable. Callers decide what that
#means: the status page carries on with filename guesses only, and the label
#route refuses to save (503) before anything is written to Procore.

import json
import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from functools import wraps

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "labels.db")

_WRITE_LOCK = threading.Lock()
_INIT_LOCK = threading.Lock()
_initialized = set()   #db paths already initialized in this process


class LabelsUnavailable(Exception):
    #the label DB couldn't be opened, created, read or written
    pass


def _db_errors(fn):
    #sqlite/filesystem failures -> LabelsUnavailable, so callers catch one thing
    @wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (sqlite3.Error, OSError) as e:
            raise LabelsUnavailable(f"Close-out label storage is unavailable: {e}") from e
    return wrapper


def _connect(db_path=None):
    #ALWAYS inside `with closing(...)` — sqlite3's own context manager commits
    #but leaves the connection open
    connection = sqlite3.connect(db_path or DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    return connection


def init_db(db_path=None):
    #create the table if it isn't there; safe to call repeatedly
    with closing(_connect(db_path)) as connection, connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS file_labels (
                file_id     TEXT PRIMARY KEY,   --procore prostore file id
                project_id  TEXT NOT NULL,
                item_id     TEXT NOT NULL,
                filename    TEXT,
                doc_types   TEXT NOT NULL,      --JSON list of doc type labels; [] = "none of them"
                labeled_by  TEXT,
                labeled_at  TEXT NOT NULL
            )
        """)
        connection.execute("CREATE INDEX IF NOT EXISTS file_labels_project ON file_labels(project_id)")


def _ensure(db_path=None):
    key = db_path or DB_PATH
    if key in _initialized:
        return
    with _INIT_LOCK:
        if key not in _initialized:
            init_db(db_path)
            _initialized.add(key)


def _row_to_label(row):
    return {
        "file_id": row["file_id"],
        "project_id": row["project_id"],
        "item_id": row["item_id"],
        "filename": row["filename"],
        "doc_types": json.loads(row["doc_types"] or "[]"),
        "labeled_by": row["labeled_by"],
        "labeled_at": row["labeled_at"],
    }


@_db_errors
def get_project_labels(project_id, db_path=None):
    #{file_id (str): label} for every labeled file in the project
    _ensure(db_path)
    with closing(_connect(db_path)) as connection:
        rows = connection.execute("SELECT * FROM file_labels WHERE project_id = ?", (str(project_id),)).fetchall()
    return {r["file_id"]: _row_to_label(r) for r in rows}


@_db_errors
def get_label(file_id, db_path=None):
    _ensure(db_path)
    with closing(_connect(db_path)) as connection:
        row = connection.execute("SELECT * FROM file_labels WHERE file_id = ?", (str(file_id),)).fetchone()
    return _row_to_label(row) if row else None


@_db_errors
def save_label(project_id, item_id, file_id, filename, doc_types, labeled_by, db_path=None):
    #insert or replace the label for one file; returns the saved label
    _ensure(db_path)
    clean = []
    for d in doc_types or []:
        if d and d not in clean:
            clean.append(d)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _WRITE_LOCK, closing(_connect(db_path)) as connection, connection:
        connection.execute("""
            INSERT INTO file_labels (file_id, project_id, item_id, filename, doc_types, labeled_by, labeled_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_id) DO UPDATE SET
                project_id = excluded.project_id, item_id = excluded.item_id,
                filename = excluded.filename, doc_types = excluded.doc_types,
                labeled_by = excluded.labeled_by, labeled_at = excluded.labeled_at
        """, (str(file_id), str(project_id), str(item_id), filename, json.dumps(clean), labeled_by, now))
    return get_label(file_id, db_path)
