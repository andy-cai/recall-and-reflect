"""Undo restores everything a rating changed; due counts match the session you get.

Run: python -m unittest tests.test_undo_and_counts
"""

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app.db.database import Database, to_iso
from app.db.knowledge_map import MapStore
from app.db.repository import Repository
from app.services.llm import LLMService


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "test.db")
        self.db.initialize()
        self.repo = Repository(db=self.db)

    def tearDown(self):
        self._tmp.cleanup()

    def topic(self, title, new=0, known=0, subject="S"):
        """A topic with `known` reviewed cards that are due, then `new` new ones."""
        lid = self.repo.create_learning(title, "text", subject=subject)
        ids = [self.repo.create_question(lid, f"{title}{i}?", "a") for i in range(known + new)]
        now = datetime.now()
        for qid in ids[:known]:
            self.db.execute(
                "UPDATE questions SET state = 2, stability = 5, difficulty = 5, "
                "last_reviewed_at = ?, next_review_at = ? WHERE id = ?",
                (to_iso(now - timedelta(days=9)), to_iso(now - timedelta(days=1)), qid))
        return lid, ids

    def rate(self, qid, rating=3, **kw):
        return self.repo.apply_review(self.repo.get_question(qid), rating, **kw)

    def rows(self):
        return [tuple(r) for r in self.db.fetch_all("SELECT * FROM questions ORDER BY id")]


class TestUndo(Case):
    def test_restores_the_card_its_siblings_and_its_skip(self):
        _, ids = self.topic("t", new=1, known=2)
        self.repo.mark_skipped(ids[0])
        before = self.rows()
        res = self.rate(ids[0])
        self.assertNotEqual(self.rows(), before)
        self.assertEqual(self.repo.undo_review(res.review_id), ids[0])
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.repo.reviews_today(), 0)

    def test_a_sibling_moved_since_keeps_its_new_date(self):
        _, ids = self.topic("t", known=2)
        res = self.rate(ids[0])
        later = datetime.now().replace(microsecond=0) + timedelta(days=12)
        self.repo.set_card_due(ids[1], later)
        self.repo.undo_review(res.review_id)
        self.assertEqual(self.repo.get_question(ids[1]).next_review_at, later)

    def test_undoes_the_review_it_was_given_not_the_latest(self):
        _, (a,) = self.topic("a", known=1)
        _, (b,) = self.topic("b", known=1)
        first, second = self.rate(a), self.rate(b)
        self.assertEqual(self.repo.undo_review(first.review_id), a)
        self.assertIsNone(self.repo.undo_review(first.review_id))        # already gone
        self.assertIsNotNone(self.db.fetch_one(
            "SELECT 1 FROM reviews WHERE id = ?", (second.review_id,)))

    def test_refuses_when_the_card_was_reviewed_again(self):
        _, (a,) = self.topic("a", known=1)
        first = self.rate(a, 1)
        self.rate(a, 3)
        after = self.rows()
        self.assertIsNone(self.repo.undo_review(first.review_id))
        self.assertEqual(self.rows(), after)

    def test_reviews_saved_before_undo_info_existed(self):
        _, (a,) = self.topic("a", known=1)
        before = self.rows()
        res = self.rate(a)
        self.db.execute("UPDATE reviews SET undo_info = NULL")
        self.assertEqual(self.repo.undo_review(res.review_id), a)
        self.assertEqual(self.rows(), before)


class TestCounts(Case):
    def assertCount(self, count, **scope):
        self.assertEqual(count, len(self.repo.get_due_questions(**scope)))

    def setUp(self):
        super().setUp()
        self.repo.set_setting("new_per_day", "2")
        self.mixed, _ = self.topic("mixed", new=2, known=2, subject="A")
        self.known, _ = self.topic("known", known=3, subject="B")
        self.fresh = [self.topic(f"new{i}", new=2, subject="A")[0] for i in range(4)]

    def test_total_matches_the_session(self):
        self.assertEqual(self.repo.get_due_count(), 4)          # 2 known + 2 of 4 new
        self.assertCount(self.repo.get_due_count())
        self.assertEqual(self.repo.new_topics_waiting(), 2)

    def test_still_matches_once_the_new_cards_are_used_up(self):
        for q in self.repo.get_due_questions():
            self.repo.apply_review(q, 3)
        self.assertEqual(self.repo.get_due_count(), 0)
        self.assertCount(0)
        self.assertEqual(self.repo.new_topics_waiting(), 2)

    def test_a_skipped_known_card_does_not_give_its_place_to_a_new_one(self):
        for r in self.db.fetch_all("SELECT id FROM questions WHERE learning_id = ? AND state = 2",
                                   (self.mixed,)):
            self.repo.mark_skipped(r["id"])
        queue = self.repo.get_due_questions()
        self.assertEqual(self.repo.get_due_count(), len(queue))
        self.assertEqual(queue[-1].learning_id, self.mixed)      # skipped: last, still known
        self.assertEqual(queue[-1].state, 2)

    def test_areas_and_focus_match_their_sessions(self):
        for s in self.repo.subjects_summary():
            self.assertCount(s["due"], subject=s["name"])
        self.repo.set_priority(self.mixed, 1)
        self.repo.set_priority(self.fresh[0], 1)
        focus = self.repo.focus_summary()
        self.assertEqual(focus, {"topics": 2, "due": 2})
        self.assertCount(focus["due"], focus=True)

    def test_map_branches_match_and_count_a_shared_topic_once(self):
        store = MapStore(self.db)
        root = store.add_node("Area")
        kids = [store.add_node(n, parent_id=root) for n in ("one", "two")]
        for kid in kids:
            store.link(kid, self.mixed)
        for lid in self.fresh:
            store.link(kids[1], lid)
        nodes = {n["id"]: n for n in store.tree()["nodes"]}
        self.assertEqual([nodes[i]["agg"]["due"] for i in (root, *kids)], [3, 1, 3])
        for nid in (root, *kids):
            self.assertCount(nodes[nid]["agg"]["due"],
                             learning_ids=store.subtree_learning_ids(nid))

    def test_about_to_slip_names_one_card_per_topic(self):
        self.assertEqual(sorted(r["learning_id"] for r in self.repo.at_risk_cards(3)),
                         sorted([self.mixed, self.known]))


class TestApi(Case):
    def test_answer_then_undo_by_id(self):
        from app import main
        for p in (mock.patch("app.db.repository.get_database", return_value=self.db),
                  mock.patch.object(LLMService, "local_models", return_value=[])):
            p.start()
            self.addCleanup(p.stop)
        client = TestClient(main.app, base_url="http://127.0.0.1:8765")
        _, (a,) = self.topic("a", known=1)
        _, (b,) = self.topic("b", known=1)
        ids = [client.post("/api/review/answer", json={"question_id": q, "rating": 3}).json()["review_id"]
               for q in (a, b)]
        undo = lambda body: client.post("/api/review/undo", json=body).json()["question_id"]
        self.assertEqual(undo({"review_id": ids[0]}), a)
        self.assertIsNone(undo({"review_id": ids[0]}))
        self.assertEqual(client.get("/api/today").json()["due"], 1)


if __name__ == "__main__":
    unittest.main()
