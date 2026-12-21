"""Fit the FSRS-6 parameters to your own review history ("Scheduler fit").

py-fsrs ships an `Optimizer` that trains the 21 parameters on review logs. It
needs torch, which this app does not install by default: the optimiser is an
optional extra (`pip install -r requirements-optimizer.txt`). Without it this
module reports "not installed" and everything else runs on the defaults.

A fit is never taken on trust. Reviews are split by time: the optimiser sees
only the older ones, and both parameter sets then predict the newest
HOLDOUT_FRACTION, which neither was fitted to. The score is log loss (the mean
of -ln p(what actually happened)), computed here in plain Python. Fitted
parameters are stored only if they beat the defaults by MIN_GAIN; otherwise the
app stays as it was.

Only "scored" reviews carry information about forgetting: a review of a card
that had been reviewed before, at least a day earlier (py-fsrs trains on
exactly these and ignores first and same-day reviews for the loss).
"""

import importlib.util
import math
import threading
from datetime import datetime, timezone
from typing import Optional, Sequence

import fsrs as _fsrs

from app.core.fsrs import DEFAULT_WEIGHTS, LEARNING_STEPS, RELEARNING_STEPS, valid_weights
from app.db import fsrs_params
from app.db.database import Database, from_iso, to_iso

# Scored reviews needed before a fit is offered. Below this a held-out fifth is
# a few dozen reviews and the comparison is mostly noise.
MIN_REVIEWS = 200
# Newest share of scored reviews held back to judge the fit.
HOLDOUT_FRACTION = 0.2
# Fitted parameters must cut held-out log loss by at least this share (1%).
MIN_GAIN = 0.01
INSTALL_HINT = "pip install -r requirements-optimizer.txt"

_EPS = 1e-6
_OPTIONAL_MODULES = ("torch", "pandas", "tqdm")

# One review: (card id, rating 1-4, when, as aware UTC).
History = list[tuple[int, int, datetime]]


class OptimizerUnavailable(RuntimeError):
    """torch (or pandas / tqdm) is not installed."""


class NotEnoughReviews(RuntimeError):
    pass


# ---------- availability ----------

def available() -> bool:
    """True if the optional optimiser dependencies are installed. Does not
    import them (torch takes seconds to load)."""
    try:
        return all(importlib.util.find_spec(m) is not None for m in _OPTIONAL_MODULES)
    except (ImportError, ValueError):
        return False


def optimizer_class():
    """py-fsrs's Optimizer, or None when its optional dependencies are missing."""
    if not available():
        return None
    try:
        from fsrs.optimizer import Optimizer
        import fsrs.optimizer as mod
    except Exception:
        return None
    # without torch py-fsrs defines a stub that raises on construction
    return Optimizer if hasattr(mod, "torch") else None


# ---------- review history ----------

def review_history(db: Database) -> History:
    """Every stored review, oldest first."""
    out: History = []
    for r in db.fetch_all("SELECT question_id, rating, reviewed_at FROM reviews ORDER BY reviewed_at, id"):
        when = from_iso(r["reviewed_at"])
        if when is None or r["rating"] not in (1, 2, 3, 4):
            continue
        # stored naive values are local time; aware ones convert as they are
        out.append((int(r["question_id"]), int(r["rating"]), when.astimezone(timezone.utc)))
    out.sort(key=lambda h: h[2])
    return out


def _scored_times(history: History) -> list[datetime]:
    last: dict[int, datetime] = {}
    times = []
    for card_id, _rating, when in history:
        prev = last.get(card_id)
        if prev is not None and (when - prev).days > 0:
            times.append(when)
        last[card_id] = when
    return times


def count_scored(history: History) -> int:
    """Reviews that count towards a fit (see module docstring)."""
    return len(_scored_times(history))


def holdout_cutoff(history: History) -> Optional[datetime]:
    """The moment that splits scored reviews into older (fit) and newest
    HOLDOUT_FRACTION (judge). None if there is nothing to split."""
    times = sorted(_scored_times(history))
    if len(times) < 2:
        return None
    return times[min(len(times) - 1, int(len(times) * (1 - HOLDOUT_FRACTION)))]


# ---------- evaluation (pure Python) ----------

def log_loss(history: History, weights: Sequence[float],
             since: Optional[datetime] = None) -> tuple[Optional[float], int]:
    """Mean log loss of `weights` predicting the scored reviews in `history`
    (only those at or after `since`, if given), and how many were scored.

    Each card's history is replayed from its first review with these weights;
    before every scored review the predicted recall chance p is compared with
    what happened (Again = forgot): loss = -ln(p) if recalled else -ln(1 - p).
    Lower is better; None when nothing was scored."""
    sched = _fsrs.Scheduler(parameters=tuple(weights), enable_fuzzing=False,
                            learning_steps=LEARNING_STEPS, relearning_steps=RELEARNING_STEPS)
    cards: dict[int, "_fsrs.Card"] = {}
    total, n = 0.0, 0
    for card_id, rating, when in sorted(history, key=lambda h: h[2]):
        card = cards.get(card_id)
        if card is None:
            card = _fsrs.Card(card_id=card_id, due=when)
        if (card.last_review is not None and (when - card.last_review).days > 0
                and (since is None or when >= since)):
            p = float(sched.get_card_retrievability(card, when))
            p = min(1 - _EPS, max(_EPS, p))
            total += -math.log(p) if rating > 1 else -math.log(1 - p)
            n += 1
        cards[card_id], _ = sched.review_card(card, _fsrs.Rating(rating), review_datetime=when)
    return (total / n if n else None), n


# ---------- fitting ----------

def _train(optimizer_cls, train: History, n_scored: int) -> Optional[tuple]:
    logs = [_fsrs.ReviewLog(card_id=c, rating=_fsrs.Rating(r), review_datetime=t, review_duration=None)
            for c, r, t in train]
    # py-fsrs returns the defaults untouched when there are fewer scored reviews
    # than one mini-batch (512). A personal history is smaller than that for
    # months, so shrink the batch for this run (at least 4 steps per epoch);
    # the held-out comparison is what guards against a poor small-data fit.
    try:
        import fsrs.optimizer as mod
    except Exception:
        mod = None
    stock = getattr(mod, "mini_batch_size", None)
    try:
        if isinstance(stock, int) and n_scored < stock * 4:
            mod.mini_batch_size = max(32, min(stock, n_scored // 4))
        return valid_weights(optimizer_cls(logs).compute_optimal_parameters())
    finally:
        if stock is not None:
            mod.mini_batch_size = stock


def fit(db: Database, optimizer_cls=None) -> dict:
    """Fit, judge on held-out reviews, store only a winner. Returns the attempt
    record (also saved as the last attempt). Slow: run it off the event loop."""
    history = review_history(db)
    n = count_scored(history)
    if n < MIN_REVIEWS:
        raise NotEnoughReviews(f"{n} of {MIN_REVIEWS} reviews")
    optimizer_cls = optimizer_cls or optimizer_class()
    if optimizer_cls is None:
        raise OptimizerUnavailable(INSTALL_HINT)

    cutoff = holdout_cutoff(history)
    train = [h for h in history if h[2] < cutoff]
    fitted = _train(optimizer_cls, train, count_scored(train))
    loss_default, held_out = log_loss(history, DEFAULT_WEIGHTS, since=cutoff)
    loss_fitted = log_loss(history, fitted, since=cutoff)[0] if fitted else None

    kept = (fitted is not None and loss_fitted is not None and loss_default is not None
            and fitted != tuple(DEFAULT_WEIGHTS)
            and loss_fitted <= loss_default * (1 - MIN_GAIN))
    attempt = {
        "at": to_iso(datetime.now().replace(microsecond=0)),
        "outcome": "kept" if kept else "not_better",
        "reviews": n,
        "held_out": held_out,
        "logloss_default": round(loss_default, 4) if loss_default is not None else None,
        "logloss_fitted": round(loss_fitted, 4) if loss_fitted is not None else None,
    }
    if kept:
        fsrs_params.save_fit(db, {
            "weights": [round(w, 6) for w in fitted],
            "fitted_at": attempt["at"],
            "reviews": n,
            "held_out": held_out,
            "logloss_default": attempt["logloss_default"],
            "logloss_fitted": attempt["logloss_fitted"],
        })
    # a fit that loses leaves whatever was in use (defaults or an earlier fit) alone
    fsrs_params.save_last_attempt(db, attempt)
    return attempt


def reset(db: Database) -> None:
    """Back to py-fsrs defaults. Cards keep their due dates."""
    fsrs_params.clear_fit(db)


# ---------- background job + status ----------

_lock = threading.Lock()
_job = {"running": False, "error": None}


def start_fit(db: Database) -> str:
    """Start a fit on a worker thread. Returns 'started', or why not:
    'running' | 'not_installed' | 'not_enough_reviews'."""
    if not available():
        return "not_installed"
    if count_scored(review_history(db)) < MIN_REVIEWS:
        return "not_enough_reviews"
    with _lock:
        if _job["running"]:
            return "running"
        _job.update(running=True, error=None)

    def work():
        try:
            fit(db)
        except OptimizerUnavailable:
            _job["error"] = "not_installed"
        except Exception as e:                      # surfaced in status, never raised into the server
            _job["error"] = str(e) or type(e).__name__
        finally:
            _job["running"] = False

    threading.Thread(target=work, daemon=True, name="fsrs-fit").start()
    return "started"


def status(db: Database) -> dict:
    n = count_scored(review_history(db))
    current = fsrs_params.load_fit(db)
    out = {
        "available": available(),
        "install_hint": INSTALL_HINT,
        "reviews": n,
        "min_reviews": MIN_REVIEWS,
        "enough": n >= MIN_REVIEWS,
        "running": _job["running"],
        "error": _job["error"],
        "source": "fitted" if current else "default",
        "fit": None,
        "last_attempt": fsrs_params.load_last_attempt(db),
    }
    if current:
        out["fit"] = {k: current.get(k) for k in
                      ("fitted_at", "reviews", "held_out", "logloss_default", "logloss_fitted")}
    return out
