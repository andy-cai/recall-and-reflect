"""tools/rr.py: the shell interface Claude Code uses. Privacy gates + logging.

Run: python -m unittest tests.test_rr_cli
"""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from app.db.database import Database
from app.db.repository import Repository

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import rr  # noqa: E402


class CliCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db = Database(Path(self._tmp.name) / "test.db")
        db.initialize()
        self.repo = Repository(db=db)
        self.public = self.repo.create_learning("Mohr's circle", "Ask Priya Sharma about it")
        self.person = self.repo.create_learning("Priya Sharma", "battery bay", subject="People")
        self.secret = self.repo.create_learning("Salary negotiation", "x", private=True)

    def tearDown(self):
        self._tmp.cleanup()

    def run_cli(self, *argv) -> tuple[int, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = rr.main(list(argv), ctx=rr.Ctx(self.repo))
        return code, buf.getvalue()

    def test_people_and_private_never_listed_and_names_redacted(self):
        code, out = self.run_cli("topics", "list")
        self.assertEqual(code, 0)
        self.assertIn("Mohr's circle", out)
        self.assertNotIn("Salary", out)
        self.assertNotIn("Priya", out)
        self.assertIn("2 People/Private topic(s) not shown", out)
        code, out = self.run_cli("topics", "show", str(self.person))
        self.assertEqual(code, 4)
        self.assertNotIn("battery bay", out)
        code, out = self.run_cli("topics", "show", str(self.public))
        self.assertIn("Ask [name] about it", out)

    def test_every_output_is_logged(self):
        self.run_cli("topics", "list")
        self.run_cli("map", "export")
        log = self.repo.cloud_log_entries()
        self.assertEqual({e["action"] for e in log}, {"rr CLI: topics list", "rr CLI: map export"})
        self.assertTrue(all(e["model"] == rr.LOG_MODEL for e in log))

    def test_apply_previews_unless_yes(self):
        f = Path(self._tmp.name) / "map.txt"
        f.write_text("Mechanics\n  Mohr's circle {topics:%d}\n" % self.public, encoding="utf-8")
        code, out = self.run_cli("map", "apply", str(f))
        self.assertIn("Preview only", out)
        self.assertEqual(self.repo.db.fetch_one("SELECT COUNT(*) n FROM map_nodes")["n"], 0)
        code, out = self.run_cli("map", "apply", str(f), "--yes")
        self.assertIn("Applied", out)
        self.assertEqual(self.repo.db.fetch_one("SELECT COUNT(*) n FROM map_links")["n"], 1)


class CardCase(CliCase):
    def setUp(self):
        super().setUp()
        self.card = self.repo.create_question(self.public, "Who explains it?", "Priya Sharma, with care")
        self.plain = self.repo.create_question(self.public, "What does it show?", "Stress on rotated planes")
        self.hidden = self.repo.create_question(self.secret, "Salary floor?", "secret-answer")
        self.person_card = self.repo.create_question(self.person, "Works on?", "battery bay")
        self.path = Path(self._tmp.name) / "cards.json"

    def listed(self) -> dict:
        _, out = self.run_cli("cards", "list", "--json")
        return {c["id"]: c for c in json.loads(out)}

    def apply(self, *flags, **data):
        self.path.write_text(json.dumps(data), encoding="utf-8")
        return self.run_cli("cards", "apply", str(self.path), *flags)

    def text(self, cid) -> tuple:
        q = self.repo.get_question(cid)
        return q.question, q.answer

    def test_list_hides_people_and_private_and_redacts(self):
        for args in (("cards", "list"), ("cards", "list", "--json")):
            code, out = self.run_cli(*args)
            self.assertEqual(code, 0)
            for leak in ("Salary", "secret-answer", "battery bay", "Priya"):
                self.assertNotIn(leak, out)
            self.assertIn("[name], with care", out)
        for topic in (self.secret, self.person):
            code, out = self.run_cli("cards", "list", "--topic", str(topic))
            self.assertEqual(code, 4)
            self.assertNotIn("Salary floor", out)
            self.assertNotIn("Works on", out)

    def test_list_and_preview_are_logged(self):
        self.run_cli("cards", "list")
        self.apply(adds=[{"topic": self.public, "question": "Q?", "answer": "A"}])
        actions = {e["action"] for e in self.repo.cloud_log_entries()}
        self.assertEqual(actions, {"rr CLI: cards list", "rr CLI: cards apply"})

    def test_preview_changes_nothing_then_yes_applies(self):
        rev = self.listed()[self.plain]["rev"]
        change = dict(edits=[{"id": self.plain, "rev": rev, "answer": "Stress vs plane angle", "why": "sharper"}],
                      adds=[{"topic": self.public, "question": "New?", "answer": "Yes"}])
        code, out = self.apply(**change)
        self.assertEqual(code, 0)
        self.assertIn("Preview only: 1 edit(s), 1 new card(s)", out)
        self.assertIn("why: sharper", out)
        self.assertEqual(self.text(self.plain)[1], "Stress on rotated planes")
        self.assertEqual(len(self.repo.get_questions_for_learning(self.public)), 2)
        code, out = self.apply("--yes", **change)
        self.assertIn("Applied", out)
        self.assertEqual(self.text(self.plain), ("What does it show?", "Stress vs plane angle"))
        self.assertEqual(len(self.repo.get_questions_for_learning(self.public)), 3)

    def test_edit_keeps_schedule(self):
        self.repo.db.execute(
            "UPDATE questions SET stability = 12.5, difficulty = 4.2, state = 2, lapses = 1, "
            "last_reviewed_at = '2026-01-01T00:00:00', next_review_at = '2026-02-01T00:00:00' WHERE id = ?",
            (self.plain,))
        cols = "stability, difficulty, state, lapses, last_reviewed_at, next_review_at, suspended, created_at"
        before = dict(self.repo.db.fetch_one(f"SELECT {cols} FROM questions WHERE id = ?", (self.plain,)))
        rev = self.listed()[self.plain]["rev"]
        self.apply("--yes", edits=[{"id": self.plain, "rev": rev, "answer": "Changed"}])
        after = dict(self.repo.db.fetch_one(f"SELECT {cols} FROM questions WHERE id = ?", (self.plain,)))
        self.assertEqual(before, after)

    def test_hidden_cards_and_topics_refused_like_missing_ones(self):
        code, out = self.apply("--yes", edits=[{"id": self.hidden, "rev": "x", "answer": "new"}])
        self.assertEqual(code, 2)
        self.assertIn(f"no card {self.hidden}", out)
        self.assertEqual(self.text(self.hidden)[1], "secret-answer")
        for topic in (self.secret, self.person, 99999):
            code, out = self.apply("--yes", adds=[{"topic": topic, "question": "Q?", "answer": "A"}])
            self.assertEqual(code, 2)
            self.assertIn(f"no topic {topic}", out)
        self.assertEqual(len(self.repo.get_questions_for_learning(self.secret)), 1)

    def test_redacted_text_round_trips_without_losing_the_name(self):
        c = self.listed()[self.card]
        code, out = self.apply("--yes", edits=[{"id": self.card, "rev": c["rev"], "answer": c["answer"],
                                                "question": "Who explains it, exactly?"}])
        self.assertEqual(code, 0)
        self.assertEqual(self.text(self.card), ("Who explains it, exactly?", "Priya Sharma, with care"))

    def test_new_text_with_placeholder_is_refused(self):
        c = self.listed()[self.card]
        code, out = self.apply("--yes", edits=[{"id": self.card, "rev": c["rev"], "answer": "[name], briefly"}])
        self.assertEqual(code, 2)
        self.assertEqual(self.text(self.card)[1], "Priya Sharma, with care")
        code, _ = self.apply("--yes", adds=[{"topic": self.public, "question": "Who?", "answer": "[name]"}])
        self.assertEqual(code, 2)

    def test_stale_edit_refused(self):
        rev = self.listed()[self.plain]["rev"]
        self.repo.update_question(self.plain, "What does it show?", "Owner edited this")
        code, out = self.apply("--yes", edits=[{"id": self.plain, "rev": rev, "answer": "Mine"}])
        self.assertEqual(code, 2)
        self.assertIn("changed since", out)
        self.assertEqual(self.text(self.plain)[1], "Owner edited this")

    def test_one_bad_change_applies_nothing(self):
        rev = self.listed()[self.plain]["rev"]
        code, out = self.apply("--yes", edits=[{"id": self.plain, "rev": rev, "answer": "Good"}],
                               adds=[{"topic": self.public, "question": "", "answer": "A"}])
        self.assertEqual(code, 2)
        self.assertEqual(self.text(self.plain)[1], "Stress on rotated planes")

    def test_cloze_edit_refused_and_duplicates_blocked(self):
        cloze = self.repo.create_question(self.public, "A {{...}} b", "x", card_type="cloze",
                                          cloze_source="A {{x}} b", cloze_index=1)
        rev = self.listed()[cloze]["rev"]
        code, out = self.apply("--yes", edits=[{"id": cloze, "rev": rev, "answer": "y"}])
        self.assertEqual(code, 2)
        self.assertIn("edit it in the app", out)
        code, out = self.apply("--yes", adds=[{"topic": self.public, "question": "What does it show?", "answer": "A"}])
        self.assertEqual(code, 2)
        self.assertIn("already has", out)

    def test_recall_card_is_editable(self):
        recall = self.repo.create_question(self.public, "Explain it", "Old reference", card_type="recall")
        rev = self.listed()[recall]["rev"]
        code, _ = self.apply("--yes", edits=[{"id": recall, "rev": rev, "answer": "New reference"}])
        self.assertEqual(code, 0)
        self.assertEqual(self.text(recall)[1], "New reference")

    def test_unsupported_sections_refused(self):
        code, out = self.apply("--yes", deletes=[self.plain])
        self.assertEqual(code, 2)
        self.assertEqual(len(self.repo.get_questions_for_learning(self.public)), 2)


class TopicEditCase(CliCase):
    def setUp(self):
        super().setUp()
        self.repo.set_key_ideas(self.public, ["Ask Priya Sharma", "Rotated planes"])
        self.repo.set_key_ideas(self.secret, ["hidden idea"])
        self.path = Path(self._tmp.name) / "topics.json"

    def exported(self) -> dict:
        _, out = self.run_cli("topics", "export")
        return {t["id"]: t for t in json.loads(out)}

    def apply(self, *flags, **data):
        self.path.write_text(json.dumps(data), encoding="utf-8")
        return self.run_cli("topics", "apply", str(self.path), *flags)

    def ideas(self, tid) -> list:
        return self.repo.get_key_ideas(tid)

    def test_export_hides_people_and_private_and_redacts(self):
        code, out = self.run_cli("topics", "export")
        self.assertEqual(code, 0)
        for leak in ("Salary", "hidden idea", "battery bay", "Priya"):
            self.assertNotIn(leak, out)
        self.assertIn("Ask [name]", out)
        for topic in (self.secret, self.person):
            code, out = self.run_cli("topics", "export", "--id", str(topic))
            self.assertEqual(code, 4)
            self.assertNotIn("hidden idea", out)

    def test_preview_changes_nothing_then_yes_applies(self):
        t = self.exported()[self.public]
        change = dict(edits=[{"id": self.public, "rev": t["rev"], "title": "Mohr circles", "why": "plural"}])
        code, out = self.apply(**change)
        self.assertEqual(code, 0)
        self.assertIn("Preview only: 1 topic(s)", out)
        self.assertIn("why: plural", out)
        self.assertEqual(self.repo.get_learning(self.public).title, "Mohr's circle")
        code, out = self.apply("--yes", **change)
        self.assertIn("Applied", out)
        self.assertEqual(self.repo.get_learning(self.public).title, "Mohr circles")

    def test_idea_edit_keeps_id_and_tallies_and_adds_at_end(self):
        before = self.ideas(self.public)[1]
        self.repo.db.execute("UPDATE key_ideas SET hits = 3, misses = 2, miss_streak = 1 WHERE id = ?", (before["id"],))
        t = self.exported()[self.public]
        code, _ = self.apply("--yes", edits=[{"id": self.public, "rev": t["rev"], "ideas": [
            {"id": before["id"], "idea": "Stress on rotated planes"}, {"idea": "A brand new idea"}]}])
        self.assertEqual(code, 0)
        ideas = self.ideas(self.public)
        self.assertEqual([i["idea"] for i in ideas], ["Ask Priya Sharma", "Stress on rotated planes", "A brand new idea"])
        self.assertEqual((ideas[1]["id"], ideas[1]["hits"], ideas[1]["misses"], ideas[1]["miss_streak"]),
                         (before["id"], 3, 2, 1))
        self.assertEqual(ideas[2]["position"], 2)

    def test_edit_touches_only_text(self):
        self.repo.set_notes(self.public, "my note")
        self.repo.create_question(self.public, "Q?", "A")
        t = self.exported()[self.public]
        self.apply("--yes", edits=[{"id": self.public, "rev": t["rev"], "content": "Replaced content"}])
        topic = self.repo.get_learning(self.public)
        self.assertEqual(topic.content, "Replaced content")
        self.assertEqual(topic.notes, "my note")
        self.assertFalse(topic.private)
        self.assertEqual(self.repo.get_questions_for_learning(self.public)[0].answer, "A")

    def test_redacted_text_round_trips_without_losing_the_name(self):
        t = self.exported()[self.public]
        first = t["ideas"][0]
        code, _ = self.apply("--yes", edits=[{"id": self.public, "rev": t["rev"], "content": t["content"],
                                              "title": "New title", "ideas": [first]}])
        self.assertEqual(code, 0)
        topic = self.repo.get_learning(self.public)
        self.assertEqual(topic.content, "Ask Priya Sharma about it")
        self.assertEqual(self.ideas(self.public)[0]["idea"], "Ask Priya Sharma")
        self.assertEqual(topic.title, "New title")

    def test_new_text_with_placeholder_is_refused(self):
        t = self.exported()[self.public]
        for edit in ({"content": "Ask [name] nicely"}, {"title": "[name]"},
                     {"ideas": [{"idea": "See [name]"}]},
                     {"ideas": [{"id": t["ideas"][0]["id"], "idea": "See [name] soon"}]}):
            code, out = self.apply("--yes", edits=[{"id": self.public, "rev": t["rev"], **edit}])
            self.assertEqual(code, 2, edit)
        self.assertEqual(self.repo.get_learning(self.public).content, "Ask Priya Sharma about it")

    def test_hidden_topics_refused_like_missing_ones(self):
        for topic in (self.secret, self.person, 99999):
            code, out = self.apply("--yes", edits=[{"id": topic, "rev": "x", "content": "new"}])
            self.assertEqual(code, 2)
            self.assertIn(f"no topic {topic}", out)
        self.assertEqual(self.repo.get_learning(self.secret).content, "x")

    def test_stale_edit_refused(self):
        t = self.exported()[self.public]
        self.repo.update_learning(self.public, "Mohr's circle", "Owner edited this")
        code, out = self.apply("--yes", edits=[{"id": self.public, "rev": t["rev"], "content": "Mine"}])
        self.assertEqual(code, 2)
        self.assertIn("changed since", out)
        self.assertEqual(self.repo.get_learning(self.public).content, "Owner edited this")

    def test_one_bad_edit_applies_nothing(self):
        other = self.repo.create_learning("Other", "Other text")
        topics = self.exported()
        code, _ = self.apply("--yes", edits=[
            {"id": other, "rev": topics[other]["rev"], "content": "Good"},
            {"id": self.public, "rev": topics[self.public]["rev"], "content": ""}])
        self.assertEqual(code, 2)
        self.assertEqual(self.repo.get_learning(other).content, "Other text")

    def test_only_text_fields_can_change(self):
        t = self.exported()[self.public]
        for field, value in (("private", True), ("subject", "People"), ("notes", "x"), ("is_active", 0)):
            code, out = self.apply("--yes", edits=[{"id": self.public, "rev": t["rev"], field: value}])
            self.assertEqual(code, 2, field)
        code, _ = self.apply("--yes", deletes=[self.public])
        self.assertEqual(code, 2)
        topic = self.repo.get_learning(self.public)
        self.assertFalse(topic.private)
        self.assertTrue(topic.is_active)

    def test_idea_from_another_topic_refused(self):
        foreign = self.ideas(self.secret)[0]["id"]
        t = self.exported()[self.public]
        code, out = self.apply("--yes", edits=[{"id": self.public, "rev": t["rev"],
                                                "ideas": [{"id": foreign, "idea": "stolen"}]}])
        self.assertEqual(code, 2)
        self.assertEqual(self.ideas(self.secret)[0]["idea"], "hidden idea")

    def test_export_and_preview_are_logged(self):
        t = self.exported()[self.public]
        self.apply(edits=[{"id": self.public, "rev": t["rev"], "title": "New"}])
        actions = {e["action"] for e in self.repo.cloud_log_entries()}
        self.assertEqual(actions, {"rr CLI: topics export", "rr CLI: topics apply"})


if __name__ == "__main__":
    unittest.main()
