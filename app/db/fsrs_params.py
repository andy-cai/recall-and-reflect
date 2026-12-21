"""Where the personal FSRS fit lives (settings table, JSON values).

`fsrs_fit`      the parameters in use, present only while a fit is active:
                {"weights": [21 floats], "fitted_at": iso, "reviews": n,
                 "logloss_default": x, "logloss_fitted": y}
`fsrs_fit_last` the outcome of the most recent attempt, kept or not.

Everything that schedules or estimates recall reads the weights through
`load_weights`, so the whole app agrees on one curve. Storing or clearing a fit
never touches cards: their due dates stand, and the parameters in force apply
from each card's next review.
"""

import json
from typing import Optional

from app.core.fsrs import valid_weights
from app.db.database import Database

FIT_KEY = "fsrs_fit"
LAST_KEY = "fsrs_fit_last"


def _get(db: Database, key: str) -> Optional[dict]:
    row = db.fetch_one("SELECT value FROM settings WHERE key = ?", (key,))
    if not row or not row["value"]:
        return None
    try:
        data = json.loads(row["value"])
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _set(db: Database, key: str, data: dict) -> None:
    db.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, json.dumps(data)),
    )


def load_fit(db: Database) -> Optional[dict]:
    """The active fit, or None when the defaults are in use (or the stored
    value is unusable)."""
    fit = _get(db, FIT_KEY)
    if not fit:
        return None
    weights = valid_weights(fit.get("weights"))
    if weights is None:
        return None
    return {**fit, "weights": list(weights)}


def load_weights(db: Database) -> Optional[tuple]:
    """Fitted parameters to pass as `weights=`; None means py-fsrs defaults."""
    fit = load_fit(db)
    return tuple(fit["weights"]) if fit else None


def save_fit(db: Database, fit: dict) -> None:
    if valid_weights(fit.get("weights")) is None:
        raise ValueError("not a valid FSRS-6 parameter set")
    _set(db, FIT_KEY, fit)


def clear_fit(db: Database) -> None:
    db.execute("DELETE FROM settings WHERE key IN (?, ?)", (FIT_KEY, LAST_KEY))


def load_last_attempt(db: Database) -> Optional[dict]:
    return _get(db, LAST_KEY)


def save_last_attempt(db: Database, attempt: dict) -> None:
    _set(db, LAST_KEY, attempt)
