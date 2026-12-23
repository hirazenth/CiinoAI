"""reminders.py — persistent, natural-language reminders.

The bot is a selfbot: it has no slash commands, so "remind me in 20 minutes to
check the oven" arrives as ordinary chat. This module turns that text into a
due timestamp, stores it on disk (surviving restarts), and main.py runs a small
background loop that fires it back into the channel it was created in.

Parsing is deliberately forgiving and never raises: `parse_when` returns a
`datetime` or `None`, and the caller reports failure instead of crashing.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("reminders")

MIN_DELAY = 5.0                 # refuse "in 1s" — pointless and spammy
MAX_DELAY = 365 * 24 * 3600.0   # a year is plenty
MAX_PER_CHANNEL = 50

_UNIT_SECONDS = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "week": 604800, "weeks": 604800,
}

_DURATION_TOKEN = re.compile(r"(\d+(?:\.\d+)?)\s*([a-z]+)")
_CLOCK = re.compile(
    r"\b(?:at\s+)?(\d{1,2})(?:[:.](\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?\b", re.I
)
_LEAD_WORDS = re.compile(r"^\s*(?:in|after|about|around|for)\s+", re.I)

_WEEKDAYS = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}


def _add_duration(base: datetime, text: str) -> Optional[datetime]:
    """Sum every "<number><unit>" token in `text` ("1h30m" / "2 hours 5 min")."""
    total = 0.0
    found = False
    for amount, unit in _DURATION_TOKEN.findall(text.lower()):
        seconds = _UNIT_SECONDS.get(unit)
        if seconds is None:
            continue
        try:
            total += float(amount) * seconds
        except ValueError:
            continue
        found = True
    if not found or total <= 0:
        return None
    return base + timedelta(seconds=total)


def _clock_time(text: str) -> Optional[tuple]:
    """Return (hour, minute) if `text` contains a wall-clock time."""
    for match in _CLOCK.finditer(text):
        hour_s, minute_s, meridiem = match.group(1), match.group(2), match.group(3)
        # Skip bare years like "2026" and stray numbers used as counts.
        if not minute_s and not meridiem and len(hour_s) > 2:
            continue
        try:
            hour = int(hour_s)
            minute = int(minute_s or 0)
        except ValueError:
            continue
        if meridiem:
            suffix = meridiem.replace(".", "").lower()
            if hour > 12 or hour < 1:
                continue
            if suffix == "pm" and hour != 12:
                hour += 12
            elif suffix == "am" and hour == 12:
                hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    return None


def parse_when(text: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """Best-effort parse of when a reminder is due, or None if unclear."""
    if not text:
        return None
    now = now or datetime.now()
    low = text.lower().strip()

    # ── tomorrow / today / tonight [at 9pm] ──────────────────────────
    day_offset = None
    if re.search(r"\btomorrow\b|\btmr\b", low):
        day_offset = 1
    elif re.search(r"\btonight\b", low):
        day_offset = 0
    elif re.search(r"\btoday\b", low):
        day_offset = 0

    if day_offset is not None:
        clock = _clock_time(low) or ((20, 0) if "tonight" in low else (9, 0))
        target = (now + timedelta(days=day_offset)).replace(
            hour=clock[0], minute=clock[1], second=0, microsecond=0
        )
        if target <= now:
            if day_offset == 1:
                pass  # tomorrow is always future
            else:
                target += timedelta(days=1)
        return target

    # ── "monday at 9" ────────────────────────────────────────────────
    for name, weekday in _WEEKDAYS.items():
        if re.search(rf"\b{name}\b", low):
            clock = _clock_time(low) or (9, 0)
            ahead = (weekday - now.weekday()) % 7 or 7
            return (now + timedelta(days=ahead)).replace(
                hour=clock[0], minute=clock[1], second=0, microsecond=0
            )

    # ── "in 10 minutes" / "10m" ─────────────────────────────────────
    # A duration anywhere in the sentence wins: "check the oven in 10 minutes"
    # must not be read as the clock time 10:00.
    in_duration = re.search(r"\b(?:in|after|within)\s+\d", low)
    duration = _add_duration(now, low)
    if duration is not None and (in_duration or _DURATION_TOKEN.match(low)):
        return duration

    # ── "at 18:30" / "9pm" ──────────────────────────────────────────
    clock = _clock_time(low)
    if clock is not None:
        target = now.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)  # next occurrence
        return target

    return None


def describe_delay(target: datetime, now: Optional[datetime] = None) -> str:
    """Human form of how far away `target` is: "2h 5m", "3d 4h", "45s"."""
    now = now or datetime.now()
    seconds = int((target - now).total_seconds())
    if seconds < 0:
        return "now"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    if minutes:
        return f"{minutes}m {secs}s" if secs and minutes < 5 else f"{minutes}m"
    return f"{secs}s"


def _format_stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%a %d %b %H:%M")


_DAY_WORD = re.compile(r"\b(?:tomorrow|tmr|today|tonight)\b", re.I)
_WEEKDAY_WORD = re.compile(
    r"\b(?:" + "|".join(_WEEKDAYS) + r")\b", re.I
)


def split_when(text: str, now: Optional[datetime] = None):
    """Split "in 10 minutes to check the oven" → (due, "check the oven").

    Returns (None, original text) when no time expression is found. The model is
    asked for separate fields, but people phrase things naturally and often the
    whole sentence lands in one argument.
    """
    if not text or not text.strip():
        return None, ""
    now = now or datetime.now()
    due = parse_when(text, now)
    if due is None:
        return None, text.strip()

    original = text.strip()
    low = original.lower()
    spans = []

    # Duration tokens (with their leading "in"/"after"/"around").
    duration_hits = list(_DURATION_TOKEN.finditer(low))
    duration_hits = [m for m in duration_hits if m.group(2) in _UNIT_SECONDS]
    if duration_hits:
        start = duration_hits[0].start()
        # Extend backwards over "in"/"after"/"around" so it gets removed too.
        lead = re.search(r"\b(?:in|after|around|about|for)\s+$", low[:start])
        if lead:
            start = lead.start()
        spans.append((start, duration_hits[-1].end()))
    else:
        day = _DAY_WORD.search(low) or _WEEKDAY_WORD.search(low)
        if day:
            spans.append((day.start(), day.end()))
        clock = _CLOCK.search(low)
        if clock and (clock.group(2) or clock.group(3)):
            spans.append((clock.start(), clock.end()))

    if not spans:
        return due, original

    start = min(s for s, _ in spans)
    end = max(e for _, e in spans)
    remainder = (original[:start] + " " + original[end:]).strip()
    remainder = re.sub(
        r"^\s*(?:please\s+)?remind\s+(?:me|us)?\s*(?:to|that)?\s*", "", remainder, flags=re.I
    )
    remainder = re.sub(r"^[\s,;:\-–—]*(?:to|that|and)\b\s*", "", remainder, flags=re.I)
    return due, remainder.strip(" ,;:-–—")



class ReminderStore:
    """Reminders kept in a JSON file so they survive a restart."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._items: List[Dict[str, Any]] = []
        self._next_id = 1
        self.load()

    # ── persistence ─────────────────────────────────────────────────
    def load(self) -> None:
        try:
            if not self.path.exists():
                return
            data = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            log.warning("reminders.json unreadable — starting empty")
            return

        items = data.get("items") if isinstance(data, dict) else None
        if isinstance(items, list):
            self._items = [item for item in items if isinstance(item, dict)]
        self._next_id = int(data.get("next_id", 1)) if isinstance(data, dict) else 1
        if self._items:
            highest = max(int(i.get("id", 0)) for i in self._items)
            self._next_id = max(self._next_id, highest + 1)

    def save(self) -> None:
        payload = {"next_id": self._next_id, "items": self._items}
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(payload, indent=1), "utf-8")
            tmp.replace(self.path)
        except OSError:
            log.exception("Could not save reminders.json")

    # ── queries ─────────────────────────────────────────────────────
    def all(self) -> List[Dict[str, Any]]:
        return sorted(self._items, key=lambda item: item.get("due", 0))

    def pending(
        self, channel_id: Optional[int] = None, author_id: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        items = self.all()
        if channel_id is not None:
            items = [i for i in items if i.get("channel_id") == channel_id]
        if author_id is not None:
            items = [i for i in items if i.get("author_id") == author_id]
        return items

    def count(self) -> int:
        return len(self._items)

    # ── mutations ───────────────────────────────────────────────────
    def add(
        self,
        channel_id: int,
        author_id: int,
        text: str,
        due: datetime,
        guild_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        item = {
            "id": self._next_id,
            "channel_id": int(channel_id),
            "guild_id": int(guild_id) if guild_id else None,
            "author_id": int(author_id),
            "text": (text or "").strip(),
            "due": due.timestamp(),
            "created": time.time(),
        }
        self._next_id += 1
        self._items.append(item)
        self.save()
        return item

    def pop_due(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """Remove and return every reminder whose time has come."""
        now = time.time() if now is None else now
        due = [item for item in self._items if item.get("due", 0) <= now]
        if due:
            due_ids = {item.get("id") for item in due}
            self._items = [i for i in self._items if i.get("id") not in due_ids]
            self.save()
        return sorted(due, key=lambda item: item.get("due", 0))

    def cancel(
        self, reminder_id: int, author_id: Optional[int] = None
    ) -> Optional[Dict[str, Any]]:
        """Remove by id. When `author_id` is given, only that person's is removed."""
        for item in list(self._items):
            if item.get("id") != reminder_id:
                continue
            if author_id is not None and item.get("author_id") != author_id:
                return None
            self._items = [i for i in self._items if i.get("id") != reminder_id]
            self.save()
            return item
        return None

    # ── rendering ───────────────────────────────────────────────────
    def listing(self, items: List[Dict[str, Any]]) -> str:
        if not items:
            return "No reminders set."
        now = datetime.now()
        lines = ["⏰ **Reminders**"]
        for item in items:
            due = datetime.fromtimestamp(item.get("due", 0))
            left = describe_delay(due, now)
            lines.append(
                f"`#{item.get('id')}` {_format_stamp(item.get('due', 0))} "
                f"(in {left}) — {item.get('text') or '(no text)'}"
            )
        return "\n".join(lines)
