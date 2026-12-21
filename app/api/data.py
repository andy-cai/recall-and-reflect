"""Your data: full JSON export / restore, a CSV of cards, and local backups.

Everything here stays on this machine: the exports are downloads to your own
browser and the backups are files next to the database. They include People
and Private topics, so none of this may be exposed through tools/rr.py or any
cloud path.
"""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse, Response

from app.db import backup
from app.db.database import get_database
from app.db.repository import Repository
from app.services.choices import ChoicesError, import_choices
from app.services.llm import OllamaError, get_llm

router = APIRouter(prefix="/api/data", tags=["data"])


def _attachment(name: str) -> dict:
    return {"Content-Disposition": f'attachment; filename="{name}"'}


def _stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d")


@router.get("/export")
def export_json():
    """Everything as one versioned JSON document (the input to /restore)."""
    return JSONResponse(backup.export_all(get_database()),
                        headers=_attachment(f"recall-and-reflect-{_stamp()}.json"))


@router.get("/export.csv")
def export_csv():
    """Every card as a spreadsheet row."""
    text = "\ufeff" + backup.cards_csv(get_database())   # BOM: Excel reads it as UTF-8
    return Response(text, media_type="text/csv; charset=utf-8",
                    headers=_attachment(f"recall-and-reflect-cards-{_stamp()}.csv"))


@router.get("/status")
def status():
    return backup.backup_status(get_database())


@router.post("/backup")
def backup_now():
    db = get_database()
    try:
        path = backup.backup_database(db)
    except Exception as e:   # disk full, folder not writable…
        return JSONResponse({"error": f"Backup failed: {e}"}, status_code=500)
    return {"file": path.name, **backup.backup_status(db)}


@router.post("/restore")
def restore(doc: Any = Body(...), replace: bool = False):
    """Load an export. 409 when the library isn't empty, unless replace=1 —
    and then a backup of the current database is taken first."""
    db = get_database()
    if replace:
        try:
            backup.backup_database(db)
        except Exception as e:
            return JSONResponse({"error": f"Could not back up first, nothing changed: {e}"},
                                status_code=500)
    try:
        result = backup.restore_all(db, doc, replace=replace)
    except backup.RestoreError as e:
        return JSONResponse({"error": str(e), "occupied": e.occupied},
                            status_code=409 if e.occupied else 400)
    _reload_settings()
    return {"ok": True, **result}


@router.post("/choices")
def import_answer_options(doc: Any = Body(...)):
    """Attach written multiple-choice options to cards (Easy session). The
    file is one you chose in your own browser; see app/services/choices.py
    for the format. Items that don't fit a card are skipped and reported."""
    try:
        return import_choices(Repository(get_database()), doc)
    except ChoicesError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


def _reload_settings() -> None:
    """Restored settings take effect now, not at the next start. The cloud
    switch is not among them: a restore never turns cloud assist on."""
    repo, llm = Repository(), get_llm()
    for key, setter in (("model", llm.set_model), ("fast_model", llm.set_fast_model)):
        value = repo.get_setting(key)
        if value:
            try:
                setter(value)
            except OllamaError:
                pass
    style = repo.get_setting("gen_style")
    if style:
        llm.set_gen_style(style)
