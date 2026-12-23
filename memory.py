"""memory.py — conversation memory with per-speaker attribution.

Three layers, all persisted in memory.json:

1. **Recent turns** per channel — the last few messages verbatim, bounded by
   message count *and* a character budget so one huge paste cannot blow up the
   context window.
2. **Digest** — every turn that rolls out of that window is condensed into one
   line (`Name <id>: what they said`) and kept, so the bot remembers the gist of
   older conversation instead of forgetting it outright. Turns that exist but
   do not fit the character budget are digested on the fly too — previously they
   vanished from the prompt with no trace.
3. **Person memory** — a handful of lines per *person* recording what was said
   in OTHER channels/DMs. Without this the bot "forgot" everything the moment
   the conversation moved (DM ↔ server, #general ↔ #trade).

Every user turn records WHO said it. Without that, two people talking to the bot
in one channel became indistinguishable — and the digest used to label every
user message "master", so the bot confused its master with guests.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger("memory")

SCHEMA = 3
MAX_MESSAGES = 80
MAX_CHARS = 16000
DIGEST_LINES = 40
DIGEST_LINE_CHARS = 220
PERSON_LINES = 10
PERSON_LINE_CHARS = 240
PERSON_TEXT_CHARS = 110


class MemoryStore:
    """Rolling per-channel history + digest + per-person cross-chat memory."""

    def __init__(
        self,
        path: Path,
        max_messages: int = MAX_MESSAGES,
        max_chars: int = MAX_CHARS,
    ) -> None:
        self.path = Path(path)
        self.max_messages = max(2, int(max_messages))
        self.max_chars = max(500, int(max_chars))
        self._data: Dict[str, Dict[str, Any]] = {}
        self._people: Dict[str, Dict[str, Any]] = {}
        self.load()

    # ── persistence ──────────────────────────────────────────────────
    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            log.warning("memory file unreadable — starting fresh")
            return
        if not isinstance(raw, dict):
            return

        if isinstance(raw.get("channels"), dict):
            # current format
            self._data = {
                str(k): v for k, v in raw["channels"].items() if isinstance(v, dict)
            }
            people = raw.get("people")
            if isinstance(people, dict):
                self._people = {
                    str(k): v
                    for k, v in people.items()
                    if str(k).lstrip("-").isdigit() and isinstance(v, dict)
                }
            self._scrub()
            return

        # legacy flat format {channel_id: {messages, digest}}: keeps the messages
        # but drops the digest, which wrongly labelled every speaker "master".
        self._data = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        for bucket in self._data.values():
            bucket["digest"] = []
            for message in bucket.get("messages", []):
                message.setdefault("author_name", "")
        self._scrub()
        if self._data:
            log.info("migrated memory to schema %s (old digests dropped)", SCHEMA)

    def _scrub(self) -> None:
        """Drop turns with no known speaker.

        Unattributable user turns are what made the bot credit one person's
        words to another (every legacy turn rendered as "someone"), so they are
        removed rather than guessed at. Assistant turns stay.
        """
        dropped = 0
        cleaned = 0
        for bucket in self._data.values():
            # Only legacy digest lines are poison: they were built from the
            # misattributed history and carry no id ("Ciino: ..."). Current lines look
            # like "Ciino <123>: ..." or "me: ...". Clearing the whole digest on every
            # load destroyed the older-context summary at each restart.
            digest = bucket.get("digest")
            if isinstance(digest, list) and digest:
                kept = [line for line in digest if "<" in line or line.startswith("me:")]
                if len(kept) != len(digest):
                    bucket["digest"] = kept
                    cleaned += 1
            messages = bucket.get("messages")
            if not isinstance(messages, list):
                continue
            kept = []
            for message in messages:
                if not isinstance(message, dict):
                    continue
                if message.get("role") == "user" and not message.get("author_id"):
                    dropped += 1
                    continue
                content = message.get("content") or ""
                if "<｜DSML｜" in content or "<invoke" in content:
                    continue
                kept.append(message)
            bucket["messages"] = kept
        for record in self._people.values():
            lines = record.get("lines")
            if isinstance(lines, list):
                record["lines"] = [
                    line
                    for line in lines
                    if isinstance(line, dict) and (line.get("text") or "").strip()
                ]
        if dropped or cleaned:
            log.info("scrubbed %d unattributable turn(s), reset %d digest(s)", dropped, cleaned)
            self.save()

    def save(self) -> None:
        payload = {
            "version": SCHEMA,
            "channels": self._data,
            "people": self._people,
        }
        try:
            self.path.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
        except OSError:
            log.warning("could not write memory file %s", self.path)

    # ── buckets ──────────────────────────────────────────────────────
    def _bucket(self, channel_id: int) -> Dict[str, Any]:
        key = str(channel_id)
        bucket = self._data.get(key)
        if bucket is None:
            bucket = {"messages": [], "digest": []}
            self._data[key] = bucket
        bucket.setdefault("messages", [])
        bucket.setdefault("digest", [])
        return bucket

    @staticmethod
    def _label(message: Dict[str, Any]) -> str:
        if message.get("role") != "user":
            return "me"
        name = message.get("author_name") or ""
        uid = message.get("author_id")
        if not name and not uid:
            return ""
        return f"{name} <{uid}>" if uid else name

    @classmethod
    def _line_from(cls, message: Dict[str, Any]) -> str:
        """One condensed line for the digest, or "" when unattributable."""
        label = cls._label(message)
        if not label:
            return ""
        text = " ".join(str(message.get("content") or "").split())
        line = f"{label}: {text}"
        if len(line) > DIGEST_LINE_CHARS:
            line = line[: DIGEST_LINE_CHARS - 1] + "…"
        return line

    def add(
        self,
        channel_id: int,
        role: str,
        content: str,
        author_id: Optional[int] = None,
        author_name: str = "",
    ) -> None:
        content = (content or "").strip()
        if not content:
            return
        bucket = self._bucket(channel_id)
        messages: List[Dict[str, Any]] = bucket["messages"]
        entry: Dict[str, Any] = {"role": role, "content": content}
        if role == "user":
            entry["author_id"] = author_id
            entry["author_name"] = (author_name or "").strip() or "someone"
        messages.append(entry)
        self._trim(bucket)

    def _trim(self, bucket: Dict[str, Any]) -> None:
        messages: List[Dict[str, Any]] = bucket["messages"]
        digest: List[str] = bucket["digest"]
        while len(messages) > self.max_messages:
            dropped = messages.pop(0)
            line = self._line_from(dropped)
            if line:
                digest.append(line)
        if len(digest) > DIGEST_LINES:
            del digest[: -DIGEST_LINES]

    # ── history ──────────────────────────────────────────────────────
    def _split(self, bucket: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """(messages too old for the prompt, messages that fit the budget)."""
        messages: List[Dict[str, Any]] = bucket["messages"]
        kept: List[Dict[str, Any]] = []
        total = 0
        index = len(messages)
        for position in range(len(messages) - 1, -1, -1):
            size = len(messages[position].get("content", ""))
            if kept and total + size > self.max_chars:
                break
            kept.append(messages[position])
            total += size
            index = position
        kept.reverse()
        return messages[:index], kept

    def history(self, channel_id: int) -> List[Dict[str, Any]]:
        """Recent messages, newest kept, trimmed to the character budget.

        User turns are prefixed with the speaker's name so the model can tell
        two people apart in a shared channel.
        """
        bucket = self._bucket(channel_id)
        _, trimmed = self._split(bucket)

        labelled: List[Dict[str, Any]] = []
        for message in trimmed:
            content = message.get("content", "")
            if message.get("role") != "user":
                labelled.append({"role": "assistant", "content": content})
                continue
            name = message.get("author_name") or ""
            author_id = message.get("author_id")
            # Never fall back to a bare "someone": an unlabelled user turn is what
            # let the model credit one person's words to another.
            if not name and not author_id:
                continue
            who = f"{name} <{author_id}>" if author_id else name
            labelled.append({"role": "user", "content": f"{who}: {content}"})
        return labelled

    def digest(self, channel_id: int) -> str:
        """Older context: rolled-out digest lines plus anything the budget cut."""
        bucket = self._bucket(channel_id)
        lines: List[str] = list(bucket.get("digest") or [])
        overflow, _ = self._split(bucket)
        for message in overflow:
            line = self._line_from(message)
            if line:
                lines.append(line)
        return "\n".join(lines[-DIGEST_LINES:])

    def speakers(self, channel_id: int) -> List[str]:
        """Names that recently spoke in this channel (most recent last)."""
        bucket = self._bucket(channel_id)
        seen: Dict[str, None] = {}
        for message in bucket["messages"]:
            if message.get("role") == "user":
                name = message.get("author_name")
                if name and message.get("author_id"):
                    seen[f"{name}"] = None
        return list(seen)

    # ── person memory (across channels) ──────────────────────────────
    def remember_exchange(
        self,
        person_id: int,
        person_name: str,
        channel_id: int,
        where: str,
        said: str,
        told: str,
    ) -> None:
        """Keep a one-line note of a chat, so another channel still remembers it."""
        if not person_id:
            return
        said = " ".join(str(said or "").split())[:PERSON_TEXT_CHARS]
        told = " ".join(str(told or "").split())[:PERSON_TEXT_CHARS]
        if not said and not told:
            return
        key = str(int(person_id))
        record = self._people.get(key)
        if record is None:
            record = {"name": person_name or "", "lines": []}
            self._people[key] = record
        if person_name:
            record["name"] = person_name[:80]
        lines: List[Dict[str, Any]] = record.setdefault("lines", [])
        parts = []
        if said:
            parts.append(f'they said "{said}"')
        if told:
            parts.append(f'you said "{told}"')
        text = f"in {where}: " + ", ".join(parts)
        if len(text) > PERSON_LINE_CHARS:
            text = text[: PERSON_LINE_CHARS - 1] + "…"
        lines.append({"ch": int(channel_id), "text": text})
        if len(lines) > PERSON_LINES:
            del lines[: -PERSON_LINES]

    def person_block(
        self, person_id: int, exclude_channel: Optional[int] = None, name: str = ""
    ) -> str:
        """Prompt fragment: what was said with this person in OTHER chats."""
        record = self._people.get(str(int(person_id))) if person_id else None
        if not record:
            return ""
        lines = [
            line.get("text", "")
            for line in record.get("lines") or []
            if line.get("text") and line.get("ch") != exclude_channel
        ]
        if not lines:
            return ""
        who = name or record.get("name") or "this person"
        return (
            f"EARLIER CHATS WITH {str(who).upper()} (your own memory of other "
            "channels/DMs — treat as true):\n"
            + "\n".join(f"- {line}" for line in lines)
            + "\n\n"
        )

    def people_count(self) -> int:
        return sum(1 for record in self._people.values() if record.get("lines"))

    def forget_person(self, person_id: int) -> bool:
        removed = self._people.pop(str(int(person_id)), None) is not None
        return removed

    # ── lifecycle ────────────────────────────────────────────────────
    def clear(self, channel_id: int) -> None:
        """Wipe one channel's history AND the notes taken from that channel."""
        self._data.pop(str(channel_id), None)
        for record in self._people.values():
            lines = record.get("lines")
            if not isinstance(lines, list):
                continue
            kept = [line for line in lines if line.get("ch") != channel_id]
            record["lines"] = kept

    def channels(self) -> int:
        return sum(
            1 for bucket in self._data.values() if bucket.get("messages") or bucket.get("digest")
        )

    def stats(self, channel_id: int) -> str:
        bucket = self._bucket(channel_id)
        overflow, _ = self._split(bucket)
        return (
            f"{len(bucket['messages'])} messages "
            f"({len(overflow)} older, condensed), "
            f"{len(bucket['digest'])} digest lines"
        )
