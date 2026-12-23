"""utils/resolve.py — turn vague human references into a real Discord user.

Master says "ping him", "ping the guy above", "respond to @alex" or pastes a raw
id. This module turns any of those into a concrete user, using (in order):
explicit mentions, a raw snowflake id, the replied-to author, recent channel
authors, the guild member cache, and finally a fetch by id.
"""
from __future__ import annotations

import difflib
import logging
import re
from typing import Any, List, Optional, Tuple

import discord

log = logging.getLogger("resolve")

_PUNCT_RE = re.compile(r"[^\w\s@#.-]")
_WS_RE = re.compile(r"\s+")
_ID_RE = re.compile(r"(?<!\d)(\d{15,25})(?!\d)")

VAGUE_EXACT = {
    "", "him", "her", "them", "they", "he", "she", "it", "that", "this",
    "that guy", "this guy", "that person", "this person", "that user", "this user",
    "the guy", "the person", "the user", "someone", "somebody", "anyone",
    "the one above", "above", "the guy above", "the person above", "previous",
    "last person", "the last person", "the last one", "last one",
    "whoever", "whoever that was", "the same person", "same person",
    "the other one", "other one", "the person i was talking to",
}

VAGUE_HINTS = (
    "above", "last person", "last one", "whoever", "previous", "just talked",
    "just spoke", "same person", "earlier", "that one", "the one who",
    "i was talking to", "i mentioned",
)


def normalize(text: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace."""
    text = _PUNCT_RE.sub(" ", (text or "").lower())
    return _WS_RE.sub(" ", text).strip()


def is_vague(query: str) -> bool:
    """True when the reference does not actually name anybody."""
    q = normalize(query)
    if q in VAGUE_EXACT:
        return True
    return any(hint in q for hint in VAGUE_HINTS)


def strip_filler(query: str) -> str:
    """Drop filler words in front of a name ("to alex" → "alex")."""
    q = normalize(query)
    changed = True
    while changed:
        changed = False
        for prefix in (
            "to ", "at ", "the user ", "user ", "the member ", "member ",
            "guy named ", "person named ", "named ", "called ",
        ):
            if q.startswith(prefix):
                q = q[len(prefix):].strip()
                changed = True
    return q


def extract_id(text: str) -> Optional[int]:
    """First snowflake-looking number in the text, if any."""
    match = _ID_RE.search(text or "")
    return int(match.group(1)) if match else None


def display_name(user: Any) -> str:
    for attr in ("display_name", "global_name", "name"):
        value = getattr(user, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return str(getattr(user, "id", "unknown"))


def _names(user: Any) -> List[str]:
    names: List[str] = []
    for attr in ("display_name", "global_name", "name", "nick"):
        value = getattr(user, attr, None)
        if isinstance(value, str) and value.strip():
            names.append(value.strip())
    return names


def name_score(query: str, user: Any) -> float:
    """0.0 (no relation) … 1.0 (exact name match)."""
    q = normalize(query)
    if not q:
        return 0.0
    best = 0.0
    for name in _names(user):
        n = normalize(name)
        if not n:
            continue
        if n == q:
            return 1.0
        if n.startswith(q) or q.startswith(n):
            best = max(best, 0.9)
        elif q in n:
            best = max(best, 0.82)
        else:
            best = max(best, difflib.SequenceMatcher(None, q, n).ratio() * 0.8)
    return best


async def _reply_author(message: discord.Message, self_id: int) -> Optional[Any]:
    reference = getattr(message, "reference", None)
    if reference is None:
        return None
    target = reference.resolved
    if isinstance(target, discord.Message):
        return target.author if target.author.id != self_id else None
    if not reference.message_id:
        return None
    try:
        fetched = await message.channel.fetch_message(reference.message_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return None
    return fetched.author if fetched.author.id != self_id else None


async def recent_authors(channel: Any, limit: int, self_id: int) -> List[Any]:
    """Distinct authors in the channel, newest first, excluding ourselves."""
    authors: List[Any] = []
    seen = set()
    try:
        async for msg in channel.history(limit=limit):
            author = getattr(msg, "author", None)
            if author is None or author.id == self_id or author.id in seen:
                continue
            seen.add(author.id)
            authors.append(author)
    except (discord.Forbidden, discord.HTTPException):
        log.debug("cannot read history in channel %s", getattr(channel, "id", "?"))
    return authors


def member_pool(message: discord.Message) -> List[Any]:
    guild = getattr(message, "guild", None)
    if guild is None:
        return []
    try:
        return list(guild.members)
    except Exception:  # pragma: no cover - defensive
        return []


async def _lookup_id(bot: Any, message: discord.Message, user_id: int) -> Optional[Any]:
    guild = getattr(message, "guild", None)
    if guild is not None:
        member = guild.get_member(user_id)
        if member is not None:
            return member
    user = bot.get_user(user_id)
    if user is not None:
        return user
    try:
        return await bot.fetch_user(user_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return None


async def resolve_user(
    bot: Any,
    message: discord.Message,
    query: str,
    *,
    history_limit: int = 30,
) -> Tuple[Optional[Any], str]:
    """Best guess for who master means. Returns ``(user, human reason)``."""
    self_id = bot.user.id
    raw = query or ""

    # 1. an explicit mention always wins — no id needed from master
    for user in getattr(message, "mentions", []) or []:
        if user.id != self_id:
            return user, "the mention in your message"

    # 2. a raw snowflake id anywhere in the text
    maybe_id = extract_id(raw)
    if maybe_id is not None and maybe_id != self_id:
        found = await _lookup_id(bot, message, maybe_id)
        if found is not None:
            return found, f"the id {maybe_id}"

    reply_author = await _reply_author(message, self_id)
    authors = await recent_authors(message.channel, history_limit, self_id)
    pool = member_pool(message)

    q = strip_filler(raw)

    # 3. vague reference → replied-to person, else whoever spoke last
    if is_vague(q):
        if reply_author is not None:
            return reply_author, "the message you replied to"
        if authors:
            return authors[0], "the last person who wrote here"
        others = [m for m in pool if m.id != self_id]
        if len(others) == 1:
            return others[0], "the only member I can see"
        return None, "no idea who you mean"

    # 4. fuzzy name match across every candidate source
    ordered: List[Any] = []
    if reply_author is not None:
        ordered.append(reply_author)
    ordered.extend(authors)
    ordered.extend(pool)

    scored: List[Tuple[float, Any]] = []
    seen = set()
    recent_cutoff = 1 + len(authors)
    for index, user in enumerate(ordered):
        if user is None or user.id == self_id or user.id in seen:
            continue
        seen.add(user.id)
        score = name_score(q, user)
        if score <= 0:
            continue
        if index < recent_cutoff:
            score += 0.05  # people who just spoke are likelier targets
        scored.append((score, user))

    if not scored:
        return None, f"nobody matching '{q}'"

    scored.sort(key=lambda item: item[0], reverse=True)
    best_score, best_user = scored[0]
    if best_score < 0.55:
        return None, f"no close match for '{q}'"
    return best_user, f"best match for '{q}'"
