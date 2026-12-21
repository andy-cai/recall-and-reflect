"""Export, restore and file backups: the JSON export is a real backup (it
restores ids, scheduling state and review history), restore refuses to
overwrite a library unless told to, the CSV lists every card, and file
backups rotate. Scratch databases only."""

import csv
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app.api import data as data_api
from app.db import backup
from app.db.database import Database
from app.db.knowledge_map import MapStore
from app.db.repository import Repository


def _fresh(folder: str, name: str = "test.db") -> Repository:
    db = Database(Path(folder) / name)
    db.initialize()
    return Repository(db=db)


def _dump(repo: Repository) -> dict:
    """Every exported table, row for row, for before/after comparison."""
    doc = backup.export_all(repo.db)
    return {name: sorted(json.dumps(r, sort_keys=True) for r in rows)
            for name, rows in doc["tables"].items()}


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = _fresh(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _populate(self, repo: Repository) -> dict:
        topic = repo.create_learning("Bolted joints", "Members are the stiffer spring.",
                                     reflection="Q: why?", subject="Machine Design",
                                     tags=["fatigue", "joints"], conversation='[{"role":"user"}]')
        repo.set_key_ideas(topic, ["Bolt sees C·P", "Separation hands it everything"])
        recall = repo.create_recall_card(topic, "Bolted joints", "Members are the stiffer spring.")
        detail = repo.create_question(topic, "What is C?", "kb/(kb+km), with “quotes”, commas\nand a newline")
        repo.apply_review(repo.get_question(recall), 3, recall_text="springs in parallel",
                          confidence=2, ai_verdict="correct", elapsed_ms=4200)
        repo.apply_review(repo.get_question(detail), 1, bury_siblings=False)
        person = repo.create_learning("Priya Sharma", "battery bay", subject="People")
        repo.create_question(person, "Battery bay. Who?", "Priya Sharma")
        secret = repo.create_learning("Salary notes", "numbers", private=True)
        store = MapStore(repo.db)
        area = store.add_node("Machine Design")
        item = store.add_node("Joints", parent_id=area)
        store.link(item, topic)
        repo.set_setting("daily_target", 33)
        repo.set_setting("gen_style", "Terse.")
        repo.log_cloud("card rewrite", "gemini-3.5-flash", 120, 1, ok=True)
        return {"topic": topic, "recall": recall, "detail": detail,
                "person": person, "secret": secret, "item": item}


class TestExportRestore(Case):
    def test_round_trip_into_an_empty_database(self):
        ids = self._populate(self.repo)
        doc = json.loads(json.dumps(backup.export_all(self.repo.db)))   # as it travels: via JSON
        self.assertEqual(doc["format"], backup.EXPORT_FORMAT)
        self.assertEqual(doc["version"], backup.EXPORT_VERSION)
        self.assertEqual(doc["counts"], {"topics": 3, "cards": 3, "reviews": 2})

        other = _fresh(self._tmp.name, "restored.db")
        result = backup.restore_all(other.db, doc)
        self.assertEqual((result["topics"], result["cards"], result["reviews"]), (3, 3, 2))
        self.assertEqual(_dump(other), _dump(self.repo))

        # and it behaves like the original, not just compares equal
        topic = other.get_learning(ids["topic"])
        self.assertEqual((topic.title, topic.subject, topic.tags),
                         ("Bolted joints", "Machine Design", ["fatigue", "joints"]))
        self.assertEqual([i["idea"] for i in other.get_key_ideas(ids["topic"])],
                         ["Bolt sees C·P", "Separation hands it everything"])
        before, after = self.repo.get_question(ids["recall"]), other.get_question(ids["recall"])
        self.assertEqual((after.stability, after.difficulty, after.state, after.next_review_at),
                         (before.stability, before.difficulty, before.state, before.next_review_at))
        self.assertTrue(other.get_learning(ids["secret"]).private)
        self.assertEqual(other.people_names(), ["Priya Sharma"])
        self.assertEqual(MapStore(other.db).subtree_learning_ids(ids["item"]), [ids["topic"]])
        self.assertEqual(other.get_daily_target(), 33)
        # new rows continue after the restored ids instead of colliding with them
        self.assertGreater(other.create_learning("New", "x"), max(ids["topic"], ids["secret"]))

    def test_export_includes_people_and_private_topics(self):
        self._populate(self.repo)
        titles = {r["title"] for r in backup.export_all(self.repo.db)["tables"]["learnings"]}
        self.assertEqual(titles, {"Bolted joints", "Priya Sharma", "Salary notes"})

    def test_secrets_and_the_cloud_switch_never_travel(self):
        self._populate(self.repo)
        self.repo.set_setting("cloud_enabled", "1")
        self.repo.set_setting("some_api_key", "sk-123")
        self.repo.set_setting("sync_token", "t0k")
        doc = backup.export_all(self.repo.db)
        keys = {r["key"] for r in doc["tables"]["settings"]}
        self.assertEqual(keys, {"daily_target", "gen_style"})
        self.assertNotIn("sk-123", json.dumps(doc))

        # a hand-edited document can't switch cloud assist on either
        doc["tables"]["settings"].append({"key": "cloud_enabled", "value": "1"})
        other = _fresh(self._tmp.name, "restored.db")
        backup.restore_all(other.db, doc)
        self.assertIsNone(other.get_setting("cloud_enabled"))

    def test_refuses_a_database_that_already_has_topics(self):
        self._populate(self.repo)
        doc = backup.export_all(self.repo.db)
        other = _fresh(self._tmp.name, "other.db")
        kept = other.create_learning("Mine", "keep me")
        with self.assertRaises(backup.RestoreError) as ctx:
            backup.restore_all(other.db, doc)
        self.assertTrue(ctx.exception.occupied)
        self.assertEqual(other.get_learning(kept).title, "Mine")
        self.assertEqual(other.total_counts()["learnings"], 1)

    def test_replace_swaps_everything(self):
        self._populate(self.repo)
        doc = backup.export_all(self.repo.db)
        other = _fresh(self._tmp.name, "other.db")
        gone = other.create_learning("Old topic", "x", tags=["old"])
        other.create_question(gone, "q", "a")
        MapStore(other.db).add_node("Old area")
        other.set_setting("theme", "light")            # not in the document: kept
        other.log_cloud("key ideas", "gemini-3.5-flash", 5, 0, ok=True)
        backup.restore_all(other.db, doc, replace=True)
        titles = {r["title"] for r in other.db.fetch_all("SELECT title FROM learnings")}
        self.assertEqual(titles, {"Bolted joints", "Priya Sharma", "Salary notes"})
        self.assertEqual({t["name"] for t in other.all_tags()}, {"fatigue", "joints"})
        self.assertEqual([r["text"] for r in other.db.fetch_all("SELECT text FROM map_nodes ORDER BY id")],
                         ["Machine Design", "Joints"])
        self.assertEqual(other.get_setting("theme"), "light")
        # this machine's audit trail is not rewritten by a restore
        self.assertEqual([e["action"] for e in other.cloud_log_entries()], ["key ideas"])

    def test_a_bad_document_changes_nothing(self):
        self._populate(self.repo)
        good = backup.export_all(self.repo.db)
        before = _dump(self.repo)
        for bad in (None, [], {"format": "something else"},
                    {**good, "version": backup.EXPORT_VERSION + 1},
                    {**good, "tables": {"questions": []}},
                    {**good, "tables": {**good["tables"], "questions": "nope"}},
                    # a card pointing at a topic that isn't there: caught at commit
                    {**good, "tables": {**good["tables"], "learnings": []}}):
            with self.assertRaises(backup.RestoreError):
                backup.restore_all(self.repo.db, bad, replace=True)
            self.assertEqual(_dump(self.repo), before)

    def test_unknown_tables_and_columns_are_ignored(self):
        self._populate(self.repo)
        doc = backup.export_all(self.repo.db)
        doc["tables"]["sqlite_master"] = [{"name": "x"}]
        doc["tables"]["no_such_table"] = [{"a": 1}]
        doc["tables"]["learnings"][0]['from_the_future"; DROP TABLE reviews; --'] = 1
        other = _fresh(self._tmp.name, "other.db")
        backup.restore_all(other.db, doc)
        self.assertEqual(other.total_counts(), {"learnings": 3, "cards": 3, "reviews": 2})


class TestCsv(Case):
    def test_one_row_per_card(self):
        ids = self._populate(self.repo)
        rows = list(csv.DictReader(io.StringIO(backup.cards_csv(self.repo.db))))
        self.assertEqual(list(rows[0].keys()), backup.CSV_COLUMNS)
        self.assertEqual(len(rows), 3)
        by_id = {int(r["card_id"]): r for r in rows}
        detail = by_id[ids["detail"]]
        self.assertEqual((detail["topic"], detail["subject"], detail["tags"]),
                         ("Bolted joints", "Machine Design", "fatigue, joints"))
        self.assertEqual(detail["answer"], "kb/(kb+km), with “quotes”, commas\nand a newline")
        self.assertEqual((detail["type"], detail["lapses"], detail["reviews"]), ("basic", "0", "1"))
        recall = by_id[ids["recall"]]
        self.assertEqual(recall["type"], "recall")
        self.assertTrue(recall["due"] and float(recall["stability"]) > 0)
        self.assertEqual(sorted(r["private"] for r in rows), ["0", "0", "1"])

    def test_empty_library_is_just_the_header(self):
        self.assertEqual(backup.cards_csv(self.repo.db).strip(), ",".join(backup.CSV_COLUMNS))


class TestFileBackups(Case):
    def test_backup_is_a_readable_copy_next_to_the_database(self):
        self._populate(self.repo)
        path = backup.backup_database(self.repo.db)
        self.assertEqual(path.parent, Path(self._tmp.name) / "backups")
        copy = Repository(db=Database(path))
        self.assertEqual(copy.total_counts(), self.repo.total_counts())
        self.assertEqual(list(path.parent.glob("*.part")), [])

    def test_rotation_keeps_the_newest(self):
        start = datetime(2026, 12, 1, 8, 0, 0)
        for day in range(6):
            backup.backup_database(self.repo.db, keep=3, now=start + timedelta(days=day))
        names = [p.name for p in backup.list_backups(self.repo.db)]
        self.assertEqual(names, ["recall-20261206-080000.db", "recall-20261205-080000.db",
                                 "recall-20261204-080000.db"])

    def test_pruning_leaves_other_files_alone(self):
        folder = backup.backup_dir(self.repo.db)
        folder.mkdir()
        (folder / "notes.txt").write_text("mine")
        (folder / "recall-manual-copy.db").write_text("mine")
        for day in range(3):
            backup.backup_database(self.repo.db, keep=1, now=datetime(2026, 12, 1 + day))
        self.assertEqual(sorted(p.name for p in folder.iterdir()),
                         ["notes.txt", "recall-20261203-000000.db", "recall-manual-copy.db"])

    def test_automatic_backup_runs_once_a_day(self):
        self._populate(self.repo)
        morning = datetime(2026, 12, 21, 8, 0, 0)
        self.assertIsNotNone(backup.backup_if_due(self.repo.db, now=morning))
        self.assertIsNone(backup.backup_if_due(self.repo.db, now=morning + timedelta(hours=6)))
        self.assertIsNotNone(backup.backup_if_due(self.repo.db, now=morning + timedelta(days=1)))
        self.assertEqual(len(backup.list_backups(self.repo.db)), 2)

    def test_no_automatic_backup_of_an_empty_library(self):
        self.assertIsNone(backup.backup_if_due(self.repo.db))
        self.assertEqual(backup.list_backups(self.repo.db), [])

    def test_status_reports_the_latest(self):
        self.assertIsNone(backup.backup_status(self.repo.db)["last_at"])
        backup.backup_database(self.repo.db, now=datetime(2026, 12, 20, 9, 30, 0))
        backup.backup_database(self.repo.db, now=datetime(2026, 12, 21, 7, 5, 9))
        st = backup.backup_status(self.repo.db)
        self.assertEqual((st["last_at"], st["count"], st["keep"]),
                         ("2026-12-21T07:05:09", 2, backup.BACKUP_KEEP))


class TestDataApi(Case):
    def setUp(self):
        super().setUp()
        from app.main import app
        self._patches = [
            mock.patch.object(data_api, "get_database", return_value=self.repo.db),
            mock.patch.object(data_api, "_reload_settings"),
        ]
        for p in self._patches:
            p.start()
        self.client = TestClient(app)   # no lifespan: the real database is never opened

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        super().tearDown()

    def test_downloads(self):
        self._populate(self.repo)
        resp = self.client.get("/api/data/export")
        self.assertEqual(resp.status_code, 200)
        self.assertRegex(resp.headers["content-disposition"],
                         r'^attachment; filename="recall-and-reflect-\d{4}-\d\d-\d\d\.json"$')
        self.assertEqual(resp.json()["counts"]["topics"], 3)
        resp = self.client.get("/api/data/export.csv")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.headers["content-type"].startswith("text/csv"))
        self.assertIn(".csv", resp.headers["content-disposition"])
        self.assertEqual(len(list(csv.DictReader(io.StringIO(resp.text.lstrip("\ufeff"))))), 3)

    def test_backup_now_and_status(self):
        self.assertIsNone(self.client.get("/api/data/status").json()["last_at"])
        body = self.client.post("/api/data/backup").json()
        self.assertRegex(body["file"], r"^recall-\d{8}-\d{6}\.db$")
        self.assertEqual(body["count"], 1)
        self.assertIsNotNone(self.client.get("/api/data/status").json()["last_at"])

    def test_restore_asks_before_replacing_and_backs_up_first(self):
        self._populate(self.repo)
        doc = self.client.get("/api/data/export").json()
        extra = self.repo.create_learning("Added after the export", "x")

        resp = self.client.post("/api/data/restore", json=doc)
        self.assertEqual(resp.status_code, 409)
        self.assertTrue(resp.json()["occupied"])
        self.assertIsNotNone(self.repo.get_learning(extra))
        self.assertEqual(backup.list_backups(self.repo.db), [])

        resp = self.client.post("/api/data/restore?replace=1", json=doc)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["topics"], 3)
        self.assertIsNone(self.repo.get_learning(extra))
        saved = backup.list_backups(self.repo.db)
        self.assertEqual(len(saved), 1)   # the pre-restore copy still has the extra topic
        self.assertEqual(Repository(db=Database(saved[0])).total_counts()["learnings"], 4)

    def test_restore_rejects_other_json(self):
        for body in ({"hello": "world"}, [1, 2], "text"):
            resp = self.client.post("/api/data/restore", json=body)
            self.assertEqual(resp.status_code, 400, body)


class TestNotExposedToTheCloudTool(unittest.TestCase):
    def test_rr_cli_cannot_export_or_restore(self):
        """tools/rr.py feeds a cloud model; the full export includes People
        and Private topics, so the tool must not reach it."""
        source = (Path(__file__).resolve().parent.parent / "tools" / "rr.py").read_text(encoding="utf-8")
        for needle in ("app.db.backup", "export_all", "restore_all", "cards_csv", "api/data"):
            self.assertNotIn(needle, source)


if __name__ == "__main__":
    unittest.main()
