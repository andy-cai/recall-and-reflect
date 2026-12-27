"""Reflect (capture) endpoints: streaming follow-up questions + card generation."""

from typing import Optional

from fastapi import APIRouter
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from app.db.repository import Repository
from app.services.cloud import CloudError, get_cloud
from app.services.embeddings import get_embeddings
from app.services.llm import OllamaError, get_llm

router = APIRouter(prefix="/api/capture", tags=["capture"])


class Msg(BaseModel):
    role: str
    content: str


class CloudIntent(BaseModel):
    """What the cloud gate needs to know. A Reflect session has no saved topic
    yet, so the request states what the topic is going to be."""
    use_cloud: bool = False          # Reflect's per-session Gemini switch
    subject: Optional[str] = None    # the subject typed so far
    private: bool = False            # the topic will be saved private


class FollowupReq(CloudIntent):
    messages: list[Msg]


class CardsReq(CloudIntent):
    transcript: str
    n: int = 4


def cloud_gate(req: CloudIntent) -> tuple[bool, Optional[JSONResponse]]:
    """The server-side wall in front of every capture call that could reach
    Gemini. Returns (use the cloud?, refusal).

    - A People or private topic asking for the cloud is refused with a 403,
      exactly like the card-rewrite endpoint; nothing is sent anywhere.
    - Cloud assist switched off (or no key) on the server: the request is
      answered by the local model, whatever the client asked for.
    Past this gate, CloudAssist._generate still redacts saved People names and
    records the request in the audit log."""
    if not req.use_cloud:
        return False, None
    is_people = (req.subject or "").strip().lower() == "people"
    if is_people or req.private:
        return False, JSONResponse(
            {"error": ("People topics never leave this machine. Switch Reflect to Private."
                       if is_people else
                       "This topic is private and never leaves this machine. Switch Reflect to Private.")},
            status_code=403)
    if not get_cloud().status()["ready"]:
        return False, None
    return True, None


@router.post("/followup")
def followup(req: FollowupReq):
    """The AI's next single follow-up question (plain text). Local model streams;
    cloud mode (explicit, per-session) returns the full text in one body."""
    history = [{"role": m.role, "content": m.content} for m in req.messages]

    use_cloud, refusal = cloud_gate(req)
    if refusal:
        return refusal
    if use_cloud:
        try:
            text = get_cloud().followup(history, get_llm().gen_style)
            return StreamingResponse(iter([text]), media_type="text/plain; charset=utf-8",
                                     headers={"X-RR-Source": "cloud"})
        except CloudError:
            pass   # fall through to the local model

    llm = get_llm()
    if not llm.status()["available"]:
        return JSONResponse({"error": "no_local_model"}, status_code=503)

    def gen():
        try:
            for piece in llm.capture_followup_stream(history):
                yield piece
        except OllamaError:
            return

    return StreamingResponse(gen(), media_type="text/plain; charset=utf-8",
                             headers={"X-RR-Source": "local"})


@router.post("/cards")
def cards(req: CardsReq):
    """Generate draft cards from the capture conversation."""
    n = max(1, min(8, req.n))
    use_cloud, refusal = cloud_gate(req)
    if refusal:
        return refusal
    if use_cloud:
        try:
            return {"cards": get_cloud().generate_cards(req.transcript, n, get_llm().gen_style),
                    "source": "cloud"}
        except CloudError:
            pass   # fall through to the local model
    llm = get_llm()
    if not llm.status()["available"]:
        return JSONResponse({"error": "no_local_model"}, status_code=503)
    try:
        generated = llm.generate_cards(req.transcript, n=n, basic_only=True)
    except OllamaError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    return {"cards": generated, "source": "local"}


class IdeasReq(CloudIntent):
    transcript: str


@router.post("/ideas")
def ideas(req: IdeasReq):
    """Distill the conversation into key ideas, the rubric future recall is graded against."""
    use_cloud, refusal = cloud_gate(req)
    if refusal:
        return refusal
    if use_cloud:
        try:
            return {"ideas": get_cloud().extract_key_ideas(req.transcript, get_llm().gen_style),
                    "source": "cloud"}
        except CloudError:
            pass   # fall through to the local model
    llm = get_llm()
    if not llm.status()["available"]:
        return JSONResponse({"error": "no_local_model"}, status_code=503)
    try:
        extracted = llm.extract_key_ideas(req.transcript)
    except OllamaError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    return {"ideas": extracted, "source": "local"}


class ConnectionsReq(BaseModel):
    text: str


@router.post("/connections")
def connections(req: ConnectionsReq):
    """Stretch connections: which topics the learner already studied are nearest
    to what they're capturing right now. Pure embeddings — no generation, instant."""
    emb = get_embeddings()
    if not emb.model_available():
        return {"connections": []}
    near = emb.nearest_to_text(req.text, k=3, floor=0.55)
    repo = Repository()
    out = []
    for n in near:
        learning = repo.get_learning(n["learning_id"])
        if learning:
            out.append({"id": learning.id, "title": learning.title, "score": n["score"]})
    return {"connections": out}


class PrettifyReq(BaseModel):
    text: str


@router.post("/prettify")
def prettify(req: PrettifyReq):
    """Typeset informal math ('sigma_y = sigma0 + k/sqrt(d)') as $...$ TeX."""
    llm = get_llm()
    if not llm.status()["available"]:
        return {"text": req.text}
    try:
        return {"text": llm.prettify_math(req.text)}
    except OllamaError:
        return {"text": req.text}   # never block the manuscript on this


class SubjectReq(BaseModel):
    transcript: str


@router.post("/subject")
def suggest_subject(req: SubjectReq):
    """Suggest a subject area for what was just captured (prefers existing subjects)."""
    llm = get_llm()
    if not llm.status()["available"]:
        return JSONResponse({"error": "no_local_model"}, status_code=503)
    try:
        subject = llm.suggest_subject(req.transcript, Repository().subject_names())
    except OllamaError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    return {"subject": subject}
