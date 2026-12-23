"""facts.py — durable things people told the bot to remember about them.

`people.py` learns *how* someone writes (style, humour, quirks). This module is
different: it stores explicit, stable facts — "my timezone is GMT+8", "I main
bedwars", "call me Ash, not Ashley". Those get injected into the system prompt
for that speaker so the bot stops re-asking things it was already told.

Notes to keep it useful rather than a transcript:
- near-duplicates are merged instead of piled up;
- each person is capped, oldest dropped first;
- everything is plain JSON on disk, so a restart loses nothing.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger("facts")

PER_USER_LIMIT = 40
MAX_FACT_CHARS = 240
_SIMILARITY = 0.88

# Auto-extraction limits: how many facts one message may contribute, and how long
# a sentence may be before we stop treating it as "something they told us".
AUTO_MAX_PER_TURN = 3
AUTO_MIN_CHARS = 8
AUTO_MAX_SENTENCE = 240

_PUNCT = re.compile(r"[^\w\s]")
_SPACES = re.compile(r"\s+")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+|\s+[—–]\s+")

# Words too common to identify *which* fact a sentence is about.
_STOPWORDS = {
    "the", "and", "but", "for", "with", "that", "this", "these", "those", "have",
    "has", "had", "was", "were", "are", "you", "your", "yours", "his", "her", "its",
    "our", "their", "them", "they", "not", "from", "about", "into", "really", "very",
    "just", "also", "too", "now", "then", "lol", "lmao", "idk", "btw", "tho", "though",
    "actually", "pretty", "kinda", "sorta", "like",
}
_WORD = re.compile(r"[a-z0-9]+")


def _signature(text: str) -> set:
    """The identifying words of a fact, for spotting the same thing said twice."""
    return {
        word
        for word in _WORD.findall((text or "").lower())
        if len(word) >= 3 and word not in _STOPWORDS
    }


def _overlap(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))

# "remember that…", "keep in mind…", "for the record…" — the person is telling us.
_EXPLICIT = re.compile(
    r"\b(?:remember|note down|note that|keep in mind|don'?t forget|for the record)"
    r"\b[\s:,\-]+(.{3,})",
    re.IGNORECASE,
)

# Third-person or hypothetical tails: "…you know?", "…if that's ok" are not facts.
_TRAILING_ASK = re.compile(
    r"(?i)\b(?:please|pls|thanks|thank you|ok|okay|right|you know|if that'?s ok)\b[\s.!]*$"
)

# Objects that are about *me* rather than a lasting preference: "i love you".
_SECOND_PERSON = re.compile(
    r"(?i)^(?:with |to |about )?(?:you|u|ya|your|ur|this server|this chat)\b"
)

# High-precision first-person statements worth keeping. Each one means the sentence
# itself is the fact ("my timezone is GMT+8"), so we store the sentence, not a fragment.
_STATEMENTS = [
    re.compile(r"\bmy name(?:'s| is)\b", re.I),
    # "call me Ash" yes, "call me when you're free" / "call me an idiot" no
    re.compile(
        r"\b(?:you can )?call me\s+"
        r"(?!(?:when|whenever|if|back|later|tomorrow|tonight|after|before|on|at|in|"
        r"by|please|anytime|crazy|stupid|dumb|insane|weird|an|a|the)\b)",
        re.I,
    ),
    re.compile(r"\bi go by\b", re.I),
    re.compile(r"\bmy (?:nick|nickname|username|handle|tag) is\b", re.I),
    re.compile(r"\bi(?:'m| am) \d{1,2}\s*(?:years? old|y/?o)\b", re.I),
    re.compile(r"\bmy (?:birthday|bday)(?:'s| is)\b", re.I),
    re.compile(r"\bmy time ?zone(?:'s| is)\b", re.I),
    re.compile(r"\bi(?:'m| am)\s+(?:in|on|at)?\s*(?:GMT|UTC)\s*[+-]?\s*\d{1,2}", re.I),
    re.compile(r"\bi live (?:in|at)\b", re.I),
    re.compile(r"\bi(?:'m| am) from\b", re.I),
    re.compile(r"\bi work (?:as|at|in|for)\b", re.I),
    re.compile(r"\bi study\b", re.I),
    re.compile(r"\bi go to\b.+\b(?:school|college|uni|university|class)", re.I),
    re.compile(
        r"\bi have (?:a|an|one|two|three|four|five|\d+)\s+"
        r"(?:cat|dog|bird|hamster|rabbit|bunny|snake|fish|parrot|turtle|pet|puppy|kitten)s?\b",
        re.I,
    ),
    re.compile(r"\bi main\b", re.I),
    re.compile(r"\bi (?:play|played|am playing)\b", re.I),
    re.compile(r"\bi(?:'m| am) learning\b", re.I),
    re.compile(r"\bi speak\b", re.I),
    re.compile(r"\bmy fav(?:ou?rite)?\s+\w+\s+(?:is|are)\b", re.I),
    re.compile(
        r"\bi (?:really |absolutely |kinda |sorta )?"
        r"(?:love|like|hate|dislike|enjoy|prefer|don'?t like|do not like)\b",
        re.I,
    ),
]

# Anything phrased as a question is not a statement of fact.
_QUESTION_START = re.compile(
    r"(?i)^\s*(?:do|does|did|can|could|would|should|will|are|is|am|was|were|have|has|what|"
    r"when|where|who|why|how)\b"
)


def detect_facts(text: str) -> List[str]:
    """Pull durable, first-person facts out of a message (no API call).

    Deliberately conservative: only sentences that either explicitly ask to be
    remembered or match a known "my X is Y / I main X / I'm from X" shape.
    """
    found: List[str] = []
    seen = set()

    for sentence in _SENTENCE_SPLIT.split(text or ""):
        cleaned = _tidy(sentence)
        if len(cleaned) < AUTO_MIN_CHARS or len(cleaned) > AUTO_MAX_SENTENCE:
            continue
        if "?" in cleaned or _QUESTION_START.match(cleaned):
            continue

        explicit = _EXPLICIT.search(cleaned)
        if explicit:
            payload = _tidy(explicit.group(1))
            payload = _TRAILING_ASK.sub("", payload).strip(" .,-")
            key = _normalise(payload)
            if len(key) >= 3 and key not in {"this", "that", "it", "this one"}:
                if key not in seen:
                    seen.add(key)
                    found.append(payload)
                continue

        for pattern in _STATEMENTS:
            match = pattern.search(cleaned)
            if not match:
                continue
            tail = cleaned[match.end():].strip(" .,-!") or cleaned
            if _SECOND_PERSON.match(tail):
                break  # "i love you" / "i like this chat" — not a fact about them
            key = _normalise(cleaned)
            if key not in seen:
                seen.add(key)
                found.append(cleaned)
            break

    return found


def _normalise(text: str) -> str:
    """Comparable form of a fact (case/punctuation/whitespace insensitive)."""
    cleaned = _PUNCT.sub(" ", (text or "").lower().replace("_", " "))
    return _SPACES.sub(" ", cleaned).strip()


def _tidy(text: str) -> str:
    """Keep a fact readable: one line, trimmed, no leading bullet."""
    single = _SPACES.sub(" ", (text or "").replace("\n", " ")).strip()
    single = single.lstrip("-*• ").strip()
    if len(single) > MAX_FACT_CHARS:
        single = single[: MAX_FACT_CHARS - 1].rstrip() + "…"
    return single


class FactStore:
    """Per-user list of remembered facts, persisted to JSON."""

    def __init__(self, path: Path, per_user_limit: int = PER_USER_LIMIT) -> None:
        self.path = Path(path)
        self.per_user_limit = max(1, per_user_limit)
        self._users: Dict[str, Dict[str, Any]] = {}
        self._next_id = 1
        self.load()

    # ── persistence ─────────────────────────────────────────────────
    def load(self) -> None:
        try:
            if not self.path.exists():
                return
            data = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            log.warning("facts.json unreadable — starting empty")
            return
        users = data.get("users") if isinstance(data, dict) else None
        if isinstance(users, dict):
            self._users = {
                str(uid): record
                for uid, record in users.items()
                if isinstance(record, dict)
            }
        highest = 0
        for record in self._users.values():
            for fact in record.get("facts") or []:
                if isinstance(fact, dict):
                    highest = max(highest, int(fact.get("id", 0)))
        self._next_id = max(int(data.get("next_id", 1)) if isinstance(data, dict) else 1,
                            highest + 1)

    def save(self) -> None:
        payload = {"next_id": self._next_id, "users": self._users}
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(payload, indent=1, ensure_ascii=False), "utf-8")
            tmp.replace(self.path)
        except OSError:
            log.exception("Could not save facts.json")

    # ── internals ───────────────────────────────────────────────────
    def _record(self, user_id: int, name: str = "") -> Dict[str, Any]:
        key = str(user_id)
        record = self._users.setdefault(key, {"name": "", "facts": []})
        if name:
            record["name"] = name[:80]
        record.setdefault("facts", [])
        return record

    # ── mutations ───────────────────────────────────────────────────
    def _store(
        self,
        user_id: int,
        fact: str,
        name: str = "",
        source: str = "ask",
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Add or refresh one fact. Returns (item, is_new); (None, False) if unusable."""
        text = _tidy(fact)
        if not text or len(_normalise(text)) < 3:
            return None, False

        record = self._record(user_id, name)
        facts: List[Dict[str, Any]] = record["facts"]
        needle = _normalise(text)
        signature = _signature(text)

        for existing in facts:
            old = _normalise(existing.get("text", ""))
            same = old == needle or difflib.SequenceMatcher(None, old, needle).ratio() >= _SIMILARITY
            if not same and source == "auto":
                # "hey my timezone is GMT+8 lol" and "my timezone is GMT+8" are one fact.
                same = _overlap(signature, _signature(existing.get("text", ""))) >= 0.8
            if same:
                existing["text"] = text  # refresh wording, keep its id
                existing["at"] = time.time()
                if source == "ask":  # an explicit "remember this" outranks a guess
                    existing["source"] = "ask"
                self.save()
                return existing, False

        item = {
            "id": self._next_id,
            "text": text,
            "at": time.time(),
            "source": "ask" if source == "ask" else "auto",
        }
        self._next_id += 1
        facts.append(item)

        # Auto-guessed notes go before the things people explicitly asked for.
        while len(facts) > self.per_user_limit:
            victim = next((f for f in facts if f.get("source") == "auto"), facts[0])
            facts.remove(victim)

        self.save()
        return item, True

    def remember(self, user_id: int, fact: str, name: str = "", source: str = "ask") -> str:
        """Store a fact; returns the message to show the speaker."""
        text = _tidy(fact)
        if not text:
            return "failed: there was nothing to remember."
        if len(_normalise(text)) < 3:
            return "failed: that is too short to be worth remembering."

        item, is_new = self._store(user_id, text, name, source=source)
        if item is None:
            return "failed: that is too short to be worth remembering."
        if not is_new:
            return f"📌 Already had that one, updated it (`#{item['id']}`)."
        note = f"📌 Remembered (`#{item['id']}`)."
        if len(self.facts(user_id)) >= self.per_user_limit:
            note += " Dropped an older note to stay tidy."
        return note

    def auto_remember(self, user_id: int, name: str, text: str) -> List[str]:
        """Silently keep whatever durable facts were just stated. No API call.

        Returns the facts that were genuinely new, so the caller can log them.
        """
        stored: List[str] = []
        for fact in detect_facts(text)[:AUTO_MAX_PER_TURN]:
            item, is_new = self._store(user_id, fact, name, source="auto")
            if item is not None and is_new:
                stored.append(item["text"])
        return stored

    def forget(self, user_id: int, which: str) -> str:
        """Remove a fact by 1-based position, #id, or matching text."""
        record = self._users.get(str(user_id))
        facts: List[Dict[str, Any]] = list((record or {}).get("facts") or [])
        if not facts:
            return "failed: I have nothing remembered for you."

        which = (which or "").strip()
        target: Optional[Dict[str, Any]] = None

        if which:
            digits = which.lstrip("#")
            if digits.isdigit():
                wanted = int(digits)
                # A "#N" form is an id; a bare small number may be a position.
                target = next((f for f in facts if f.get("id") == wanted), None)
                if target is None and wanted <= len(facts):
                    target = facts[wanted - 1]
            if target is None:
                needle = _normalise(which)
                for fact in facts:
                    if needle and needle in _normalise(fact.get("text", "")):
                        target = fact
                        break

        if target is None:
            return f"failed: no remembered fact matched '{which or '(nothing given)'}'."

        record["facts"] = [f for f in facts if f.get("id") != target.get("id")]
        self.save()
        return f"🗑 Forgot `#{target['id']}`: {target.get('text')}"

    def clear(self, user_id: int) -> int:
        record = self._users.get(str(user_id))
        if not record:
            return 0
        count = len(record.get("facts") or [])
        record["facts"] = []
        self.save()
        return count

    # ── queries ────────────────────────────────────────────────────
    def facts(self, user_id: int) -> List[Dict[str, Any]]:
        record = self._users.get(str(user_id)) or {}
        return list(record.get("facts") or [])

    def name(self, user_id: int) -> str:
        return str((self._users.get(str(user_id)) or {}).get("name") or "")

    def count(self) -> int:
        return sum(len(r.get("facts") or []) for r in self._users.values())

    def people(self) -> int:
        return sum(1 for r in self._users.values() if r.get("facts"))

    # ── rendering ──────────────────────────────────────────────────
    def listing(self, user_id: int, name: str = "") -> str:
        facts = self.facts(user_id)
        who = name or self.name(user_id) or "them"
        if not facts:
            return f"I have nothing remembered about {who} yet."
        lines = [f"🧠 **What I remember about {who}**"]
        for index, fact in enumerate(facts, start=1):
            tag = " *(picked up on its own)*" if fact.get("source") == "auto" else ""
            lines.append(f"`{index}.` {fact.get('text')}{tag}")
        return "\n".join(lines)

    def block(self, user_id: int, name: str = "") -> str:
        """Prompt fragment listing the speaker's facts (empty when none)."""
        facts = self.facts(user_id)
        if not facts:
            return ""
        who = name or self.name(user_id) or "this person"
        lines = [
            f"WHAT I ALREADY KNOW ABOUT {who.upper()} "
            "(true — never ask again, never say I don't remember it):"
        ]
        lines.extend(f"- {fact.get('text')}" for fact in facts)
        return "\n".join(lines) + "\n\n"
