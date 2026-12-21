"""Scheduler fit: personal FSRS parameters (status, run, reset)."""

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.db.repository import Repository
from app.services import optimizer

router = APIRouter(prefix="/api/scheduler", tags=["scheduler"])

_REFUSALS = {
    "not_installed": (501, f"Optimiser not installed ({optimizer.INSTALL_HINT})."),
    "not_enough_reviews": (409, f"Needs {optimizer.MIN_REVIEWS} reviews of cards you'd seen before."),
    "running": (409, "A fit is already running."),
}


@router.get("/fit")
def fit_status():
    """Is the optimiser installed, are there enough reviews, which parameters
    are in use (default / fitted), and how the last fit scored."""
    return optimizer.status(Repository().db)


@router.post("/fit")
def run_fit():
    """Start a fit in the background; poll GET /api/scheduler/fit for the result.
    Fitted parameters are kept only if they predict held-out reviews better."""
    db = Repository().db
    started = optimizer.start_fit(db)
    if started != "started":
        code, message = _REFUSALS[started]
        return JSONResponse({"error": started, "message": message}, status_code=code)
    return JSONResponse({"started": True, **optimizer.status(db)}, status_code=202)


@router.post("/fit/reset")
def reset_fit():
    """Back to the default parameters. Existing due dates are left alone."""
    db = Repository().db
    if optimizer.status(db)["running"]:
        return JSONResponse({"error": "running", "message": _REFUSALS["running"][1]}, status_code=409)
    optimizer.reset(db)
    return optimizer.status(db)
