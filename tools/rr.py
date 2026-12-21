"""rr — read your Recall & Reflect data and edit the map, topics and cards from a shell.

Built for Claude Code (and you): plain-text in, plain-text out, the app's own
rules on every write. Works whether or not the app is running.

    python tools/rr.py map export [--status] [-o FILE]   the map as indented text
    python tools/rr.py map apply FILE [--yes] [--delete]  make the map match FILE
    python tools/rr.py map weak [-n 15]                   weakest items, with paths
    python tools/rr.py topics list [--unplaced] [--search WORDS]
    python tools/rr.py topics show ID
    python tools/rr.py cards export [-o FILE]             question cards as JSON (read-only)
    python tools/rr.py topics export [--id ID]... [-o FILE]   topics as JSON, for editing
    python tools/rr.py topics apply FILE [--yes]          edit topic text and key ideas
    python tools/rr.py cards list [--topic ID]... [--json] [-o FILE]
    python tools/rr.py cards apply FILE [--yes]           edit card text, add cards

`map apply` previews by default and changes nothing; --yes applies, and
--delete is also required when the file drops existing items. `topics apply`
and `cards apply` also preview unless --yes, and apply all of a file or none of it.

Privacy: this tool's output may be read by a cloud model (that's the point of
running it under Claude Code), so it follows the same gates as cloud assist —
People and Private topics are never listed or shown, saved People names are
replaced with [name], and every output is recorded in Settings › Sent to cloud
as "rr CLI". The map, topic text, key ideas and card text are writable. Nothing
here deletes a topic, card or key idea, reschedules a card, or changes a topic's
subject or privacy. Edited key ideas and cards keep their tallies and schedules.
"""

import argparse
import difflib
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.core.choices import eligible                             # noqa: E402
from app.core.fsrs import retrievability                          # noqa: E402
from app.db.database import from_iso                              # noqa: E402
from app.db.knowledge_map import MapStore                         # noqa: E402
from app.db.repository import Repository                          # noqa: E402
from app.services.cloud import redact_people                      # noqa: E402

LOG_MODEL = "rr CLI (external tool)"
REDACTED = "[name]"


class Ctx:
    def __init__(self, repo: Repository | None = None):
        self.repo = repo or Repository()
        self.map = MapStore(self.repo.db)
        self.names = self.repo.people_names()
        self.redacted = 0

    def redact(self, text: str) -> str:
        out, n = redact_people(text or "", self.names)
        self.redacted += n
        return out

    def emit(self, action: str, text: str, out=None) -> None:
        """Print (or write) output and record that it left the app."""
        if out:
            Path(out).write_text(text, encoding="utf-8")
            print(f"wrote {out} ({len(text)} chars)")
        else:
            sys.stdout.write(text if text.endswith("\n") else text + "\n")
        self.repo.log_cloud(f"rr CLI: {action}", LOG_MODEL, len(text), self.redacted, True)


def _hidden_ids(repo: Repository) -> set[int]:
    rows = repo.db.fetch_all(
        "SELECT id FROM learnings WHERE private = 1 OR LOWER(TRIM(COALESCE(subject,''))) = 'people'")
    return {r["id"] for r in rows}


def _recall(repo: Repository) -> dict[int, tuple[int, float | None]]:
    """learning_id -> (card count, mean recall chance of reviewed cards)."""
    now = datetime.now()
    weights = repo.get_fsrs_weights()
    acc: dict[int, list] = {}
    for r in repo.db.fetch_all(
            "SELECT learning_id, state, stability, last_reviewed_at FROM questions WHERE suspended = 0"):
        a = acc.setdefault(r["learning_id"], [0, []])
        a[0] += 1
        last = from_iso(r["last_reviewed_at"])
        if r["state"] >= 1 and r["stability"] > 0 and last:
            a[1].append(retrievability(r["stability"], max(0.0, (now - last).total_seconds() / 86400), weights))
    return {k: (v[0], sum(v[1]) / len(v[1]) if v[1] else None) for k, v in acc.items()}


# ---------- map ----------

def map_export(ctx: Ctx, args) -> int:
    text = ctx.map.export_text(status=args.status, redact=ctx.redact)
    ctx.emit("map export", text, args.output)
    return 0


def map_apply(ctx: Ctx, args) -> int:
    text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
    plan = ctx.map.plan_apply(text, redact=ctx.redact)
    if plan["errors"]:
        print("Not applied. Fix these first:")
        for e in plan["errors"]:
            print("  ✕ " + e)
        return 2
    if not plan["changes"] and not plan["deletes"]:
        print("No changes.")
        return 0
    for c in plan["changes"]:
        print("  " + c)
    for d in plan["deletes"]:
        print("  " + d + "  (linked topics stay in the Library)")
    if not args.yes:
        print(f"\nPreview only: {len(plan['changes'])} change(s), {len(plan['deletes'])} deletion(s). "
              "Re-run with --yes to apply" + (" (and --delete to allow deletions)." if plan["deletes"] else "."))
        return 0
    if plan["deletes"] and not args.delete:
        print("\nNot applied: the file drops existing items. Re-run with --yes --delete if that's intended.")
        return 3
    res = ctx.map.apply_text(text, allow_delete=args.delete, redact=ctx.redact)
    print(f"\nApplied: {res['changes']} change(s), {res['deleted']} item(s) deleted.")
    return 0


def map_weak(ctx: Ctx, args) -> int:
    tree = ctx.map.tree()
    by_id = {n["id"]: n for n in tree["nodes"]}

    def path(n):
        out, cur, g = [], n, 0
        while cur and g < 64:
            out.append(ctx.redact(cur["text"]))
            cur = by_id.get(cur["parent_id"])
            g += 1
        return " › ".join(reversed(out))

    order = {"shaky": 0, "fading": 1, "none": 2, "new": 3, "solid": 4}
    items = [n for n in tree["nodes"] if n["state"] and n["kind"] == "item"]
    items.sort(key=lambda n: (not n["flag"], order[n["state"]], n["r"] if n["r"] is not None else 2))
    lines = [f"{'state':7} {'recall':>6}  item (id)"]
    for n in items[: args.n]:
        r = f"{round(n['r'] * 100)}%" if n["r"] is not None else "-"
        lines.append(f"{n['state'] + ('!' if n['flag'] else ''):7} {r:>6}  {path(n)} (id:{n['id']})")
    roots = [n for n in tree["nodes"] if n["parent_id"] is None and n["kind"] == "item" and n.get("agg")]
    lines.append("")
    lines.append("areas: " + "; ".join(
        f"{ctx.redact(n['text'])} {n['agg']['counts']['solid']}/{n['agg']['total']} solid, "
        f"{n['agg']['counts']['none']} uncovered, {n['agg']['due']} due" for n in roots))
    ctx.emit("map weak", "\n".join(lines))
    return 0


# ---------- topics (read-only) ----------

def topics_list(ctx: Ctx, args) -> int:
    hidden = _hidden_ids(ctx.repo)
    placed = {r["learning_id"] for r in ctx.repo.db.fetch_all("SELECT DISTINCT learning_id FROM map_links")}
    stats = _recall(ctx.repo)
    rows = ctx.repo.db.fetch_all(
        "SELECT id, title, subject FROM learnings WHERE is_active = 1 ORDER BY subject COLLATE NOCASE, title")
    words = [w.lower() for w in (args.search or "").split()]
    lines = [f"{'id':>5}  {'cards':>5}  {'recall':>6}  {'map':3}  subject / title"]
    shown = 0
    for r in rows:
        if r["id"] in hidden or (args.unplaced and r["id"] in placed):
            continue
        hay = f"{r['title']} {r['subject'] or ''}".lower()
        if words and not all(w in hay for w in words):
            continue
        cards, rec = stats.get(r["id"], (0, None))
        lines.append(f"{r['id']:>5}  {cards:>5}  {(str(round(rec * 100)) + '%') if rec is not None else '-':>6}  "
                     f"{'yes' if r['id'] in placed else 'no':3}  {ctx.redact(r['subject'] or '-')} / {ctx.redact(r['title'])}")
        shown += 1
    lines.append(f"\n{shown} topic(s)" + (f"; {len(hidden)} People/Private topic(s) not shown" if hidden else ""))
    ctx.emit("topics list", "\n".join(lines))
    return 0


def topics_show(ctx: Ctx, args) -> int:
    if args.id in _hidden_ids(ctx.repo):
        print("That topic is People or Private: it stays on this machine and isn't shown here.")
        return 4
    learning = ctx.repo.get_learning(args.id)
    if not learning or not learning.is_active:
        print(f"No topic {args.id}.")
        return 1
    cards, rec = _recall(ctx.repo).get(args.id, (0, None))
    ideas = ctx.repo.get_key_ideas(args.id)
    nodes = ctx.map.nodes_for_learning(args.id)
    out = [f"# {ctx.redact(learning.title)}  (id {args.id})",
           f"subject: {ctx.redact(learning.subject or '-')}   cards: {cards}   recall: "
           + (f"{round(rec * 100)}%" if rec is not None else "not reviewed yet"),
           "map: " + ("; ".join(" › ".join(ctx.redact(p) for p in n["path"]) + f" (id:{n['id']})" for n in nodes)
                      if nodes else "not placed"),
           "", ctx.redact(learning.content or "")]
    if ideas:
        out += ["", "key ideas:"] + [f"  - {ctx.redact(i['idea'])}" for i in ideas]
    ctx.emit("topics show", "\n".join(out))
    return 0


# ---------- cards (read-only) ----------

def cards_export(ctx: Ctx, args) -> int:
    """Question cards that can be multiple choice, as JSON: the input for
    writing answer options. The owner imports the result themselves
    (Settings › Your data); nothing here writes."""
    hidden = _hidden_ids(ctx.repo)
    have = {r["question_id"] for r in ctx.repo.db.fetch_all("SELECT question_id FROM question_choices")}
    rows = ctx.repo.db.fetch_all(
        """
        SELECT q.id, q.question, q.answer, q.card_type, l.id AS lid, l.title, l.subject
        FROM questions q JOIN learnings l ON l.id = q.learning_id
        WHERE l.is_active = 1 AND q.suspended = 0 AND q.card_type = 'basic'
        ORDER BY l.subject COLLATE NOCASE, l.title COLLATE NOCASE, q.id
        """)
    cards = [
        {"question_id": r["id"], "topic_id": r["lid"], "topic": ctx.redact(r["title"]),
         "subject": ctx.redact(r["subject"] or ""), "question": ctx.redact(r["question"]),
         "answer": ctx.redact(r["answer"]), "has_choices": r["id"] in have}
        for r in rows
        if r["lid"] not in hidden and eligible(r["card_type"], r["question"], r["answer"])
    ]
    doc = {"format": "recall-and-reflect/cards", "version": 1, "cards": cards}
    ctx.emit("cards export", json.dumps(doc, ensure_ascii=False, indent=1), args.output)
    return 0


# ---------- topic edits ----------

TOPIC_FIELDS = {"id", "rev", "title", "content", "ideas", "why"}


def _topic_rev(title: str, content: str, ideas: list[dict]) -> str:
    """Fingerprint of a topic's text, so an edit can't overwrite a newer one."""
    parts = [title, content] + [f"{i['id']}:{i['idea']}" for i in ideas]
    return hashlib.sha1("\0".join(parts).encode("utf-8")).hexdigest()[:12]


def _changed_bits(old: str, new: str, context: int = 6) -> list[str]:
    """Just the changed stretches of a long text, with a few words either side."""
    a, b = old.split(), new.split()
    out = []
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for group in matcher.get_grouped_opcodes(context):
        i1, i2 = group[0][1], group[-1][2]
        j1, j2 = group[0][3], group[-1][4]
        out += ["  - ... " + " ".join(a[i1:i2]) + " ...", "  + ... " + " ".join(b[j1:j2]) + " ..."]
    return out


def topics_export(ctx: Ctx, args) -> int:
    hidden = _hidden_ids(ctx.repo)
    wanted = args.id or []
    if any(t in hidden for t in wanted):
        print("That topic is People or Private: it stays on this machine and isn't shown here.")
        return 4
    rows = ctx.repo.db.fetch_all("SELECT id, title, content FROM learnings WHERE is_active = 1 ORDER BY id")
    out = []
    for r in rows:
        if r["id"] in hidden or (wanted and r["id"] not in wanted):
            continue
        ideas = ctx.repo.get_key_ideas(r["id"])
        out.append({"id": r["id"], "rev": _topic_rev(r["title"], r["content"], ideas),
                    "title": ctx.redact(r["title"]), "content": ctx.redact(r["content"]),
                    "ideas": [{"id": i["id"], "idea": ctx.redact(i["idea"])} for i in ideas]})
    ctx.emit("topics export", json.dumps(out, ensure_ascii=False, indent=1), args.output)
    return 0


def _clean_text(value, shown: str, label: str, errors: list[str]):
    """New text for a field, or None if it's unchanged or unusable."""
    text = value.strip() if isinstance(value, str) else ""
    if text == shown:                       # came back as shown: keep the original
        return None
    if not text:
        errors.append(f"{label} can't be empty")
    elif REDACTED in text:
        errors.append(f"{label} contains {REDACTED}, which would replace a saved name")
    else:
        return text
    return None


def _plan_topics(ctx: Ctx, data: dict) -> tuple[list[str], list[dict], list[str]]:
    errors: list[str] = []
    edits: list[dict] = []
    out: list[str] = []
    unknown = set(data) - {"edits"}
    if unknown:
        errors.append(f"unknown section(s) {sorted(unknown)}: only edits are supported")
    hidden = _hidden_ids(ctx.repo)
    seen: set[int] = set()
    for e in data.get("edits", []):
        tid = e.get("id")
        topic = None if tid in hidden else ctx.repo.get_learning(tid)
        if not topic or not topic.is_active:   # same answer for a hidden topic as a missing one
            errors.append(f"no topic {tid}")
            continue
        if tid in seen:
            errors.append(f"topic {tid} is edited twice")
            continue
        seen.add(tid)
        extra = set(e) - TOPIC_FIELDS
        if extra:
            errors.append(f"topic {tid}: can't change {sorted(extra)} here")
            continue
        ideas = ctx.repo.get_key_ideas(tid)
        if e.get("rev") != _topic_rev(topic.title, topic.content, ideas):
            errors.append(f"topic {tid} changed since it was exported: export it again")
            continue
        new = {"id": tid, "title": topic.title, "content": topic.content, "ideas": {}, "new_ideas": []}
        lines: list[str] = []
        shown_title = ctx.redact(topic.title)
        if "title" in e:
            text = _clean_text(e["title"], shown_title, f"topic {tid}: title", errors)
            if text:
                new["title"] = text
                lines += [f"  - title: {shown_title}", f"  + title: {text}"]
        if "content" in e:
            shown = ctx.redact(topic.content)
            text = _clean_text(e["content"], shown, f"topic {tid}: content", errors)
            if text:
                new["content"] = text
                lines += ["  content:"] + _changed_bits(shown, text)
        by_id = {i["id"]: i for i in ideas}
        have = {ctx.redact(i["idea"]) for i in ideas}
        for item in e.get("ideas", []):
            iid = item.get("id")
            if iid is None:
                text = item.get("idea").strip() if isinstance(item.get("idea"), str) else ""
                if not text:
                    errors.append(f"topic {tid}: a new key idea can't be empty")
                elif REDACTED in text:
                    errors.append(f"topic {tid}: a new key idea contains {REDACTED}")
                elif text in have:
                    errors.append(f"topic {tid} already has the key idea {text!r}")
                else:
                    have.add(text)
                    new["new_ideas"].append(text)
                    lines.append(f"  + new key idea: {text}")
            elif iid not in by_id:
                errors.append(f"topic {tid} has no key idea {iid}")
            elif iid in new["ideas"]:
                errors.append(f"key idea {iid} is edited twice")
            else:
                shown = ctx.redact(by_id[iid]["idea"])
                text = _clean_text(item.get("idea"), shown, f"key idea {iid}", errors)
                if text:
                    new["ideas"][iid] = text
                    lines += [f"  - key idea: {shown}", f"  + key idea: {text}"]
        if lines:
            edits.append(new)
            out.append(f"edit topic {tid} ({shown_title})")
            if e.get("why"):
                out.append(f"  why: {e['why']}")
            out += lines
    return errors, edits, out


def topics_apply(ctx: Ctx, args) -> int:
    raw = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        print(f"Not applied: the file isn't valid JSON ({exc}).")
        return 2
    if not isinstance(data, dict):
        print('Not applied: expected {"edits": [...]}.')
        return 2
    errors, edits, lines = _plan_topics(ctx, data)
    if errors:
        ctx.emit("topics apply", "\n".join(["Not applied. Fix these first:"] + ["  x " + e for e in errors]))
        return 2
    if not edits:
        print("No changes.")
        return 0
    if not args.yes:
        ctx.emit("topics apply", "\n".join(lines + ["", f"Preview only: {len(edits)} topic(s). Re-run with --yes to apply."]))
        return 0
    ctx.repo.apply_topic_changes(edits)
    print(f"Applied: {len(edits)} topic(s).")
    return 0


# ---------- cards ----------

def _rev(question: str, answer: str) -> str:
    """Fingerprint of a card's text, so an edit can't overwrite a newer one."""
    return hashlib.sha1(f"{question}\0{answer}".encode("utf-8")).hexdigest()[:12]


def _visible_cards(repo: Repository) -> dict[int, dict]:
    """Every card a cloud model may see, by id: never People or Private ones."""
    hidden = _hidden_ids(repo)
    rows = repo.db.fetch_all(
        "SELECT q.id, q.learning_id, q.question, q.answer, q.card_type, q.suspended, "
        "l.title, l.subject, (SELECT COUNT(*) FROM reviews r WHERE r.question_id = q.id) AS reviews "
        "FROM questions q JOIN learnings l ON l.id = q.learning_id "
        "WHERE l.is_active = 1 ORDER BY l.subject COLLATE NOCASE, l.id, q.id")
    return {r["id"]: dict(r) for r in rows if r["learning_id"] not in hidden}


def cards_list(ctx: Ctx, args) -> int:
    topics = args.topic or []
    hidden = _hidden_ids(ctx.repo)
    if any(t in hidden for t in topics):
        print("That topic is People or Private: it stays on this machine and isn't shown here.")
        return 4
    cards = [c for c in _visible_cards(ctx.repo).values() if not topics or c["learning_id"] in topics]
    if args.json:
        text = json.dumps([{
            "id": c["id"], "rev": _rev(c["question"], c["answer"]), "topic": c["learning_id"],
            "topic_title": ctx.redact(c["title"]), "subject": ctx.redact(c["subject"] or ""),
            "type": c["card_type"], "reviews": c["reviews"], "suspended": bool(c["suspended"]),
            "question": ctx.redact(c["question"]), "answer": ctx.redact(c["answer"]),
        } for c in cards], ensure_ascii=False, indent=1)
    else:
        lines = []
        for c in cards:
            note = f"{c['card_type']}, {c['reviews']} review(s)" + (", suspended" if c["suspended"] else "")
            lines += [f"# card {c['id']}  topic {c['learning_id']}: {ctx.redact(c['title'])}  ({note})",
                      "Q: " + ctx.redact(c["question"]), "A: " + ctx.redact(c["answer"]), ""]
        lines.append(f"{len(cards)} card(s)")
        text = "\n".join(lines)
    ctx.emit("cards list", text, args.output)
    return 0


def _plan_cards(ctx: Ctx, data: dict) -> tuple[list[str], list[dict], list[dict], list[str]]:
    """Check a change file against the database. Returns errors, edits, adds, preview lines."""
    cards = _visible_cards(ctx.repo)
    errors: list[str] = []
    edits: list[dict] = []
    adds: list[dict] = []
    out: list[str] = []
    unknown = set(data) - {"edits", "adds"}
    if unknown:
        errors.append(f"unknown section(s) {sorted(unknown)}: only edits and adds are supported")

    seen: set[int] = set()
    for e in data.get("edits", []):
        cid = e.get("id")
        card = cards.get(cid)
        if not card:                        # same answer for a hidden card as a missing one
            errors.append(f"no card {cid}")
            continue
        if cid in seen:
            errors.append(f"card {cid} is edited twice")
            continue
        seen.add(cid)
        if card["card_type"] == "cloze":   # rendered from cloze_source, not the card text
            errors.append(f"card {cid} is a cloze card: edit it in the app")
            continue
        if e.get("rev") != _rev(card["question"], card["answer"]):
            errors.append(f"card {cid} changed since it was listed: list it again")
            continue
        new = {"id": cid, "question": card["question"], "answer": card["answer"]}
        changed = []
        for field in ("question", "answer"):
            if field not in e:
                continue
            value = (e[field] or "").strip() if isinstance(e[field], str) else ""
            shown = ctx.redact(card[field])
            if value == shown:              # came back as shown: keep the original
                continue
            if not value:
                errors.append(f"card {cid}: {field} can't be empty")
            elif REDACTED in value:
                errors.append(f"card {cid}: {field} contains {REDACTED}, which would replace a saved name")
            else:
                new[field] = value
                changed.append((field, shown, value))
        if changed:
            edits.append(new)
            out.append(f"edit card {cid} ({ctx.redact(card['title'])}; {card['reviews']} review(s), schedule kept)")
            if e.get("why"):
                out.append(f"  why: {e['why']}")
            for field, old, value in changed:
                out += [f"  - {field}: {old}", f"  + {field}: {value}"]

    hidden = _hidden_ids(ctx.repo)
    active = {r["id"] for r in ctx.repo.db.fetch_all("SELECT id FROM learnings WHERE is_active = 1")}
    titles = {c["learning_id"]: c["title"] for c in cards.values()}
    existing = {(c["learning_id"], c["question"]) for c in cards.values()}
    for a in data.get("adds", []):
        topic = a.get("topic")
        q = a["question"].strip() if isinstance(a.get("question"), str) else ""
        ans = a["answer"].strip() if isinstance(a.get("answer"), str) else ""
        if topic in hidden or topic not in active:
            errors.append(f"no topic {topic}")
        elif not q or not ans:
            errors.append(f"new card on topic {topic}: question and answer are both required")
        elif REDACTED in q or REDACTED in ans:
            errors.append(f"new card on topic {topic}: contains {REDACTED}")
        elif (topic, q) in existing:
            errors.append(f"topic {topic} already has the card {q!r}")
        else:
            existing.add((topic, q))
            adds.append({"topic": topic, "question": q, "answer": ans})
            title = titles.get(topic) or ctx.repo.get_learning(topic).title
            out.append(f"add card to topic {topic} ({ctx.redact(title)})")
            if a.get("why"):
                out.append(f"  why: {a['why']}")
            out += [f"  + question: {q}", f"  + answer: {ans}"]
    return errors, edits, adds, out


def cards_apply(ctx: Ctx, args) -> int:
    raw = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        print(f"Not applied: the file isn't valid JSON ({exc}).")
        return 2
    if not isinstance(data, dict):
        print('Not applied: expected {"edits": [...], "adds": [...]}.')
        return 2
    errors, edits, adds, lines = _plan_cards(ctx, data)
    if errors:
        ctx.emit("cards apply", "\n".join(["Not applied. Fix these first:"] + ["  x " + e for e in errors]))
        return 2
    if not edits and not adds:
        print("No changes.")
        return 0
    summary = f"{len(edits)} edit(s), {len(adds)} new card(s)"
    if not args.yes:
        ctx.emit("cards apply", "\n".join(lines + ["", f"Preview only: {summary}. Re-run with --yes to apply."]))
        return 0
    ctx.repo.apply_card_changes(edits, adds)
    print(f"Applied: {summary}.")
    return 0


def main(argv=None, ctx: Ctx | None = None) -> int:
    p = argparse.ArgumentParser(prog="rr", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="group", required=True)

    m = sub.add_parser("map", help="the knowledge map").add_subparsers(dest="cmd", required=True)
    e = m.add_parser("export", help="print the map as editable text")
    e.add_argument("--status", action="store_true", help="annotate items with state, recall and due counts")
    e.add_argument("-o", "--output", help="write to a file instead of stdout")
    e.set_defaults(fn=map_export)
    a = m.add_parser("apply", help="make the map match an edited export (previews unless --yes)")
    a.add_argument("file", help="edited export, or - for stdin")
    a.add_argument("--yes", action="store_true", help="apply the changes")
    a.add_argument("--delete", action="store_true", help="allow deleting items missing from the file")
    a.set_defaults(fn=map_apply)
    w = m.add_parser("weak", help="weakest items first, with their paths")
    w.add_argument("-n", type=int, default=15)
    w.set_defaults(fn=map_weak)

    t = sub.add_parser("topics", help="your topics").add_subparsers(dest="cmd", required=True)
    tl = t.add_parser("list", help="id, cards, recall, placed?, subject / title")
    tl.add_argument("--unplaced", action="store_true", help="only topics not in the map")
    tl.add_argument("--search", help="words that must all appear in title or subject")
    tl.set_defaults(fn=topics_list)
    ts = t.add_parser("show", help="one topic: content, key ideas, where it sits in the map")
    ts.add_argument("id", type=int)
    ts.set_defaults(fn=topics_show)
    te = t.add_parser("export", help="topics as JSON, with the revs and key idea ids edits need")
    te.add_argument("--id", type=int, action="append", help="only this topic (repeatable)")
    te.add_argument("-o", "--output", help="write to a file instead of stdout")
    te.set_defaults(fn=topics_export)
    tp = t.add_parser("apply", help="apply a JSON file of topic edits (previews unless --yes)")
    tp.add_argument("file", help='JSON with "edits" [id, rev, title?, content?, ideas?, why?], or -')
    tp.add_argument("--yes", action="store_true", help="apply the changes")
    tp.set_defaults(fn=topics_apply)

    c = sub.add_parser("cards", help="review cards: read, export, edit text, add").add_subparsers(dest="cmd", required=True)
    cl = c.add_parser("list", help="cards with their question and answer")
    cl.add_argument("--topic", type=int, action="append", help="only this topic (repeatable)")
    cl.add_argument("--json", action="store_true", help="JSON, with the rev each edit must quote")
    cl.add_argument("-o", "--output", help="write to a file instead of stdout")
    cl.set_defaults(fn=cards_list)
    ca = c.add_parser("apply", help="apply a JSON file of edits and adds (previews unless --yes)")
    ca.add_argument("file", help='JSON with "edits" [id, rev, question?, answer?, why?] and "adds" [topic, question, answer, why?], or -')
    ca.add_argument("--yes", action="store_true", help="apply the changes")
    ca.set_defaults(fn=cards_apply)

    ce = c.add_parser("export", help="question cards that can be multiple choice, as JSON")
    ce.add_argument("-o", "--output", help="write to a file instead of stdout")
    ce.set_defaults(fn=cards_export)

    args = p.parse_args(argv)
    return args.fn(ctx or Ctx(), args)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):   # Windows consoles default to cp1252; cards hold σ, π, ...
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
