"""Recall (review) endpoints: queue, AI grading (plain + rubric), rating (FSRS), undo."""

import json
from datetime import datetime
from typing import Optional

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.config import LEECH_LAPSES
from app.core.cloze import render_answer, render_question
from app.core.exam import cap_result
from app.core.fsrs import CardState, State, format_result, preview_intervals
from app.db.models import Question
from app.db.knowledge_map import MapStore
from app.db.repository import Repository
from app.services.choices import build_choices
from app.services.llm import OllamaError, get_llm

router = APIRouter(prefix="/api/review", tags=["review"])


def _serialize(q: Question, title: str, retention: float,
               ideas: Optional[list[dict]] = None, subject: str = "",
               private: bool = False, exam_cap: Optional[datetime] = None,
               weights: Optional[tuple] = None) -> dict:
    if q.card_type == "cloze" and q.cloze_source and q.cloze_index is not None:
        front = render_question(q.cloze_source, q.cloze_index)
        answer = render_answer(q.cloze_source, q.cloze_index)
    else:
        front = q.question
        answer = q.answer

    card = CardState(
        state=State(q.state), stability=q.stability, difficulty=q.difficulty,
        lapses=q.lapses, last_reviewed_at=q.last_reviewed_at, step=q.step,
    )
    preview = preview_intervals(card, retention=retention, weights=weights)
    # an upcoming exam caps the interval; show what the button will really give
    now = datetime.now()
    intervals = {r.name.lower(): format_result(cap_result(res, exam_cap, now))
                 for r, res in preview.items()}

    return {
        "id": q.id,
        "learning_id": q.learning_id,
        "card_type": q.card_type,
        "front": front,
        "answer": answer,
        "reference": q.answer if q.card_type != "cloze" else answer,
        "source": q.cloze_source,
        "title": title,
        "subject": subject,
        "private": private,
        "is_new": q.state == State.NEW,
        "due": q.next_review_at is None or q.next_review_at <= now,   # false = early review
        "lapses": q.lapses,
        "leech": q.lapses >= LEECH_LAPSES,   # keeps slipping: offer a rewrite / suspend
        "intervals": intervals,
        # the rubric for topic-recall cards: reveal checklist + idea-based hints
        "ideas": [{"id": i["id"], "text": i["idea"]} for i in ideas] if ideas else [],
        # solid topics qualify for a teach-back swap-in (stability ≥ 3 weeks)
        "teach_eligible": q.card_type == "recall" and q.stability >= 21,
    }


@router.get("/queue")
def queue(tag: Optional[str] = None, learning_id: Optional[int] = None,
          subject: Optional[str] = None, limit: int = 1000,
          focus: int = 0, mode: Optional[str] = None, node: Optional[int] = None,
          easy: int = 0, ahead: int = 0):
    """ahead=1 adds cards that aren't due yet, after the ones that are."""
    repo = Repository()
    branch = MapStore(repo.db).subtree_learning_ids(node) if node else None
    retention = repo.get_desired_retention()
    weights = repo.get_fsrs_weights()
    if mode == "evening":
        # wind-down: today's misses + today's captures, a small pass before sleep
        due = repo.evening_queue(limit=min(limit, 10))
    else:
        due = repo.get_due_questions(limit=limit, tag=tag, learning_id=learning_id,
                                     subject=subject, focus=bool(focus), learning_ids=branch,
                                     prefer_choice=bool(easy), ahead=bool(ahead))

    titles: dict[int, str] = {}
    subjects: dict[int, str] = {}
    privates: dict[int, bool] = {}
    sched: dict[int, tuple] = {}   # per topic: (retention, due cap) after its subject's exam date
    ideas: dict[int, list[dict]] = {}
    for q in due:
        if q.learning_id not in titles:
            learning = repo.get_learning(q.learning_id)
            titles[q.learning_id] = learning.title if learning else ""
            subjects[q.learning_id] = (learning.subject or "") if learning else ""
            privates[q.learning_id] = learning.private if learning else False
            sched[q.learning_id] = repo.exam_scheduling(q.learning_id)
        if q.card_type == "recall" and q.learning_id not in ideas:
            ideas[q.learning_id] = repo.get_key_ideas(q.learning_id)

    cards = [
        _serialize(q, titles.get(q.learning_id, ""), sched.get(q.learning_id, (retention, None))[0],
                   ideas.get(q.learning_id) if q.card_type == "recall" else None,
                   subjects.get(q.learning_id, ""), privates.get(q.learning_id, False),
                   exam_cap=sched.get(q.learning_id, (retention, None))[1], weights=weights)
        for q in due
    ]
    return {"cards": cards, "llm": get_llm().quick_status()["available"]}


@router.get("/choices")
def choices(question_id: int):
    """Easy session: four options for a question card, stable for the day.
    {"options": null} when the card isn't multiple choice (free recall, cloze,
    a sketch task) or three good wrong answers can't be found."""
    return build_choices(Repository(), question_id)


class GradeReq(BaseModel):
    question_id: int
    recall: str = ""


@router.post("/grade")
def grade(req: GradeReq):
    repo = Repository()
    q = repo.get_question(req.question_id)
    if not q:
        return JSONResponse({"error": "not_found"}, status_code=404)
    llm = get_llm()
    if not llm.status()["available"]:
        return JSONResponse({"error": "no_local_model"}, status_code=503)

    # Topic recall with a rubric → grade per key idea (successive relearning).
    # If rubric grading fails (timeout, truncated/unparseable output), fall back
    # to plain reference grading rather than failing the review.
    if q.card_type == "recall":
        ideas = repo.get_key_ideas(q.learning_id)
        if ideas:
            try:
                return _grade_rubric(repo, llm, q, ideas, req.recall)
            except OllamaError:
                pass

    if q.card_type == "cloze" and q.cloze_source and q.cloze_index is not None:
        front = render_question(q.cloze_source, q.cloze_index)
        reference = render_answer(q.cloze_source, q.cloze_index)
    else:
        front, reference = q.question, q.answer

    try:
        result = llm.grade_recall(front, reference, req.recall)
    except OllamaError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    return result


def _grade_rubric(repo: Repository, llm, q: Question, ideas: list[dict], recall: str):
    learning = repo.get_learning(q.learning_id)
    topic = learning.title if learning else q.question
    graded = llm.grade_rubric(topic, [i["idea"] for i in ideas], recall)  # may raise OllamaError

    results = [
        {"id": idea["id"], "text": idea["idea"], "result": res}
        for idea, res in zip(ideas, graded["results"])
    ]
    hits = sum(1 for r in results if r["result"] == "hit")
    verdict = ("correct" if hits == len(results)
               else "wrong" if not any(r["result"] in ("hit", "partial") for r in results)
               else "partial")

    # Tally per-idea outcomes; a 2-miss streak earns the idea its own drill card.
    drilled = []
    for idea in repo.record_idea_results([{"id": r["id"], "result": r["result"]} for r in results]):
        try:
            card = llm.drill_question(topic, idea["idea"])
        except OllamaError:
            continue
        repo.create_question(q.learning_id, card["question"], card["answer"])
        repo.mark_idea_drilled(idea["id"])
        drilled.append(card["question"])

    missed = [r["text"] for r in results if r["result"] == "miss"]
    return {
        "verdict": verdict,
        "missing": missed[0] if missed else "",
        "poke": graded["poke"],
        "ideas": results,
        "drilled": drilled,
    }


class AnswerReq(BaseModel):
    question_id: int
    rating: int
    recall: Optional[str] = None
    confidence: Optional[int] = None
    ai_verdict: Optional[str] = None
    elapsed_ms: Optional[int] = None
    bury: bool = True   # false for topic-scoped practice sessions
    idea_results: Optional[list[dict]] = None  # rubric outcomes from /grade
    mode: Optional[str] = None  # "choice" = picked from options (Easy session): capped at Good


@router.post("/answer")
def answer(req: AnswerReq):
    repo = Repository()
    q = repo.get_question(req.question_id)
    if not q:
        return JSONResponse({"error": "not_found"}, status_code=404)
    if req.rating not in (1, 2, 3, 4):
        return JSONResponse({"error": "bad_rating"}, status_code=400)

    result = repo.apply_review(
        q, req.rating, recall_text=req.recall, confidence=req.confidence,
        ai_verdict=req.ai_verdict, elapsed_ms=req.elapsed_ms, bury_siblings=req.bury,
        idea_results=json.dumps(req.idea_results) if req.idea_results else None,
        mode="choice" if req.mode == "choice" else None,
    )
    return {
        "interval_days": result.interval_days,
        "interval_label": format_result(result),
        "next_review_at": result.next_review_at.isoformat(),
        "due": repo.get_due_count(),
        "lapses": result.lapses,
        "leech": result.lapses >= LEECH_LAPSES,
        "review_id": result.review_id,
    }


class UndoReq(BaseModel):
    review_id: Optional[int] = None   # from /answer; without one, the latest review


@router.post("/undo")
def undo(req: Optional[UndoReq] = None):
    return {"question_id": Repository().undo_review(req.review_id if req else None)}


class RampReq(BaseModel):
    days: int = 5


@router.post("/ramp")
def ramp(req: RampReq):
    """Welcome-back mode: spread the overdue pile over the next N days,
    keeping today's most-at-risk allotment."""
    return Repository().ramp_backlog(req.days)
