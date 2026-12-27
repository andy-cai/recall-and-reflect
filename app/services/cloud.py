"""Opt-in cloud assist via the Google Gemini API (free tier).

Strictly opt-in: nothing here runs unless BOTH are true — GEMINI_API_KEY (or
GOOGLE_API_KEY) in the environment / a root .env, AND the Settings toggle —
and even then only when you explicitly choose it (the per-click "Improve with
Gemini" on a card, or Reflect's per-session Gemini switch). Reviews, grading,
and embeddings always stay on the local models; People and private topics are
refused outright.

Two further courtesies, both visible in Settings:
- every outbound text part has your saved People names replaced with [name]
  first (best-effort: nicknames and typos slip through — the hard gate for
  People topics is elsewhere);
- every request is recorded in a local audit log (when, what, how much), so
  you can see exactly what ever left this machine.

Get a free key at https://aistudio.google.com (the free tier covers this
app's usage comfortably).
"""

import json
import os
import re
import threading
import time
from typing import Any, Optional

from app.config import (CLOUD_BASE_URL, CLOUD_DEFAULT_MODEL, CLOUD_MODELS, CLOUD_MODELS_RETRY_S,
                        CLOUD_MODELS_TTL_S)

# Model ids go into the request URL path, so only plain Gemini ids are accepted.
_MODEL_ID_RE = re.compile(r"^gemini-[a-z0-9][a-z0-9.\-]{0,63}$")
# Listed models that can't do this app's job (text in, text/JSON out).
_SKIP_MARKERS = ("tts", "image", "embedding", "live", "audio", "native", "robotics",
                 "computer-use", "veo", "imagen", "-exp")


def usable_models(listing: list) -> list[str]:
    """Filter a models.list response down to text-generation Gemini ids,
    stable before preview, Flash before Pro, newest version first."""
    out = []
    for m in listing or []:
        if not isinstance(m, dict):
            continue
        name = str(m.get("name", "")).removeprefix("models/")
        if not _MODEL_ID_RE.match(name):
            continue
        if "generateContent" not in (m.get("supportedGenerationMethods") or []):
            continue
        if any(s in name for s in _SKIP_MARKERS):
            continue
        out.append(name)

    def version(n: str) -> float:
        match = re.match(r"gemini-(\d+(?:\.\d+)?)", n)
        return float(match.group(1)) if match else 0.0

    def key(n: str):
        tier = 0 if "flash" in n and "lite" not in n else 1 if "lite" in n else 2
        return ("preview" in n, tier, -version(n), n)

    return sorted(dict.fromkeys(out), key=key)


class CloudError(Exception):
    pass


_NAME_MIN = 3   # skip name fragments shorter than this ("Al", "Bo") — too collision-prone


def redact_people(text: str, names: list[str]) -> tuple[str, int]:
    """Replace saved People names with [name] in outbound text.

    Word-boundary and case-sensitive (so a colleague named Will never collides
    with the word "will"); full names are replaced before their parts so
    "Priya Sharma" becomes one [name], not two. A full multi-word name is
    unambiguous, so it also matches in any case and across any whitespace
    ("priya  sharma"). Returns (text, replacements)."""
    if not text or not names:
        return text, 0
    tokens: set[str] = set()
    for name in names:
        name = (name or "").strip()
        if not name:
            continue
        tokens.add(name)
        tokens.update(p for p in name.split() if len(p) >= _NAME_MIN)
    count = 0
    for token in sorted(tokens, key=len, reverse=True):
        parts = token.split()
        body = r"\s+".join(re.escape(p) for p in parts)
        pattern = r"(?<![\w\[])" + body + r"(?![\w\]])"
        text, n = re.subn(pattern, "[name]", text,
                          flags=re.IGNORECASE if len(parts) > 1 else 0)
        count += n
    return text, count


class CloudAssist:
    def __init__(self):
        self.enabled: bool = False
        self.model: str = CLOUD_DEFAULT_MODEL
        self._listed: Optional[list[str]] = None   # from the models endpoint
        self._listed_at: float = 0.0
        self._listing_tried_at: float = 0.0        # last background fetch, for listed_models()

    # ---------- configuration ----------

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        self._listing_tried_at = 0.0

    def set_model(self, model: str) -> None:
        model = (model or "").strip()
        self.model = model if _MODEL_ID_RE.match(model) else CLOUD_DEFAULT_MODEL

    def available_models(self, refresh: bool = False) -> list[str]:
        """Models Google currently offers this key, fetched from the models
        endpoint (cached; no notes are sent, but the call is still audit-logged).
        Falls back to the built-in list when not ready or the listing fails."""
        fresh = self._listed is not None and time.time() - self._listed_at < CLOUD_MODELS_TTL_S
        if (refresh or not fresh) and self.enabled and self.key_present():
            listed = self._fetch_models()
            if listed:
                self._listed, self._listed_at = listed, time.time()
        return self._known_models()

    def listed_models(self) -> list[str]:
        """available_models() for page loads: answers from what is known now and
        fetches a missing or stale listing in the background."""
        now = time.time()
        fresh = self._listed is not None and now - self._listed_at < CLOUD_MODELS_TTL_S
        if not fresh and self.enabled and self.key_present() \
                and now - self._listing_tried_at > CLOUD_MODELS_RETRY_S:
            self._listing_tried_at = now
            threading.Thread(target=self.available_models, daemon=True).start()
        return self._known_models()

    def _known_models(self) -> list[str]:
        if self._listed:
            return list(self._listed)
        out = list(CLOUD_MODELS)
        if self.model not in out:
            out.insert(0, self.model)
        return out

    def _fetch_models(self) -> Optional[list[str]]:
        try:
            import httpx
            listing: list = []
            token = ""
            with httpx.Client(timeout=15.0) as client:
                for _ in range(5):   # pages; the list is short in practice
                    params = {"pageSize": 1000, **({"pageToken": token} if token else {})}
                    resp = client.get(f"{CLOUD_BASE_URL}/models", params=params,
                                      headers={"x-goog-api-key": self._key()})
                    if resp.status_code != 200:
                        self._log("model list", 0, 0, ok=False,
                                  detail=f"HTTP {resp.status_code}")
                        return None
                    body = resp.json()
                    listing += body.get("models", [])
                    token = body.get("nextPageToken", "")
                    if not token:
                        break
            self._log("model list", 0, 0, ok=True)
            return usable_models(listing) or None
        except Exception as e:
            self._log("model list", 0, 0, ok=False, detail=str(e)[:200])
            return None

    def resolve_model(self) -> str:
        """The chosen model if Google still offers it, else the default if
        offered, else the top of the listing (newest stable full Flash)."""
        if not self._listed:
            return self.model
        if self.model in self._listed:
            return self.model
        if CLOUD_DEFAULT_MODEL in self._listed:
            return CLOUD_DEFAULT_MODEL
        return self._listed[0]

    @staticmethod
    def _key() -> str:
        return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""

    @classmethod
    def key_present(cls) -> bool:
        return bool(cls._key())

    def status(self) -> dict:
        ready = self.enabled and self.key_present()
        reason = None
        if not self.enabled:
            reason = "Cloud assist is switched off."
        elif not self.key_present():
            reason = "Set GEMINI_API_KEY in the environment (free key at aistudio.google.com), then restart."
        return {"enabled": self.enabled, "model": self.resolve_model(),
                "key_present": self.key_present(), "ready": ready, "reason": reason}

    # ---------- calls ----------

    def complete_json(self, system: str, prompt: str, schema: type,
                      max_tokens: int = 2500, action: str = "cloud call") -> Any:
        """One structured-output generateContent call, validated against the
        pydantic schema. Raises CloudError unless ready."""
        st = self.status()
        if not st["ready"]:
            raise CloudError(st["reason"] or "Cloud assist is not configured.")

        # Dynamic thinking stays ON: quality over latency for these per-click
        # calls. Thoughts count against the output budget, so give headroom.
        gen_config: dict = {
            "responseMimeType": "application/json",
            "temperature": 0.4,
            "maxOutputTokens": max(max_tokens, 8000),
        }
        sys_text = (f"{system}\n\nReturn ONLY a JSON object matching this schema "
                    f"(no prose, no code fences):\n{json.dumps(schema.model_json_schema())}")
        text = self._generate(sys_text, [{"role": "user", "parts": [{"text": prompt}]}],
                              gen_config, action=action)
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
        try:
            return schema.model_validate_json(text)
        except Exception:
            match = re.search(r"\{[\s\S]*\}", text)
            if match:
                try:
                    return schema.model_validate_json(match.group())
                except Exception:
                    pass
            raise CloudError("Could not parse Gemini's structured output.")

    def _generate(self, system: str, contents: list, gen_config: dict,
                  action: str = "cloud call") -> str:
        """One generateContent call; returns the joined text parts.

        Every call passes through here, so this is where the two privacy
        courtesies live: saved People names are redacted from the outbound
        parts, and the request is recorded in the local audit log. The system
        prompt is app-authored (plus your style line) and is not redacted."""
        st = self.status()
        if not st["ready"]:
            raise CloudError(st["reason"] or "Cloud assist is not configured.")
        import httpx
        self.available_models()           # cached; remaps a retired saved model
        model = self.resolve_model()
        contents, chars, redacted = self._prepare(contents)
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": contents,
            "generationConfig": gen_config,
        }
        try:
            with httpx.Client(timeout=90.0) as client:
                resp = client.post(
                    f"{CLOUD_BASE_URL}/models/{model}:generateContent",
                    headers={"x-goog-api-key": self._key()},
                    json=body,
                )
        except httpx.HTTPError as e:
            self._log(action, chars, redacted, ok=False, detail=str(e), model=model)
            raise CloudError(f"Cloud request failed: {e}")
        if resp.status_code == 404:
            self._listed = None           # the model list is stale; refetch next time
            detail = (f"Google no longer offers {model}. Pick another model in Settings "
                      "(the list there is refreshed from Google).")
            self._log(action, chars, redacted, ok=False, detail=detail, model=model)
            raise CloudError(detail)
        if resp.status_code != 200:
            detail = ("Gemini rejected the request. Check that GEMINI_API_KEY is valid."
                      if resp.status_code == 400 else
                      "Free-tier rate limit hit. Wait a minute and try again."
                      if resp.status_code == 429 else
                      f"Gemini service error ({resp.status_code}). Try again shortly."
                      if resp.status_code >= 500 else
                      f"Cloud request failed (HTTP {resp.status_code}).")
            self._log(action, chars, redacted, ok=False, detail=detail, model=model)
            raise CloudError(detail)
        # the payload left the machine and was answered — log it as sent
        self._log(action, chars, redacted, ok=True, model=model)
        try:
            parts = resp.json()["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        except (KeyError, IndexError, ValueError):
            raise CloudError("Gemini returned no usable content (possibly safety-blocked).")

    def _prepare(self, contents: list) -> tuple[list, int, int]:
        """Redact saved People names from every outbound text part; count the
        characters of your material actually being sent."""
        names = self._people_names()
        chars = redacted = 0
        out = []
        for c in contents:
            parts = []
            for p in c.get("parts", []):
                text, n = redact_people(p.get("text", ""), names)
                chars += len(text)
                redacted += n
                parts.append({**p, "text": text})
            out.append({**c, "parts": parts})
        return out, chars, redacted

    @staticmethod
    def _people_names() -> list[str]:
        try:
            from app.db.repository import Repository
            return Repository().people_names()
        except Exception:
            return []   # best-effort: never block the click on a lookup

    def _log(self, action: str, chars: int, redacted: int, ok: bool, detail: str = "",
             model: str = "") -> None:
        try:
            from app.db.repository import Repository
            Repository().log_cloud(action, model or self.model, chars, redacted, ok, detail)
        except Exception:
            pass   # the log is a courtesy; never fail the call over it

    def followup(self, history: list[dict], style: str) -> str:
        """One Socratic follow-up for the Reflect manuscript (engineering mode)."""
        from app.services.llm import _CAPTURE_SYSTEM
        contents = [{"role": "user" if m["role"] == "user" else "model",
                     "parts": [{"text": m["content"]}]} for m in history]
        system = f"{_CAPTURE_SYSTEM}\n\nSTYLE (follow strictly):\n{style}"
        return self._generate(system, contents,
                              {"temperature": 0.7, "maxOutputTokens": 8000},
                              action="Reflect follow-up")

    def extract_key_ideas(self, transcript: str, style: str) -> list[str]:
        from app.services.llm import _IDEAS_SYSTEM, KeyIdeaList
        system = f"{_IDEAS_SYSTEM}\n\nSTYLE (follow strictly):\n{style}"
        prompt = f"Conversation:\n---\n{transcript[:8000]}\n---\nDistill the key ideas."
        result = self.complete_json(system, prompt, KeyIdeaList, max_tokens=3000,
                                    action="key ideas")
        return [i.strip() for i in result.ideas if i.strip()][:8]

    def refine_card(self, topic: str, content: str, question: str, answer: str,
                    feedback: str, style: str) -> dict:
        from app.services.llm import REFINE_SYSTEM, GenCard, build_refine_prompt
        system = f"{REFINE_SYSTEM}\n\nSTYLE (follow strictly):\n{style}"
        prompt = build_refine_prompt(topic, content, question, answer, feedback)
        result = self.complete_json(system, prompt, GenCard, max_tokens=1500,
                                    action="card rewrite")
        if not (result.question.strip() and result.answer.strip()):
            raise CloudError("Cloud model returned no usable card.")
        return {"question": result.question.strip(), "answer": result.answer.strip()}

    def generate_cards(self, transcript: str, n: int, style: str) -> list[dict]:
        from app.services.llm import _CARDS_BASIC_SYSTEM, CardSet
        system = f"{_CARDS_BASIC_SYSTEM}\n\nSTYLE (follow strictly):\n{style}"
        prompt = f"Aim for about {n} questions.\n\nConversation:\n---\n{transcript[:6000]}\n---"
        result = self.complete_json(system, prompt, CardSet, max_tokens=3000,
                                    action="detail questions")
        out = [{"type": "basic", "question": c.question.strip(), "answer": c.answer.strip()}
               for c in result.cards if c.question.strip() and c.answer.strip()]
        if not out:
            raise CloudError("Cloud model returned no usable cards.")
        return out


_service: Optional[CloudAssist] = None


def get_cloud() -> CloudAssist:
    global _service
    if _service is None:
        _service = CloudAssist()
    return _service
