"""Tests for leech handling, exam-date mode and the stats built on stored reviews.

Uses a throwaway SQLite file per test. Run: python -m unittest discover tests
"""

import tempfile
import unittest
from unittest import mock
from datetime import date, datetime, time, timedelta
from pathlib import Path

from app.config import (
    EXAM_CAP_LEAD_DAYS, EXAM_PRIORITY_DAYS, EXAM_RAMP_DAYS, EXAM_RETENTION_CAP, LEECH_LAPSES,
)
from app.core import exam
from app.core.fsrs import ScheduleResult, State
from app.db import repository
from app.db.database import Database, to_iso
from app.db.repository import Repository


def days_ago(n: float) -> str:
    return to_iso(datetime.now() - timedelta(days=n))


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db = Database(Path(self._tmp.name) / "test.db")
        db.initialize()
        self.repo = Repository(db=db)

    def tearDown(self):
        self._tmp.cleanup()

    def make_card(self, title: str, subject: str = "") -> tuple[int, int]:
        lid = self.repo.create_learning(title, f"content of {title}", subject=subject or None)
        return lid, self.repo.create_question(lid, f"{title} q", f"{title} a")

    def set_reviewed(self, qid: int, stability: float, reviewed_days_ago: float,
                     due_days_ago: float = 0.5, lapses: int = 0):
        self.repo.db.execute(
            "UPDATE questions SET state = 2, stability = ?, difficulty = 5, lapses = ?, "
            "last_reviewed_at = ?, next_review_at = ? WHERE id = ?",
            (stability, lapses, days_ago(reviewed_days_ago), days_ago(due_days_ago), qid))

    def add_review(self, qid: int, rating: int, state_before: int = 2,
                   elapsed_ms=None, reviewed_days_ago: float = 1):
        self.repo.db.execute(
            "INSERT INTO reviews (question_id, rating, reviewed_at, state_before, elapsed_ms) "
            "VALUES (?, ?, ?, ?, ?)",
            (qid, rating, days_ago(reviewed_days_ago), state_before, elapsed_ms))


# ---------------------------------------------------------------- leeches

class TestLeeches(Case):
    def test_lapse_counts_only_again_from_review_state(self):
        _, qid = self.make_card("creep")
        q = self.repo.get_question(qid)
        self.assertEqual(self.repo.apply_review(q, 1).lapses, 0)       # new card: not a lapse
        q = self.repo.get_question(qid)
        self.assertEqual(self.repo.apply_review(q, 1).lapses, 0)       # still learning
        self.set_reviewed(qid, stability=10, reviewed_days_ago=10)
        q = self.repo.get_question(qid)
        self.assertEqual(self.repo.apply_review(q, 3).lapses, 0)       # passed
        self.set_reviewed(qid, stability=10, reviewed_days_ago=10)
        q = self.repo.get_question(qid)
        self.assertEqual(self.repo.apply_review(q, 1).lapses, 1)       # forgot a review card
        q = self.repo.get_question(qid)
        self.assertEqual(self.repo.apply_review(q, 1).lapses, 1)       # relearning: no double count

    def test_card_becomes_a_leech_at_the_threshold(self):
        _, qid = self.make_card("creep")
        self.set_reviewed(qid, 10, 10, lapses=LEECH_LAPSES - 1)
        self.assertEqual(self.repo.leech_count(), 0)
        self.repo.apply_review(self.repo.get_question(qid), 1)
        self.assertEqual(self.repo.leech_count(), 1)
        (leech,) = self.repo.leeches()
        self.assertEqual((leech["question_id"], leech["lapses"]), (qid, LEECH_LAPSES))

    def test_undo_takes_the_lapse_back(self):
        _, qid = self.make_card("creep")
        self.set_reviewed(qid, 10, 10, lapses=LEECH_LAPSES - 1)
        self.repo.apply_review(self.repo.get_question(qid), 1)
        self.repo.undo_last_review()
        self.assertEqual(self.repo.leech_count(), 0)

    def test_suspended_and_deleted_topics_are_not_listed(self):
        _, q1 = self.make_card("a")
        lid2, q2 = self.make_card("b")
        _, q3 = self.make_card("c")
        for q in (q1, q2, q3):
            self.set_reviewed(q, 10, 10, lapses=LEECH_LAPSES + 2)
        self.repo.set_suspended(q1, True)
        self.repo.db.execute("UPDATE learnings SET is_active = 0 WHERE id = ?", (lid2,))
        self.assertEqual([c["question_id"] for c in self.repo.leeches()], [q3])

    def test_worst_first(self):
        _, q1 = self.make_card("a")
        _, q2 = self.make_card("b")
        self.set_reviewed(q1, 10, 10, lapses=LEECH_LAPSES)
        self.set_reviewed(q2, 10, 10, lapses=LEECH_LAPSES + 3)
        self.assertEqual([c["question_id"] for c in self.repo.leeches()], [q2, q1])

    def test_rewriting_a_leech_resets_lapses_but_keeps_memory_state(self):
        _, qid = self.make_card("creep")
        self.set_reviewed(qid, 12.5, 10, lapses=LEECH_LAPSES)
        self.assertTrue(self.repo.update_question(qid, "a sharper question", "creep a"))
        q = self.repo.get_question(qid)
        self.assertEqual(q.lapses, 0)
        self.assertEqual((q.stability, q.state), (12.5, 2))
        self.assertEqual(self.repo.leech_count(), 0)

    def test_saving_unchanged_text_does_not_reset(self):
        _, qid = self.make_card("creep")
        self.set_reviewed(qid, 10, 10, lapses=LEECH_LAPSES)
        self.assertFalse(self.repo.update_question(qid, "creep q", "creep a"))
        self.assertEqual(self.repo.get_question(qid).lapses, LEECH_LAPSES)

    def test_editing_a_non_leech_keeps_its_lapses(self):
        _, qid = self.make_card("creep")
        self.set_reviewed(qid, 10, 10, lapses=LEECH_LAPSES - 1)
        self.assertFalse(self.repo.update_question(qid, "new text", "new answer"))
        self.assertEqual(self.repo.get_question(qid).lapses, LEECH_LAPSES - 1)


# ---------------------------------------------------------------- exam rules (pure)

class TestExamRules(unittest.TestCase):
    def test_no_exam_or_far_exam_leaves_target_alone(self):
        self.assertEqual(exam.exam_retention(0.90, None), 0.90)
        self.assertEqual(exam.exam_retention(0.90, EXAM_RAMP_DAYS), 0.90)
        self.assertEqual(exam.exam_retention(0.90, 200), 0.90)

    def test_past_exam_has_no_effect(self):
        self.assertEqual(exam.exam_retention(0.90, -1), 0.90)
        yesterday = date.today() - timedelta(days=1)
        self.assertIsNone(exam.exam_cap(yesterday))

    def test_linear_ramp_to_the_peak_on_exam_day(self):
        self.assertAlmostEqual(exam.exam_retention(0.90, 0), 0.95)          # min(0.95, 0.97)
        self.assertAlmostEqual(exam.exam_retention(0.85, 0), 0.92)          # target + 0.07
        half = EXAM_RAMP_DAYS // 2
        expect = 0.85 + 0.07 * (1 - half / EXAM_RAMP_DAYS)
        self.assertAlmostEqual(exam.exam_retention(0.85, half), expect, places=3)
        ramp = [exam.exam_retention(0.90, d) for d in range(EXAM_RAMP_DAYS, -1, -1)]
        self.assertEqual(ramp, sorted(ramp))                                # never dips

    def test_a_target_already_above_the_cap_is_never_lowered(self):
        self.assertEqual(exam.exam_retention(0.97, 3), 0.97)
        self.assertLessEqual(exam.exam_retention(0.94, 0), max(0.94, EXAM_RETENTION_CAP))

    def test_cap_is_the_morning_before_the_exam(self):
        now = datetime(2026, 6, 1, 9, 0)
        cap = exam.exam_cap(date(2026, 6, 20), now)
        self.assertEqual(cap, datetime.combine(date(2026, 6, 20) - timedelta(days=EXAM_CAP_LEAD_DAYS), time(4, 0)))
        # once that moment is behind us (eve of the exam, exam day) nothing is capped
        self.assertIsNone(exam.exam_cap(date(2026, 6, 2), now))
        self.assertIsNone(exam.exam_cap(date(2026, 6, 1), now))

    def _result(self, state, due):
        return ScheduleResult(state=state, stability=30, difficulty=5, lapses=0,
                              interval_days=40, next_review_at=due)

    def test_cap_result_pulls_long_intervals_back(self):
        now = datetime(2026, 6, 1, 9, 0)
        cap = datetime(2026, 6, 19, 4, 0)
        out = exam.cap_result(self._result(State.REVIEW, now + timedelta(days=40)), cap, now)
        self.assertEqual(out.next_review_at, cap)
        self.assertEqual(out.interval_days, 18)

    def test_cap_result_leaves_short_intervals_and_learning_steps(self):
        now = datetime(2026, 6, 1, 9, 0)
        cap = datetime(2026, 6, 19, 4, 0)
        short = self._result(State.REVIEW, now + timedelta(days=3))
        self.assertIs(exam.cap_result(short, cap, now), short)
        step = self._result(State.RELEARNING, now + timedelta(days=40))
        self.assertIs(exam.cap_result(step, cap, now), step)
        self.assertIs(exam.cap_result(short, None, now), short)


# ---------------------------------------------------------------- exam mode in the repository

class TestExamMode(Case):
    def exam_in(self, subject: str, days: int):
        self.repo.set_subject_exam(subject, date.today() + timedelta(days=days))

    def test_set_clear_and_summary(self):
        self.make_card("beams", "Mechanics")
        self.make_card("loose")
        self.exam_in("mechanics", 12)                       # name match is case-insensitive
        by_name = {s["name"]: s for s in self.repo.subjects_summary()}
        self.assertEqual(by_name["Mechanics"]["exam_days"], 12)
        self.assertEqual(by_name["Mechanics"]["exam_date"],
                         (date.today() + timedelta(days=12)).isoformat())
        self.assertIsNone(by_name[""]["exam_days"])
        self.repo.set_subject_exam("Mechanics", None)
        self.assertIsNone(self.repo.subjects_summary()[0]["exam_days"])

    def test_past_exam_is_reported_as_negative_and_changes_nothing(self):
        lid, _ = self.make_card("beams", "Mechanics")
        self.exam_in("Mechanics", -3)
        self.assertEqual(self.repo.subjects_summary()[0]["exam_days"], -3)
        self.assertEqual(self.repo.exam_scheduling(lid), (self.repo.get_desired_retention(), None))
        self.assertEqual(self.repo.upcoming_exams(30), [])

    def test_scheduling_only_changes_for_the_exam_subject(self):
        lid_m, _ = self.make_card("beams", "Mechanics")
        lid_o, _ = self.make_card("entropy", "Thermo")
        self.exam_in("Mechanics", 5)
        target = self.repo.get_desired_retention()
        retention, cap = self.repo.exam_scheduling(lid_m)
        self.assertGreater(retention, target)
        self.assertLessEqual(retention, EXAM_RETENTION_CAP)
        self.assertIsNotNone(cap)
        self.assertEqual(self.repo.exam_scheduling(lid_o), (target, None))

    def test_review_is_never_scheduled_past_the_exam(self):
        _, q_m = self.make_card("beams", "Mechanics")
        _, q_o = self.make_card("entropy", "Thermo")
        for q in (q_m, q_o):
            self.set_reviewed(q, stability=200, reviewed_days_ago=200)
        self.exam_in("Mechanics", 10)
        exam_day = datetime.combine(date.today() + timedelta(days=10), time(0, 0))
        res_m = self.repo.apply_review(self.repo.get_question(q_m), 3)
        res_o = self.repo.apply_review(self.repo.get_question(q_o), 3)
        self.assertLess(res_m.next_review_at, exam_day)
        self.assertGreater(res_m.next_review_at, datetime.now())
        self.assertLessEqual(res_m.interval_days, 10)
        self.assertEqual(self.repo.get_question(q_m).next_review_at, res_m.next_review_at)
        self.assertGreater(res_o.next_review_at, exam_day)              # other subjects untouched

    def test_far_exam_still_caps_the_due_date(self):
        _, qid = self.make_card("beams", "Mechanics")
        self.set_reviewed(qid, stability=400, reviewed_days_ago=400)
        self.exam_in("Mechanics", 60)                                   # outside the ramp
        res = self.repo.apply_review(self.repo.get_question(qid), 3)
        self.assertLess(res.next_review_at, datetime.combine(date.today() + timedelta(days=60), time(0, 0)))

    def test_review_is_scheduled_with_the_ramped_retention(self):
        _, q_m = self.make_card("beams", "Mechanics")
        _, q_o = self.make_card("entropy", "Thermo")
        self.exam_in("Mechanics", 5)
        target = self.repo.get_desired_retention()
        used = []
        real = repository.schedule

        def spy(card, rating, now, retention, *args, **kwargs):
            used.append(retention)
            return real(card, rating, now, retention, *args, **kwargs)

        with mock.patch.object(repository, "schedule", spy):
            self.repo.apply_review(self.repo.get_question(q_m), 3)
            self.repo.apply_review(self.repo.get_question(q_o), 3)
        self.assertAlmostEqual(used[0], exam.exam_retention(target, 5))
        self.assertGreater(used[0], target)
        self.assertEqual(used[1], target)

    def test_final_stretch_puts_weak_exam_cards_first(self):
        _, q_exam = self.make_card("beams", "Mechanics")
        _, q_other = self.make_card("entropy", "Thermo")
        _, q_solid = self.make_card("trusses", "Mechanics")
        self.set_reviewed(q_exam, stability=10, reviewed_days_ago=40)    # weak (~0.7)
        self.set_reviewed(q_other, stability=2, reviewed_days_ago=60)    # weaker still
        self.set_reviewed(q_solid, stability=100, reviewed_days_ago=5)   # exam subject, but solid
        self.assertEqual([q.id for q in self.repo.get_due_questions()], [q_other, q_exam, q_solid])
        self.exam_in("Mechanics", EXAM_PRIORITY_DAYS)
        self.assertEqual([q.id for q in self.repo.get_due_questions()], [q_exam, q_other, q_solid])

    def test_no_queue_priority_before_the_final_stretch_or_after_the_exam(self):
        _, q_exam = self.make_card("beams", "Mechanics")
        _, q_other = self.make_card("entropy", "Thermo")
        self.set_reviewed(q_exam, stability=10, reviewed_days_ago=40)
        self.set_reviewed(q_other, stability=2, reviewed_days_ago=60)
        for days in (EXAM_PRIORITY_DAYS + 1, -1):
            self.exam_in("Mechanics", days)
            self.assertEqual([q.id for q in self.repo.get_due_questions()], [q_other, q_exam])

    def test_upcoming_exams_window_and_order(self):
        self.make_card("beams", "Mechanics")
        self.make_card("entropy", "Thermo")
        self.make_card("fourier", "Maths")
        self.exam_in("Mechanics", 20)
        self.exam_in("Thermo", 3)
        self.exam_in("Maths", 45)
        self.exam_in("Ghost subject", 2)                    # no topics: never shown
        self.assertEqual([(s["name"], s["exam_days"]) for s in self.repo.upcoming_exams(30)],
                         [("Thermo", 3), ("Mechanics", 20)])

    def test_deleting_the_subject_drops_its_exam_date(self):
        self.make_card("beams", "Mechanics")
        self.exam_in("Mechanics", 5)
        self.repo.delete_subject("Mechanics")
        self.assertEqual(self.repo.subject_exams(), {})


# ---------------------------------------------------------------- stats

class TestStats(Case):
    def test_retention_by_subject(self):
        _, q_m = self.make_card("beams", "Mechanics")
        _, q_t = self.make_card("entropy", "Thermo")
        _, q_u = self.make_card("loose")
        for rating in (3, 3, 4, 1):                          # 3 of 4 review-state passes
            self.add_review(q_m, rating)
        self.add_review(q_m, 1, state_before=0)              # counted as a review, not in retention
        self.add_review(q_t, 3, state_before=1)              # learning only: no retention figure
        self.add_review(q_u, 2)
        self.add_review(q_m, 1, reviewed_days_ago=45)        # outside the window
        rows = {r["subject"]: r for r in self.repo.retention_by_subject(30)}
        self.assertEqual(rows["Mechanics"], {"subject": "Mechanics", "reviews": 5, "retention": 0.75})
        self.assertEqual(rows["Thermo"]["reviews"], 1)
        self.assertIsNone(rows["Thermo"]["retention"])
        self.assertEqual(rows["Uncategorized"]["retention"], 1.0)
        self.assertEqual(next(iter(rows)), "Mechanics")      # most reviewed first

    def test_subject_rows_agree_with_overall_retention(self):
        _, q_m = self.make_card("beams", "Mechanics")
        for rating in (3, 1):
            self.add_review(q_m, rating)
        self.assertEqual(self.repo.retention_rate(30), 0.5)
        self.assertEqual(self.repo.retention_by_subject(30)[0]["retention"], 0.5)

    def test_median_review_seconds(self):
        _, qid = self.make_card("beams")
        self.assertIsNone(self.repo.median_review_seconds(30))
        for ms in (4000, 9000, 600000):                      # one outlier barely moves a median
            self.add_review(qid, 3, elapsed_ms=ms)
        self.add_review(qid, 3, elapsed_ms=None)             # teach-backs record no time
        self.add_review(qid, 3, elapsed_ms=1000, reviewed_days_ago=45)
        self.assertEqual(self.repo.median_review_seconds(30), 9.0)
        self.add_review(qid, 3, elapsed_ms=5000)
        self.assertEqual(self.repo.median_review_seconds(30), 7.0)


if __name__ == "__main__":
    unittest.main()
