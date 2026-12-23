"""people.py — a profile for everyone who talks to the bot.

Records who spoke, when, how often, and *how they write* (length, emoji, caps,
questions, laughter, interjections like "hmmmmm" / "mneh", favourite words).
From that it builds a short style hint so replies match the person's personality
and humour instead of using one flat voice for everybody.

Layers
  measured — computed automatically from their messages
  note     — an explicit style note set by master (`set_style` action); wins

Persisted in people.json. No API calls, no extra cost.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("people")

# Words that signal humour / informality when present in a message.
_LAUGH_CUES = (
    "lol", "lmao", "lmfao", "haha", "hehe", "hahah", "rofl", "jaja",
    "😂", "🤣", "💀", "😭", "😹",
)

# Known interjections. Elongated forms ("hmmmmm") are folded to these.
_INTERJECTIONS = {
    "hmm", "hm", "hmmm", "mhm", "mm", "mmm", "meh", "mneh", "mehh", "ugh",
    "uhh", "uh", "eh", "ehh", "ah", "oh", "oof", "welp", "yep", "nope", "nah",
    "lol", "haha", "hehe", "bruh", "ayy", "pfft", "tsk", "huh", "yeah", "yo",
    "mhm", "phew", "yikes", "sheesh", "welp", "hmph", "psh", "tch",
}

_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "\U00002B00-\U00002BFF"
    "]"
)
_WORD_RE = re.compile(r"[a-zA-Z']{2,}")
_REPEAT_RE = re.compile(r"(.)\1{2,}")
_STOPWORDS = {
    "the", "and", "you", "that", "this", "with", "have", "for", "not", "but",
    "are", "was", "were", "what", "when", "why", "how", "your", "yours", "its",
    "it's", "i'm", "you're", "just", "like", "can", "will", "would", "should",
    "could", "about", "there", "their", "them", "then", "than", "from", "they",
    "been", "being", "does", "did", "doing", "into", "out", "get", "got",
    "all", "any", "some", "one", "two", "yes", "okay", "ok", "the", "to",
    "of", "in", "on", "at", "is", "it", "a", "an", "i", "u", "me", "my",
    "we", "us", "so", "if", "do", "be", "as", "by", "or", "no", "up", "am",
    "very", "really", "much", "more", "most", "also", "now", "here", "where",
}

MIN_MESSAGES = 3
MAX_SAMPLES = 3
MAX_SAMPLE_CHARS = 160
MAX_WORD_ENTRIES = 40
MAX_QUIRK_ENTRIES = 12
MAX_NOTE_CHARS = 300


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _fold_elongation(word: str) -> str:
    """'hmmmmm' → 'hm', 'sooooo' → 'so'."""
    return _REPEAT_RE.sub(r"\1", word)


class PeopleStore:
    """Everyone the bot has met, plus how each of them writes."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._people: Dict[str, Dict[str, Any]] = {}
        self.load()

    # ── persistence ─────────────────────────────────────────────────
    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            log.warning("people file unreadable — starting fresh")
            return
        if isinstance(raw, dict):
            self._people = {
                str(k): v
                for k, v in raw.items()
                if str(k).isdigit() and isinstance(v, dict)
            }

    def save(self) -> None:
        try:
            self.path.write_text(
                json.dumps(self._people, ensure_ascii=False), encoding="utf-8"
            )
        except OSError:
            log.warning("could not write people file %s", self.path)

    # ── records ─────────────────────────────────────────────────────
    def _bucket(self, user_id: int, name: str = "") -> Dict[str, Any]:
        key = str(int(user_id))
        record = self._people.get(key)
        if record is None:
            record = {
                "id": int(user_id),
                "name": name or "",
                "first_seen": _now(),
                "last_seen": _now(),
                "messages": 0,
                "chars": 0,
                "emoji": 0,
                "exclaim": 0,
                "question": 0,
                "laugh": 0,
                "lower_start": 0,
                "caps_words": 0,
                "short": 0,
                "long": 0,
                "words": {},
                "quirks": {},
                "samples": [],
                "note": "",
            }
            self._people[key] = record
        record.setdefault("words", {})
        record.setdefault("quirks", {})
        record.setdefault("samples", [])
        record.setdefault("note", "")
        if name:
            record["name"] = name
        return record

    def observe(self, user_id: int, name: str, text: str) -> None:
        """Record one message. Cheap — safe on every incoming message."""
        text = (text or "").strip()
        if not text:
            return
        record = self._bucket(user_id, name)
        record["messages"] = int(record.get("messages", 0)) + 1
        record["chars"] = int(record.get("chars", 0)) + len(text)
        record["last_seen"] = _now()

        lowered = text.lower()
        record["emoji"] = int(record.get("emoji", 0)) + len(_EMOJI_RE.findall(text))
        if "!" in text:
            record["exclaim"] = int(record.get("exclaim", 0)) + 1
        if "?" in text:
            record["question"] = int(record.get("question", 0)) + 1
        if any(cue in lowered for cue in _LAUGH_CUES):
            record["laugh"] = int(record.get("laugh", 0)) + 1
        if text[:1].islower():
            record["lower_start"] = int(record.get("lower_start", 0)) + 1
        if any(word.isupper() and len(word) > 2 for word in text.split()):
            record["caps_words"] = int(record.get("caps_words", 0)) + 1
        if len(text) <= 25:
            record["short"] = int(record.get("short", 0)) + 1
        elif len(text) >= 160:
            record["long"] = int(record.get("long", 0)) + 1

        # favourite words + interjections ("hmmmmm" folds to "hmm")
        words: Dict[str, int] = record["words"]
        quirks: Dict[str, int] = record["quirks"]
        for raw_word in _WORD_RE.findall(lowered):
            if len(raw_word) < 3 or raw_word in _STOPWORDS:
                continue
            folded = _fold_elongation(raw_word)
            if raw_word in _INTERJECTIONS or folded in _INTERJECTIONS:
                key = raw_word if raw_word in _INTERJECTIONS else folded
                quirks[key] = quirks.get(key, 0) + 1
            elif len(raw_word) >= 4:
                words[raw_word] = words.get(raw_word, 0) + 1
        if len(words) > MAX_WORD_ENTRIES:
            top = sorted(words.items(), key=lambda item: item[1], reverse=True)
            record["words"] = dict(top[:MAX_WORD_ENTRIES])
        if len(quirks) > MAX_QUIRK_ENTRIES:
            top = sorted(quirks.items(), key=lambda item: item[1], reverse=True)
            record["quirks"] = dict(top[:MAX_QUIRK_ENTRIES])

        # keep a few short real messages as tone reference
        samples: List[str] = record["samples"]
        if len(text) <= MAX_SAMPLE_CHARS and text not in samples:
            samples.append(text)
            if len(samples) > MAX_SAMPLES:
                del samples[: len(samples) - MAX_SAMPLES]

    # ── queries ─────────────────────────────────────────────────────
    def has(self, user_id: int) -> bool:
        return str(int(user_id)) in self._people

    def get(self, user_id: int) -> Optional[Dict[str, Any]]:
        return self._people.get(str(int(user_id)))

    def count(self) -> int:
        return len(self._people)

    def ids(self) -> List[int]:
        return [int(key) for key in self._people]

    def keep_only(self, ids: Any) -> int:
        """Drop profiles of people this account never talks to.

        Profiling every message in every server filled people.json with
        thousands of strangers; only the master and the allowlist matter.
        """
        keep = {str(int(i)) for i in ids}
        gone = [key for key in self._people if key not in keep]
        for key in gone:
            self._people.pop(key, None)
        if gone:
            self.save()
        return len(gone)

    def set_note(self, user_id: int, note: str, name: str = "") -> None:
        record = self._bucket(user_id, name)
        record["note"] = (note or "").strip()[:MAX_NOTE_CHARS]
        self.save()

    def note_of(self, user_id: int) -> str:
        record = self.get(user_id)
        return record.get("note", "") if record else ""

    def forget(self, user_id: int) -> bool:
        removed = self._people.pop(str(int(user_id)), None) is not None
        if removed:
            self.save()
        return removed

    def describe(self, user_id: int) -> str:
        """Human-readable profile, for `whois` / `people`."""
        record = self.get(user_id)
        if record is None:
            return "no profile yet"
        messages = max(1, int(record.get("messages", 0)))
        avg = int(record.get("chars", 0)) / messages
        parts = [
            f"{record.get('name') or 'unknown'} (id {record.get('id')})",
            f"{messages} message(s), avg {avg:.0f} chars",
        ]
        if record.get("emoji"):
            parts.append(f"emoji {record['emoji'] / messages:.1f}/msg")
        if record.get("laugh"):
            parts.append(f"laughs {record['laugh'] / messages:.0%}")
        quirks = record.get("quirks") or {}
        if quirks:
            top = sorted(quirks.items(), key=lambda item: item[1], reverse=True)[:4]
            parts.append("quirks: " + ", ".join(word for word, _ in top))
        words = record.get("words") or {}
        if words:
            top = sorted(words.items(), key=lambda item: item[1], reverse=True)[:5]
            parts.append("words: " + ", ".join(word for word, _ in top))
        if record.get("note"):
            parts.append(f"style note: {record['note']}")
        return " | ".join(parts)

    def style_hint(self, user_id: int) -> str:
        """Short instruction telling the model how this person writes."""
        record = self.get(user_id)
        if record is None:
            return ""
        note = (record.get("note") or "").strip()
        messages = int(record.get("messages", 0))
        if messages < MIN_MESSAGES and not note:
            return ""

        pieces: List[str] = []
        if messages >= MIN_MESSAGES:
            avg = int(record.get("chars", 0)) / max(1, messages)
            if avg <= 25:
                pieces.append("very short messages")
            elif avg <= 60:
                pieces.append("brief messages")
            elif avg >= 160:
                pieces.append("long, detailed messages")

            ratio = lambda key: int(record.get(key, 0)) / max(1, messages)  # noqa: E731
            if ratio("lower_start") >= 0.6:
                pieces.append("writes lowercase, rarely capitalised")
            if ratio("emoji") >= 0.4 or int(record.get("emoji", 0)) / max(1, messages) >= 0.5:
                pieces.append("uses emoji a lot")
            elif int(record.get("emoji", 0)) == 0 and messages >= 8:
                pieces.append("never uses emoji")
            if ratio("laugh") >= 0.25:
                pieces.append("jokes and laughs often")
            if ratio("exclaim") >= 0.5:
                pieces.append("expressive, lots of !")
            if ratio("question") >= 0.5:
                pieces.append("asks a lot of questions")
            if ratio("caps_words") >= 0.3:
                pieces.append("sometimes types in caps for emphasis")
            if ratio("short") >= 0.7:
                pieces.append("one-liners")

            quirks = record.get("quirks") or {}
            if quirks:
                top = sorted(quirks.items(), key=lambda item: item[1], reverse=True)[:4]
                pieces.append("interjections: " + ", ".join(f"'{w}'" for w, _ in top))
            words = record.get("words") or {}
            if words:
                top = sorted(words.items(), key=lambda item: item[1], reverse=True)[:4]
                pieces.append("favourite words: " + ", ".join(w for w, _ in top))

        hint = ""
        if pieces:
            hint = "How they write: " + "; ".join(pieces) + ". Mirror this rhythm and tone."
        if note:
            hint = (hint + " " if hint else "") + f"Master's style note for them: {note}"
        return hint

    def recent_speakers(self, limit: int = 10) -> List[Dict[str, Any]]:
        records = [r for r in self._people.values() if isinstance(r, dict)]
        records.sort(key=lambda r: r.get("last_seen", ""), reverse=True)
        return records[:limit]
