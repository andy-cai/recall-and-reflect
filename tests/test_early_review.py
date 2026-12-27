"""Reviewing before cards are due, and page loads that don't wait on Ollama or Gemini.

Run: python -m unittest tests.test_early_review
"""

import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app.core import fsrs
from app.db.database import Database, to_iso
from app.db.repository import Repository
from app.services.cloud import CloudAssist
from app.services.llm import LLMService


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "test.db")
        self.db.initialize()
        self.repo = Repository(db=self.db)

    def tearDown(self):
        self._tmp.cleanup()

    def card(self, title, stability=None, reviewed=5.0, due_in=3.0, subject="S"):
        """One topic with one card; without a stability the card is new."""
        lid = self.repo.create_learning(title, "text", subject=subject)
        qid = self.repo.create_question(lid, f"{title}?", "answer")
        if stability is not None:
            now = datetime.now()
            self.db.execute(
                "UPDATE questions SET state = 2, stability = ?, difficulty = 5, "
                "last_reviewed_at = ?, next_review_at = ? WHERE id = ?",
                (stability, to_iso(now - timedelta(days=reviewed)),
                 to_iso(now + timedelta(days=due_in)), qid))
        return qid

    def ids(self, **kw):
        return [q.id for q in self.repo.get_due_questions(**kw)]


class TestAheadQueue(Case):
    def test_due_first_then_weakest_then_reviewed_today(self):
        today = self.card("today", stability=0.01, reviewed=0.0)
        strong = self.card("strong", stability=200)
        weak = self.card("weak", stability=2)
        due = self.card("due", stability=300, due_in=-1)
        self.assertEqual(self.ids(), [due])
        self.assertEqual(self.ids(ahead=True), [due, weak, strong, today])
        self.assertEqual(self.ids(ahead=True, limit=2), [due, weak])

    def test_area_with_nothing_due_still_has_cards(self):
        mine = self.card("a", stability=10, subject="Thermo")
        self.card("b", stability=10, subject="Fluids")
        self.assertEqual(self.ids(subject="Thermo"), [])
        self.assertEqual(self.ids(subject="Thermo", ahead=True), [mine])

    def test_new_cards_over_the_daily_cap_come_after_the_rest(self):
        self.repo.set_setting("new_per_day", "1")
        first, second = self.card("n1"), self.card("n2")
        known = self.card("known", stability=10)
        self.assertEqual(self.ids(), [first])
        self.assertEqual(self.ids(ahead=True), [first, known, second])

    def test_one_card_per_topic(self):
        lid = self.repo.create_learning("t", "text")
        for i in range(3):
            self.repo.create_question(lid, f"q{i}", "a")
        self.assertEqual(len(self.ids(ahead=True)), 1)
        self.assertEqual(len(self.ids(ahead=True, learning_id=lid)), 3)

    def test_suspended_cards_stay_out(self):
        qid = self.card("s", stability=10)
        self.db.execute("UPDATE questions SET suspended = 1 WHERE id = ?", (qid,))
        self.assertEqual(self.ids(ahead=True), [])


class TestApi(Case):
    def setUp(self):
        super().setUp()
        from app import main
        patches = [mock.patch("app.db.repository.get_database", return_value=self.db),
                   mock.patch.object(LLMService, "local_models", return_value=[])]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        # the same Host the browser sends; no lifespan, so nothing starts up
        self.client = TestClient(main.app, base_url="http://127.0.0.1:8765")

    def test_queue_marks_early_cards(self):
        due = self.card("due", stability=10, due_in=-1)
        early = self.card("early", stability=10)
        got = self.client.get("/api/review/queue").json()["cards"]
        self.assertEqual([(c["id"], c["due"]) for c in got], [(due, True)])
        got = self.client.get("/api/review/queue?ahead=1").json()["cards"]
        self.assertEqual([(c["id"], c["due"]) for c in got], [(due, True), (early, False)])

    def test_not_today_never_pulls_a_later_date_closer(self):
        qid = self.card("far", stability=50, due_in=20)
        before = self.repo.get_question(qid).next_review_at
        r = self.client.post(f"/api/cards/{qid}/bury", json={"days": 1})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.repo.get_question(qid).next_review_at, before)


class TestTags(Case):
    def test_list_gives_each_topic_its_own_tags(self):
        a = self.repo.create_learning("a", "x", tags=["zeta", "alpha"])
        b = self.repo.create_learning("b", "x")
        got = {i["learning"].id: i["learning"].tags for i in self.repo.list_learnings()}
        self.assertEqual(got[a], self.repo.get_tags_for_learning(a))
        self.assertEqual(sorted(got[a]), ["alpha", "zeta"])
        self.assertEqual(got[b], [])


class TestNoWaiting(unittest.TestCase):
    def test_quick_status_does_not_wait_for_a_slow_ollama(self):
        llm, release = LLMService(), threading.Event()
        calls = []

        def slow():
            calls.append(1)
            release.wait(5)
            return ["qwen3:8b"]

        with mock.patch.object(llm, "local_models", side_effect=slow), \
                mock.patch("app.services.llm.OLLAMA_STATUS_WAIT_S", 0.05):
            start = time.monotonic()
            self.assertFalse(llm.quick_status()["available"])
            self.assertFalse(llm.quick_status()["available"])
            self.assertLess(time.monotonic() - start, 2)
            self.assertEqual(len(calls), 1)       # one check in flight, not one per page
            release.set()
            llm._check.join(5)
            self.assertTrue(llm.quick_status()["available"])
            self.assertEqual(len(calls), 1)       # answered from the fresh listing

    def test_gemini_models_are_listed_in_the_background(self):
        cloud, release = CloudAssist(), threading.Event()
        cloud.enabled = True

        def slow():
            release.wait(5)
            return ["gemini-9-test"]

        with mock.patch.object(cloud, "key_present", return_value=True), \
                mock.patch.object(cloud, "_fetch_models", side_effect=slow) as fetch:
            self.assertNotIn("gemini-9-test", cloud.listed_models())
            cloud.listed_models()
            release.set()
            for _ in range(100):
                if "gemini-9-test" in cloud.listed_models():
                    break
                time.sleep(0.02)
            self.assertIn("gemini-9-test", cloud.listed_models())
            self.assertEqual(fetch.call_count, 1)

    def test_gemini_is_not_contacted_while_cloud_is_off(self):
        cloud = CloudAssist()
        cloud.enabled = False
        with mock.patch.object(cloud, "key_present", return_value=True), \
                mock.patch.object(cloud, "_fetch_models") as fetch:
            cloud.listed_models()
            time.sleep(0.05)
            fetch.assert_not_called()

    def test_building_a_card_never_sleeps(self):
        with mock.patch("time.sleep", side_effect=AssertionError("slept")):
            fsrs._to_fsrs_card(fsrs.CardState(), datetime.now())


if __name__ == "__main__":
    unittest.main()
