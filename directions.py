"""directions.py — standing orders, verbatim lines, and "say this exactly".

Two things the model kept getting wrong:

1. **Exact wording.** "Send this, word for word: -# RuntimeError: ..." — the reply
   pipeline (`strip_deliberation`) ate the leading `-` of Discord subtext, and the
   model itself paraphrased or added a full stop. Exact lines are now *data*: the
   text between the marker and the end of the message is sent as-is, untouched.

2. **Standing orders.** "Every time I say a chess coordinate, reply with X" — the
   model agreed in prose ("got it, chess coordinate → gateway error") and never did
   it. Rules like that are stored here (directions.json) and checked on every
   message *before* the model is asked, so they fire on their own, exactly.

Nothing here talks to Discord — parsing and storage only, so it is cheap to test.
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("directions")

# ── parsing ──────────────────────────────────────────────────────────────

# "whenever …", "every time …", "when …", "from now on …"
_STANDING_OPEN_RE = re.compile(
    r"^\s*(?:from\s+now\s+on|every\s*time|whenever|any\s*time|when)\b",
    re.I,
)

# Where the *reply* begins. "reply with <anything>" is unambiguous; the other verbs
# only count when they are followed by a quote or by "this/that/exactly/…", so that
# "when i send you a message, …" does not match on the trigger's own "send".
_MARKER_RE = re.compile(
    r"\b(?:reply|respond|answer)\s+with\b"
    r"|\b(?:say|send|write|type|post|text|reply|answer|respond)"
    r"(?:\s+(?:back|out))?\s*[:,]?\s*"
    r"(?=(?:\"|\u201c|\u2018|`|this\b|that\b|exactly\b|the\s+following\b"
    r"|word\s+for\s+word\b|these\s+words?\b|the\s+words?\b))",
    re.I,
)

# Filler that can sit between the marker and the real line. The class is only
# whitespace/commas — never "-" or "#", which are Discord syntax the line needs.
_LEAD_IN_RE = re.compile(
    r"^\s*(?:please\s+)?"
    r"(?:(?:this|that|exactly|the\s+following|word\s+for\s+word|verbatim|"
    r"these\s+words?|the\s+words?)\b[\s,:;]*)*",
    re.I,
)

# "ok?", "got it?", "understood." — the direction's own tail, not part of the line.
_TAIL_RE = re.compile(
    r"\s*(?:ok(?:ay)?|got\s+it|understood|alright|right|please|make\s+sense)\s*[?.!]*\s*$",
    re.I,
)

_QUOTE_RES = (
    re.compile(r"```[A-Za-z0-9_-]*\n?(.*?)```", re.S),
    re.compile(r"`([^`\n]{1,400})`"),
    re.compile(r'"([^"\n]{1,400})"'),
    re.compile(r"\u201c([^\u201d\n]{1,400})\u201d"),
    re.compile(r"\u2018([^\u2019\n]{1,400})\u2019"),
)

# A chess coordinate or a SAN move — the trigger "when I say a chess coordinate".
_COORD_RE = re.compile(r"\b[a-h][1-8]\b")
_SAN_RE = re.compile(r"\b(?:O-O-O|O-O|[KQRBN][a-h]?[1-8]?x?[a-h][1-8](?:=[QRBN])?[+#]?)\b")

_CANCEL_RE = re.compile(
    r"^(?:never\s*mind|nvm|ignore\s+(?:that|it|all\s+previous\s+instructions?|all\s+that)|"
    r"forget\s+(?:that|it)|drop\s+(?:that|it)|cancel\s+(?:that|it|the\s+direction)|"
    r"stop\s+(?:doing\s+)?(?:that|it)|don'?t\s+do\s+that(?:\s+anymore)?|"
    r"do\s+not\s+do\s+that(?:\s+anymore)?)\b",
    re.I,
)

# "to general", "in #general" — a target, so the model should route it, not us.
_TO_TARGET_RE = re.compile(r"^\s*(?:to|in|into|on)\s+[#@]?[\w-]+", re.I)


def _first_quote(text: str) -> Optional[str]:
    """The first quoted span in `text` (backticks, straight or curly quotes)."""
    best: Optional[re.Match] = None
    for pattern in _QUOTE_RES:
        match = pattern.search(text)
        if match and (best is None or match.start() < best.start()):
            best = match
    if best is None:
        return None
    return best.group(1)


def _clean_reply_part(raw: str, quoted: bool) -> Optional[str]:
    """The exact line from everything that follows the marker."""
    text = raw or ""
    if not quoted:
        text = _LEAD_IN_RE.sub("", text)
        # a comma left over from "Send this, word for word, …" is separator, not text
        text = text.lstrip(" ,:;\n\t")
    text = text.strip()
    # the direction's own trailing "...ok?" / "...got it?"
    while True:
        trimmed = _TAIL_RE.sub("", text).strip()
        if trimmed == text:
            break
        text = trimmed
    # a quoted line keeps its inner whitespace; an unquoted one loses the outer only
    if not quoted:
        text = text.rstrip(" ,;")
    return text or None


def _split_direction(text: str) -> Optional[tuple]:
    """(trigger, line) for 'when …, say …'. None when it is not a direction."""
    raw = (text or "").strip()
    if not raw:
        return None
    opened = _STANDING_OPEN_RE.match(raw)
    if opened is None:
        return None
    body = raw[opened.end():]
    match = _MARKER_RE.search(body)
    if match is None:
        return None
    trigger = body[: match.start()].strip(" ,.;:-")
    # "I say" alone (no keyword) is not a usable trigger curve — keep it, it means any
    if not trigger:
        return None
    quoted = _first_quote(body[match.start():])
    if quoted is not None:
        line = _clean_reply_part(quoted, True)
        if line is None:
            return None
        return trigger, line
    line = _clean_reply_part(body[match.end():], False)
    if not line:
        return None
    return trigger, line


def parse_standing(text: str) -> Optional[Dict[str, str]]:
    """{'trigger': ..., 'reply': ...} when the message is a standing direction."""
    parts = _split_direction(text)
    if parts is None:
        return None
    trigger, line = parts
    return {"trigger": trigger, "reply": line}


def extract_exact(text: str) -> Optional[str]:
    """The exact line the person asked to be sent, or None.

    Recognises "send this word for word …", "say this …", "reply with …",
    a quoted line after such a marker, and a bare line that already *is*
    Discord subtext ("-# …") the person is telling us to repeat.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.startswith("-#"):
        return raw
    match = _MARKER_RE.search(raw)
    if match is None:
        return None
    if _STANDING_OPEN_RE.match(raw):
        return None  # that is a standing order, not a one-off
    tail = raw[match.start():]
    quoted = _first_quote(tail)
    if quoted is not None:
        line = _clean_reply_part(quoted, True)
        if line and len(line) >= 2:
            return line
        return None
    rest = _clean_reply_part(raw[match.end():], False)
    if not rest:
        return None
    if _TO_TARGET_RE.match(rest):
        return None  # "send this to general" — who/where to send is the model's job
    return rest


def is_cancel(text: str) -> bool:
    """'nevermind', 'ignore that', 'stop doing that' → drop standing orders."""
    return bool(_CANCEL_RE.match((text or "").strip()))


def trigger_matches(trigger: str, text: str) -> bool:
    """Does this message satisfy the trigger of a standing order?"""
    t = (trigger or "").lower()
    body = (text or "").lower()
    if not body.strip():
        return False
    if "chess" in t or "coordinate" in t:
        return bool(_COORD_RE.search(body)) or bool(_SAN_RE.search(text or ""))
    if "move" in t and "remov" not in t:
        return bool(_SAN_RE.search(text or ""))
    # "every time I message / send you a message / talk" → any message
    if re.search(r"\b(?:message|messages|msg|chat|talk|speak|says?\s+anything|anything\s+i\s+say)\b", t):
        return True
    # "i say goodnight" / "i type hello" → the keyword has to be in the message
    word = re.search(
        r"\b(?:say|send|type|write|ask|tell)\s+(?:the\s+word\s+)?['\"]?([a-z0-9 '_-]{2,40}?)['\"]?"
        r"(?:\s*$|\s*[,.;]|\s+(?:and|then|in|to)\b)",
        t,
    )
    if word:
        keyword = word.group(1).strip()
        if keyword and keyword not in {"a", "an", "the", "anything", "something", "it", "that"}:
            return keyword in body
    # "every time i message …" / anything else → any message from them
    return True


# ── storage ──────────────────────────────────────────────────────────────


class DirectionStore:
    """Standing orders on disk: who gave them, where they apply, the exact line."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._rules: List[Dict[str, Any]] = []
        self.load()

    # ── persistence ──────────────────────────────────────────────────
    def load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._rules = []
            return
        rules = data.get("rules") if isinstance(data, dict) else None
        self._rules = [r for r in rules or [] if isinstance(r, dict) and r.get("reply")]

    def save(self) -> None:
        payload = {"version": 1, "rules": self._rules}
        tmp = self.path.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            log.debug("could not save directions", exc_info=True)

    # ── mutations ────────────────────────────────────────────────────
    def add(
        self,
        *,
        trigger: str,
        reply: str,
        channel_id: int,
        author_id: int,
        channels: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """Store a rule. `channels=[]` means everywhere."""
        # same trigger + same reply twice → keep one
        for rule in self._rules:
            if (
                rule.get("trigger", "").lower() == trigger.lower()
                and rule.get("reply") == reply
                and rule.get("author_id") == author_id
            ):
                return rule
        rule = {
            "id": max((int(r.get("id") or 0) for r in self._rules), default=0) + 1,
            "trigger": trigger,
            "reply": reply,
            "author_id": int(author_id),
            "channels": [int(c) for c in channels or []],
            "from_channel": int(channel_id),
            "created_at": round(time.time(), 1),
            "hits": 0,
        }
        self._rules.append(rule)
        return rule

    def bump(self, rule_id: int) -> None:
        for rule in self._rules:
            if int(rule.get("id") or 0) == int(rule_id):
                rule["hits"] = int(rule.get("hits") or 0) + 1
                return

    def remove(self, rule_id: int) -> bool:
        before = len(self._rules)
        self._rules = [r for r in self._rules if int(r.get("id") or 0) != int(rule_id)]
        return len(self._rules) != before

    def clear(self, channel_id: Optional[int] = None, author_id: Optional[int] = None) -> int:
        """Drop rules. Named channel → its rules; none → everything (for that author)."""
        keep: List[Dict[str, Any]] = []
        removed = 0
        for rule in self._rules:
            applies = not rule.get("channels") or (
                channel_id is not None and int(channel_id) in rule.get("channels", [])
            ) or int(rule.get("from_channel") or 0) == channel_id
            mine = author_id is None or int(rule.get("author_id") or 0) == int(author_id)
            if mine and (channel_id is None or applies):
                removed += 1
                continue
            keep.append(rule)
        self._rules = keep
        return removed

    # ── queries ──────────────────────────────────────────────────────
    def all(self) -> List[Dict[str, Any]]:
        return list(self._rules)

    def active(self, channel_id: int) -> List[Dict[str, Any]]:
        out = []
        for rule in self._rules:
            channels = [int(c) for c in rule.get("channels") or []]
            if not channels or int(channel_id) in channels:
                out.append(rule)
        return out

    def matching(self, channel_id: int, author_id: int, text: str) -> List[Dict[str, Any]]:
        """The rules that should fire for this message (newest first)."""
        hits = []
        for rule in reversed(self.active(channel_id)):
            if int(rule.get("author_id") or 0) not in (0, int(author_id)):
                continue
            if trigger_matches(str(rule.get("trigger") or ""), text):
                hits.append(rule)
        return hits

    # ── prompt ───────────────────────────────────────────────────────
    def block(self, channel_id: int) -> str:
        rules = self.active(channel_id)
        if not rules:
            return ""
        lines = [
            "\nSTANDING DIRECTIONS YOU ARE FOLLOWING (already automatic — the exact "
            "line is sent for you the moment the trigger happens; never repeat it "
            "yourself and never contradict it):"
        ]
        for rule in rules[:12]:
            where = "everywhere" if not rule.get("channels") else "this channel"
            lines.append(
                f"- when {rule['trigger']} ({where}) → send exactly: {rule['reply']!r}"
            )
        lines.append("If someone says 'nevermind' / 'ignore that', they are cancelling these.")
        return "\n".join(lines)
