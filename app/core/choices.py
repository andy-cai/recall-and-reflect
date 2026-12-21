"""Multiple-choice options for the Easy session: the pure rules.

Which cards can be answered by picking, how answers are compared, and what
text an option shows. No database or model access here; selection lives in
app/services/choices.py.
"""

import re
from typing import Optional

_SKETCH_RE = re.compile(r"\bsketch\b", re.I)
_ASSOC_RE = re.compile(r"^(🧷 )?your association:", re.I)
_DATED_RE = re.compile(r"^\d{4}-\d{2}-\d{2}: ")

N_DISTRACTORS = 3
_CONTAIN_MIN = 8


def norm(text: Optional[str]) -> str:
    """Case- and whitespace-insensitive form, for comparing answers."""
    return " ".join((text or "").split()).lower()


def norm_question(text: Optional[str]) -> str:
    """Whitespace-normalised (case kept), for matching a card by its question."""
    return " ".join((text or "").split())


def is_sketch(question: Optional[str]) -> bool:
    return bool(_SKETCH_RE.search(question or ""))


def is_people(subject: Optional[str]) -> bool:
    return (subject or "").strip().lower() == "people"


def eligible(card_type: str, question: Optional[str], answer: Optional[str]) -> bool:
    """Plain question cards that aren't paper tasks. Free-recall cards (a
    rubric, not one answer) and cloze cards are never multiple choice."""
    return card_type == "basic" and not is_sketch(question) and bool((answer or "").strip())


def people_direction(question: Optional[str]) -> str:
    """'name' = the story cues the name ("… Who?"); 'story' = the name cues the person."""
    return "name" if (question or "").strip().lower().endswith("who?") else "story"


def people_option(question: Optional[str], answer: Optional[str]) -> str:
    """What a People card shows as an option: the name alone for a "Who?" card
    (the facts under it would give it away), otherwise the story without the
    association and dated update lines."""
    lines = [ln for ln in (answer or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    if people_direction(question) == "name":
        return lines[0].strip()
    kept = [ln for ln in lines if not _ASSOC_RE.match(ln.strip()) and not _DATED_RE.match(ln.strip())]
    return "\n".join(kept or lines).strip()


def clean_distractors(items, correct_forms: list[str]) -> list[str]:
    """Distinct, non-empty distractors, minus any that equal a correct form of
    the answer or contain one (containment only counts for a form long enough
    to be an answer rather than a common word). Order kept."""
    wrong = [norm(c) for c in correct_forms if norm(c)]
    seen: set[str] = set()
    out: list[str] = []
    for item in items or []:
        if not isinstance(item, str):
            continue
        text = item.strip()
        key = norm(text)
        if not key or key in seen:
            continue
        if any(key == w or (len(w) >= _CONTAIN_MIN and w in key) for w in wrong):
            continue
        seen.add(key)
        out.append(text)
    return out
