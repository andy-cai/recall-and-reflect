"""FastAPI application: API routers + the static SPA, plus startup warm-up."""

import threading
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles

from app.api import assistant, capture, knowledge_map, learnings, review, settings as settings_api, stats, teach
from app.api import data as data_api
from app.api import scheduler as scheduler_api
from app.config import APP_NAME, APP_VERSION, WEB_DIR
from app.db.backup import backup_if_due
from app.db.database import get_database
from app.db.repository import Repository
from app.services.cloud import get_cloud
from app.services.llm import OllamaError, get_llm
from app.services.notify import ReminderService

_reminder: Optional[ReminderService] = None


def _daily_backup(db) -> None:
    """At most one automatic copy of the database per day; never blocks startup."""
    try:
        backup_if_due(db)
    except Exception:
        pass   # a failed backup must not stop the app; Settings shows the last good one


def _bundled_choices(db) -> None:
    """Give starter-curriculum cards their shipped multiple-choice options if
    they have none yet (seeds/choices/); never blocks or stops startup."""
    try:
        from app.services.choices import apply_bundled_choices
        apply_bundled_choices(Repository(db))
    except Exception:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    db = get_database()  # create schema if needed
    threading.Thread(target=_daily_backup, args=(db,), daemon=True).start()
    threading.Thread(target=_bundled_choices, args=(db,), daemon=True).start()
    repo = Repository()
    saved_model = repo.get_setting("model")
    if saved_model:
        try:
            get_llm().set_model(saved_model)
        except OllamaError:
            pass
    saved_fast = repo.get_setting("fast_model")
    if saved_fast:
        try:
            get_llm().set_fast_model(saved_fast)
        except OllamaError:
            pass
    saved_style = repo.get_setting("gen_style")
    if saved_style:
        get_llm().set_gen_style(saved_style)
    get_cloud().set_enabled(str(repo.get_setting("cloud_enabled", "0")) == "1")
    saved_cloud_model = repo.get_setting("cloud_model")
    if saved_cloud_model:
        get_cloud().set_model(saved_cloud_model)
    threading.Thread(target=get_llm().warm, daemon=True).start()  # warm model off the hot path
    global _reminder
    _reminder = ReminderService(Repository())
    _reminder.start()
    yield
    if _reminder:
        _reminder.stop()


app = FastAPI(title=APP_NAME, version=APP_VERSION, lifespan=lifespan)


@app.middleware("http")
async def no_store(request: Request, call_next):
    """Local single-user app — never let the browser cache stale JS/CSS/JSON."""
    resp = await call_next(request)
    resp.headers["Cache-Control"] = "no-store"
    return resp


app.include_router(capture.router)
app.include_router(review.router)
app.include_router(learnings.router)
app.include_router(stats.router)
app.include_router(settings_api.router)
app.include_router(teach.router)
app.include_router(assistant.router)
app.include_router(knowledge_map.router)
app.include_router(data_api.router)
app.include_router(scheduler_api.router)

# The SPA. Mounted last so /api/* routes take precedence.
app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
