"""Getting your data out, and keeping copies of it.

Three things, all local:
- export_all / restore_all: the whole library as one versioned JSON document
  (a real backup: restore_all puts it back, ids and scheduling state intact);
- cards_csv: every card as a spreadsheet row;
- backup_database: a consistent timestamped copy of the SQLite file in a
  `backups/` folder next to it, at most one automatic copy a day, newest N kept.

The export contains People and Private topics: it is a download to your own
browser. It must never be wired into tools/rr.py or any cloud path.
"""

import base64
import csv
import io
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from app.config import APP_VERSION
from app.db.database import Database, to_iso

EXPORT_FORMAT = "recall-and-reflect/export"
EXPORT_VERSION = 1

BACKUP_DIRNAME = "backups"
BACKUP_KEEP = 14
_BACKUP_RE = re.compile(r"^recall-(\d{8})-(\d{6})\.db$")

# Derived data, rebuilt on demand (vectors are re-embedded from the topics).
_SKIP_TABLES = {"embeddings"}
# Settings that never travel: anything secret-shaped, and the cloud switch,
# which a restore must not be able to turn on.
_SECRET_SETTING_RE = re.compile(r"api_?key|token|secret|password", re.I)
_LOCAL_ONLY_SETTINGS = {"cloud_enabled"}


class RestoreError(Exception):
    """The document can't be restored. `occupied` = the database already has data."""

    def __init__(self, message: str, occupied: bool = False):
        super().__init__(message)
        self.occupied = occupied


def _setting_travels(key: str) -> bool:
    return key not in _LOCAL_ONLY_SETTINGS and not _SECRET_SETTING_RE.search(key or "")


def _tables(conn) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
    return [r["name"] for r in rows if r["name"] not in _SKIP_TABLES]


def _columns(conn, table: str) -> list[str]:
    return [r["name"] for r in conn.execute(f'PRAGMA table_info("{table}")')]


def _out(value):
    return {"$b64": base64.b64encode(value).decode("ascii")} if isinstance(value, bytes) else value


def _in(value):
    if isinstance(value, dict):
        if set(value) == {"$b64"}:
            return base64.b64decode(value["$b64"])
        raise RestoreError("Unreadable value in the export.")
    if isinstance(value, list):
        raise RestoreError("Unreadable value in the export.")
    return value


# ---------- JSON export / restore ----------

def export_all(db: Database) -> dict:
    """Everything, table by table: topics (learnings), key ideas, tags, cards
    (questions, with their scheduling state), reviews, the knowledge map, the
    cloud audit log and settings (minus secrets)."""
    with db.get_connection() as conn:
        conn.execute("BEGIN")   # one snapshot across all tables
        tables = {}
        for name in _tables(conn):
            rows = [{k: _out(r[k]) for k in r.keys()}
                    for r in conn.execute(f'SELECT * FROM "{name}"')]
            if name == "settings":
                rows = [r for r in rows if _setting_travels(r.get("key"))]
            tables[name] = rows
        conn.rollback()
    return {
        "format": EXPORT_FORMAT,
        "version": EXPORT_VERSION,
        "app_version": APP_VERSION,
        "exported_at": to_iso(datetime.now()),
        "counts": {"topics": len(tables.get("learnings", [])),
                   "cards": len(tables.get("questions", [])),
                   "reviews": len(tables.get("reviews", []))},
        "tables": tables,
    }


def restore_all(db: Database, doc, replace: bool = False) -> dict:
    """Load an export_all document. Refuses when the database already holds
    topics or map items unless replace=True, which swaps everything for the
    document's contents. One transaction: a bad document changes nothing."""
    if not isinstance(doc, dict) or doc.get("format") != EXPORT_FORMAT:
        raise RestoreError("Not a Recall & Reflect export.")
    version = doc.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or not 1 <= version <= EXPORT_VERSION:
        raise RestoreError("This export was made by a newer version of the app.")
    data = doc.get("tables")
    if not isinstance(data, dict) or not isinstance(data.get("learnings"), list):
        raise RestoreError("The export has no topics table.")

    counts: dict[str, int] = {}
    with db.get_connection() as conn:
        conn.isolation_level = None            # explicit transaction below
        conn.execute("BEGIN IMMEDIATE")
        try:
            known = _tables(conn)
            occupied = any(
                conn.execute(f'SELECT 1 FROM "{t}" LIMIT 1').fetchone()
                for t in ("learnings", "map_nodes") if t in known)
            if occupied and not replace:
                raise RestoreError("This database already has topics.", occupied=True)
            conn.execute("PRAGMA defer_foreign_keys = ON")   # any insert order; checked at commit
            # Settings are merged, never wiped. The audit log is this machine's
            # record of what left it: kept as-is, and only filled from the
            # document when it is empty (a fresh database).
            keep_log = "cloud_log" in known and bool(
                conn.execute("SELECT 1 FROM cloud_log LIMIT 1").fetchone())
            for table in known:
                if table not in ("settings", "cloud_log"):
                    conn.execute(f'DELETE FROM "{table}"')
            for table in known:
                rows = data.get(table)
                if rows is None or (table == "cloud_log" and keep_log):
                    continue
                if not isinstance(rows, list):
                    raise RestoreError(f"Table {table} is malformed.")
                cols = _columns(conn, table)
                n = 0
                for row in rows:
                    if not isinstance(row, dict):
                        raise RestoreError(f"Table {table} is malformed.")
                    if table == "settings" and not _setting_travels(str(row.get("key"))):
                        continue
                    use = [c for c in cols if c in row]
                    if not use:
                        continue
                    names = ", ".join(f'"{c}"' for c in use)
                    marks = ", ".join("?" * len(use))
                    conn.execute(f'INSERT OR REPLACE INTO "{table}" ({names}) VALUES ({marks})',
                                 [_in(row[c]) for c in use])
                    n += 1
                counts[table] = n
            conn.execute("COMMIT")
        except RestoreError:
            conn.execute("ROLLBACK")
            raise
        except (sqlite3.Error, TypeError, ValueError) as e:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise RestoreError(f"The export could not be loaded ({e}).")
    return {"topics": counts.get("learnings", 0), "cards": counts.get("questions", 0),
            "reviews": counts.get("reviews", 0), "tables": counts}


# ---------- CSV ----------

CSV_COLUMNS = ["topic", "subject", "tags", "private", "card_id", "type", "question", "answer",
               "state", "due", "stability", "difficulty", "lapses", "reviews",
               "last_reviewed", "suspended", "created"]
_STATES = {0: "new", 1: "learning", 2: "review", 3: "relearning"}


def cards_csv(db: Database) -> str:
    """One row per card, with its topic and scheduling state."""
    rows = db.fetch_all(
        """
        SELECT l.title, l.subject, l.private, q.*,
               (SELECT COUNT(*) FROM reviews r WHERE r.question_id = q.id) AS n_reviews,
               (SELECT GROUP_CONCAT(name, ', ') FROM
                   (SELECT t.name AS name FROM tags t JOIN learning_tags lt ON lt.tag_id = t.id
                    WHERE lt.learning_id = l.id ORDER BY t.name)) AS tag_list
        FROM questions q JOIN learnings l ON l.id = q.learning_id
        ORDER BY l.subject COLLATE NOCASE, l.title COLLATE NOCASE, q.id
        """)
    buf = io.StringIO()
    out = csv.writer(buf, lineterminator="\n")
    out.writerow(CSV_COLUMNS)
    for r in rows:
        out.writerow([
            r["title"], r["subject"] or "", r["tag_list"] or "", 1 if r["private"] else 0,
            r["id"], r["card_type"], r["question"], r["answer"],
            _STATES.get(r["state"], r["state"]), r["next_review_at"] or "",
            round(r["stability"] or 0, 2), round(r["difficulty"] or 0, 2), r["lapses"],
            r["n_reviews"], r["last_reviewed_at"] or "", 1 if r["suspended"] else 0,
            r["created_at"] or "",
        ])
    return buf.getvalue()


# ---------- file backups ----------

def backup_dir(db: Database) -> Path:
    return Path(db.db_path).parent / BACKUP_DIRNAME


def list_backups(db: Database) -> list[Path]:
    """This app's backup files, newest first."""
    folder = backup_dir(db)
    if not folder.is_dir():
        return []
    return sorted((p for p in folder.iterdir() if _BACKUP_RE.match(p.name)),
                  key=lambda p: p.name, reverse=True)


def _stamp(path: Path) -> Optional[datetime]:
    m = _BACKUP_RE.match(path.name)
    try:
        return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S") if m else None
    except ValueError:
        return None


def backup_database(db: Database, keep: int = BACKUP_KEEP,
                    now: Optional[datetime] = None) -> Path:
    """Copy the database with SQLite's online backup API (consistent even while
    the app is writing), then prune to the newest `keep` copies."""
    now = now or datetime.now()
    folder = backup_dir(db)
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"recall-{now.strftime('%Y%m%d-%H%M%S')}.db"
    tmp = dest.with_name(dest.name + ".part")
    src = sqlite3.connect(db.db_path)
    try:
        out = sqlite3.connect(tmp)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    tmp.replace(dest)
    for old in list_backups(db)[max(1, keep):]:
        try:
            old.unlink()
        except OSError:
            pass
    return dest


def backup_if_due(db: Database, keep: int = BACKUP_KEEP,
                  now: Optional[datetime] = None) -> Optional[Path]:
    """The automatic daily copy: skipped when today already has one, or when
    there is nothing in the library yet."""
    now = now or datetime.now()
    today = now.strftime("%Y%m%d")
    if any(_BACKUP_RE.match(p.name).group(1) == today for p in list_backups(db)):
        return None
    if not db.fetch_one("SELECT 1 FROM learnings LIMIT 1"):
        return None
    return backup_database(db, keep=keep, now=now)


def backup_status(db: Database) -> dict:
    files = list_backups(db)
    last = _stamp(files[0]) if files else None
    return {"last_at": to_iso(last), "count": len(files), "keep": BACKUP_KEEP,
            "folder": str(backup_dir(db))}
