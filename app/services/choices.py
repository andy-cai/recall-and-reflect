"""Multiple-choice options for the Easy session: picking them, importing them.

build_choices() answers "what four options does this card show today?":
- options written for the card (question_choices: imported by the owner,
  bundled with the starter curriculum, or kept from an earlier local top-up)
  come first;
- otherwise the wrong answers are the owner's own material: answers of other
  question cards, nearest topics first, then the same subject, then anything,
  preferring answers about as long as the right one;
- if that is still short, the LOCAL fast model writes the rest (never a cloud
  model, never for People), and they are kept so the set stays stable.

People cards only ever draw from other People cards of the same direction,
and no other card draws from a People or Private topic. Everything here runs
on this machine.

import_choices() is the owner's import (Settings › Your data, and the options
bundled in seeds/choices/). It is deliberately not reachable from tools/rr.py.
"""

import json
import math
import random
from datetime import date
from pathlib import Path
from typing import Optional

from app.config import SEEDS_DIR
from app.core.choices import (N_DISTRACTORS, clean_distractors, eligible, is_people, norm,
                              norm_question, people_direction, people_option)
from app.db.repository import Repository
from app.services.cloud import redact_people

CHOICES_FORMAT = "recall-and-reflect/choices"
CHOICES_VERSION = 1
CHOICES_DIR = SEEDS_DIR / "choices"

_POOL = 6            # the day's three wrong answers are drawn from the best few
_NO_OPTIONS = {"options": None}


class ChoicesError(Exception):
    """The document is not a choices file."""


def _rng(question_id: int, today: Optional[date]) -> random.Random:
    # same card, same day -> same options in the same order (a reload doesn't reshuffle)
    return random.Random(f"{question_id}:{(today or date.today()).isoformat()}")


def _length_gap(a: str, b: str) -> float:
    return min(3.0, abs(math.log2(max(1, len(a)) / max(1, len(b)))))


def _neighbour_topics(repo: Repository, learning_id: int) -> set[int]:
    """Topics whose stored vectors sit near this one. Reads only; no model call."""
    try:
        from app.services.embeddings import EmbeddingService
        near = EmbeddingService(repo.db).nearest(learning_id, k=8, floor=0.45)
        return {n["learning_id"] for n in near}
    except Exception:
        return set()


def _from_library(repo: Repository, q, learning, own_option: str) -> list[str]:
    """Other cards' answers, most plausible first."""
    rows = repo.db.fetch_all(
        """
        SELECT q.id, q.question, q.answer, q.learning_id, l.subject, l.private
        FROM questions q JOIN learnings l ON l.id = q.learning_id
        WHERE q.card_type = 'basic' AND q.suspended = 0 AND l.is_active = 1
          AND q.learning_id != ? AND q.id != ?
        ORDER BY q.id
        """, (q.learning_id, q.id))
    person = is_people(learning.subject)
    subject = norm(learning.subject)
    near = set() if person else _neighbour_topics(repo, q.learning_id)
    ranked = []
    for r in rows:
        if not eligible("basic", r["question"], r["answer"]):
            continue
        theirs_person = is_people(r["subject"])
        if person:
            # names with names, stories with stories; nothing from outside People
            if not theirs_person or people_direction(r["question"]) != people_direction(q.question):
                continue
            text, tier = people_option(r["question"], r["answer"]), 0
        else:
            if theirs_person or r["private"]:
                continue
            text = r["answer"].strip()
            tier = 0 if r["learning_id"] in near else 1 if norm(r["subject"]) == subject else 2
        ranked.append((tier + _length_gap(text, own_option), r["id"], text))
    ranked.sort(key=lambda x: (x[0], x[1]))
    return [text for _, _, text in ranked]


def _from_local_model(llm, q, need: int) -> list[str]:
    try:
        if llm is None:
            from app.services.llm import get_llm
            llm = get_llm()
        return list(llm.choice_distractors(q.question, q.answer, need))
    except Exception:
        return []   # Ollama down or an unusable reply: the card just isn't multiple choice


def build_choices(repo: Repository, question_id: int, llm=None, today: Optional[date] = None,
                  use_llm: bool = True) -> dict:
    """{"options": [4 strings], "correct": index} or {"options": None}."""
    q = repo.get_question(question_id)
    if not q or not eligible(q.card_type, q.question, q.answer):
        return dict(_NO_OPTIONS)
    learning = repo.get_learning(q.learning_id)
    if not learning:
        return dict(_NO_OPTIONS)
    person = is_people(learning.subject)
    own = people_option(q.question, q.answer) if person else q.answer.strip()
    if not own:
        return dict(_NO_OPTIONS)
    rng = _rng(question_id, today)

    stored = repo.get_choices(question_id)
    kept: list[str] = []
    if stored:
        short = stored["correct"]
        kept = clean_distractors(stored["distractors"], [q.answer, own, short or ""])
        if len(kept) >= N_DISTRACTORS:
            return _assemble(short or own, rng.sample(kept, N_DISTRACTORS), rng)

    correct_forms = [q.answer, own]
    pool = clean_distractors(kept + _from_library(repo, q, learning, own), correct_forms)
    head = pool[:max(_POOL, len(kept))]
    if len(head) > N_DISTRACTORS:
        # written-for-this-card options stay; the rest rotate by day
        rest = [d for d in head if d not in kept]
        picks = kept + rng.sample(rest, N_DISTRACTORS - len(kept))
    else:
        picks = head

    if len(picks) < N_DISTRACTORS and use_llm and not person:
        made = clean_distractors(picks + _from_local_model(llm, q, N_DISTRACTORS - len(picks)),
                                 correct_forms)[len(picks):]
        made = made[:N_DISTRACTORS - len(picks)]
        if made and (not stored or stored["source"] == "local"):
            # keep them: the model would write different ones on the next load
            repo.set_choices(question_id, kept + made, source="local")
        # the order a later load will see them in (stored first), so the shuffle matches
        picks = kept + made + [p for p in picks if p not in kept]

    if len(picks) < N_DISTRACTORS:
        return dict(_NO_OPTIONS)
    return _assemble(own, picks[:N_DISTRACTORS], rng)


def _assemble(correct: str, wrong: list[str], rng: random.Random) -> dict:
    options = [correct] + list(wrong)
    order = list(range(len(options)))
    rng.shuffle(order)
    return {"options": [options[i] for i in order], "correct": order.index(0)}


# ---------- import ----------

def _eligible_cards(repo: Repository) -> dict[int, dict]:
    rows = repo.db.fetch_all(
        """
        SELECT q.id, q.question, q.answer, q.card_type, l.title, l.subject, l.is_active
        FROM questions q JOIN learnings l ON l.id = q.learning_id
        """)
    return {r["id"]: dict(r) for r in rows}


def import_choices(repo: Repository, doc, source: str = "import",
                   only_missing: bool = False) -> dict:
    """Attach written options to cards. Returns {"applied": n, "skipped": [{…, "reason"}]}.

    Each item names its card by `question_id` + `question`, or by `topic`
    (title) + `question`; the question text must match the card as it reads
    now (whitespace aside), so a stale id can't put options on the wrong card.
    Valid items are written in one transaction; invalid ones are reported and
    skipped. only_missing leaves cards that already have options alone."""
    if not isinstance(doc, dict) or doc.get("format") != CHOICES_FORMAT:
        raise ChoicesError("Not an answer-options file.")
    version = doc.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or not 1 <= version <= CHOICES_VERSION:
        raise ChoicesError("This file was made for a newer version of the app.")
    items = doc.get("items")
    if not isinstance(items, list):
        raise ChoicesError("The file has no items.")

    cards = _eligible_cards(repo)
    names = repo.people_names()
    have = {r["question_id"] for r in repo.db.fetch_all("SELECT question_id FROM question_choices")}

    def forms(text: str) -> set[str]:
        # the card as stored, and as tools/rr.py shows it (People names -> [name])
        return {norm_question(text), norm_question(redact_people(text or "", names)[0])}

    def is_card(c: dict) -> bool:
        return eligible(c["card_type"], c["question"], c["answer"])

    by_topic: dict[str, list[int]] = {}
    for cid, c in cards.items():
        if c["is_active"] and is_card(c):
            for title in forms(c["title"]):
                by_topic.setdefault(title.lower(), []).append(cid)

    plan: dict[int, tuple[list[str], Optional[str]]] = {}
    skipped: list[dict] = []

    def skip(item, reason: str, qid=None) -> None:
        entry = {"question_id": qid, "reason": reason}
        if isinstance(item, dict):
            for key in ("topic", "question"):
                if isinstance(item.get(key), str):
                    entry[key] = item[key][:120]
        skipped.append(entry)

    for item in items:
        if not isinstance(item, dict):
            skip(item, "not an object")
            continue
        qid = item.get("question_id")
        question = item.get("question")
        if not isinstance(question, str) or not question.strip():
            skip(item, "no question text", qid if isinstance(qid, int) else None)
            continue
        want = norm_question(question)
        if isinstance(qid, int) and not isinstance(qid, bool):
            card = cards.get(qid)
            if not card:
                skip(item, "card not found", qid)
                continue
            if not is_card(card):
                skip(item, "not a multiple-choice card", qid)
                continue
            if want not in forms(card["question"]):
                skip(item, "question text does not match the card", qid)
                continue
        elif isinstance(item.get("topic"), str) and item["topic"].strip():
            ids = by_topic.get(norm_question(item["topic"]).lower(), [])
            hits = sorted({i for i in ids if want in forms(cards[i]["question"])})
            if len(hits) != 1:
                skip(item, "no card with that question in that topic" if not hits
                     else "more than one card matches")
                continue
            qid = hits[0]
            card = cards[qid]
        else:
            skip(item, "needs question_id or topic")
            continue

        correct = item.get("correct")
        if correct is not None and not isinstance(correct, str):
            skip(item, "correct must be text", qid)
            continue
        correct = (correct or "").strip() or None
        own = (people_option(card["question"], card["answer"])
               if is_people(card["subject"]) else card["answer"])
        raw = item.get("distractors")
        wrong = clean_distractors(raw if isinstance(raw, list) else [],
                                  [card["answer"], own, correct or ""])
        if len(wrong) < N_DISTRACTORS:
            skip(item, f"needs {N_DISTRACTORS} distinct wrong options that differ from the answer", qid)
            continue
        if only_missing and qid in have:
            skip(item, "already has options", qid)
            continue
        plan[qid] = (wrong, correct)

    if plan:
        with repo.db.get_connection() as conn:
            for qid, (wrong, correct) in plan.items():
                repo.set_choices(qid, wrong, correct=correct, source=source, conn=conn)
            conn.commit()
    return {"applied": len(plan), "skipped": skipped}


def apply_bundled_choices(repo: Optional[Repository] = None,
                          directory: Optional[Path] = None) -> int:
    """Attach the options shipped in seeds/choices/*.json to starter-curriculum
    cards that have none yet. Never replaces existing options; safe to run
    repeatedly; a missing folder or a bad file is ignored. Returns cards filled."""
    folder = Path(directory) if directory is not None else CHOICES_DIR
    try:
        paths = sorted(folder.glob("*.json")) if folder.is_dir() else []
    except OSError:
        return 0
    if not paths:
        return 0
    repo = repo or Repository()
    applied = 0
    for path in paths:
        try:
            with open(path, encoding="utf-8") as f:
                doc = json.load(f)
            applied += import_choices(repo, doc, source="bundled", only_missing=True)["applied"]
        except Exception:
            continue
    return applied
