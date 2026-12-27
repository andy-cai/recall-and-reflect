"""Learnings + cards CRUD, and saving a captured learning."""

import threading
from datetime import datetime, timedelta
from typing import Optional, Union

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.config import LEECH_LAPSES
from app.core.cloze import render_answer, render_question, validate_cloze
from app.core.exam import parse_date
from app.db.knowledge_map import MapStore
from app.db.repository import Repository
from app.services.cloud import CloudError, get_cloud
from app.services.embeddings import get_embeddings
from app.services.llm import OllamaError, get_llm
from app.services.seeds import import_decks, load_decks, remove_decks

router = APIRouter(prefix="/api", tags=["learnings"])

CONTRAST_FLOOR = 0.86   # similarity above which two topics look confusable


def _embed_async(learning_id: int, title: str, content: str) -> None:
    """Embed off the hot path; failures are silent (no embed model running)."""
    threading.Thread(
        target=lambda: get_embeddings().ensure(learning_id, title, content),
        daemon=True,
    ).start()


class CardIn(BaseModel):
    type: str = "basic"
    question: str = ""
    answer: str = ""
    source: str = ""


class LearningIn(BaseModel):
    title: str = ""
    content: str = ""
    reflection: Optional[str] = None
    subject: Optional[str] = None
    conversation: Optional[str] = None
    tags: list[str] = []
    cards: list[CardIn] = []
    key_ideas: list[str] = []  # the rubric the topic's free recall is graded against
    recall_card: bool = True   # auto-add a free-recall prompt for the topic
    private: bool = False      # never sent to any cloud model (People always are)
    notes: Optional[str] = None
    map_node_id: Optional[int] = None  # captured from a map item ("Cover this"): link it there


def _derive_title(content: str) -> str:
    first = (content or "").strip().splitlines()[0] if content.strip() else "Untitled"
    first = first.strip().lstrip("#").strip()
    return (first[:70] + "…") if len(first) > 70 else (first or "Untitled")


def _persist_cards(repo: Repository, learning_id: int, cards: list[CardIn]) -> int:
    n = 0
    for c in cards:
        ctype = (c.type or "basic").strip().lower()
        if ctype == "cloze" and c.source.strip():
            # one card per cN; a source that does not validate is skipped
            if validate_cloze(c.source.strip()) is None:
                n += len(repo.create_cloze_note(learning_id, c.source.strip()))
        elif c.question.strip() and c.answer.strip():
            repo.create_question(learning_id, c.question.strip(), c.answer.strip())
            n += 1
    return n


@router.post("/learnings")
def create_learning(body: LearningIn):
    repo = Repository()
    title = body.title.strip() or _derive_title(body.content)
    lid = repo.create_learning(title, body.content.strip(), body.reflection,
                              subject=body.subject, tags=body.tags, conversation=body.conversation,
                              private=body.private)
    if body.notes and body.notes.strip():
        repo.set_notes(lid, body.notes.strip())
    n = _persist_cards(repo, lid, body.cards)
    if body.key_ideas:
        repo.set_key_ideas(lid, body.key_ideas)
    if body.recall_card:
        repo.create_recall_card(lid, title, body.content.strip())
        n += 1
    if body.map_node_id is not None:
        store = MapStore(repo.db)
        if store.get_node(body.map_node_id):
            store.link(body.map_node_id, lid)
    _embed_async(lid, title, body.content)
    return {"id": lid, "title": title, "cards": n}


@router.get("/learnings")
def list_learnings(search: str = "", tag: Optional[str] = None):
    repo = Repository()
    items = repo.list_learnings(search=search, tag=tag)
    # Semantic enrich: "plasticity onset" should find Luder's bands even though
    # no word matches. Appended after the literal hits, best-effort.
    if search and not tag:
        emb = get_embeddings()
        if emb.model_available():
            near = emb.nearest_to_text(search, k=8, floor=0.45)
            have = {it["learning"].id for it in items}
            wanted = [n["learning_id"] for n in near if n["learning_id"] not in have]
            if wanted:
                by_id = {it["learning"].id: it
                         for it in repo.list_learnings(search="", tag=None, limit=1000)}
                items += [by_id[lid] for lid in wanted if lid in by_id]
    return {
        "learnings": [
            {
                "id": it["learning"].id,
                "title": it["learning"].title,
                "subject": it["learning"].subject or "",
                "priority": it["learning"].priority,
                "private": it["learning"].private,
                "created_at": it["learning"].created_at.isoformat() if it["learning"].created_at else None,
                "tags": it["learning"].tags,
                "card_count": it["card_count"],
                "due_count": it["due_count"],
            }
            for it in items
        ],
        "tags": repo.all_tags(),
        "subjects": repo.subjects_summary(),
    }


@router.get("/learnings/{learning_id}")
def get_learning(learning_id: int):
    repo = Repository()
    learning = repo.get_learning(learning_id)
    if not learning:
        return JSONResponse({"error": "not_found"}, status_code=404)
    cards = repo.get_questions_for_learning(learning_id)
    return {
        "learning": {
            "id": learning.id, "title": learning.title, "content": learning.content,
            "reflection": learning.reflection, "subject": learning.subject or "",
            "conversation": learning.conversation, "notes": learning.notes or "",
            "priority": learning.priority, "private": learning.private, "tags": learning.tags,
            "created_at": learning.created_at.isoformat() if learning.created_at else None,
        },
        "key_ideas": repo.get_key_ideas(learning_id),
        "cards": [
            {
                "id": c.id, "question": c.question, "answer": c.answer,
                "card_type": c.card_type, "cloze_source": c.cloze_source,
                "cloze_index": c.cloze_index,
                "suspended": c.suspended, "state": c.state,
                "next_review_at": c.next_review_at.isoformat() if c.next_review_at else None,
                "stability": round(c.stability, 1),
                "lapses": c.lapses, "leech": c.lapses >= LEECH_LAPSES and not c.suspended,
            }
            for c in cards
        ],
    }


class KeyIdeaIn(BaseModel):
    id: Optional[int] = None
    idea: str = ""


class LearningUpdate(BaseModel):
    title: str
    content: str
    reflection: Optional[str] = None
    subject: Optional[str] = None
    notes: Optional[str] = None
    tags: list[str] = []
    # plain texts, or {"id", "idea"} to edit a saved idea in place (keeps its tallies)
    key_ideas: Optional[list[Union[str, KeyIdeaIn]]] = None
    private: Optional[bool] = None


@router.put("/learnings/{learning_id}")
def update_learning(learning_id: int, body: LearningUpdate):
    repo = Repository()
    repo.update_learning(learning_id, body.title.strip(), body.content.strip(),
                         reflection=body.reflection, subject=body.subject,
                         tags=body.tags, notes=body.notes, private=body.private)
    if body.key_ideas is not None:
        repo.sync_key_ideas(learning_id, [
            {"idea": k} if isinstance(k, str) else {"id": k.id, "idea": k.idea}
            for k in body.key_ideas])
    _embed_async(learning_id, body.title, body.content)
    return {"ok": True, "key_ideas": repo.get_key_ideas(learning_id)}


class PrivateReq(BaseModel):
    private: bool


@router.post("/learnings/{learning_id}/private")
def set_private(learning_id: int, body: PrivateReq):
    """Mark a topic private: it is refused by every cloud path, like People.
    People topics cannot be un-marked."""
    repo = Repository()
    learning = repo.get_learning(learning_id)
    if not learning:
        return JSONResponse({"error": "not_found"}, status_code=404)
    if (learning.subject or "").strip().lower() == "people" and not body.private:
        return JSONResponse({"error": "People topics are always private."}, status_code=400)
    repo.set_private(learning_id, body.private)
    return {"ok": True, "private": body.private}


class PersonNoteReq(BaseModel):
    text: str


@router.post("/learnings/{learning_id}/person_update")
def person_update(learning_id: int, body: PersonNoteReq):
    """'Anything new with them?' — append a dated line to a person's story,
    on the topic and on every card reveal, so the next review is current."""
    repo = Repository()
    learning = repo.get_learning(learning_id)
    if not learning:
        return JSONResponse({"error": "not_found"}, status_code=404)
    if (learning.subject or "").strip().lower() != "people":
        return JSONResponse({"error": "Only People topics take person updates."}, status_code=400)
    if not body.text.strip():
        return JSONResponse({"error": "empty"}, status_code=400)
    repo.append_person_update(learning_id, body.text.strip())
    _embed_async(learning_id, learning.title, learning.content)
    return {"ok": True}


@router.post("/learnings/{learning_id}/association")
def person_association(learning_id: int, body: PersonNoteReq):
    """Rework the memory hook after a miss: replaces the 'Your association'
    line on the person's cards (a stronger self-made image is the fix)."""
    repo = Repository()
    learning = repo.get_learning(learning_id)
    if not learning:
        return JSONResponse({"error": "not_found"}, status_code=404)
    if (learning.subject or "").strip().lower() != "people":
        return JSONResponse({"error": "Only People topics have associations."}, status_code=400)
    repo.set_person_association(learning_id, body.text)
    return {"ok": True}


# ---------- related concepts / contrast cards (local embeddings) ----------

@router.get("/learnings/{learning_id}/related")
def related(learning_id: int):
    repo = Repository()
    learning = repo.get_learning(learning_id)
    if not learning:
        return JSONResponse({"error": "not_found"}, status_code=404)
    emb = get_embeddings()
    if not emb.model_available():
        return {"related": [], "contrast": None, "embeddings": False}
    emb.ensure(learning_id, learning.title, learning.content)
    emb.backfill(24)   # opportunistically embed the rest of the library
    near = emb.nearest(learning_id, k=5)
    out = []
    for n in near:
        other = repo.get_learning(n["learning_id"])
        if other:
            out.append({"id": other.id, "title": other.title, "score": n["score"]})
    contrast = None
    if out and out[0]["score"] >= CONTRAST_FLOOR and get_llm().status()["available"]:
        contrast = {"with_id": out[0]["id"], "with_title": out[0]["title"]}
    return {"related": out, "contrast": contrast, "embeddings": True}


class ContrastReq(BaseModel):
    with_id: int


@router.post("/learnings/{learning_id}/contrast")
def add_contrast(learning_id: int, body: ContrastReq):
    """Generate + attach a discrimination card for two confusable topics."""
    repo = Repository()
    a, b = repo.get_learning(learning_id), repo.get_learning(body.with_id)
    if not a or not b:
        return JSONResponse({"error": "not_found"}, status_code=404)
    llm = get_llm()
    if not llm.status()["available"]:
        return JSONResponse({"error": "no_local_model"}, status_code=503)
    try:
        card = llm.contrast_card({"title": a.title, "content": a.content},
                                 {"title": b.title, "content": b.content})
    except OllamaError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    repo.create_question(learning_id, card["question"], card["answer"])
    return {"added": 1, "question": card["question"]}


class DupeCheckReq(BaseModel):
    titles: list[str]


@router.post("/topics/check_dupes")
def check_dupes(body: DupeCheckReq):
    """Flag titles that are nearly identical to existing topics (before bulk add)."""
    emb = get_embeddings()
    titles = [t.strip() for t in body.titles if t.strip()][:60]
    if not titles or not emb.model_available():
        return {"dupes": []}
    repo = Repository()
    vectors = emb.embed_texts(titles)
    if not vectors:
        return {"dupes": []}
    emb.backfill(24)
    existing = emb.all_vectors()
    dupes = []
    from app.services.embeddings import cosine
    for title, vec in zip(titles, vectors):
        best_id, best = None, 0.0
        for lid, v in existing:
            s = cosine(vec, v)
            if s > best:
                best_id, best = lid, s
        if best_id is not None and best >= 0.88:
            match = repo.get_learning(best_id)
            if match:
                dupes.append({"title": title, "match_id": best_id,
                              "match_title": match.title, "score": round(best, 2)})
    return {"dupes": dupes}


@router.post("/learnings/{learning_id}/generate")
def generate_more(learning_id: int):
    """Generate a few more cards for an existing topic (on demand): open
    questions, plus cloze where the material is a definition, formula or list.
    Local model only."""
    repo = Repository()
    llm = get_llm()
    learning = repo.get_learning(learning_id)
    if not learning:
        return JSONResponse({"error": "not_found"}, status_code=404)
    if not llm.status()["available"]:
        return JSONResponse({"error": "no_local_model"}, status_code=503)
    transcript = f"Topic: {learning.title}\n\n{learning.content or ''}\n\n{learning.reflection or ''}".strip()
    try:
        cards = llm.generate_cards(transcript, n=3, basic_only=False)
    except OllamaError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    have = {c.cloze_source for c in repo.get_questions_for_learning(learning_id) if c.cloze_source}
    added = cloze = 0
    for c in cards:
        if c.get("type") == "cloze":
            src = (c.get("source") or "").strip()
            if src in have or validate_cloze(src) is not None:
                continue
            made = len(repo.create_cloze_note(learning_id, src))
            have.add(src)
            added += made
            cloze += made
        elif c.get("question") and c.get("answer"):
            repo.create_question(learning_id, c["question"], c["answer"], card_type="basic")
            added += 1
    return {"added": added, "cloze": cloze}


@router.delete("/learnings/{learning_id}")
def delete_learning(learning_id: int):
    Repository().delete_learning(learning_id)
    return {"ok": True}


@router.post("/learnings/{learning_id}/cards")
def add_card(learning_id: int, body: CardIn):
    """Add one card by hand. type 'cloze' takes a `source` with {{c1::…}}
    deletions and makes one card per cN."""
    repo = Repository()
    if not repo.get_learning(learning_id):
        return JSONResponse({"error": "not_found"}, status_code=404)
    if (body.type or "").strip().lower() == "cloze":
        problem = validate_cloze(body.source.strip())
        if problem:
            return JSONResponse({"error": problem}, status_code=400)
    elif not (body.question.strip() and body.answer.strip()):
        return JSONResponse({"error": "A card needs a question and an answer."}, status_code=400)
    n = _persist_cards(repo, learning_id, [body])
    return {"added": n}


class CardUpdate(BaseModel):
    question: str = ""
    answer: str = ""
    source: Optional[str] = None   # cloze cards: the note's source text


@router.put("/cards/{card_id}")
def update_card(card_id: int, body: CardUpdate):
    """Edit a card. A cloze card is edited through its source: every card of
    that note is re-derived, cards are added/removed to match the cN numbers,
    and the ones that stay keep their schedule."""
    repo = Repository()
    q = repo.get_question(card_id)
    if not q:
        return JSONResponse({"error": "not_found"}, status_code=404)
    if q.card_type == "cloze":
        if body.source is None:
            return JSONResponse({"error": "Cloze cards are edited through their source text."},
                                status_code=400)
        source = body.source.strip()
        problem = validate_cloze(source)
        if problem:
            return JSONResponse({"error": problem}, status_code=400)
        res = repo.update_cloze_source(card_id, source)
        kept = card_id in res["updated"]
        if kept and q.lapses >= LEECH_LAPSES and source != (q.cloze_source or "").strip():
            repo.reset_lapses(card_id)   # a rewritten leech starts its lapse count over
        return {
            "ok": True, "updated": len(res["updated"]), "added": len(res["added"]),
            "removed": len(res["removed"]),
            # how this card reads now; null when its cN left the source
            "card": {"front": render_question(source, q.cloze_index),
                     "answer": render_answer(source, q.cloze_index),
                     "source": source} if kept else None,
        }
    # rewriting a leech resets its lapse count (see Repository.update_question)
    reset = repo.update_question(card_id, body.question.strip(), body.answer.strip())
    return {"ok": True, "leech_reset": bool(reset)}


@router.get("/cards/leeches")
def list_leeches():
    """Cards that keep slipping: lapsed LEECH_LAPSES+ times and not suspended."""
    return {"threshold": LEECH_LAPSES, "cards": Repository().leeches()}


@router.delete("/cards/{card_id}")
def delete_card(card_id: int):
    Repository().delete_question(card_id)
    return {"ok": True}


class RefineReq(BaseModel):
    feedback: str = ""
    use_cloud: bool = False   # explicit per-click opt-in


@router.post("/cards/{card_id}/refine")
def refine_card(card_id: int, body: RefineReq):
    """Rewrite a card from the learner's feedback. Local model by default;
    Gemini (cloud assist) only when the user explicitly clicked the cloud
    action, and never for a People or private topic (403)."""
    repo = Repository()
    q = repo.get_question(card_id)
    if not q:
        return JSONResponse({"error": "not_found"}, status_code=404)
    learning = repo.get_learning(q.learning_id)
    topic = learning.title if learning else ""
    content = learning.content if learning else ""
    style = get_llm().gen_style

    if body.use_cloud:
        is_people = ((learning.subject or "") if learning else "").strip().lower() == "people"
        if is_people or (learning.private if learning else False):
            return JSONResponse(
                {"error": ("People topics never leave this machine. Use the local rewrite."
                           if is_people else
                           "This topic is marked private and never leaves this machine. Use the local rewrite.")},
                status_code=403)
        try:
            card = get_cloud().refine_card(topic, content, q.question, q.answer,
                                           body.feedback, style)
        except CloudError as e:
            return JSONResponse({"error": str(e)}, status_code=502)
        return {**card, "source": "cloud"}

    llm = get_llm()
    if not llm.status()["available"]:
        return JSONResponse({"error": "no_local_model"}, status_code=503)
    try:
        card = llm.refine_card(topic, content, q.question, q.answer, body.feedback)
    except OllamaError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    return {**card, "source": "local"}


class BuryReq(BaseModel):
    days: int = 1


@router.post("/cards/{card_id}/bury")
def bury_card(card_id: int, body: BuryReq):
    """Push a card out N days without rating it ('not today')."""
    repo = Repository()
    q = repo.get_question(card_id)
    if not q:
        return JSONResponse({"error": "not_found"}, status_code=404)
    days = max(1, min(30, body.days))
    target = (datetime.now() + timedelta(days=days)).replace(hour=4, minute=0, second=0, microsecond=0)
    if q.next_review_at and q.next_review_at > target:
        target = q.next_review_at    # an early review: never pull its date closer
    repo.set_card_due(card_id, target)
    return {"ok": True, "next_review_at": target.isoformat()}


@router.post("/cards/{card_id}/skip")
def skip_card(card_id: int):
    """Skipped in Review: stays due, but goes to the back of the queue until rated."""
    repo = Repository()
    if not repo.get_question(card_id):
        return JSONResponse({"error": "not_found"}, status_code=404)
    repo.mark_skipped(card_id)
    return {"ok": True}


class SuspendReq(BaseModel):
    suspended: bool


@router.post("/cards/{card_id}/suspend")
def suspend_card(card_id: int, body: SuspendReq):
    Repository().set_suspended(card_id, body.suspended)
    return {"ok": True}


# ---------- focus (priority topics) ----------

class PriorityReq(BaseModel):
    priority: int = 1


@router.post("/learnings/{learning_id}/priority")
def set_learning_priority(learning_id: int, body: PriorityReq):
    Repository().set_priority(learning_id, body.priority)
    return {"ok": True}


class FocusInterpretReq(BaseModel):
    text: str


@router.post("/focus/interpret")
def interpret_focus(body: FocusInterpretReq):
    """Map 'I want to prioritize my vibrations final + battery stuff' onto actual
    subjects and topics. Uses the local model when up, substring matching otherwise."""
    repo = Repository()
    llm = get_llm()
    topics = [{"id": r["id"], "title": r["title"]}
              for r in repo.db.fetch_all(
                  "SELECT id, title FROM learnings WHERE is_active = 1 "
                  "ORDER BY created_at DESC LIMIT 500")]
    titles = {t["id"]: t["title"] for t in topics}

    matched = None
    if llm.status()["available"]:
        try:
            plan = llm.interpret_focus(body.text, repo.subject_names(), topics)
            matched = {
                "subjects": plan["subjects"],
                "learnings": [{"id": i, "title": titles[i]} for i in plan["learning_ids"]],
            }
        except OllamaError:
            matched = None
    if matched is None or (not matched["subjects"] and not matched["learnings"]):
        matched = repo.match_focus_text(body.text)
    return matched


class FocusApplyReq(BaseModel):
    subjects: list[str] = []
    learning_ids: list[int] = []
    priority: int = 1


@router.post("/focus/apply")
def apply_focus(body: FocusApplyReq):
    repo = Repository()
    for s in body.subjects:
        if s.strip():
            repo.set_subject_priority(s.strip(), body.priority)
    for lid in body.learning_ids:
        repo.set_priority(lid, body.priority)
    return {"ok": True, "focus": repo.focus_summary()}


@router.post("/focus/clear")
def clear_focus():
    cleared = Repository().clear_focus()
    return {"cleared": cleared}


# ---------- subjects ----------

@router.get("/subjects")
def list_subjects():
    repo = Repository()
    return {"subjects": repo.subjects_summary(), "names": repo.subject_names()}


class SubjectExamReq(BaseModel):
    subject: str
    date: Optional[str] = None   # ISO date; null clears it


@router.post("/subjects/exam")
def set_subject_exam(body: SubjectExamReq):
    """Set or clear a subject's exam date (rules: app/core/exam.py)."""
    name = body.subject.strip()
    if not name:
        return JSONResponse({"error": "Pick a subject first."}, status_code=400)
    when = parse_date(body.date) if body.date else None
    if body.date and when is None:
        return JSONResponse({"error": "Use a date like 2027-01-15."}, status_code=400)
    repo = Repository()
    repo.set_subject_exam(name, when)
    return {"ok": True, "subject": name, "exam_date": when.isoformat() if when else None}


@router.get("/subjects/counts")
def subject_counts(name: str = ""):
    """Topics/cards/reviews under a subject — what a delete would take with it."""
    return Repository().subject_counts(name)


class SubjectDeleteReq(BaseModel):
    subject: str = ""


@router.post("/subjects/delete")
def delete_subject(body: SubjectDeleteReq):
    """Delete every topic filed under a subject ('' = uncategorized).
    Cascades to cards, key ideas, tags and review history."""
    removed, reviews = Repository().delete_subject(body.subject)
    return {"removed": removed, "reviews": reviews}


# ---------- starter curriculum (the seed decks, without the CLI) ----------

@router.get("/seeds/status")
def seeds_status():
    """How much of the starter curriculum is currently in the library."""
    decks = load_decks()
    available = sum(len(d.get("topics", [])) for d in decks)
    present, reviews = remove_decks(Repository(), decks, apply=False, verbose=False)
    return {"available": available, "present": present, "reviews": reviews}


@router.post("/seeds/import")
def seeds_import():
    """Import the seed decks (idempotent: existing titles are skipped)."""
    created, cards, _ = import_decks(Repository(), load_decks(), verbose=False)
    return {"created": created, "cards": cards}


@router.post("/seeds/remove")
def seeds_remove():
    """Remove seed topics, matched by title — renamed and user topics are kept."""
    removed, reviews = remove_decks(Repository(), load_decks(), apply=True, verbose=False)
    return {"removed": removed, "reviews": reviews}


@router.post("/subjects/suggest")
def suggest_subjects():
    """One LLM pass proposing a subject for each uncategorized note (for approval)."""
    repo = Repository()
    llm = get_llm()
    if not llm.status()["available"]:
        return JSONResponse({"error": "no_local_model"}, status_code=503)
    items = repo.uncategorized_learnings()
    if not items:
        return {"suggestions": []}
    batch = items[:40]
    try:
        guesses = llm.suggest_subjects(
            [{"id": i["id"], "title": i["title"]} for i in batch], repo.subject_names())
    except OllamaError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    by_id = {g["id"]: g["subject"] for g in guesses}
    return {"suggestions": [
        {"id": i["id"], "title": i["title"], "subject": by_id.get(i["id"], "")} for i in batch]}


class Assignment(BaseModel):
    id: int
    subject: str = ""


class AssignReq(BaseModel):
    assignments: list[Assignment]


@router.post("/subjects/assign")
def assign_subjects(body: AssignReq):
    repo = Repository()
    for a in body.assignments:
        repo.set_subject(a.id, a.subject.strip() or None)
    return {"updated": len(body.assignments)}


# ---------- bulk add topics ----------

class BulkItem(BaseModel):
    title: str
    note: str = ""


class BulkReq(BaseModel):
    items: list[BulkItem]
    subject: Optional[str] = None
    tags: list[str] = []
    per_day: int = 8   # ease-in: how many become due each day


@router.post("/topics/bulk")
def bulk_topics(body: BulkReq):
    """Create many topics fast. Each gets a free-recall card; due dates are staggered
    so a big backlog eases into review over days instead of all at once."""
    repo = Repository()
    per_day = max(1, min(100, body.per_day))
    now = datetime.now()
    created = 0
    for i, it in enumerate(t for t in body.items if t.title.strip()):
        title = it.title.strip()
        lid = repo.create_learning(title, it.note.strip(), subject=body.subject, tags=body.tags)
        cid = repo.create_recall_card(lid, title, it.note.strip())
        offset = i // per_day
        if offset > 0:
            repo.set_card_due(cid, now + timedelta(days=offset))
        created += 1
    return {"created": created}


class SplitReq(BaseModel):
    text: str


@router.post("/topics/split")
def split_topics(body: SplitReq):
    """Use the local model to extract a list of topics from pasted text (for approval)."""
    llm = get_llm()
    if not llm.status()["available"]:
        return JSONResponse({"error": "no_local_model"}, status_code=503)
    try:
        topics = llm.split_topics(body.text)
    except OllamaError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    return {"topics": topics}
