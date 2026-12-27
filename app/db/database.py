"""SQLite connection + schema.

Datetimes are stored as ISO-8601 TEXT (not via sqlite's implicit datetime
adapters, which are deprecated in modern Python) and parsed explicitly.
"""

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

from app.config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS learnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    reflection TEXT,                       -- elaboration captured during the chat
    subject TEXT,                          -- primary area / project (a note's "home")
    conversation TEXT,                     -- raw capture transcript (JSON)
    notes TEXT,                            -- free notes added over time
    priority INTEGER NOT NULL DEFAULT 0,   -- 1 = focused: reviewed first, new cards first
    private INTEGER NOT NULL DEFAULT 0,    -- 1 = never sent to any cloud model (People always are)
    created_at TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    learning_id INTEGER NOT NULL REFERENCES learnings(id) ON DELETE CASCADE,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    card_type TEXT NOT NULL DEFAULT 'basic',  -- 'basic' | 'cloze'
    cloze_source TEXT,
    cloze_index INTEGER,

    stability REAL NOT NULL DEFAULT 0,
    difficulty REAL NOT NULL DEFAULT 0,
    state INTEGER NOT NULL DEFAULT 0,         -- fsrs.State
    lapses INTEGER NOT NULL DEFAULT 0,
    last_reviewed_at TEXT,
    next_review_at TEXT,

    suspended INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    rating INTEGER NOT NULL,
    reviewed_at TEXT NOT NULL,

    recall_text TEXT,                         -- what the user typed (free recall)
    confidence INTEGER,                       -- 1 guessing .. 3 sure
    ai_verdict TEXT,                          -- 'correct' | 'partial' | 'wrong'

    stability_before REAL, difficulty_before REAL, state_before INTEGER,
    next_review_before TEXT, lapses_before INTEGER, last_reviewed_before TEXT,
    stability_after REAL, difficulty_after REAL, state_after INTEGER,
    next_review_after TEXT, lapses_after INTEGER, interval_after INTEGER,
    elapsed_ms INTEGER
);

-- Pre-written multiple-choice options for a card (Easy session). `distractors`
-- is a JSON array of wrong answers; `correct` an optional short form of the
-- right one, shown as its option. source: 'import' | 'bundled' | 'local'.
CREATE TABLE IF NOT EXISTS question_choices (
    question_id INTEGER PRIMARY KEY REFERENCES questions(id) ON DELETE CASCADE,
    distractors TEXT NOT NULL,
    correct TEXT,
    source TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS key_ideas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    learning_id INTEGER NOT NULL REFERENCES learnings(id) ON DELETE CASCADE,
    idea TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    hits INTEGER NOT NULL DEFAULT 0,                -- times recalled at review
    misses INTEGER NOT NULL DEFAULT 0,
    miss_streak INTEGER NOT NULL DEFAULT 0,         -- consecutive misses; 2 spawns a drill card
    drilled INTEGER NOT NULL DEFAULT 0,             -- a drill card was already created
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL COLLATE NOCASE
);

CREATE TABLE IF NOT EXISTS learning_tags (
    learning_id INTEGER NOT NULL REFERENCES learnings(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (learning_id, tag_id)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

-- Audit trail for the opt-in cloud assist: one row per outbound request, so
-- Settings can show exactly what ever left this machine.
CREATE TABLE IF NOT EXISTS cloud_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    action TEXT NOT NULL,         -- 'follow-up' | 'key ideas' | 'cards' | 'card rewrite'
    model TEXT NOT NULL,
    chars INTEGER NOT NULL,       -- characters of your material in the payload
    redacted INTEGER NOT NULL,    -- saved People names replaced with [name]
    ok INTEGER NOT NULL,          -- 1 = Gemini answered, 0 = request failed
    detail TEXT                   -- error text on failure, else empty
);

-- The knowledge map: an outline of the areas you want to keep (your "degree
-- review"). Nodes link to topics; each node's status is computed from those
-- topics' cards, never typed by hand. kind 'inbox' = a parked item not yet
-- placed in the tree (parent_id stays NULL).
CREATE TABLE IF NOT EXISTS map_nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_id INTEGER REFERENCES map_nodes(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'item',    -- 'item' | 'inbox'
    source TEXT,                          -- where it comes from: Degree, MFE, Internships…
    flag INTEGER NOT NULL DEFAULT 0,      -- 1 = you marked it "lacking understanding"
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS map_links (
    node_id INTEGER NOT NULL REFERENCES map_nodes(id) ON DELETE CASCADE,
    learning_id INTEGER NOT NULL REFERENCES learnings(id) ON DELETE CASCADE,
    PRIMARY KEY (node_id, learning_id)
);

-- Exam-date mode: an optional deadline per subject (subjects are just the text
-- on learnings.subject, so the date is keyed by that name). Rules: app/core/exam.py.
CREATE TABLE IF NOT EXISTS subject_exams (
    subject TEXT PRIMARY KEY COLLATE NOCASE,
    exam_date TEXT NOT NULL               -- ISO date, local
);

CREATE INDEX IF NOT EXISTS idx_map_nodes_parent ON map_nodes(parent_id, position);
CREATE INDEX IF NOT EXISTS idx_map_links_learning ON map_links(learning_id);
CREATE INDEX IF NOT EXISTS idx_key_ideas_learning ON key_ideas(learning_id);
CREATE INDEX IF NOT EXISTS idx_questions_learning ON questions(learning_id);
CREATE INDEX IF NOT EXISTS idx_questions_next_review ON questions(next_review_at);
CREATE INDEX IF NOT EXISTS idx_reviews_question ON reviews(question_id);
CREATE INDEX IF NOT EXISTS idx_reviews_date ON reviews(reviewed_at);
"""


def to_iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt is not None else None


def from_iso(value) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    s = str(value).strip().replace(" ", "T", 1)
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


class Database:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = db_path

    def initialize(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self.get_connection() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)
            conn.commit()

    @staticmethod
    def _migrate(conn) -> None:
        """Idempotent, additive migrations for DBs created by older schemas."""
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(learnings)")}
        if "subject" not in cols:
            conn.execute("ALTER TABLE learnings ADD COLUMN subject TEXT")
        if "conversation" not in cols:
            conn.execute("ALTER TABLE learnings ADD COLUMN conversation TEXT")
        if "notes" not in cols:
            conn.execute("ALTER TABLE learnings ADD COLUMN notes TEXT")
        if "priority" not in cols:
            conn.execute("ALTER TABLE learnings ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
        if "private" not in cols:
            conn.execute("ALTER TABLE learnings ADD COLUMN private INTEGER NOT NULL DEFAULT 0")
            # People were always private in spirit; make it so in data too
            conn.execute("UPDATE learnings SET private = 1 WHERE LOWER(TRIM(COALESCE(subject,''))) = 'people'")
        rcols = {r["name"] for r in conn.execute("PRAGMA table_info(reviews)")}
        if "idea_results" not in rcols:
            # per-idea rubric outcomes for recall cards, JSON: [{"id":..,"result":"hit|partial|miss"}]
            conn.execute("ALTER TABLE reviews ADD COLUMN idea_results TEXT")
        # FSRS-6 (py-fsrs) tracks the (re)learning-step index; NULL outside a step.
        if "step_before" not in rcols:
            conn.execute("ALTER TABLE reviews ADD COLUMN step_before INTEGER")
            conn.execute("ALTER TABLE reviews ADD COLUMN step_after INTEGER")
        # How the card was answered: NULL = typed / self-graded, 'choice' = picked
        # from options in an Easy session (rating capped at Good).
        if "mode" not in rcols:
            conn.execute("ALTER TABLE reviews ADD COLUMN mode TEXT")
        # What else the rating changed, so undo can put it back. JSON:
        # {"skipped_at": .., "until": .., "siblings": [[card id, due before], ..]}
        if "undo_info" not in rcols:
            conn.execute("ALTER TABLE reviews ADD COLUMN undo_info TEXT")
        qcols = {r["name"] for r in conn.execute("PRAGMA table_info(questions)")}
        if "step" not in qcols:
            conn.execute("ALTER TABLE questions ADD COLUMN step INTEGER")
        # Set when you skip a card in Review; it sorts behind every other due card
        # until it is next rated (apply_review clears it).
        if "skipped_at" not in qcols:
            conn.execute("ALTER TABLE questions ADD COLUMN skipped_at TEXT")

    @contextmanager
    def get_connection(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
        finally:
            conn.close()

    def execute(self, query: str, params: tuple = ()) -> int:
        with self.get_connection() as conn:
            cur = conn.execute(query, params)
            conn.commit()
            return cur.lastrowid

    def fetch_one(self, query: str, params: tuple = ()) -> Optional[sqlite3.Row]:
        with self.get_connection() as conn:
            return conn.execute(query, params).fetchone()

    def fetch_all(self, query: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self.get_connection() as conn:
            return conn.execute(query, params).fetchall()


_database: Optional[Database] = None


def get_database() -> Database:
    global _database
    if _database is None:
        _database = Database()
        _database.initialize()
    return _database
