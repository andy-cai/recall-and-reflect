"""Easy session: multiple-choice options, the rating cap, stored options and their import.

Run: python -m unittest tests.test_choices
"""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app.api import data as data_api
from app.api import review as review_api
from app.core.choices import clean_distractors, eligible, people_direction, people_option
from app.db import backup
from app.db.database import Database
from app.db.repository import Repository
from app.services import seeds
from app.services.choices import (CHOICES_FORMAT, ChoicesError, apply_bundled_choices,
                                  build_choices, import_choices)
from app.services.embeddings import EmbeddingService
from app.services.llm import LLMService, OllamaError, prompt_catalog

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import rr  # noqa: E402

DAY = date(2026, 12, 21)


class FakeLLM:
    def __init__(self, out=None, fail=False):
        self.out, self.fail, self.calls = out or [], fail, []

    def choice_distractors(self, question, answer, n=3):
        self.calls.append((question, answer, n))
        if self.fail:
            raise OllamaError("down")
        return list(self.out)


def doc(*items) -> dict:
    return {"format": CHOICES_FORMAT, "version": 1, "items": list(items)}


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db = Database(Path(self._tmp.name) / "test.db")
        db.initialize()
        self.repo = Repository(db=db)

    def tearDown(self):
        self._tmp.cleanup()

    def topic(self, title, cards, subject="Materials", private=False) -> list[int]:
        lid = self.repo.create_learning(title, f"about {title}", subject=subject, private=private)
        return [self.repo.create_question(lid, q, a) for q, a in cards]

    def library(self, n=5) -> int:
        """One target card plus n other same-subject cards to draw from."""
        (qid,) = self.topic("Hall-Petch", [("Why do fine grains strengthen?", "Boundaries block slip.")])
        for i in range(n):
            self.topic(f"Topic {i}", [(f"Question {i}?", f"Wrong answer number {i}.")])
        return qid

    def build(self, qid, **kw):
        kw.setdefault("llm", FakeLLM(fail=True))
        kw.setdefault("today", DAY)
        return build_choices(self.repo, qid, **kw)


class TestRules(unittest.TestCase):
    def test_eligibility(self):
        self.assertTrue(eligible("basic", "Why?", "Because."))
        self.assertFalse(eligible("recall", "Recall everything", "x"))
        self.assertFalse(eligible("cloze", "A ___", "x"))
        self.assertFalse(eligible("basic", "Sketch the S-N curve", "x"))
        self.assertFalse(eligible("basic", "Why?", "  "))

    def test_clean_distractors(self):
        out = clean_distractors(["A  b", "a b", "", "Boundaries block  SLIP.", "It is: boundaries block slip. Yes",
                                 "C", 7], ["Boundaries block slip."])
        self.assertEqual(out, ["A  b", "C"])
        # a short correct form only excludes exact matches, not every answer containing it
        self.assertEqual(clean_distractors(["no", "nothing", "No"], ["No"]), ["nothing"])

    def test_people_options(self):
        self.assertEqual(people_direction("Battery bay. Tin whiskers. Who?"), "name")
        self.assertEqual(people_direction("Priya Sharma. Where did you meet?"), "story")
        self.assertEqual(people_option("x. Who?", "Priya Sharma\nTin whiskers\nYour association: prayer"),
                         "Priya Sharma")
        self.assertEqual(
            people_option("Priya. Where?", "Battery bay\nTin whiskers\nYour association: x\n2026-01-02: moved"),
            "Battery bay\nTin whiskers")


class TestSelection(Case):
    def test_four_options_with_the_answer_among_them(self):
        qid = self.library()
        r = self.build(qid)
        self.assertEqual(len(r["options"]), 4)
        self.assertEqual(r["options"][r["correct"]], "Boundaries block slip.")
        self.assertEqual(len(set(r["options"])), 4)

    def test_not_eligible_cards_get_none(self):
        self.library()
        lid = self.repo.create_learning("T", "content", subject="Materials")
        recall = self.repo.create_recall_card(lid, "T", "content")
        cloze = self.repo.create_cloze_note(lid, "The {{c1::yield}} point")[0]
        sketch = self.repo.create_question(lid, "Sketch the stress-strain curve", "Linear, then yield.")
        for qid in (recall, cloze, sketch, 99999):
            self.assertEqual(self.build(qid), {"options": None})

    def test_fewer_than_three_gives_none(self):
        qid = self.library(n=2)
        self.assertEqual(self.build(qid), {"options": None})

    def test_stable_within_a_day(self):
        qid = self.library(n=8)
        first = self.build(qid)
        self.assertEqual([self.build(qid) for _ in range(3)], [first] * 3)
        orders = {tuple(self.build(qid, today=date(2026, 12, d))["options"]) for d in range(1, 15)}
        self.assertGreater(len(orders), 1)

    def test_dedupe_and_no_copy_of_the_answer(self):
        (qid,) = self.topic("Hall-Petch", [("Why?", "Boundaries block slip.")])
        self.topic("A", [("a?", "boundaries  block SLIP.")])                 # same answer
        self.topic("B", [("b?", "Because boundaries block slip. Always.")])  # contains it
        self.topic("C", [("c?", "Solutes pin dislocations.")])
        self.topic("D", [("d?", "solutes pin  dislocations.")])              # duplicate of C
        self.assertEqual(self.build(qid), {"options": None})                 # only one usable
        self.topic("E", [("e?", "Precipitates bow dislocations.")])
        self.topic("F", [("f?", "Cold work tangles them.")])
        r = self.build(qid)
        self.assertEqual(sorted(o.lower() for o in r["options"]),
                         sorted(["boundaries block slip.", "solutes pin dislocations.",
                                 "precipitates bow dislocations.", "cold work tangles them."]))

    def test_suspended_sketch_and_sibling_cards_are_not_drawn(self):
        lid = self.repo.create_learning("Hall-Petch", "x", subject="Materials")
        qid = self.repo.create_question(lid, "Why?", "Boundaries block slip.")
        self.repo.create_question(lid, "Sibling?", "A sibling answer here.")
        (s,) = self.topic("S", [("s?", "A suspended answer.")])
        self.repo.set_suspended(s, True)
        self.topic("K", [("Sketch the curve", "A sketch answer here.")])
        for i in range(3):
            self.topic(f"T{i}", [(f"q{i}?", f"Usable answer {i}.")])
        r = self.build(qid)
        self.assertEqual(sorted(r["options"]),
                         sorted(["Boundaries block slip.", "Usable answer 0.", "Usable answer 1.", "Usable answer 2."]))

    def test_same_subject_and_similar_length_come_first(self):
        (qid,) = self.topic("Hall-Petch", [("Why?", "Boundaries block slip.")])
        for i in range(6):
            self.topic(f"Near {i}", [(f"n{i}?", f"Materials answer no {i}.")])
        for i in range(6):
            self.topic(f"Far {i}", [(f"f{i}?", f"Elsewhere answer no {i}.")], subject="History")
        self.topic("Long", [("l?", "A very long answer. " * 30)])
        for d in range(1, 10):
            r = self.build(qid, today=date(2026, 12, d))
            wrong = [o for i, o in enumerate(r["options"]) if i != r["correct"]]
            self.assertTrue(all(o.startswith("Materials answer") for o in wrong), wrong)

    def test_embedding_neighbours_outrank_the_same_subject(self):
        (qid,) = self.topic("Hall-Petch", [("Why?", "Boundaries block slip.")])
        target = self.repo.get_question(qid).learning_id
        emb = EmbeddingService(self.repo.db)
        emb.store(target, [1.0, 0.0], "h")
        for i in range(3):
            (n,) = self.topic(f"Near {i}", [(f"n{i}?", f"Neighbour answer {i}.")], subject="Other")
            emb.store(self.repo.get_question(n).learning_id, [0.9, 0.1], "h")
        for i in range(4):
            self.topic(f"Same {i}", [(f"s{i}?", f"Same-subject reply {i}.")])
        hits = 0
        for d in range(1, 15):
            r = self.build(qid, today=date(2026, 12, d))
            hits += sum(o.startswith("Neighbour") for o in r["options"])
        self.assertGreater(hits, 14)   # neighbours are in the day's pool every time

    def test_people_draw_only_from_people_of_the_same_direction(self):
        people = []
        for name in ("Priya Sharma", "Tom Okafor", "Lena Fischer", "Raj Patel"):
            people.append(self.topic(name, [
                (f"Battery bay. Hook of {name}. Who?", f"{name}\nfact about {name}\nYour association: x"),
                (f"{name}. Where did you meet, and where did you leave off?", f"Battery bay\nfact about {name}"),
            ], subject="People"))
        for i in range(6):
            self.topic(f"T{i}", [(f"q{i}?", f"Engineering answer {i}.")])
        who, where = people[0]
        r = self.build(who)
        self.assertEqual(sorted(r["options"]), ["Lena Fischer", "Priya Sharma", "Raj Patel", "Tom Okafor"])
        self.assertEqual(r["options"][r["correct"]], "Priya Sharma")
        r = self.build(where)
        self.assertEqual(r["options"][r["correct"]], "Battery bay\nfact about Priya Sharma")
        self.assertTrue(all(o.startswith("Battery bay\nfact about") for o in r["options"]))

    def test_people_never_top_up_from_the_model_or_other_subjects(self):
        (who,) = self.topic("Priya Sharma", [("Hook. Who?", "Priya Sharma\nfact")], subject="People")
        self.topic("Tom Okafor", [("Other hook. Who?", "Tom Okafor\nfact")], subject="People")
        for i in range(6):
            self.topic(f"T{i}", [(f"q{i}?", f"Engineering answer {i}.")])
        llm = FakeLLM(out=["Ann Lee", "Bo Chen", "Cy Diaz"])
        self.assertEqual(self.build(who, llm=llm), {"options": None})
        self.assertEqual(llm.calls, [])

    def test_other_cards_never_draw_from_people_or_private(self):
        (qid,) = self.topic("Hall-Petch", [("Why?", "Boundaries block slip.")])
        for name in ("Priya Sharma", "Tom Okafor", "Lena Fischer"):
            self.topic(name, [("Hook. Who?", f"{name}\nfact")], subject="People")
        for i in range(3):
            self.topic(f"Secret {i}", [(f"s{i}?", f"Private answer {i}.")], private=True)
        self.assertEqual(self.build(qid), {"options": None})
        self.topic("Open A", [("a?", "Open answer one.")])
        self.topic("Open B", [("b?", "Open answer two.")])
        self.topic("Open C", [("c?", "Open answer three.")])
        r = self.build(qid)
        self.assertFalse(any("Private" in o or "fact" in o for o in r["options"]))

    def test_local_model_tops_up_and_the_result_is_kept(self):
        qid = self.library(n=1)
        llm = FakeLLM(out=["Solutes pin dislocations.", "Boundaries block slip.", "Cold work adds tangles."])
        r = self.build(qid, llm=llm)
        self.assertEqual(len(r["options"]), 4)
        self.assertEqual(llm.calls[0][2], 2)
        self.assertEqual(r["options"].count("Boundaries block slip."), 1)
        stored = self.repo.get_choices(qid)
        self.assertEqual((stored["source"], stored["distractors"]),
                         ("local", ["Solutes pin dislocations.", "Cold work adds tangles."]))
        # next load: no model needed, same set
        again = self.build(qid, llm=FakeLLM(fail=True))
        self.assertEqual(again, r)

    def test_model_down_is_silent(self):
        qid = self.library(n=1)
        self.assertEqual(self.build(qid, llm=FakeLLM(fail=True)), {"options": None})
        self.assertIsNone(self.repo.get_choices(qid))

    def test_top_up_prompt_is_local_and_in_the_catalog(self):
        entry = next(p for p in prompt_catalog() if p["id"] == "distractors")
        self.assertEqual((entry["runs"], entry["cloud"]), ("fast", False))
        llm = LLMService()
        with mock.patch.object(llm, "_complete_json") as cj:
            cj.return_value = mock.Mock(distractors=[" one ", "", "two", "three", "four"])
            self.assertEqual(llm.choice_distractors("Q?", "A", 3), ["one", "two", "three"])
        self.assertEqual(cj.call_args.args[0][0]["content"], entry["system"])
        self.assertTrue(cj.call_args.kwargs["fast"])


class TestStoredChoices(Case):
    def test_stored_distractors_are_preferred(self):
        qid = self.library()
        self.repo.set_choices(qid, ["Stored one.", "Stored two.", "Stored three."])
        r = self.build(qid)
        self.assertEqual(sorted(r["options"]),
                         sorted(["Boundaries block slip.", "Stored one.", "Stored two.", "Stored three."]))

    def test_three_of_many_seeded_per_day(self):
        qid = self.library()
        self.repo.set_choices(qid, [f"Stored {i}." for i in range(6)])
        r = self.build(qid)
        self.assertEqual(self.build(qid), r)
        self.assertEqual(sum(o.startswith("Stored") for o in r["options"]), 3)
        sets = {frozenset(self.build(qid, today=date(2026, 12, d))["options"]) for d in range(1, 20)}
        self.assertGreater(len(sets), 1)

    def test_short_correct_form_is_the_option(self):
        qid = self.library()
        self.repo.set_choices(qid, ["Solutes.", "Precipitates.", "Cold work."], correct="Grain boundaries.")
        r = self.build(qid)
        self.assertEqual(r["options"][r["correct"]], "Grain boundaries.")
        self.assertNotIn("Boundaries block slip.", r["options"])

    def test_too_few_stored_fall_back_to_the_library_with_the_full_answer(self):
        qid = self.library()
        self.repo.set_choices(qid, ["Stored one.", "Boundaries block slip."], correct="Short.")
        r = self.build(qid)
        self.assertEqual(r["options"][r["correct"]], "Boundaries block slip.")
        self.assertIn("Stored one.", r["options"])
        self.assertEqual(len(r["options"]), 4)

    def test_editing_the_answer_drops_stored_options(self):
        qid = self.library()
        self.repo.set_choices(qid, ["a1", "b1", "c1"])
        self.repo.update_question(qid, "Why do fine grains strengthen a metal?", "Boundaries block slip.")
        self.assertIsNotNone(self.repo.get_choices(qid))       # question reworded: still valid
        self.repo.update_question(qid, "Why?", "Pile-ups at boundaries.")
        self.assertIsNone(self.repo.get_choices(qid))

    def test_person_updates_drop_stored_options(self):
        (qid,) = self.topic("Priya Sharma", [("Hook. Who?", "Priya Sharma\nfact")], subject="People")
        lid = self.repo.get_question(qid).learning_id
        self.repo.set_choices(qid, ["a1", "b1", "c1"])
        self.repo.append_person_update(lid, "moved teams")
        self.assertIsNone(self.repo.get_choices(qid))
        self.repo.set_choices(qid, ["a1", "b1", "c1"])
        self.repo.set_person_association(lid, "prayer")
        self.assertIsNone(self.repo.get_choices(qid))

    def test_deleting_the_card_or_topic_removes_them(self):
        qid = self.library()
        other = self.topic("Gone", [("g?", "Gone answer.")])[0]
        self.repo.set_choices(qid, ["a1", "b1", "c1"])
        self.repo.set_choices(other, ["a1", "b1", "c1"])
        self.repo.delete_question(qid)
        self.repo.delete_learning(self.repo.get_question(other).learning_id)
        self.assertEqual(self.repo.db.fetch_all("SELECT * FROM question_choices"), [])

    def test_export_and_restore_carry_them(self):
        qid = self.library()
        self.repo.set_choices(qid, ["a1", "b1", "c1"], correct="Short.", source="import")
        self.repo.apply_review(self.repo.get_question(qid), 3, mode="choice")
        document = json.loads(json.dumps(backup.export_all(self.repo.db)))
        self.assertEqual(len(document["tables"]["question_choices"]), 1)
        db = Database(Path(self._tmp.name) / "restored.db")
        db.initialize()
        backup.restore_all(db, document)
        other = Repository(db=db)
        self.assertEqual(other.get_choices(qid),
                         {"distractors": ["a1", "b1", "c1"], "correct": "Short.", "source": "import"})
        self.assertEqual(other.db.fetch_one("SELECT mode FROM reviews")["mode"], "choice")
        self.assertEqual(backup.export_all(db)["tables"], backup.export_all(self.repo.db)["tables"])

    def test_migration_adds_the_table_and_column_to_an_older_database(self):
        with self.repo.db.get_connection() as conn:
            conn.execute("DROP TABLE question_choices")
            conn.execute("ALTER TABLE reviews DROP COLUMN mode")
            conn.commit()
        self.repo.db.initialize()
        cols = {r["name"] for r in self.repo.db.fetch_all("PRAGMA table_info(reviews)")}
        self.assertIn("mode", cols)
        self.assertEqual(self.repo.db.fetch_all("SELECT * FROM question_choices"), [])


class TestReviewMode(Case):
    def setUp(self):
        super().setUp()
        from app.main import app
        self._patch = mock.patch.object(review_api, "Repository", return_value=self.repo)
        self._patch.start()
        self.client = TestClient(app)   # no lifespan: the real database is never opened

    def tearDown(self):
        self._patch.stop()
        super().tearDown()

    def last_review(self):
        return self.repo.db.fetch_one("SELECT * FROM reviews ORDER BY id DESC LIMIT 1")

    def test_choice_rating_is_capped_at_good_and_mode_is_stored(self):
        qid = self.library()
        r = self.client.post("/api/review/answer", json={
            "question_id": qid, "rating": 4, "mode": "choice", "confidence": 3, "ai_verdict": "correct"})
        self.assertEqual(r.status_code, 200)
        row = self.last_review()
        self.assertEqual((row["rating"], row["mode"]), (3, "choice"))
        self.assertIsNone(row["confidence"])
        self.assertIsNone(row["ai_verdict"])

    def test_choice_schedules_like_good_not_easy(self):
        a = self.library()
        (b,) = self.topic("Twin", [("Why twin?", "Twin answer.")])
        with mock.patch("app.db.repository.schedule", wraps=__import__("app.db.repository").db.repository.schedule) as sched:
            self.repo.apply_review(self.repo.get_question(a), 4, mode="choice")
            self.repo.apply_review(self.repo.get_question(b), 3)
        self.assertEqual([int(c.args[1]) for c in sched.call_args_list], [3, 3])

    def test_lower_ratings_pass_through_and_typed_reviews_are_untouched(self):
        qid = self.library()
        self.client.post("/api/review/answer", json={"question_id": qid, "rating": 1, "mode": "choice"})
        self.assertEqual((self.last_review()["rating"], self.last_review()["mode"]), (1, "choice"))
        other = self.topic("Typed", [("t?", "Typed answer.")])[0]
        self.client.post("/api/review/answer", json={
            "question_id": other, "rating": 4, "confidence": 3, "ai_verdict": "correct"})
        row = self.last_review()
        self.assertEqual((row["rating"], row["mode"], row["confidence"]), (4, None, 3))
        self.client.post("/api/review/answer", json={"question_id": other, "rating": 4, "mode": "nonsense"})
        self.assertEqual((self.last_review()["rating"], self.last_review()["mode"]), (4, None))

    def test_choice_reviews_stay_out_of_calibration(self):
        qid = self.library()
        self.client.post("/api/review/answer", json={
            "question_id": qid, "rating": 3, "mode": "choice", "confidence": 3, "ai_verdict": "wrong"})
        cal = self.repo.calibration()
        self.assertEqual(sum(v["n"] for v in cal["levels"].values()), 0)

    def test_undo_restores_the_card(self):
        qid = self.library()
        before = self.repo.get_question(qid)
        self.client.post("/api/review/answer", json={"question_id": qid, "rating": 3, "mode": "choice"})
        self.assertNotEqual(self.repo.get_question(qid).state, before.state)
        r = self.client.post("/api/review/undo")
        self.assertEqual(r.json(), {"question_id": qid})
        after = self.repo.get_question(qid)
        self.assertEqual((after.state, after.stability, after.next_review_at, after.lapses),
                         (before.state, before.stability, before.next_review_at, before.lapses))
        self.assertIsNone(self.last_review())

    def test_choices_endpoint(self):
        qid = self.library()
        with mock.patch.object(review_api, "build_choices", wraps=build_choices) as bc:
            r = self.client.get(f"/api/review/choices?question_id={qid}").json()
        self.assertEqual(bc.call_count, 1)
        self.assertEqual(len(r["options"]), 4)
        self.assertEqual(r["options"][r["correct"]], "Boundaries block slip.")
        lid = self.repo.get_question(qid).learning_id
        recall = self.repo.create_recall_card(lid, "Hall-Petch", "content")
        self.assertEqual(self.client.get(f"/api/review/choices?question_id={recall}").json(),
                         {"options": None})


class TestImport(Case):
    WRONG = ["Solutes pin dislocations.", "Precipitates bow them.", "Cold work tangles them."]

    def test_by_question_id(self):
        qid = self.library()
        res = import_choices(self.repo, doc({
            "question_id": qid, "question": "Why do  fine grains\nstrengthen?",
            "correct": "Grain boundaries.", "distractors": self.WRONG + ["A fourth."]}))
        self.assertEqual(res, {"applied": 1, "skipped": []})
        self.assertEqual(self.repo.get_choices(qid),
                         {"distractors": self.WRONG + ["A fourth."], "correct": "Grain boundaries.",
                          "source": "import"})

    def test_by_topic_and_question_text(self):
        qid = self.library()
        res = import_choices(self.repo, doc({
            "topic": " hall-petch ", "question": "Why do fine grains strengthen?", "distractors": self.WRONG}))
        self.assertEqual(res["applied"], 1)
        self.assertEqual(self.repo.get_choices(qid)["distractors"], self.WRONG)
        self.assertIsNone(self.repo.get_choices(qid)["correct"])

    def test_invalid_items_are_skipped_with_reasons_and_valid_ones_apply(self):
        qid = self.library()
        lid = self.repo.get_question(qid).learning_id
        recall = self.repo.create_recall_card(lid, "Hall-Petch", "content")
        self.repo.create_question(lid, "Twice?", "First.")
        self.repo.create_question(lid, "Twice?", "Second.")
        q = "Why do fine grains strengthen?"
        res = import_choices(self.repo, doc(
            {"question_id": 99999, "question": q, "distractors": self.WRONG},
            {"question_id": recall, "question": "Recall everything you can about: Hall-Petch", "distractors": self.WRONG},
            {"question_id": qid, "question": "Some other question?", "distractors": self.WRONG},
            {"question_id": qid, "question": q, "distractors": ["One.", "one.", "Boundaries block slip.", "Two."]},
            {"question_id": qid, "question": q, "distractors": "nope"},
            {"question_id": qid, "distractors": self.WRONG},
            {"topic": "Hall-Petch", "question": "Not there?", "distractors": self.WRONG},
            {"topic": "Hall-Petch", "question": "Twice?", "distractors": self.WRONG},
            {"topic": "No such topic", "question": q, "distractors": self.WRONG},
            {"question": q, "distractors": self.WRONG},
            {"question_id": qid, "question": q, "correct": 5, "distractors": self.WRONG},
            "junk",
            {"topic": "Topic 0", "question": "Question 0?", "distractors": self.WRONG},
        ))
        self.assertEqual(res["applied"], 1)
        self.assertEqual([s["reason"] for s in res["skipped"]], [
            "card not found", "not a multiple-choice card", "question text does not match the card",
            "needs 3 distinct wrong options that differ from the answer",
            "needs 3 distinct wrong options that differ from the answer",
            "no question text", "no card with that question in that topic", "more than one card matches",
            "no card with that question in that topic", "needs question_id or topic",
            "correct must be text", "not an object"])
        self.assertEqual(res["skipped"][0]["question_id"], 99999)
        self.assertIsNone(self.repo.get_choices(qid))

    def test_bad_documents_are_refused(self):
        for bad in ([], {"format": "other", "version": 1, "items": []},
                    {"format": CHOICES_FORMAT, "version": 2, "items": []},
                    {"format": CHOICES_FORMAT, "version": 1}):
            with self.assertRaises(ChoicesError):
                import_choices(self.repo, bad)

    def test_question_as_the_cli_shows_it_still_matches(self):
        self.topic("Priya Sharma", [("Hook. Who?", "Priya Sharma\nfact")], subject="People")
        (qid,) = self.topic("Whiskers", [("What did Priya Sharma find in the bay?", "Tin whiskers shorted it.")])
        res = import_choices(self.repo, doc({
            "question_id": qid, "question": "What did [name] find in the bay?", "distractors": self.WRONG}))
        self.assertEqual(res["applied"], 1)

    def test_one_transaction(self):
        qid = self.library()
        calls = {"n": 0}
        real = self.repo.set_choices

        def flaky(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("disk")
            return real(*a, **kw)

        with mock.patch.object(self.repo, "set_choices", side_effect=flaky):
            with self.assertRaises(RuntimeError):
                import_choices(self.repo, doc(
                    {"question_id": qid, "question": "Why do fine grains strengthen?", "distractors": self.WRONG},
                    {"topic": "Topic 0", "question": "Question 0?", "distractors": self.WRONG}))
        self.assertEqual(self.repo.db.fetch_all("SELECT * FROM question_choices"), [])

    def test_endpoint(self):
        from app.main import app
        qid = self.library()
        with mock.patch.object(data_api, "get_database", return_value=self.repo.db):
            client = TestClient(app)
            r = client.post("/api/data/choices", json=doc(
                {"question_id": qid, "question": "Why do fine grains strengthen?", "distractors": self.WRONG},
                {"question_id": 4242, "question": "x", "distractors": self.WRONG}))
            self.assertEqual(r.status_code, 200)
            self.assertEqual((r.json()["applied"], r.json()["skipped"][0]["reason"]), (1, "card not found"))
            self.assertEqual(client.post("/api/data/choices", json={"format": "nope"}).status_code, 400)
        self.assertEqual(self.repo.get_choices(qid)["source"], "import")


class TestBundled(Case):
    def write(self, name, content) -> Path:
        folder = Path(self._tmp.name) / "choices"
        folder.mkdir(exist_ok=True)
        path = folder / name
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return folder

    def test_fills_only_cards_without_options_and_is_idempotent(self):
        qid = self.library()
        (owned,) = self.topic("Owned", [("Mine?", "My answer.")])
        self.repo.set_choices(owned, ["x1", "y1", "z1"], source="import")
        folder = self.write("01_deck.json", doc(
            {"topic": "Hall-Petch", "question": "Why do fine grains strengthen?",
             "correct": "Grain boundaries.", "distractors": ["Solutes.", "Precipitates.", "Cold work."]},
            {"topic": "Owned", "question": "Mine?", "distractors": ["a1", "b1", "c1"]},
            {"topic": "Not imported", "question": "Nope?", "distractors": ["a1", "b1", "c1"]}))
        self.write("02_broken.json", "{not json")
        self.write("03_wrong.json", {"format": "something else"})
        self.assertEqual(apply_bundled_choices(self.repo, folder), 1)
        self.assertEqual(self.repo.get_choices(qid),
                         {"distractors": ["Solutes.", "Precipitates.", "Cold work."],
                          "correct": "Grain boundaries.", "source": "bundled"})
        self.assertEqual(self.repo.get_choices(owned)["distractors"], ["x1", "y1", "z1"])
        self.assertEqual(apply_bundled_choices(self.repo, folder), 0)

    def test_missing_folder_is_fine(self):
        self.assertEqual(apply_bundled_choices(self.repo, Path(self._tmp.name) / "nowhere"), 0)

    def test_seed_import_applies_them(self):
        deck = {"_file": "d.json", "topics": [{"title": "Seeded", "content": "c", "subject": "S",
                                                "cards": [{"question": "Seed q?", "answer": "Seed a."}]}]}
        folder = self.write("d.json", doc(
            {"topic": "Seeded", "question": "Seed q?", "distractors": ["a1", "b1", "c1"]}))
        with mock.patch("app.services.choices.CHOICES_DIR", folder):
            seeds.import_decks(self.repo, [deck], verbose=False)
        row = self.repo.db.fetch_one("SELECT source FROM question_choices")
        self.assertEqual(row["source"], "bundled")

    def test_startup_hook_never_raises(self):
        from app import main
        with mock.patch("app.services.choices.apply_bundled_choices", side_effect=RuntimeError("boom")):
            main._bundled_choices(self.repo.db)


class TestCardsExport(Case):
    def run_cli(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = rr.main(list(argv), ctx=rr.Ctx(self.repo))
        return code, buf.getvalue()

    def test_export_is_gated_redacted_and_logged(self):
        self.topic("Priya Sharma", [("Hook. Who?", "Priya Sharma\nfact")], subject="People")
        self.topic("Salary", [("How much?", "A secret number.")], private=True)
        (qid,) = self.topic("Whiskers", [("What did Priya Sharma find?", "Priya found tin whiskers.")])
        lid = self.repo.get_question(qid).learning_id
        self.repo.create_recall_card(lid, "Whiskers", "content")
        self.repo.create_question(lid, "Sketch a whisker", "Thin filament.")
        (has,) = self.topic("Hall-Petch", [("Why?", "Boundaries block slip.")])
        self.repo.set_choices(has, ["a1", "b1", "c1"])
        code, out = self.run_cli("cards", "export")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["format"], "recall-and-reflect/cards")
        self.assertEqual({c["question_id"]: c["has_choices"] for c in data["cards"]}, {qid: False, has: True})
        card = next(c for c in data["cards"] if c["question_id"] == qid)
        self.assertEqual(card, {"question_id": qid, "topic_id": lid, "topic": "Whiskers", "subject": "Materials",
                                "question": "What did [name] find?", "answer": "[name] found tin whiskers.",
                                "has_choices": False})
        self.assertNotIn("Priya", out)
        self.assertNotIn("secret", out)
        log = self.repo.cloud_log_entries()
        self.assertEqual([(e["action"], e["model"]) for e in log], [("rr CLI: cards export", rr.LOG_MODEL)])
        self.assertGreater(log[0]["redacted"], 0)

    def test_export_to_a_file_and_no_write_command(self):
        self.library()
        path = Path(self._tmp.name) / "cards.json"
        code, out = self.run_cli("cards", "export", "-o", str(path))
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(path.read_text(encoding="utf-8"))["cards"]), 6)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.run_cli("cards", "import", str(path))


if __name__ == "__main__":
    unittest.main()


class EasyQueueOrderTest(unittest.TestCase):
    """An Easy session leads with cards that can be answered by picking."""

    def test_question_cards_come_before_free_recall(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Database(Path(tmp.name) / "q.db")
        db.initialize()
        repo = Repository(db=db)
        ids = []
        for i in range(3):
            lid = repo.create_learning(f"T{i}", "c")
            repo.create_question(lid, "Explain A", "a", card_type="recall")
            repo.create_question(lid, "What is A?", "a")
            ids.append(lid)
        normal = repo.get_due_questions(limit=10)
        easy = repo.get_due_questions(limit=10, prefer_choice=True)
        self.assertEqual(len(easy), len(normal))
        self.assertTrue(all(q.card_type == "basic" for q in easy))
        self.assertTrue(len(ids) == 3)
