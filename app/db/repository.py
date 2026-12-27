"""All database access. apply_review() owns the FSRS state transition."""

import json
import re
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Optional

from app.config import DEFAULT_DAILY_TARGET, DEFAULT_DESIRED_RETENTION, DEFAULT_NEW_PER_DAY
from app.config import LEECH_LAPSES
from app.core import exam as exam_rules
from app.core.cloze import extract_cloze_cards
from app.core.fsrs import CardState, Rating, ScheduleResult, State, retrievability, schedule
from app.db import fsrs_params
from app.db.database import Database, from_iso, get_database, to_iso
from app.db.models import Learning, Question


def session_size(topics: list[dict], new_budget: int) -> int:
    """How many cards a session over these due topics serves (see due_topics)."""
    known = sum(1 for t in topics if t["known"])
    return known + min(new_budget, len(topics) - known)


class Repository:
    def __init__(self, db: Optional[Database] = None):
        self.db = db or get_database()

    # ---------- row mappers ----------

    @staticmethod
    def _question(row) -> Question:
        return Question(
            id=row["id"],
            learning_id=row["learning_id"],
            question=row["question"],
            answer=row["answer"],
            card_type=row["card_type"],
            cloze_source=row["cloze_source"],
            cloze_index=row["cloze_index"],
            stability=row["stability"],
            difficulty=row["difficulty"],
            state=row["state"],
            lapses=row["lapses"],
            last_reviewed_at=from_iso(row["last_reviewed_at"]),
            next_review_at=from_iso(row["next_review_at"]),
            step=row["step"] if "step" in row.keys() else None,
            suspended=bool(row["suspended"]),
            created_at=from_iso(row["created_at"]),
        )

    def _learning(self, row, tags: Optional[list[str]] = None) -> Learning:
        return Learning(
            id=row["id"],
            title=row["title"],
            content=row["content"],
            reflection=row["reflection"],
            subject=row["subject"],
            conversation=row["conversation"],
            notes=row["notes"],
            priority=row["priority"] if "priority" in row.keys() else 0,
            private=bool(row["private"]) if "private" in row.keys() else False,
            created_at=from_iso(row["created_at"]),
            is_active=bool(row["is_active"]),
            tags=self.get_tags_for_learning(row["id"]) if tags is None else tags,
        )

    # ---------- learnings ----------

    def create_learning(
        self, title: str, content: str, reflection: Optional[str] = None,
        subject: Optional[str] = None, tags: Optional[list[str]] = None,
        conversation: Optional[str] = None, private: bool = False,
    ) -> int:
        now = to_iso(datetime.now())
        if (subject or "").strip().lower() == "people":
            private = True   # People are private by construction, not by convention
        lid = self.db.execute(
            "INSERT INTO learnings (title, content, reflection, subject, conversation, private, created_at, is_active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
            (title, content, reflection, (subject or None), (conversation or None), 1 if private else 0, now),
        )
        if tags:
            self.set_learning_tags(lid, tags)
        return lid

    def create_recall_card(self, learning_id: int, title: str, content: str,
                           prompt: Optional[str] = None) -> int:
        """The default 'free recall' prompt for a topic. A custom prompt turns it
        into a task ('Derive…', 'Compare…', 'Walk through…') — stronger retrieval
        than 'recall everything about X'."""
        question = (prompt or "").strip() or f"Recall everything you can about: {title}"
        return self.create_question(
            learning_id=learning_id, question=question,
            answer=(content or "").strip(), card_type="recall",
        )

    def set_notes(self, learning_id: int, notes: Optional[str]) -> None:
        self.db.execute("UPDATE learnings SET notes = ? WHERE id = ?",
                        ((notes or None), learning_id))

    def set_card_due(self, question_id: int, next_at: datetime) -> None:
        """Pre-schedule a (still-new) card's first appearance — used to ease in bulk topics."""
        self.db.execute("UPDATE questions SET next_review_at = ? WHERE id = ?",
                        (to_iso(next_at), question_id))

    def get_learning(self, learning_id: int) -> Optional[Learning]:
        row = self.db.fetch_one("SELECT * FROM learnings WHERE id = ?", (learning_id,))
        return self._learning(row) if row else None

    def list_learnings(
        self, search: str = "", tag: Optional[str] = None, limit: int = 500
    ) -> list[dict]:
        clauses = ["l.is_active = 1"]
        params: list = []
        if search:
            clauses.append("(l.title LIKE ? OR l.content LIKE ?)")
            params += [f"%{search}%", f"%{search}%"]
        if tag:
            clauses.append(
                "l.id IN (SELECT lt.learning_id FROM learning_tags lt "
                "JOIN tags t ON t.id = lt.tag_id WHERE t.name = ? COLLATE NOCASE)"
            )
            params.append(tag)
        where = " AND ".join(clauses)
        rows = self.db.fetch_all(
            f"""
            SELECT l.*,
                   (SELECT COUNT(*) FROM questions q WHERE q.learning_id = l.id) AS card_count,
                   (SELECT COUNT(*) FROM questions q WHERE q.learning_id = l.id
                        AND q.suspended = 0
                        AND (q.next_review_at IS NULL OR q.next_review_at <= ?)) AS due_count
            FROM learnings l
            WHERE {where}
            ORDER BY l.created_at DESC
            LIMIT ?
            """,
            (to_iso(datetime.now()), *params, limit),
        )
        tags: dict[int, list[str]] = {}
        for r in self.db.fetch_all(
                "SELECT lt.learning_id, t.name FROM learning_tags lt "
                "JOIN tags t ON t.id = lt.tag_id ORDER BY t.name"):
            tags.setdefault(r["learning_id"], []).append(r["name"])
        out = []
        for row in rows:
            learning = self._learning(row, tags.get(row["id"], []))
            out.append({
                "learning": learning,
                "card_count": row["card_count"],
                "due_count": row["due_count"],
            })
        return out

    def update_learning(
        self, learning_id: int, title: str, content: str,
        reflection: Optional[str] = None, subject: Optional[str] = None,
        tags: Optional[list[str]] = None, notes: Optional[str] = None,
        private: Optional[bool] = None,
    ) -> None:
        self.db.execute(
            "UPDATE learnings SET title = ?, content = ?, reflection = ?, subject = ?, notes = ? WHERE id = ?",
            (title, content, reflection, (subject or None), (notes or None), learning_id),
        )
        if tags is not None:
            self.set_learning_tags(learning_id, tags)
        if private is not None or (subject or "").strip().lower() == "people":
            self.set_private(learning_id, bool(private) or (subject or "").strip().lower() == "people")

    def set_subject(self, learning_id: int, subject: Optional[str]) -> None:
        self.db.execute(
            "UPDATE learnings SET subject = ? WHERE id = ?",
            ((subject or None), learning_id),
        )
        if (subject or "").strip().lower() == "people":
            self.set_private(learning_id, True)

    def set_private(self, learning_id: int, private: bool) -> None:
        self.db.execute("UPDATE learnings SET private = ? WHERE id = ?",
                        (1 if private else 0, learning_id))

    def people_names(self) -> list[str]:
        """Names of saved People — the redaction list for outbound cloud payloads."""
        rows = self.db.fetch_all(
            "SELECT title FROM learnings WHERE is_active = 1 "
            "AND LOWER(TRIM(COALESCE(subject,''))) = 'people'")
        return [r["title"].strip() for r in rows if r["title"].strip()]

    def delete_learning(self, learning_id: int) -> None:
        self.db.execute("DELETE FROM learnings WHERE id = ?", (learning_id,))

    # ---------- subjects ----------

    def subject_counts(self, subject: str) -> dict:
        """Topics, cards and recorded reviews filed under a subject ('' = uncategorized)."""
        norm = (subject or "").strip().lower()
        row = self.db.fetch_one(
            """
            SELECT COUNT(DISTINCT l.id) AS learnings,
                   COUNT(DISTINCT q.id) AS cards,
                   COUNT(r.id) AS reviews
            FROM learnings l
            LEFT JOIN questions q ON q.learning_id = l.id
            LEFT JOIN reviews r ON r.question_id = q.id
            WHERE l.is_active = 1
              AND LOWER(TRIM(COALESCE(l.subject, ''))) = ?
            """, (norm,))
        return {"learnings": row["learnings"], "cards": row["cards"], "reviews": row["reviews"]}

    def delete_subject(self, subject: str) -> tuple[int, int]:
        """Hard-delete every active topic under a subject; cascades to cards,
        key ideas, tags and review history. Returns (topics, reviews) removed."""
        counts = self.subject_counts(subject)
        norm = (subject or "").strip().lower()
        self.db.execute(
            "DELETE FROM learnings WHERE is_active = 1 "
            "AND LOWER(TRIM(COALESCE(subject, ''))) = ?", (norm,))
        if norm:
            self.set_subject_exam(norm, None)
        return counts["learnings"], counts["reviews"]

    def subjects_summary(self) -> list[dict]:
        rows = self.db.fetch_all(
            """
            SELECT COALESCE(NULLIF(TRIM(l.subject), ''), '') AS subj,
                   COUNT(DISTINCT l.id) AS learnings,
                   COUNT(q.id) AS cards
            FROM learnings l
            LEFT JOIN questions q ON q.learning_id = l.id
            WHERE l.is_active = 1
            GROUP BY subj
            ORDER BY (subj = '') ASC, learnings DESC, subj COLLATE NOCASE
            """
        )
        due: dict[str, list[dict]] = {}
        for t in self.due_topics():
            due.setdefault(t["subject"], []).append(t)
        budget = self.new_budget()
        exams = self.subject_exams()
        out = []
        for r in rows:
            exam = exams.get(r["subj"].lower())
            out.append({"name": r["subj"], "learnings": r["learnings"],
                        "cards": r["cards"] or 0,
                        "due": session_size(due.get(r["subj"], []), budget),
                        "exam_date": exam.isoformat() if exam else None,
                        "exam_days": exam_rules.days_left(exam)})   # negative = passed
        return out

    # ---------- exam dates (per subject; rules in app/core/exam.py) ----------

    def subject_exams(self) -> dict:
        """{subject name, lower-cased: exam date} for every subject that has one."""
        rows = self.db.fetch_all("SELECT subject, exam_date FROM subject_exams")
        out = {}
        for r in rows:
            d = exam_rules.parse_date(r["exam_date"])
            if d:
                out[r["subject"].strip().lower()] = d
        return out

    def set_subject_exam(self, subject: str, exam_date) -> None:
        """Set (a date / ISO string) or clear (None) a subject's exam date."""
        name = (subject or "").strip()
        if not name:
            return
        if exam_date is None:
            self.db.execute("DELETE FROM subject_exams WHERE subject = ?", (name,))
            return
        self.db.execute(
            "INSERT INTO subject_exams (subject, exam_date) VALUES (?, ?) "
            "ON CONFLICT(subject) DO UPDATE SET exam_date = excluded.exam_date",
            (name, exam_rules.parse_date(exam_date).isoformat()))

    def upcoming_exams(self, within_days: int) -> list[dict]:
        """Subjects (that still have topics) with an exam 0..within_days away, soonest first."""
        out = [s for s in self.subjects_summary()
               if s["exam_days"] is not None and 0 <= s["exam_days"] <= within_days]
        return sorted(out, key=lambda s: s["exam_days"])

    def exam_scheduling(self, learning_id: int, now: Optional[datetime] = None) -> tuple:
        """(desired retention, latest due moment or None) for a topic's cards,
        after applying its subject's exam date, if one is still ahead."""
        now = now or datetime.now()
        target = self.get_desired_retention()
        row = self.db.fetch_one(
            "SELECT e.exam_date FROM learnings l JOIN subject_exams e "
            "ON e.subject = TRIM(l.subject) WHERE l.id = ?", (learning_id,))
        exam = exam_rules.parse_date(row["exam_date"]) if row else None
        left = exam_rules.days_left(exam, now.date())
        return exam_rules.exam_retention(target, left), exam_rules.exam_cap(exam, now)

    def subject_names(self) -> list[str]:
        rows = self.db.fetch_all(
            "SELECT DISTINCT subject FROM learnings WHERE is_active = 1 "
            "AND subject IS NOT NULL AND TRIM(subject) <> '' ORDER BY subject COLLATE NOCASE"
        )
        return [r["subject"] for r in rows]

    def uncategorized_learnings(self) -> list[dict]:
        rows = self.db.fetch_all(
            "SELECT id, title, content FROM learnings WHERE is_active = 1 "
            "AND (subject IS NULL OR TRIM(subject) = '') ORDER BY created_at DESC"
        )
        return [{"id": r["id"], "title": r["title"], "content": r["content"]} for r in rows]

    # ---------- focus (priority topics: reviewed first, introduced first) ----------

    def set_priority(self, learning_id: int, priority: int) -> None:
        self.db.execute("UPDATE learnings SET priority = ? WHERE id = ?",
                        (1 if priority else 0, learning_id))

    def set_subject_priority(self, subject: str, priority: int) -> None:
        self.db.execute(
            "UPDATE learnings SET priority = ? WHERE subject = ? COLLATE NOCASE AND is_active = 1",
            (1 if priority else 0, subject))

    def clear_focus(self) -> int:
        with self.db.get_connection() as conn:
            cur = conn.execute("UPDATE learnings SET priority = 0 WHERE priority != 0")
            conn.commit()
            return cur.rowcount

    def focus_summary(self) -> dict:
        row = self.db.fetch_one(
            "SELECT COUNT(*) AS topics FROM learnings WHERE is_active = 1 AND priority = 1")
        due = [t for t in self.due_topics() if t["focus"]]
        return {"topics": row["topics"], "due": session_size(due, self.new_budget())}

    def match_focus_text(self, text: str) -> dict:
        """LLM-free fallback: substring-match the request against subjects and titles."""
        tokens = [t.strip().lower() for t in text.replace(",", " ").split() if len(t.strip()) >= 3]
        subjects = [s for s in self.subject_names()
                    if any(t in s.lower() for t in tokens)]
        rows = self.db.fetch_all(
            "SELECT id, title FROM learnings WHERE is_active = 1 ORDER BY created_at DESC LIMIT 500")
        learnings = [{"id": r["id"], "title": r["title"]} for r in rows
                     if any(t in r["title"].lower() for t in tokens)]
        return {"subjects": subjects, "learnings": learnings[:25]}

    # ---------- key ideas (the rubric a topic's free recall is graded against) ----------

    def set_key_ideas(self, learning_id: int, ideas: list[str]) -> None:
        """Replace the rubric from plain texts. An idea whose text is unchanged
        keeps its row (id and tallies); other texts start fresh."""
        self.sync_key_ideas(learning_id, [{"idea": t} for t in ideas])

    def sync_key_ideas(self, learning_id: int, items: list[dict]) -> None:
        """Make the rubric equal `items` ({"id": optional, "idea": text}), in
        that order, without touching rows that survive.

        An item with the id of one of this topic's ideas updates that row in
        place: reworded or moved, it keeps hits/misses/streak/drilled. An item
        without an id reuses the row with the same text if one is free, else
        becomes a new idea at zero. Rows not named are deleted. Drill cards an
        idea spawned are ordinary cards and stay; past reviews keep their own
        copy of the per-idea outcomes."""
        now = to_iso(datetime.now())
        with self.db.get_connection() as conn:
            rows = list(conn.execute(
                "SELECT id, idea FROM key_ideas WHERE learning_id = ? ORDER BY position, id",
                (learning_id,)))
            free = {r["id"]: r["idea"] for r in rows}
            plan: list[tuple[Optional[int], str]] = []
            clean = [(it.get("id"), (it.get("idea") or "").strip()) for it in items]
            clean = [(i, t) for i, t in clean if t]
            for iid, text in clean:                      # explicit ids claim first
                if iid is not None and iid in free:
                    del free[iid]
                    plan.append((iid, text))
                else:
                    plan.append((None, text))
            for n, (iid, text) in enumerate(plan):       # then exact-text matches
                if iid is None:
                    hit = next((k for k, v in free.items() if v == text), None)
                    if hit is not None:
                        del free[hit]
                        plan[n] = (hit, text)
            for pos, (iid, text) in enumerate(plan):
                if iid is None:
                    conn.execute(
                        "INSERT INTO key_ideas (learning_id, idea, position, created_at) "
                        "VALUES (?,?,?,?)", (learning_id, text, pos, now))
                else:
                    conn.execute("UPDATE key_ideas SET idea = ?, position = ? WHERE id = ?",
                                 (text, pos, iid))
            for gone in free:
                conn.execute("DELETE FROM key_ideas WHERE id = ?", (gone,))
            conn.commit()

    def get_key_ideas(self, learning_id: int) -> list[dict]:
        rows = self.db.fetch_all(
            "SELECT * FROM key_ideas WHERE learning_id = ? ORDER BY position, id",
            (learning_id,),
        )
        return [dict(r) for r in rows]

    def record_idea_results(self, results: list[dict]) -> list[dict]:
        """Update per-idea tallies from a graded recall. Returns ideas that just
        reached a 2-miss streak and haven't been drilled yet (drill-card candidates)."""
        needs_drill = []
        with self.db.get_connection() as conn:
            for r in results:
                if r.get("result") == "hit":
                    conn.execute(
                        "UPDATE key_ideas SET hits = hits + 1, miss_streak = 0 WHERE id = ?",
                        (r["id"],))
                else:
                    conn.execute(
                        "UPDATE key_ideas SET misses = misses + 1, miss_streak = miss_streak + 1 "
                        "WHERE id = ?", (r["id"],))
            for r in results:
                row = conn.execute("SELECT * FROM key_ideas WHERE id = ?", (r["id"],)).fetchone()
                if row and row["miss_streak"] >= 2 and not row["drilled"]:
                    needs_drill.append(dict(row))
            conn.commit()
        return needs_drill

    def mark_idea_drilled(self, idea_id: int) -> None:
        self.db.execute("UPDATE key_ideas SET drilled = 1, miss_streak = 0 WHERE id = ?",
                        (idea_id,))

    # ---------- tags ----------

    def set_learning_tags(self, learning_id: int, tags: list[str]) -> None:
        with self.db.get_connection() as conn:
            conn.execute("DELETE FROM learning_tags WHERE learning_id = ?", (learning_id,))
            for name in {t.strip() for t in tags if t.strip()}:
                conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (name,))
                tag_id = conn.execute(
                    "SELECT id FROM tags WHERE name = ? COLLATE NOCASE", (name,)
                ).fetchone()["id"]
                conn.execute(
                    "INSERT OR IGNORE INTO learning_tags (learning_id, tag_id) VALUES (?, ?)",
                    (learning_id, tag_id),
                )
            conn.commit()

    def get_tags_for_learning(self, learning_id: int) -> list[str]:
        rows = self.db.fetch_all(
            "SELECT t.name FROM tags t JOIN learning_tags lt ON lt.tag_id = t.id "
            "WHERE lt.learning_id = ? ORDER BY t.name",
            (learning_id,),
        )
        return [r["name"] for r in rows]

    def all_tags(self) -> list[dict]:
        rows = self.db.fetch_all(
            "SELECT t.name, COUNT(lt.learning_id) AS n FROM tags t "
            "LEFT JOIN learning_tags lt ON lt.tag_id = t.id "
            "GROUP BY t.id ORDER BY n DESC, t.name"
        )
        return [{"name": r["name"], "count": r["n"]} for r in rows]

    # ---------- questions (cards) ----------

    def create_question(
        self, learning_id: int, question: str, answer: str, card_type: str = "basic",
        cloze_source: Optional[str] = None, cloze_index: Optional[int] = None,
    ) -> int:
        return self.db.execute(
            "INSERT INTO questions (learning_id, question, answer, card_type, "
            "cloze_source, cloze_index, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (learning_id, question, answer, card_type, cloze_source, cloze_index,
             to_iso(datetime.now())),
        )

    def get_question(self, question_id: int) -> Optional[Question]:
        row = self.db.fetch_one("SELECT * FROM questions WHERE id = ?", (question_id,))
        return self._question(row) if row else None

    def get_questions_for_learning(self, learning_id: int) -> list[Question]:
        rows = self.db.fetch_all(
            "SELECT * FROM questions WHERE learning_id = ? ORDER BY id", (learning_id,)
        )
        return [self._question(r) for r in rows]

    def update_question(self, question_id: int, question: str, answer: str) -> bool:
        """Save a card's text. Rewriting a leech makes it a different card, so its
        lapse count starts over (FSRS memory state is kept). Returns True if reset."""
        old = self.db.fetch_one(
            "SELECT question, answer, lapses FROM questions WHERE id = ?", (question_id,))
        reset = bool(old and old["lapses"] >= LEECH_LAPSES
                     and (old["question"], old["answer"]) != (question, answer))
        self.db.execute(
            "UPDATE questions SET question = ?, answer = ?"
            + (", lapses = 0" if reset else "") + " WHERE id = ?",
            (question, answer, question_id),
        )
        if old and old["answer"] != answer:
            # stored options were written against the old answer: they may no
            # longer be wrong, or parallel to it
            self.delete_choices(question_id)
        return reset

    # ---------- stored multiple-choice options (Easy session) ----------

    def get_choices(self, question_id: int) -> Optional[dict]:
        """{"distractors": [str], "correct": short answer or None, "source": str} or None."""
        row = self.db.fetch_one(
            "SELECT * FROM question_choices WHERE question_id = ?", (question_id,))
        if not row:
            return None
        try:
            items = json.loads(row["distractors"])
        except (TypeError, ValueError):
            return None
        if not isinstance(items, list):
            return None
        return {"distractors": [d for d in items if isinstance(d, str) and d.strip()],
                "correct": (row["correct"] or "").strip() or None,
                "source": row["source"] or ""}

    def set_choices(self, question_id: int, distractors: list[str],
                    correct: Optional[str] = None, source: str = "import", conn=None) -> None:
        sql = ("INSERT INTO question_choices (question_id, distractors, correct, source, created_at) "
               "VALUES (?, ?, ?, ?, ?) ON CONFLICT(question_id) DO UPDATE SET "
               "distractors = excluded.distractors, correct = excluded.correct, "
               "source = excluded.source, created_at = excluded.created_at")
        args = (question_id, json.dumps(list(distractors), ensure_ascii=False),
                (correct or "").strip() or None, source, to_iso(datetime.now()))
        if conn is not None:
            conn.execute(sql, args)
        else:
            self.db.execute(sql, args)

    def delete_choices(self, question_id: int) -> None:
        self.db.execute("DELETE FROM question_choices WHERE question_id = ?", (question_id,))

    def _drop_topic_choices(self, conn, learning_id: int) -> None:
        conn.execute("DELETE FROM question_choices WHERE question_id IN "
                     "(SELECT id FROM questions WHERE learning_id = ?)", (learning_id,))

    def reset_lapses(self, question_id: int) -> None:
        self.db.execute("UPDATE questions SET lapses = 0 WHERE id = ?", (question_id,))

    def leeches(self) -> list[dict]:
        """Active cards that keep slipping (lapses >= LEECH_LAPSES), worst first."""
        rows = self.db.fetch_all(
            """
            SELECT q.id, q.question, q.card_type, q.lapses, l.id AS lid, l.title, l.subject
            FROM questions q JOIN learnings l ON l.id = q.learning_id
            WHERE q.suspended = 0 AND l.is_active = 1 AND q.lapses >= ?
            ORDER BY q.lapses DESC, q.id
            """, (LEECH_LAPSES,))
        return [{"question_id": r["id"], "learning_id": r["lid"], "title": r["title"],
                 "subject": r["subject"] or "", "card_type": r["card_type"],
                 "label": r["title"] if r["card_type"] == "recall" else r["question"],
                 "lapses": r["lapses"]} for r in rows]

    def leech_count(self) -> int:
        row = self.db.fetch_one(
            "SELECT COUNT(*) AS n FROM questions q JOIN learnings l ON l.id = q.learning_id "
            "WHERE q.suspended = 0 AND l.is_active = 1 AND q.lapses >= ?", (LEECH_LAPSES,))
        return row["n"] if row else 0

    def apply_topic_changes(self, edits: list[dict]) -> None:
        """Update topic text and key ideas in one transaction.

        Each edit: {id, title, content, ideas: {idea_id: text}, new_ideas: [text]}.
        Ideas are updated in place, so they keep their id and hit/miss tallies.
        Subject, privacy, notes and cards aren't touched. Embeddings notice the
        changed text themselves and refresh on the next backfill.
        """
        now = to_iso(datetime.now())
        with self.db.get_connection() as conn:
            for e in edits:
                conn.execute("UPDATE learnings SET title = ?, content = ? WHERE id = ?",
                             (e["title"], e["content"], e["id"]))
                for idea_id, text in e["ideas"].items():
                    conn.execute("UPDATE key_ideas SET idea = ? WHERE id = ? AND learning_id = ?",
                                 (text, idea_id, e["id"]))
                if e["new_ideas"]:
                    row = conn.execute("SELECT COALESCE(MAX(position), -1) AS p FROM key_ideas "
                                       "WHERE learning_id = ?", (e["id"],)).fetchone()
                    for offset, text in enumerate(e["new_ideas"], start=1):
                        conn.execute("INSERT INTO key_ideas (learning_id, idea, position, created_at) "
                                     "VALUES (?, ?, ?, ?)", (e["id"], text, row["p"] + offset, now))
            conn.commit()

    def apply_card_changes(self, edits: list[dict], adds: list[dict]) -> None:
        """Update card text and add basic cards in one transaction.

        Only question/answer text changes on an edit, so a card keeps its
        schedule and review history. New cards start unscheduled, like any
        card created in the app.
        """
        now = to_iso(datetime.now())
        with self.db.get_connection() as conn:
            for e in edits:
                # written answer options describe the old answer: drop them if it changes
                conn.execute("DELETE FROM question_choices WHERE question_id = ? AND "
                             "(SELECT answer FROM questions WHERE id = ?) IS NOT ?",
                             (e["id"], e["id"], e["answer"]))
                conn.execute("UPDATE questions SET question = ?, answer = ? WHERE id = ?",
                             (e["question"], e["answer"], e["id"]))
            for a in adds:
                conn.execute(
                    "INSERT INTO questions (learning_id, question, answer, card_type, created_at) "
                    "VALUES (?, ?, ?, 'basic', ?)",
                    (a["topic"], a["question"], a["answer"], now))
            conn.commit()

    def delete_question(self, question_id: int) -> None:
        self.db.execute("DELETE FROM questions WHERE id = ?", (question_id,))

    # ---------- cloze notes ----------
    # A cloze "note" is one source text; it owns one card per cN number. There
    # is no note table: the cards of a note are the topic's cloze cards that
    # share the same cloze_source.

    def cloze_siblings(self, question_id: int) -> list[Question]:
        q = self.get_question(question_id)
        if not q or q.card_type != "cloze" or q.cloze_source is None:
            return []
        rows = self.db.fetch_all(
            "SELECT * FROM questions WHERE learning_id = ? AND card_type = 'cloze' "
            "AND cloze_source = ? ORDER BY cloze_index, id",
            (q.learning_id, q.cloze_source))
        return [self._question(r) for r in rows]

    def create_cloze_note(self, learning_id: int, source: str) -> list[int]:
        """One card per cN in the source. Caller validates the source first."""
        return [
            self.create_question(learning_id, cc.question, cc.answer, card_type="cloze",
                                 cloze_source=source, cloze_index=cc.index)
            for cc in extract_cloze_cards(source)
        ]

    def update_cloze_source(self, question_id: int, source: str) -> dict:
        """Rewrite a cloze note from any one of its cards, in one transaction.

        Cards are matched by cN: a number still in the source keeps its row
        (scheduling and review history untouched) and gets the new text; a new
        number gets a new card; a number no longer in the source loses its
        card. Returns {"updated": [ids], "added": [ids], "removed": [ids]}."""
        siblings = self.cloze_siblings(question_id)
        if not siblings:
            raise ValueError("not a cloze card")
        learning_id = siblings[0].learning_id
        by_index: dict[int, Question] = {}
        extra: list[int] = []                 # duplicate rows for one number
        for s in siblings:
            if s.cloze_index in by_index:
                extra.append(s.id)
            else:
                by_index[s.cloze_index] = s
        wanted = {cc.index: cc for cc in extract_cloze_cards(source)}
        out = {"updated": [], "added": [], "removed": []}
        now = to_iso(datetime.now())
        with self.db.get_connection() as conn:
            for idx, cc in wanted.items():
                old = by_index.get(idx)
                if old:
                    conn.execute(
                        "UPDATE questions SET question = ?, answer = ?, cloze_source = ? "
                        "WHERE id = ?", (cc.question, cc.answer, source, old.id))
                    out["updated"].append(old.id)
                else:
                    cur = conn.execute(
                        "INSERT INTO questions (learning_id, question, answer, card_type, "
                        "cloze_source, cloze_index, created_at) VALUES (?, ?, ?, 'cloze', ?, ?, ?)",
                        (learning_id, cc.question, cc.answer, source, idx, now))
                    out["added"].append(cur.lastrowid)
            gone = [s.id for i, s in by_index.items() if i not in wanted] + extra
            for qid in gone:
                conn.execute("DELETE FROM questions WHERE id = ?", (qid,))
                out["removed"].append(qid)
            conn.commit()
        return out

    def mark_skipped(self, question_id: int) -> None:
        """Skipped in Review: still due, but behind every other due card until
        it is next rated."""
        self.db.execute("UPDATE questions SET skipped_at = ? WHERE id = ?",
                        (to_iso(datetime.now()), question_id))

    def set_suspended(self, question_id: int, suspended: bool) -> None:
        self.db.execute(
            "UPDATE questions SET suspended = ? WHERE id = ?",
            (1 if suspended else 0, question_id),
        )

    # ---------- review queue ----------

    def get_due_questions(
        self, limit: int = 200, tag: Optional[str] = None,
        learning_id: Optional[int] = None, subject: Optional[str] = None,
        focus: bool = False, learning_ids: Optional[list[int]] = None,
        prefer_choice: bool = False, ahead: bool = False,
    ) -> list[Question]:
        """Build the review queue.

        Beyond filtering to due cards, the queue is *shaped*:
        - focused topics first, then most-at-risk (lowest retrievability), new last;
        - cards you skipped go behind all of that (oldest skip first) until rated;
        - at most one card per learning per fetch, so sessions interleave topics
          instead of running siblings back-to-back (the first sibling's answer
          would prime the rest);
        - new-card introductions are throttled by the new-per-day setting,
          focused topics claiming the budget first.
        An Easy session (prefer_choice) puts question cards, the ones that can be
        answered by multiple choice, ahead of free-recall and cloze cards.
        Reviewing ahead (ahead) appends cards that aren't due yet, weakest first,
        then new cards beyond the daily cap; cards already reviewed today come last.
        Topic-scoped practice (learning_id) skips the shaping — you asked for
        exactly these cards.
        """
        now = datetime.now()
        clauses = [
            "q.suspended = 0",
            "l.is_active = 1",
        ]
        params: list = []
        if not ahead:
            clauses.append("(q.next_review_at IS NULL OR q.next_review_at <= ?)")
            params.append(to_iso(now))
        if focus:
            clauses.append("l.priority = 1")
        if subject is not None:
            if subject == "":
                clauses.append("(l.subject IS NULL OR TRIM(l.subject) = '')")
            else:
                clauses.append("l.subject = ? COLLATE NOCASE")
                params.append(subject)
        if tag:
            clauses.append(
                "q.learning_id IN (SELECT lt.learning_id FROM learning_tags lt "
                "JOIN tags t ON t.id = lt.tag_id WHERE t.name = ? COLLATE NOCASE)"
            )
            params.append(tag)
        if learning_id:
            clauses.append("q.learning_id = ?")
            params.append(learning_id)
        if learning_ids is not None:
            # a map branch: only topics linked under it (empty branch -> nothing)
            ids = [int(i) for i in learning_ids] or [-1]
            clauses.append(f"q.learning_id IN ({','.join('?' * len(ids))})")
            params.extend(ids)
        where = " AND ".join(clauses)
        rows = self.db.fetch_all(
            f"""
            SELECT q.*, l.priority AS l_priority, l.subject AS l_subject
            FROM questions q JOIN learnings l ON l.id = q.learning_id
            WHERE {where}
            ORDER BY q.next_review_at IS NULL, q.next_review_at ASC, q.id
            LIMIT {10000 if ahead else 1000}
            """,
            tuple(params),
        )
        focused = {r["id"] for r in rows if r["l_priority"]}
        # exam in its final stretch: that subject's weak due cards join the front tier
        exams = self.subject_exams()
        cramming = {r["id"] for r in rows
                    if exam_rules.in_final_stretch(exam_rules.days_left(
                        exams.get((r["l_subject"] or "").strip().lower()), now.date()))}
        skipped = {r["id"]: r["skipped_at"] for r in rows
                   if "skipped_at" in r.keys() and r["skipped_at"]}
        pool = [self._question(r) for r in rows]
        if learning_id:
            return pool[:limit]
        weights = self.get_fsrs_weights()

        def risk(q: Question) -> tuple:
            back = (1, skipped[q.id]) if q.id in skipped else (0, "")
            is_focus = 0 if q.id in focused else 1
            if prefer_choice:   # stays inside the skipped/focus tiers
                pickable = q.card_type == "basic" and not re.search(r"\bsketch\b", q.question or "", re.I)
                is_focus = (is_focus, 0 if pickable else 1)
            if q.state == int(State.NEW) or q.stability <= 0:
                return (*back, is_focus, 1, 0.0)
            elapsed = 0.0
            if q.last_reviewed_at is not None:
                elapsed = (now - q.last_reviewed_at).total_seconds() / 86400
            recall = retrievability(q.stability, elapsed, weights)
            if q.id in cramming and recall < exam_rules.EXAM_PRIORITY_RECALL:
                is_focus = (0, is_focus[1]) if prefer_choice else 0
            return (*back, is_focus, 0, recall)

        new_budget = self.new_budget()
        seen_learnings: set[int] = set()
        out: list[Question] = []
        ranked = sorted(pool, key=risk)
        # A topic with a known card due uses that one, even if you skipped it, and
        # leaves the new-card budget to other topics. An Easy session may still
        # take the topic's new question card, which can be multiple choice.
        known = set() if prefer_choice else {
            q.learning_id for q in ranked if q.state != int(State.NEW)
            and (q.next_review_at is None or q.next_review_at <= now)}
        for q in ranked:
            if q.next_review_at is not None and q.next_review_at > now:
                continue                      # only with ahead: second pass below
            if q.learning_id in seen_learnings:
                continue
            if q.state == int(State.NEW):
                if new_budget <= 0 or q.learning_id in known:
                    continue
                new_budget -= 1
            seen_learnings.add(q.learning_id)
            out.append(q)
            if len(out) >= limit:
                break
        if ahead:
            # then whatever isn't due (or is over the new-card cap), weakest first;
            # what you already reviewed today comes last
            def today(q: Question) -> bool:
                return bool(q.last_reviewed_at and q.last_reviewed_at.date() == now.date())
            for q in sorted(ranked, key=today):
                if len(out) >= limit:
                    break
                if q.learning_id not in seen_learnings:
                    seen_learnings.add(q.learning_id)
                    out.append(q)
        return out

    def new_budget(self) -> int:
        """How many more new cards today's sessions may introduce."""
        return max(0, self.get_new_per_day() - self.new_cards_today())

    def new_cards_today(self) -> int:
        row = self.db.fetch_one(
            "SELECT COUNT(*) AS n FROM reviews WHERE state_before = 0 "
            "AND date(reviewed_at) = date('now','localtime')"
        )
        return row["n"] if row else 0

    def at_risk_cards(self, n: int = 3) -> list[dict]:
        """The due cards closest to being forgotten (lowest retrievability),
        for the Today screen's 'about to slip' list. One per topic, like a session."""
        now = datetime.now()
        weights = self.get_fsrs_weights()
        rows = self.db.fetch_all(
            """
            SELECT q.id, q.question, q.card_type, q.stability, q.last_reviewed_at,
                   l.title, l.id AS lid
            FROM questions q JOIN learnings l ON l.id = q.learning_id
            WHERE q.suspended = 0 AND l.is_active = 1 AND q.state >= 1
              AND q.stability > 0 AND q.next_review_at IS NOT NULL
              AND q.next_review_at <= ?
            """,
            (to_iso(now),),
        )
        scored = []
        for r in rows:
            last = from_iso(r["last_reviewed_at"])
            elapsed = (now - last).total_seconds() / 86400 if last else 0.0
            scored.append({
                "question_id": r["id"],
                "learning_id": r["lid"],
                "label": r["title"] if r["card_type"] == "recall" else r["question"],
                "retrievability": round(retrievability(r["stability"], elapsed, weights), 2),
            })
        scored.sort(key=lambda x: x["retrievability"])
        weakest: dict[int, dict] = {}
        for s in scored:
            weakest.setdefault(s["learning_id"], s)
        return list(weakest.values())[:n]

    def ramp_backlog(self, days: int) -> dict:
        """Welcome-back mode: keep today's most-at-risk allotment (the daily target),
        spread the rest of the due pile evenly over the next `days` days."""
        days = max(1, min(30, days))
        keep = self.get_daily_target()
        due = self.get_due_questions(limit=1000)          # shaped: most-at-risk first
        # the shaped queue dedupes by learning; ramp must move *every* due card
        now = datetime.now()
        rows = self.db.fetch_all(
            "SELECT q.id FROM questions q JOIN learnings l ON l.id = q.learning_id "
            "WHERE q.suspended = 0 AND l.is_active = 1 "
            "AND (q.next_review_at IS NULL OR q.next_review_at <= ?)",
            (to_iso(now),),
        )
        keep_ids = {q.id for q in due[:keep]}
        rest = [r["id"] for r in rows if r["id"] not in keep_ids]
        if not rest:
            return {"moved": 0, "days": days}
        per_day = max(1, -(-len(rest) // days))           # ceil
        for i, qid in enumerate(rest):
            offset = min(days, 1 + i // per_day)
            target = (now + timedelta(days=offset)).replace(hour=4, minute=0, second=0, microsecond=0)
            self.set_card_due(qid, target)
        return {"moved": len(rest), "days": days}

    def evening_queue(self, limit: int = 7) -> list[Question]:
        """The wind-down session: re-practice today's misses, then today's new
        captures — material that benefits most from a pass before sleep."""
        rows = self.db.fetch_all(
            """
            SELECT q.*, MIN(r.rating) AS worst FROM questions q
            JOIN reviews r ON r.question_id = q.id
            JOIN learnings l ON l.id = q.learning_id
            WHERE date(r.reviewed_at) = date('now','localtime')
              AND q.suspended = 0 AND l.is_active = 1
            GROUP BY q.id
            HAVING worst <= 2
            ORDER BY worst, q.id
            LIMIT ?
            """,
            (limit,),
        )
        out = [self._question(r) for r in rows]
        if len(out) < limit:
            seen = {q.id for q in out}
            fresh = self.db.fetch_all(
                """
                SELECT q.* FROM questions q JOIN learnings l ON l.id = q.learning_id
                WHERE date(l.created_at) = date('now','localtime')
                  AND q.card_type = 'recall' AND q.suspended = 0 AND l.is_active = 1
                  AND q.id NOT IN (SELECT question_id FROM reviews
                                   WHERE date(reviewed_at) = date('now','localtime'))
                ORDER BY q.id LIMIT ?
                """,
                (limit - len(out),),
            )
            out += [self._question(r) for r in fresh if r["id"] not in seen]
        return out

    def days_since_last_activity(self) -> int:
        """Full days since the most recent review or capture (0 = active today)."""
        row = self.db.fetch_one(
            "SELECT MAX(d) AS last FROM ("
            "  SELECT MAX(date(reviewed_at)) AS d FROM reviews"
            "  UNION ALL SELECT MAX(date(created_at)) FROM learnings)"
        )
        if not row or not row["last"]:
            return 0
        last = from_iso(row["last"] + "T00:00:00")
        return max(0, (datetime.now().date() - last.date()).days)

    def due_topics(self) -> list[dict]:
        """Topics with a card due now: {id, subject, focus, known}. known is false
        when every due card is new, so the new-per-day limit applies to it."""
        rows = self.db.fetch_all(
            """
            SELECT l.id, COALESCE(TRIM(l.subject), '') AS subj, l.priority,
                   MAX(q.state != 0) AS known
            FROM questions q JOIN learnings l ON l.id = q.learning_id
            WHERE q.suspended = 0 AND l.is_active = 1
              AND (q.next_review_at IS NULL OR q.next_review_at <= ?)
            GROUP BY l.id
            """,
            (to_iso(datetime.now()),),
        )
        return [{"id": r["id"], "subject": r["subj"], "focus": bool(r["priority"]),
                 "known": bool(r["known"])} for r in rows]

    def get_due_count(self) -> int:
        """How many cards a session would serve now: one per topic, new ones up to
        the daily limit (the same shaping as get_due_questions)."""
        return session_size(self.due_topics(), self.new_budget())

    def new_topics_waiting(self) -> int:
        """Topics whose due cards are all new and over today's new-card limit."""
        new = sum(1 for t in self.due_topics() if not t["known"])
        return max(0, new - self.new_budget())

    # ---------- applying a review (FSRS transition) ----------

    def apply_review(
        self, q: Question, rating: int, recall_text: Optional[str] = None,
        confidence: Optional[int] = None, ai_verdict: Optional[str] = None,
        elapsed_ms: Optional[int] = None, bury_siblings: bool = True,
        idea_results: Optional[str] = None, mode: Optional[str] = None,
    ) -> ScheduleResult:
        if mode == "choice":
            # Recognising an answer among options is easier than recalling it:
            # a pick never earns more than Good, and carries no confidence or
            # AI verdict (so calibration stats only ever see typed recalls).
            rating = min(int(rating), int(Rating.GOOD))
            confidence = ai_verdict = None
        now = datetime.now()
        card = CardState(
            state=State(q.state), stability=q.stability, difficulty=q.difficulty,
            lapses=q.lapses, last_reviewed_at=q.last_reviewed_at, step=q.step,
        )
        # an upcoming exam on the card's subject raises retention and caps the due date
        retention, exam_cap = self.exam_scheduling(q.learning_id, now)
        # Hypercorrection follow-up: a confident miss is highly correctable, but the
        # correction itself decays — bring this card back a bit sooner than usual.
        if confidence == 3 and ai_verdict == "wrong":
            retention = min(0.97, retention + 0.04)
        # your fitted parameters if a fit is active, else defaults; fuzzed so
        # cards added together don't stay clumped (previews are unfuzzed)
        result = schedule(card, Rating(rating), now, retention,
                          weights=self.get_fsrs_weights(), fuzz=True)
        result = exam_rules.cap_result(result, exam_cap, now)

        with self.db.get_connection() as conn:
            skipped = conn.execute("SELECT skipped_at FROM questions WHERE id = ?",
                                   (q.id,)).fetchone()
            undo = {"skipped_at": skipped["skipped_at"] if skipped else None}
            if bury_siblings:
                undo.update(self._bury_siblings(conn, q, now))
            conn.execute(
                "UPDATE questions SET stability = ?, difficulty = ?, state = ?, "
                "lapses = ?, last_reviewed_at = ?, next_review_at = ?, step = ?, "
                "skipped_at = NULL WHERE id = ?",
                (result.stability, result.difficulty, int(result.state), result.lapses,
                 to_iso(now), to_iso(result.next_review_at), result.step, q.id),
            )
            cur = conn.execute(
                """
                INSERT INTO reviews (
                    question_id, rating, reviewed_at, recall_text, confidence, ai_verdict,
                    stability_before, difficulty_before, state_before, next_review_before,
                    lapses_before, last_reviewed_before,
                    stability_after, difficulty_after, state_after, next_review_after,
                    lapses_after, interval_after, elapsed_ms, idea_results,
                    step_before, step_after, mode, undo_info
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    q.id, rating, to_iso(now), recall_text, confidence, ai_verdict,
                    q.stability, q.difficulty, q.state, to_iso(q.next_review_at),
                    q.lapses, to_iso(q.last_reviewed_at),
                    result.stability, result.difficulty, int(result.state),
                    to_iso(result.next_review_at), result.lapses, result.interval_days,
                    elapsed_ms, idea_results, q.step, result.step, mode,
                    json.dumps(undo),
                ),
            )
            conn.commit()
        return replace(result, review_id=cur.lastrowid)

    @staticmethod
    def _bury_siblings(conn, q: Question, now: datetime) -> dict:
        """Push the learning's other due cards to tomorrow morning so siblings
        never run in the same session (the first answer primes the rest).
        Returns what it moved, for undo."""
        tomorrow = to_iso((now + timedelta(days=1)).replace(hour=4, minute=0, second=0, microsecond=0))
        moved = conn.execute(
            "SELECT id, next_review_at FROM questions WHERE learning_id = ? AND id != ? "
            "AND suspended = 0 AND (next_review_at IS NULL OR next_review_at <= ?)",
            (q.learning_id, q.id, to_iso(now))).fetchall()
        conn.executemany("UPDATE questions SET next_review_at = ? WHERE id = ?",
                         [(tomorrow, r["id"]) for r in moved])
        return {"until": tomorrow, "siblings": [[r["id"], r["next_review_at"]] for r in moved]}

    def undo_review(self, review_id: Optional[int] = None) -> Optional[int]:
        """Take a review back (the latest one by default) and return its card's id.

        Restores the card's schedule and the due dates of the siblings that review
        set aside. None if the review is gone, or the card was reviewed again since:
        its later schedule builds on this one."""
        if review_id is None:
            row = self.db.fetch_one("SELECT * FROM reviews ORDER BY id DESC LIMIT 1")
        else:
            row = self.db.fetch_one(
                "SELECT * FROM reviews r WHERE id = ? AND NOT EXISTS (SELECT 1 FROM reviews n "
                "WHERE n.question_id = r.question_id AND n.id > r.id)", (review_id,))
        if not row:
            return None
        qid = row["question_id"]
        info = json.loads(row["undo_info"] or "{}")
        with self.db.get_connection() as conn:
            for sibling, before in info.get("siblings", []):
                conn.execute(     # unless something has moved it again since
                    "UPDATE questions SET next_review_at = ? WHERE id = ? AND next_review_at = ?",
                    (before, sibling, info["until"]))
            conn.execute(
                "UPDATE questions SET stability = ?, difficulty = ?, state = ?, "
                "lapses = ?, next_review_at = ?, last_reviewed_at = ?, step = ?, skipped_at = ? WHERE id = ?",
                (row["stability_before"], row["difficulty_before"], row["state_before"],
                 row["lapses_before"], row["next_review_before"],
                 row["last_reviewed_before"], row["step_before"], info.get("skipped_at"), qid),
            )
            conn.execute("DELETE FROM reviews WHERE id = ?", (row["id"],))
            conn.commit()
        return qid

    # ---------- stats ----------

    def reviews_today(self) -> int:
        row = self.db.fetch_one(
            "SELECT COUNT(*) AS n FROM reviews WHERE date(reviewed_at) = date('now','localtime')"
        )
        return row["n"] if row else 0

    def total_counts(self) -> dict:
        learnings = self.db.fetch_one("SELECT COUNT(*) AS n FROM learnings WHERE is_active=1")["n"]
        cards = self.db.fetch_one("SELECT COUNT(*) AS n FROM questions")["n"]
        reviews = self.db.fetch_one("SELECT COUNT(*) AS n FROM reviews")["n"]
        return {"learnings": learnings, "cards": cards, "reviews": reviews}

    def reviews_by_day(self, days: int = 365) -> dict[str, int]:
        start = (datetime.now() - timedelta(days=days)).isoformat()
        rows = self.db.fetch_all(
            "SELECT date(reviewed_at) AS d, COUNT(*) AS n FROM reviews "
            "WHERE reviewed_at >= ? GROUP BY d ORDER BY d",
            (start,),
        )
        return {r["d"]: r["n"] for r in rows}

    def activity_by_day(self, days: int = 365) -> dict[str, int]:
        """Reviews + captures per day. The habit is 'engage with memory' —
        a day spent reflecting counts as showing up, not as a dead day."""
        out = dict(self.reviews_by_day(days))
        start = (datetime.now() - timedelta(days=days)).isoformat()
        rows = self.db.fetch_all(
            "SELECT date(created_at) AS d, COUNT(*) AS n FROM learnings "
            "WHERE created_at >= ? GROUP BY d ORDER BY d",
            (start,),
        )
        for r in rows:
            out[r["d"]] = out.get(r["d"], 0) + r["n"]
        return out

    def retention_rate(self, days: int = 30) -> Optional[float]:
        """Fraction of mature-ish reviews (card was already in REVIEW state) passed."""
        start = (datetime.now() - timedelta(days=days)).isoformat()
        row = self.db.fetch_one(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN rating > 1 THEN 1 ELSE 0 END) AS passed "
            "FROM reviews WHERE reviewed_at >= ? AND state_before = 2",
            (start,),
        )
        if not row or not row["total"]:
            return None
        return row["passed"] / row["total"]

    def retention_by_subject(self, days: int = 30) -> list[dict]:
        """Per subject: reviews in the window, and the pass rate of those made on
        review-state cards (same definition as retention_rate; None if there were none)."""
        start = (datetime.now() - timedelta(days=days)).isoformat()
        rows = self.db.fetch_all(
            """
            SELECT COALESCE(NULLIF(TRIM(l.subject), ''), 'Uncategorized') AS subj,
                   COUNT(*) AS reviews,
                   SUM(CASE WHEN r.state_before = 2 THEN 1 ELSE 0 END) AS graded,
                   SUM(CASE WHEN r.state_before = 2 AND r.rating > 1 THEN 1 ELSE 0 END) AS passed
            FROM reviews r
            JOIN questions q ON q.id = r.question_id
            JOIN learnings l ON l.id = q.learning_id
            WHERE r.reviewed_at >= ?
            GROUP BY subj COLLATE NOCASE
            ORDER BY reviews DESC, subj COLLATE NOCASE
            """,
            (start,),
        )
        return [{"subject": r["subj"], "reviews": r["reviews"],
                 "retention": round(r["passed"] / r["graded"], 3) if r["graded"] else None}
                for r in rows]

    def median_review_seconds(self, days: int = 30) -> Optional[float]:
        """Median time spent per card (reviews.elapsed_ms) over the window."""
        start = (datetime.now() - timedelta(days=days)).isoformat()
        rows = self.db.fetch_all(
            "SELECT elapsed_ms FROM reviews WHERE reviewed_at >= ? "
            "AND elapsed_ms IS NOT NULL AND elapsed_ms > 0 ORDER BY elapsed_ms",
            (start,),
        )
        if not rows:
            return None
        vals = [r["elapsed_ms"] for r in rows]
        mid = len(vals) // 2
        ms = vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2
        return round(ms / 1000, 1)

    def maturity_breakdown(self) -> dict[str, int]:
        rows = self.db.fetch_all("SELECT state, stability FROM questions WHERE suspended = 0")
        out = {"new": 0, "learning": 0, "young": 0, "mature": 0}
        for r in rows:
            st = r["state"]
            if st == State.NEW:
                out["new"] += 1
            elif st in (State.LEARNING, State.RELEARNING):
                out["learning"] += 1
            elif (r["stability"] or 0) >= 21:
                out["mature"] += 1
            else:
                out["young"] += 1
        return out

    def due_forecast(self, days: int = 14) -> list[dict]:
        rows = self.db.fetch_all(
            "SELECT date(next_review_at) AS d, COUNT(*) AS n FROM questions "
            "WHERE suspended = 0 AND next_review_at IS NOT NULL "
            "AND date(next_review_at) <= date('now','localtime','+' || ? || ' days') "
            "GROUP BY d ORDER BY d",
            (days,),
        )
        return [{"date": r["d"], "count": r["n"]} for r in rows]

    def get_recall_card(self, learning_id: int) -> Optional[Question]:
        row = self.db.fetch_one(
            "SELECT * FROM questions WHERE learning_id = ? AND card_type = 'recall' "
            "ORDER BY id LIMIT 1", (learning_id,))
        return self._question(row) if row else None

    def append_reflection(self, learning_id: int, text: str) -> None:
        self.db.execute(
            "UPDATE learnings SET reflection = COALESCE(reflection || char(10) || char(10), '') || ? "
            "WHERE id = ?", (text, learning_id))

    # ---------- People (living person cards) ----------

    def append_person_update(self, learning_id: int, text: str) -> None:
        """A person changes; their card should too. Appends a dated line to the
        topic content AND to every card's reveal, so the next review is current."""
        line = f"{datetime.now().strftime('%Y-%m-%d')}: {text.strip()}"
        with self.db.get_connection() as conn:
            row = conn.execute("SELECT content FROM learnings WHERE id = ?", (learning_id,)).fetchone()
            if row is not None:
                conn.execute("UPDATE learnings SET content = ? WHERE id = ?",
                             ((row["content"] or "").rstrip() + "\n" + line, learning_id))
            for r in conn.execute(
                    "SELECT id, answer FROM questions WHERE learning_id = ?", (learning_id,)).fetchall():
                conn.execute("UPDATE questions SET answer = ? WHERE id = ?",
                             ((r["answer"] or "").rstrip() + "\n" + line, r["id"]))
            self._drop_topic_choices(conn, learning_id)   # the answers changed
            conn.commit()

    _ASSOC_PREFIXES = ("your association:", "🧷 your association:")

    def set_person_association(self, learning_id: int, text: str) -> None:
        """Replace the self-invented memory hook: stored in notes, and the
        'Your association: …' line in each card answer is rewritten in place."""
        text = text.strip()
        self.set_notes(learning_id, text or None)
        line = f"Your association: {text}" if text else ""
        with self.db.get_connection() as conn:
            rows = conn.execute(
                "SELECT id, answer FROM questions WHERE learning_id = ?", (learning_id,)).fetchall()
            for r in rows:
                lines = [ln for ln in (r["answer"] or "").splitlines()
                         if not any(ln.strip().lower().startswith(p) for p in self._ASSOC_PREFIXES)]
                while lines and not lines[-1].strip():
                    lines.pop()
                if line:
                    lines.append(line)
                conn.execute("UPDATE questions SET answer = ? WHERE id = ?",
                             ("\n".join(lines), r["id"]))
            self._drop_topic_choices(conn, learning_id)   # the answers changed
            conn.commit()

    # ---------- cloud audit log ----------

    def log_cloud(self, action: str, model: str, chars: int, redacted: int,
                  ok: bool, detail: str = "") -> None:
        self.db.execute(
            "INSERT INTO cloud_log (ts, action, model, chars, redacted, ok, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (to_iso(datetime.now()), action, model, int(chars), int(redacted),
             1 if ok else 0, detail[:300]),
        )

    def cloud_log_entries(self, limit: int = 100) -> list[dict]:
        rows = self.db.fetch_all(
            "SELECT * FROM cloud_log ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def clear_cloud_log(self) -> int:
        with self.db.get_connection() as conn:
            cur = conn.execute("DELETE FROM cloud_log")
            conn.commit()
            return cur.rowcount

    def calibration(self, days: int = 90) -> dict:
        """Confidence × AI-verdict accuracy, plus the subject where mid/high
        confidence is least reliable (the overconfidence hot spot)."""
        start = (datetime.now() - timedelta(days=days)).isoformat()
        rows = self.db.fetch_all(
            """
            SELECT r.confidence, r.ai_verdict, l.subject
            FROM reviews r
            JOIN questions q ON q.id = r.question_id
            JOIN learnings l ON l.id = q.learning_id
            WHERE r.reviewed_at >= ? AND r.confidence IS NOT NULL AND r.ai_verdict IS NOT NULL
            """,
            (start,),
        )
        levels = {1: {"n": 0, "right": 0}, 2: {"n": 0, "right": 0}, 3: {"n": 0, "right": 0}}
        by_subject: dict[str, dict] = {}
        for r in rows:
            c = r["confidence"]
            if c not in levels:
                continue
            right = 1 if r["ai_verdict"] == "correct" else 0
            levels[c]["n"] += 1
            levels[c]["right"] += right
            if c >= 2:
                subj = (r["subject"] or "Uncategorized").strip() or "Uncategorized"
                s = by_subject.setdefault(subj, {"n": 0, "right": 0})
                s["n"] += 1
                s["right"] += right
        out = {
            str(c): {"n": v["n"],
                     "accuracy": round(v["right"] / v["n"], 3) if v["n"] else None}
            for c, v in levels.items()
        }
        hot = None
        for subj, s in by_subject.items():
            if s["n"] >= 8:
                acc = s["right"] / s["n"]
                if hot is None or acc < hot["accuracy"]:
                    hot = {"subject": subj, "n": s["n"], "accuracy": round(acc, 3)}
        return {"levels": out, "overconfident_subject": hot}

    # ---------- settings ----------

    def get_setting(self, key: str, default=None):
        row = self.db.fetch_one("SELECT value FROM settings WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value) -> None:
        self.db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )

    def get_daily_target(self) -> int:
        try:
            return int(self.get_setting("daily_target", DEFAULT_DAILY_TARGET))
        except (TypeError, ValueError):
            return DEFAULT_DAILY_TARGET

    def get_desired_retention(self) -> float:
        try:
            return float(self.get_setting("desired_retention", DEFAULT_DESIRED_RETENTION))
        except (TypeError, ValueError):
            return DEFAULT_DESIRED_RETENTION

    def get_new_per_day(self) -> int:
        try:
            return int(self.get_setting("new_per_day", DEFAULT_NEW_PER_DAY))
        except (TypeError, ValueError):
            return DEFAULT_NEW_PER_DAY

    def get_fsrs_weights(self) -> Optional[tuple]:
        """FSRS parameters fitted to your reviews (Settings > Scheduler fit), or
        None for py-fsrs defaults. Pass to schedule() / retrievability()."""
        return fsrs_params.load_weights(self.db)
