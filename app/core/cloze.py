"""Cloze deletion parsing and rendering.

Anki-style syntax:
    The quick brown {{c1::fox}} jumps over the lazy {{c2::dog}}.
    Optional hint:  {{c1::fox::animal}}  shows "[ animal ]" instead of "[ … ]".

Each distinct cN produces one card. When rendering card N, all cN markers are
blanked; other markers show their text.

Markers are found with a brace-balanced scan, not a regex, so TeX inside a
deletion survives: {{c1::$\\frac{a}{\\sqrt{b}}$}} ends at the *outer* "}}" even
though the TeX itself ends in "}}". A deletion may also sit inside a $…$ span
($\\sigma_y = {{c1::\\sigma_0}} + k/\\sqrt{d}$); the blank is then written in TeX
so the formula still typesets.
"""

import re
from dataclasses import dataclass
from typing import Optional

_OPEN_RE = re.compile(r"\{\{c(\d+)::")
MAX_INDEX = 20


@dataclass
class ClozeCard:
    index: int
    question: str
    answer: str


@dataclass
class Marker:
    start: int          # offset of "{{"
    end: int            # offset just past the closing "}}"
    index: int
    text: str
    hint: str = ""


def _scan_body(source: str, pos: int) -> Optional[int]:
    """From the first character of a deletion's body, return the offset of its
    closing "}}", or None when it never closes. Braces inside the body are
    balanced; a backslash escapes the next character (TeX \\{ and \\})."""
    depth = 0
    i, n = pos, len(source)
    while i < n:
        ch = source[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
            elif source.startswith("}}", i):
                return i
        i += 1
    return None


def _split_hint(body: str) -> tuple[str, str]:
    """Split "text::hint" at the last top-level "::" (outside braces and $…$)."""
    depth, in_math, cut = 0, False, -1
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "$":
            in_math = not in_math
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif ch == ":" and depth == 0 and not in_math and body.startswith("::", i):
            cut = i
            i += 2
            continue
        i += 1
    if cut < 0:
        return body, ""
    return body[:cut], body[cut + 2:]


def find_markers(source: str) -> list[Marker]:
    """Every well-formed {{cN::…}} in the source, in order. Malformed openers
    (never closed) are skipped here and reported by validate_cloze()."""
    out: list[Marker] = []
    pos = 0
    source = source or ""
    while True:
        m = _OPEN_RE.search(source, pos)
        if not m:
            break
        close = _scan_body(source, m.end())
        if close is None:
            pos = m.end()
            continue
        text, hint = _split_hint(source[m.end():close])
        out.append(Marker(m.start(), close + 2, int(m.group(1)), text, hint.strip()))
        pos = close + 2
    return out


def has_cloze(source: str) -> bool:
    return bool(find_markers(source))


def cloze_indices(source: str) -> list[int]:
    return sorted({m.index for m in find_markers(source)})


def validate_cloze(source: str) -> Optional[str]:
    """None when the source is a usable cloze note, else a one-line reason."""
    source = source or ""
    markers = find_markers(source)
    if not markers:
        if "{{c" in source:
            return "A deletion is not closed. Write it as {{c1::text}}."
        return "Mark at least one deletion, like {{c1::text}}."
    if len(_OPEN_RE.findall(source)) != len(markers):
        return "A deletion is not closed or sits inside another. Write each as {{c1::text}}."
    for m in markers:
        if not m.text.strip():
            return f"Deletion c{m.index} is empty."
        if m.index < 1 or m.index > MAX_INDEX:
            return f"Deletion numbers run from c1 to c{MAX_INDEX}."
    return None


def _math_state(source: str, upto: int) -> bool:
    """True when offset `upto` lies inside a $…$ or $$…$$ span."""
    inside = False
    i = 0
    while i < upto:
        ch = source[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "$":
            if source.startswith("$$", i):
                i += 1
            inside = not inside
        i += 1
    return inside


def _tex_text(s: str) -> str:
    return "\\text{" + re.sub(r"[\\{}$%&#_^~]", " ", s) + "}"


def _render(source: str, target_index: int, reveal: bool) -> str:
    source = source or ""
    out: list[str] = []
    last = 0
    for m in find_markers(source):
        out.append(source[last:m.start])
        last = m.end
        if m.index != target_index:
            out.append(m.text)
        elif reveal:
            out.append(f"[{m.text}]")
        elif _math_state(source, m.start):
            out.append("[\\," + (_tex_text(m.hint) if m.hint else "\\ldots") + "\\,]")
        else:
            out.append(f"[ {m.hint} ]" if m.hint else "[ … ]")
    out.append(source[last:])
    return "".join(out)


def extract_cloze_cards(source: str) -> list[ClozeCard]:
    """Parse a cloze source string and return one ClozeCard per unique cN index."""
    by_index: dict[int, list[str]] = {}
    for m in find_markers(source):
        by_index.setdefault(m.index, []).append(m.text)
    return [
        ClozeCard(index=idx, question=_render(source, idx, reveal=False),
                  answer=" / ".join(by_index[idx]))
        for idx in sorted(by_index)
    ]


def render_question(source: str, target_index: int) -> str:
    return _render(source, target_index, reveal=False)


def render_answer(source: str, target_index: int) -> str:
    return _render(source, target_index, reveal=True)
