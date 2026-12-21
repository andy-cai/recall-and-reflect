"""The server-side wall in front of every cloud path.

README › Privacy promises that People and private topics are refused on the
server, that nothing goes out while cloud assist is off, and that everything
that does go out is redacted and logged. These tests pin each of those for
Reflect's capture endpoints (which have no saved topic to look up, so the
request carries the subject / private intent), and check that no other code
path can reach Gemini. No network: the HTTP client is a fake.
"""

import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app.api import capture
from app.db.database import Database
from app.db.repository import Repository
from app.services.cloud import CloudAssist, redact_people

APP_DIR = Path(__file__).resolve().parent.parent / "app"


class _Resp:
    status_code = 200

    def __init__(self, text):
        self._text = text

    def json(self):
        return {"candidates": [{"content": {"parts": [{"text": self._text}]}}]}


class _Gemini:
    """Fake httpx.Client that records what would have left the machine."""
    sent: list = []

    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, **kw):
        _Gemini.sent.append(("GET", url, None))
        resp = _Resp("")
        resp.json = lambda: {"models": []}
        return resp

    def post(self, url, json=None, **kw):
        _Gemini.sent.append(("POST", url, json))
        if "responseMimeType" in (json or {}).get("generationConfig", {}):
            schema = json["systemInstruction"]["parts"][0]["text"]
            return _Resp('{"ideas": ["cloud idea"]}' if '"ideas"' in schema
                         else '{"cards": [{"question": "cloud q", "answer": "cloud a"}]}')
        return _Resp("cloud question?")


class _LocalLLM:
    gen_style = "Terse."

    def status(self):
        return {"available": True}

    def capture_followup_stream(self, history):
        yield "local question?"

    def generate_cards(self, transcript, n=4, basic_only=False):
        return [{"type": "basic", "question": "local q", "answer": "local a"}]

    def extract_key_ideas(self, transcript):
        return ["local idea"]


TEXT = "The clamped members are a stiffer spring than the bolt."
CALLS = [   # (path, body) for each capture endpoint that can route to Gemini
    ("/api/capture/followup", {"messages": [{"role": "user", "content": TEXT}]}),
    ("/api/capture/cards", {"transcript": TEXT}),
    ("/api/capture/ideas", {"transcript": TEXT}),
]


class GateCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db = Database(Path(self._tmp.name) / "test.db")
        db.initialize()
        self.repo = Repository(db=db)
        self.cloud = CloudAssist()
        self.cloud.set_enabled(True)
        _Gemini.sent = []
        from app.main import app
        from app.db import repository as repository_mod
        self._patches = [
            mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}),
            mock.patch("httpx.Client", _Gemini),
            mock.patch.object(capture, "get_cloud", return_value=self.cloud),
            mock.patch.object(capture, "get_llm", return_value=_LocalLLM()),
            # cloud.py's redaction list and audit log use the default repository
            mock.patch.object(repository_mod, "get_database", return_value=db),
        ]
        for p in self._patches:
            p.start()
        self.client = TestClient(app)   # no lifespan: the real database is never opened

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def posts(self):
        return [s for s in _Gemini.sent if s[0] == "POST"]

    @staticmethod
    def source(resp):
        return resp.headers.get("x-rr-source") or resp.json().get("source")


class TestCaptureGate(GateCase):
    def test_people_subject_is_refused_with_403(self):
        for path, body in CALLS:
            for subject in ("People", " people ", "PEOPLE"):
                resp = self.client.post(path, json={**body, "use_cloud": True, "subject": subject})
                self.assertEqual(resp.status_code, 403, (path, subject))
                self.assertIn("never leave", resp.json()["error"])
        self.assertEqual(_Gemini.sent, [])
        self.assertEqual(self.repo.cloud_log_entries(), [])

    def test_private_intent_is_refused_with_403(self):
        for path, body in CALLS:
            resp = self.client.post(path, json={**body, "use_cloud": True, "private": True,
                                                "subject": "Finance"})
            self.assertEqual(resp.status_code, 403, path)
        self.assertEqual(_Gemini.sent, [])

    def test_people_and_private_still_work_locally(self):
        for path, body in CALLS:
            resp = self.client.post(path, json={**body, "subject": "People", "private": True})
            self.assertEqual(resp.status_code, 200, path)
            self.assertEqual(self.source(resp), "local")
        self.assertEqual(_Gemini.sent, [])

    def test_cloud_switched_off_on_the_server_means_local(self):
        self.cloud.set_enabled(False)
        for path, body in CALLS:
            resp = self.client.post(path, json={**body, "use_cloud": True, "subject": "Mechanics"})
            self.assertEqual(resp.status_code, 200, path)
            self.assertEqual(self.source(resp), "local")
            self.assertIn("local", resp.text)
        self.assertEqual(_Gemini.sent, [])
        self.assertEqual(self.repo.cloud_log_entries(), [])

    def test_no_api_key_means_local(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            for path, body in CALLS:
                resp = self.client.post(path, json={**body, "use_cloud": True})
                self.assertEqual(self.source(resp), "local", path)
        self.assertEqual(_Gemini.sent, [])

    def test_default_is_local(self):
        for path, body in CALLS:
            self.assertEqual(self.source(self.client.post(path, json=body)), "local", path)
        self.assertEqual(_Gemini.sent, [])

    def test_allowed_cloud_call_is_redacted_and_logged(self):
        self.repo.create_learning("Priya Sharma", "battery bay", subject="People")
        text = "Priya Sharma showed me this; priya sharma was right. " + TEXT
        calls = [
            ("/api/capture/followup", {"messages": [{"role": "user", "content": text}]}),
            ("/api/capture/cards", {"transcript": text}),
            ("/api/capture/ideas", {"transcript": text}),
        ]
        for path, body in calls:
            resp = self.client.post(path, json={**body, "use_cloud": True, "subject": "Mechanics"})
            self.assertEqual(resp.status_code, 200, path)
            self.assertEqual(self.source(resp), "cloud", path)
        sent = self.posts()
        self.assertEqual(len(sent), 3)
        for _, url, payload in sent:
            self.assertIn(":generateContent", url)
            outbound = json.dumps(payload["contents"])
            self.assertNotIn("Priya", outbound)
            self.assertNotIn("priya", outbound)
            self.assertEqual(outbound.count("[name]"), 2)
        log = [e for e in self.repo.cloud_log_entries() if e["action"] != "model list"]
        self.assertEqual(sorted(e["action"] for e in log),
                         ["Reflect follow-up", "detail questions", "key ideas"])
        self.assertTrue(all(e["ok"] == 1 and e["redacted"] == 2 and e["chars"] > 0 for e in log))


class TestRedactionReach(unittest.TestCase):
    def test_full_names_match_in_any_case_and_spacing(self):
        text, n = redact_people("ask priya sharma, PRIYA  SHARMA or Priya\nSharma", ["Priya Sharma"])
        self.assertEqual(text, "ask [name], [name] or [name]")
        self.assertEqual(n, 3)

    def test_single_words_stay_case_sensitive(self):
        text, n = redact_people("it will work, will chen said; ask Will", ["Will Chen"])
        self.assertEqual(text, "it will work, [name] said; ask [name]")
        self.assertEqual(n, 2)


class TestEveryCloudPathIsGated(unittest.TestCase):
    """Structural guard: adding a new way to reach Gemini must fail a test
    until it gets its own People/private gate (and a line here)."""

    SENDERS = r"\.(followup|extract_key_ideas|refine_card|generate_cards|complete_json|_generate)\("

    def _sources(self):
        return {p.relative_to(APP_DIR).as_posix(): p.read_text(encoding="utf-8")
                for p in APP_DIR.rglob("*.py")}

    def test_only_the_gated_endpoints_call_the_cloud(self):
        callers = set()
        for name, src in self._sources().items():
            if name == "services/cloud.py":
                continue
            if re.search(r"get_cloud\(\)" + self.SENDERS, src) or re.search(r"\bcloud" + self.SENDERS, src):
                callers.add(name)
        self.assertEqual(callers, {"api/capture.py", "api/learnings.py"})

    def test_gemini_url_is_used_in_one_module_only(self):
        users = {name for name, src in self._sources().items() if "CLOUD_BASE_URL" in src}
        self.assertEqual(users, {"config.py", "services/cloud.py"})

    def test_every_request_in_cloud_py_is_logged(self):
        """cloud.py makes exactly two kinds of request: the model listing (no
        notes) and generateContent via _generate; each has its audit entry."""
        src = (APP_DIR / "services" / "cloud.py").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"client\.(get|post)\(", src)), 2)
        fetch = src[src.index("def _fetch_models"):src.index("def resolve_model")]
        generate = src[src.index("def _generate"):src.index("def _prepare")]
        self.assertIn("client.get(", fetch)
        self.assertIn('self._log("model list"', fetch)
        self.assertIn("client.post(", generate)
        self.assertIn("self._prepare(contents)", generate)       # redaction before sending
        self.assertLess(generate.index('if not st["ready"]'), generate.index("client.post("))
        self.assertGreaterEqual(generate.count("self._log(action"), 4)   # every outcome

    def test_capture_endpoints_all_pass_the_gate(self):
        src = (APP_DIR / "api" / "capture.py").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"get_cloud\(\)" + self.SENDERS, src)), 3)
        self.assertEqual(src.count("use_cloud, refusal = cloud_gate(req)"), 3)
        self.assertEqual(src.count("req.use_cloud"), 1)   # only the gate reads the raw flag


if __name__ == "__main__":
    unittest.main()
