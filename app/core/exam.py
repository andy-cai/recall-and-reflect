"""Exam-date mode: pure rules, no database.

A subject can carry an optional exam date. While that date is ahead:
- desired retention ramps linearly from the user's target to
  min(EXAM_RETENTION_CAP, target + EXAM_RETENTION_BOOST) over the last
  EXAM_RAMP_DAYS days (full boost on exam day);
- a review-state card is never scheduled later than EXAM_CAP_LEAD_DAYS before
  the exam (so everything gets one last look before it);
- in the final EXAM_PRIORITY_DAYS days, the subject's due cards whose recall
  chance is under EXAM_PRIORITY_RECALL go to the front of the queue.
Once the date has passed, none of this applies.
"""

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Optional

from app.config import (
    EXAM_CAP_LEAD_DAYS, EXAM_PRIORITY_DAYS, EXAM_PRIORITY_RECALL,  # noqa: F401 (re-exported)
    EXAM_RAMP_DAYS, EXAM_RETENTION_BOOST, EXAM_RETENTION_CAP,
)
from app.core.fsrs import ScheduleResult, State


def parse_date(value) -> Optional[date]:
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except (TypeError, ValueError):
        return None


def days_left(exam: Optional[date], today: Optional[date] = None) -> Optional[int]:
    """Whole days until the exam (0 = today, negative = passed)."""
    if exam is None:
        return None
    return (exam - (today or date.today())).days


def exam_retention(target: float, left: Optional[int]) -> float:
    """Desired retention for a card whose subject's exam is `left` days away."""
    if left is None or left < 0 or left >= EXAM_RAMP_DAYS:
        return target
    peak = max(target, min(EXAM_RETENTION_CAP, target + EXAM_RETENTION_BOOST))
    return round(target + (peak - target) * (1 - left / EXAM_RAMP_DAYS), 4)


def exam_cap(exam: Optional[date], now: Optional[datetime] = None) -> Optional[datetime]:
    """Latest allowed due moment before an upcoming exam (None = no cap)."""
    now = now or datetime.now()
    if exam is None or exam < now.date():
        return None
    cap = datetime.combine(exam - timedelta(days=EXAM_CAP_LEAD_DAYS), time(4, 0))
    return cap if cap > now else None


def cap_result(result: ScheduleResult, cap: Optional[datetime], now: datetime) -> ScheduleResult:
    """Pull a review-state schedule back to the cap; (re)learning steps are left alone."""
    if cap is None or result.state != State.REVIEW or result.next_review_at <= cap:
        return result
    days = max(1, round((cap - now).total_seconds() / 86400))
    return replace(result, next_review_at=cap, interval_days=days)


def in_final_stretch(left: Optional[int]) -> bool:
    return left is not None and 0 <= left <= EXAM_PRIORITY_DAYS

