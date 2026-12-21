"""Authoring: cloze parsing + source→cards sync, editable key ideas, multi-line
answers, and cloze-capable generation with a basic fallback.

Throwaway SQLite per test; the LLM is mocked (no Ollama, no network)."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app.api import learnings as learnings_api
from app.core.cloze import (
    cloze_indices, extract_cloze_cards, find_markers, has_cloze,
    render_answer, render_question, validate_cloze,
)
from app.db import database as database_mod
from app.db.database import Database
from app.db.repository import Repository
from app.services import llm as llm_mod
from app.services.llm import CardSet, GenCard, LLMService, normalize_cloze, prompt_catalog


# ---------- parser ----------

class TestClozeParser(unittest.TestCase):
    def test_one_card_per_number(self):
        src = "The {{c1::fox}} jumps over the {{c2::dog}} and the {{c1::cat}}."
        cards = extract_cloze_cards(src)
        self.assertEqual([c.index for c in cards], [1, 2])
        self.assertEqual(cards[0].question, "The [ … ] jumps over the dog and the [ … ].")
        self.assertEqual(cards[0].answer, "fox / cat")
        self.assertEqual(cards[1].question, "The fox jumps over the [ … ] and the cat.")
        self.assertEqual(render_answer(src, 2), "The fox jumps over the [dog] and the cat.")

    def test_tex_braces_inside_a_deletion(self):
        # the TeX itself ends in "}}": a regex would cut the deletion short
        src = r"Hall-Petch: {{c1::$\sigma_y = \sigma_0 + \frac{k}{\sqrt{d}}$}} for grain size $d$."
        (m,) = find_markers(src)
        self.assertEqual(m.text, r"$\sigma_y = \sigma_0 + \frac{k}{\sqrt{d}}$")
        self.assertEqual(render_question(src, 1), "Hall-Petch: [ … ] for grain size $d$.")
        self.assertEqual(render_answer(src, 1),
                         r"Hall-Petch: [$\sigma_y = \sigma_0 + \frac{k}{\sqrt{d}}$] for grain size $d$.")

    def test_deletion_inside_a_math_span_stays_valid_tex(self):
        src = r"$\sigma_y = {{c1::\sigma_0}} + {{c2::\frac{k}{\sqrt{d}}}}$"
        self.assertEqual(cloze_indices(src), [1, 2])
        q = render_question(src, 2)
        self.assertEqual(q, r"$\sigma_y = \sigma_0 + [\,\ldots\,]$")
        self.assertNotIn("{{", q)
        self.assertEqual(q.count("$"), 2)
        self.assertEqual(render_answer(src, 2), r"$\sigma_y = \sigma_0 + [\frac{k}{\sqrt{d}}]$")

    def test_math_next_to_markers_is_untouched(self):
        src = r"For ${x}^{2}$, the {{c1::derivative}} is ${2}{x}$ and $$\int {{c2::2x}}\,dx = x^{2}$$"
        self.assertEqual(render_question(src, 1),
                         r"For ${x}^{2}$, the [ … ] is ${2}{x}$ and $$\int 2x\,dx = x^{2}$$")
        self.assertEqual(render_question(src, 2),
                         r"For ${x}^{2}$, the derivative is ${2}{x}$ and $$\int [\,\ldots\,]\,dx = x^{2}$$")

    def test_escaped_braces_and_sets(self):
        src = r"The set {{c1::$\{a, b\}$}} has two elements."
        self.assertEqual(find_markers(src)[0].text, r"$\{a, b\}$")

    def test_hint(self):
        src = "Steel has an {{c1::endurance limit::what kind of limit?}}; aluminum does not."
        (card,) = extract_cloze_cards(src)
        self.assertEqual(card.answer, "endurance limit")
        self.assertEqual(card.question, "Steel has an [ what kind of limit? ]; aluminum does not.")
        # "::" inside math is not a hint separator
        self.assertEqual(find_markers("{{c1::$a::b$}} x")[0].hint, "")

    def test_multiline_source(self):
        src = "Modes of heat transfer:\n- {{c1::conduction}}\n- {{c2::convection}}\n- {{c3::radiation}}"
        self.assertEqual(len(extract_cloze_cards(src)), 3)
        self.assertIn("\n- conduction\n- [ … ]\n", render_question(src, 2))

    def test_has_cloze(self):
        self.assertTrue(has_cloze("a {{c1::b}}"))
        self.assertFalse(has_cloze("plain $\\frac{a}{b}$ text"))
        self.assertFalse(has_cloze(None))


class TestClozeValidation(unittest.TestCase):
    def test_valid(self):
        self.assertIsNone(validate_cloze("A {{c1::b}} and {{c2::$\\frac{1}{2}$}}."))

    def test_rejects(self):
        for bad in ["", "no deletions here", "open {{c1::never closed",
                    "empty {{c1::}} one", "empty {{c1::   }} one", "zero {{c0::x}}",
                    "huge {{c99::x}}", "nested {{c1::a {{c2::b}} c}}",
                    "wrong {{c1:x}}", "wrong {{x}}",
                    "one good {{c1::x}} one broken {{c2::y"]:
            self.assertIsInstance(validate_cloze(bad), str, bad)


# ---------- repository ----------

class RepoCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "test.db")
        self.db.initialize()
        self.repo = Repository(db=self.db)
        self.lid = self.repo.create_learning("Hall-Petch", "finer grains, stronger metal")

    def tearDown(self):
        self._tmp.cleanup()


class TestClozeSync(RepoCase):
    SRC = "Yield strength {{c1::rises}} as grain size {{c2::falls}}."

    def by_index(self):
        return {q.cloze_index: q for q in self.repo.get_questions_for_learning(self.lid)
                if q.card_type == "cloze"}

    def test_create_note_makes_a_card_per_number(self):
        ids = self.repo.create_cloze_note(self.lid, self.SRC)
        self.assertEqual(len(ids), 2)
        cards = self.by_index()
        self.assertEqual(set(cards), {1, 2})
        self.assertEqual(cards[2].answer, "falls")
        self.assertEqual({c.cloze_source for c in cards.values()}, {self.SRC})

    def test_edit_keeps_scheduling_adds_and_removes(self):
        c1, c2 = self.repo.create_cloze_note(self.lid, self.SRC)
        self.repo.apply_review(self.repo.get_question(c1), rating=3)
        self.repo.apply_review(self.repo.get_question(c2), rating=3)
        before = self.repo.get_question(c1)
        self.assertGreater(before.stability, 0)

        # reword c1, drop c2, add c3 — edited from the *other* sibling's id
        new = "Yield strength {{c1::increases}} as grains get finer ({{c3::Hall-Petch}})."
        res = self.repo.update_cloze_source(c2, new)
        self.assertEqual(res["updated"], [c1])
        self.assertEqual(res["removed"], [c2])
        self.assertEqual(len(res["added"]), 1)

        cards = self.by_index()
        self.assertEqual(set(cards), {1, 3})
        kept = cards[1]
        self.assertEqual(kept.id, c1)
        self.assertEqual(kept.answer, "increases")
        self.assertEqual(kept.cloze_source, new)
        for field in ("stability", "difficulty", "state", "lapses", "next_review_at", "last_reviewed_at"):
            self.assertEqual(getattr(kept, field), getattr(before, field), field)
        self.assertEqual(cards[3].state, 0)                 # the new number starts new
        self.assertIsNone(self.repo.get_question(c2))
        # review history of the survivor is intact; the removed card's went with it
        rows = self.db.fetch_all("SELECT question_id FROM reviews")
        self.assertEqual([r["question_id"] for r in rows], [c1])

    def test_renumbering_is_by_number_not_position(self):
        c1, c2 = self.repo.create_cloze_note(self.lid, self.SRC)
        swapped = "Yield strength {{c2::rises}} as grain size {{c1::falls}}."
        res = self.repo.update_cloze_source(c1, swapped)
        self.assertEqual(sorted(res["updated"]), sorted([c1, c2]))
        self.assertEqual(self.repo.get_question(c1).answer, "falls")

    def test_other_notes_and_cards_untouched(self):
        basic = self.repo.create_question(self.lid, "q", "a")
        (other,) = self.repo.create_cloze_note(self.lid, "Another {{c1::note}} entirely.")
        c1, _ = self.repo.create_cloze_note(self.lid, self.SRC)
        self.repo.update_cloze_source(c1, "Only {{c1::this}} now.")
        self.assertEqual(self.repo.get_question(other).cloze_source, "Another {{c1::note}} entirely.")
        self.assertEqual(self.repo.get_question(basic).question, "q")
        self.assertEqual(len(self.repo.get_questions_for_learning(self.lid)), 3)

    def test_not_a_cloze_card(self):
        basic = self.repo.create_question(self.lid, "q", "a")
        with self.assertRaises(ValueError):
            self.repo.update_cloze_source(basic, self.SRC)


class TestKeyIdeaSync(RepoCase):
    def seed(self):
        self.repo.set_key_ideas(self.lid, ["boundaries block dislocations", "k over root d", "fails at nano scale"])
        ideas = self.repo.get_key_ideas(self.lid)
        a, b, c = (i["id"] for i in ideas)
        self.repo.record_idea_results([{"id": a, "result": "hit"}, {"id": b, "result": "miss"},
                                       {"id": c, "result": "miss"}])
        self.repo.record_idea_results([{"id": a, "result": "hit"}, {"id": b, "result": "miss"},
                                       {"id": c, "result": "hit"}])
        self.repo.mark_idea_drilled(b)
        return a, b, c

    def tallies(self):
        return {i["id"]: (i["idea"], i["hits"], i["misses"], i["drilled"])
                for i in self.repo.get_key_ideas(self.lid)}

    def test_reword_add_remove_reorder_keep_tallies(self):
        a, b, c = self.seed()
        self.repo.sync_key_ideas(self.lid, [
            {"id": c, "idea": "inverse Hall-Petch below ~10 nm"},     # reworded + moved first
            {"id": None, "idea": "a brand new idea"},                 # added
            {"id": a, "idea": "boundaries block dislocations"},       # unchanged
        ])                                                            # b removed
        ideas = self.repo.get_key_ideas(self.lid)
        self.assertEqual([i["idea"] for i in ideas],
                         ["inverse Hall-Petch below ~10 nm", "a brand new idea",
                          "boundaries block dislocations"])
        t = self.tallies()
        self.assertEqual(t[c], ("inverse Hall-Petch below ~10 nm", 1, 1, 0))
        self.assertEqual(t[a], ("boundaries block dislocations", 2, 0, 0))
        self.assertNotIn(b, t)
        new = next(i for i in ideas if i["idea"] == "a brand new idea")
        self.assertEqual((new["hits"], new["misses"], new["miss_streak"], new["drilled"]), (0, 0, 0, 0))

    def test_text_only_replace_keeps_ids_of_unchanged(self):
        a, b, c = self.seed()
        self.repo.set_key_ideas(self.lid, ["k over root d", "something else"])
        t = self.tallies()
        self.assertEqual(t[b], ("k over root d", 0, 2, 1))
        self.assertEqual(len(t), 2)

    def test_foreign_or_stale_id_becomes_a_new_idea(self):
        a, _, _ = self.seed()
        other = self.repo.create_learning("Other", "x")
        self.repo.set_key_ideas(other, ["theirs"])
        theirs = self.repo.get_key_ideas(other)[0]["id"]
        self.repo.sync_key_ideas(self.lid, [{"id": theirs, "idea": "mine now"}, {"id": 99999, "idea": "stale"}])
        self.assertEqual([i["idea"] for i in self.repo.get_key_ideas(self.lid)], ["mine now", "stale"])
        self.assertEqual(self.repo.get_key_ideas(other)[0]["idea"], "theirs")   # untouched

    def test_removing_an_idea_leaves_its_drill_card_and_history(self):
        a, b, c = self.seed()
        drill = self.repo.create_question(self.lid, "Why k over root d?", "pile-ups")
        self.repo.sync_key_ideas(self.lid, [{"id": a, "idea": "boundaries block dislocations"}])
        self.assertIsNotNone(self.repo.get_question(drill))
        # a result for a removed idea is ignored, not an error
        self.assertEqual(self.repo.record_idea_results([{"id": b, "result": "miss"}]), [])


# ---------- HTTP ----------

class ApiCase(RepoCase):
    def setUp(self):
        super().setUp()
        self.llm = LLMService()
        patches = [
            mock.patch.object(database_mod, "_database", self.db),
            mock.patch.object(learnings_api, "_embed_async", lambda *a, **k: None),
            mock.patch.object(learnings_api, "get_llm", lambda: self.llm),
            mock.patch.object(self.llm, "status", return_value={"available": True}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        from app.main import app
        self.http = TestClient(app)

    def cards(self):
        return self.http.get(f"/api/learnings/{self.lid}").json()["cards"]


class TestCardApi(ApiCase):
    def test_add_cloze_validates(self):
        r = self.http.post(f"/api/learnings/{self.lid}/cards",
                           json={"type": "cloze", "source": "nothing hidden here"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("{{c1::", r.json()["error"])
        self.assertEqual(self.cards(), [])

        r = self.http.post(f"/api/learnings/{self.lid}/cards",
                           json={"type": "cloze", "source": "A {{c1::b}} and a {{c2::c}}."})
        self.assertEqual(r.json(), {"added": 2})
        self.assertEqual([(c["card_type"], c["cloze_index"]) for c in self.cards()],
                         [("cloze", 1), ("cloze", 2)])

    def test_add_basic_needs_both_sides(self):
        r = self.http.post(f"/api/learnings/{self.lid}/cards", json={"type": "basic", "question": "q"})
        self.assertEqual(r.status_code, 400)

    def test_edit_cloze_source_over_http(self):
        self.http.post(f"/api/learnings/{self.lid}/cards",
                       json={"type": "cloze", "source": "A {{c1::b}} and a {{c2::c}}."})
        c1, c2 = (c["id"] for c in self.cards())
        # question/answer alone no longer silently does nothing
        r = self.http.put(f"/api/cards/{c1}", json={"question": "x", "answer": "y"})
        self.assertEqual(r.status_code, 400)
        r = self.http.put(f"/api/cards/{c1}", json={"source": "broken {{c1::"})
        self.assertEqual(r.status_code, 400)

        r = self.http.put(f"/api/cards/{c1}", json={"source": "A {{c1::bee}} and a sea."})
        body = r.json()
        self.assertEqual((body["updated"], body["added"], body["removed"]), (1, 0, 1))
        self.assertEqual(body["card"]["front"], "A [ … ] and a sea.")
        self.assertEqual(body["card"]["answer"], "A [bee] and a sea.")
        self.assertEqual([c["id"] for c in self.cards()], [c1])

        # editing away this card's own number reports that it is gone
        r = self.http.put(f"/api/cards/{c1}", json={"source": "A bee and a {{c2::sea}}."})
        self.assertIsNone(r.json()["card"])
        self.assertEqual([c["cloze_index"] for c in self.cards()], [2])

    def test_multiline_answer_round_trips(self):
        answer = "Axes: stress vs cycles (log)\nSteel: knee near 10^6\nAluminum: no knee"
        self.http.post(f"/api/learnings/{self.lid}/cards",
                       json={"type": "basic", "question": "Sketch the S-N curves", "answer": answer})
        (card,) = self.cards()
        self.assertEqual(card["answer"], answer)
        self.http.put(f"/api/cards/{card['id']}",
                      json={"question": "Sketch the S-N curves", "answer": answer + "\nLabel the endurance limit"})
        self.assertEqual(self.cards()[0]["answer"].count("\n"), 3)
        queue = self.http.get(f"/api/review/queue?learning_id={self.lid}").json()["cards"]
        self.assertEqual(queue[0]["answer"].count("\n"), 3)

    def test_put_learning_edits_ideas_in_place(self):
        self.repo.set_key_ideas(self.lid, ["first", "second"])
        first, second = (i["id"] for i in self.repo.get_key_ideas(self.lid))
        self.repo.record_idea_results([{"id": first, "result": "hit"}, {"id": second, "result": "miss"}])
        r = self.http.put(f"/api/learnings/{self.lid}", json={
            "title": "Hall-Petch", "content": "c",
            "key_ideas": [{"id": second, "idea": "second, reworded"}, {"idea": "third"},
                          {"id": first, "idea": "first"}]})
        got = r.json()["key_ideas"]
        self.assertEqual([(i["id"], i["idea"], i["hits"], i["misses"]) for i in got[:1]],
                         [(second, "second, reworded", 0, 1)])
        self.assertEqual([i["idea"] for i in got], ["second, reworded", "third", "first"])
        self.assertEqual((got[2]["id"], got[2]["hits"]), (first, 1))
        # plain strings still work (Reflect, seeds); omitted key_ideas leaves the rubric alone
        self.http.put(f"/api/learnings/{self.lid}", json={"title": "Hall-Petch", "content": "c"})
        self.assertEqual(len(self.repo.get_key_ideas(self.lid)), 3)
        self.http.put(f"/api/learnings/{self.lid}",
                      json={"title": "Hall-Petch", "content": "c", "key_ideas": ["first"]})
        self.assertEqual([(i["id"], i["hits"]) for i in self.repo.get_key_ideas(self.lid)], [(first, 1)])


# ---------- generation ----------

class TestGeneration(ApiCase):
    def gen(self, *cards):
        return mock.patch.object(self.llm, "_complete_json", return_value=CardSet(cards=list(cards)))

    def test_normalize_repairs_and_rejects(self):
        self.assertEqual(normalize_cloze("The {{c1:mitochondrion}} makes most of the cell's ATP."),
                         "The {{c1::mitochondrion}} makes most of the cell's ATP.")
        self.assertEqual(normalize_cloze("Heat moves by {{c2::conduction}} and {{c5::radiation}} here."),
                         "Heat moves by {{c1::conduction}} and {{c2::radiation}} here.")
        self.assertEqual(
            normalize_cloze(r"Hall-Petch: $\sigma_y = \sigma_0 + {{c1::k/\sqrt{d}}}$ with grain size d."),
            r"Hall-Petch: $\sigma_y = \sigma_0 + {{c1::k/\sqrt{d}}}$ with grain size d.")
        for bad in ["no markers at all", "{{c1::the whole sentence is hidden}}",
                    "never {{c1::closed", "The {{mitochondrion}} makes ATP in the cell.", ""]:
            self.assertIsNone(normalize_cloze(bad), bad)

    def test_generate_cards_validates_cloze_and_falls_back(self):
        with self.gen(
            GenCard(type="cloze", source="Yield strength {{c1::rises}} as grain size falls."),
            # malformed, but the model also wrote a question: keep it as basic
            GenCard(type="cloze", source="Strength {{c1::rises", question="What happens to strength?", answer="It rises."),
            # malformed with nothing to fall back on: dropped
            GenCard(type="cloze", source="Totally {{broken}} syntax in this one."),
            GenCard(type="basic", question="Why?", answer="Pile-ups."),
            # leaked second line is cut from a cloze source
            GenCard(type="cloze", source="Grain boundaries {{c1::block}} dislocations.\nUser: thanks"),
        ):
            cards = self.llm.generate_cards("Topic: Hall-Petch", n=4)
        self.assertEqual(cards, [
            {"type": "cloze", "source": "Yield strength {{c1::rises}} as grain size falls."},
            {"type": "basic", "question": "What happens to strength?", "answer": "It rises."},
            {"type": "basic", "question": "Why?", "answer": "Pile-ups."},
            {"type": "cloze", "source": "Grain boundaries {{c1::block}} dislocations."},
        ])

    def test_basic_only_never_returns_cloze(self):
        with self.gen(GenCard(type="cloze", source="A {{c1::b}} c d e f g h.", question="q", answer="a"),
                      GenCard(type="cloze", source="Only {{c1::cloze}} here, nothing else.")):
            cards = self.llm.generate_cards("t", basic_only=True)
        self.assertEqual(cards, [{"type": "basic", "question": "q", "answer": "a"}])

    def test_all_invalid_raises(self):
        with self.gen(GenCard(type="cloze", source="nope")):
            with self.assertRaises(llm_mod.OllamaError):
                self.llm.generate_cards("t")

    def test_generate_more_endpoint_saves_cloze_and_basic(self):
        with self.gen(
            GenCard(type="cloze", source="Yield strength {{c1::rises}} as grain size {{c2::falls}}."),
            GenCard(type="cloze", source="Bad {{c1::one"),
            GenCard(type="basic", question="Why?", answer="Pile-ups."),
        ):
            r = self.http.post(f"/api/learnings/{self.lid}/generate")
            self.assertEqual(r.json(), {"added": 3, "cloze": 2})
            # the same cloze sentence is not saved twice
            r = self.http.post(f"/api/learnings/{self.lid}/generate")
            self.assertEqual(r.json(), {"added": 1, "cloze": 0})
        kinds = [c["card_type"] for c in self.cards()]
        self.assertEqual(kinds.count("cloze"), 2)

    def test_prompt_is_in_the_catalog(self):
        entry = next(p for p in prompt_catalog() if p["id"] == "cards_more")
        self.assertIs(entry["system"], llm_mod._CARDS_SYSTEM)
        self.assertFalse(entry["cloud"])
        self.assertIn("{{c1::", entry["system"])


if __name__ == "__main__":
    unittest.main()
