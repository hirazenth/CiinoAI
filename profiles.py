"""profiles.py — Discord profile snapshots the bot has looked at.

Discord hides a person's "About me" (bio), pronouns, banner, badges and connected
accounts behind the profile endpoint (`GET /users/{id}/profile`) — the plain user
object the bot sees in every message has none of it. This module turns such a
profile into a small JSON-safe dict and keeps what it has seen in `profiles.json`,
so a bio or set of pronouns survives restarts and can be shown back as context.

Nothing here talks to Discord: `snapshot()` only reads attributes off the objects
`discord.py-self` already parsed, which keeps it easy to test offline.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("profiles")

MAX_BIO_CHARS = 700
MAX_BLOCK_BIO = 220
MAX_MUTUAL = 8
MAX_CONNECTIONS = 6
MAX_BADGES = 8

# fields that come fresh from Discord every time a profile is fetched
_FIELDS = (
    "username",
    "global_name",
    "display_name",
    "nick",
    "bio",
    "pronouns",
    "guild_bio",
    "avatar",
    "banner",
    "accent_color",
    "account_created",
    "joined_server",
    "premium_tier",
    "badges",
    "connections",
    "mutual_guilds",
    "mutual_friend_count",
    "bot",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _iso(value: Any) -> Optional[str]:
    """datetime → ISO string; anything else → None."""
    if value is None:
        return None
    try:
        return value.astimezone(timezone.utc).isoformat(timespec="seconds")
    except Exception:
        return None


def _text(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split()) if value else ""
    return text[:limit]


def _multiline(value: Any, limit: int) -> str:
    """Bio-style text: keep the line breaks, cap the length."""
    text = str(value or "").strip()
    return text[:limit]


def _url_of(asset: Any) -> Optional[str]:
    url = getattr(asset, "url", None)
    return str(url) if url else None


def _enum_text(value: Any) -> str:
    """ConnectionType / any enum-ish value → plain text."""
    raw = getattr(value, "value", None)
    return str(raw if raw is not None else (value or ""))


def _as_int(value: Any) -> int:
    """Discord enum values (e.g. PremiumType) → plain int, 0 when unknown."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    raw = getattr(value, "value", value)
    if isinstance(raw, int):
        return raw
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def snapshot(user: Any, profile: Any = None, bot: Any = None) -> Dict[str, Any]:
    """Everything worth keeping about one user.

    `user` is a discord.User/Member the bot already resolved; `profile` is what
    `await user.profile()` returned (optional — without it only the public user
    fields and any bio/pronouns already cached are captured). `bot` is used to put
    names on mutual servers.
    """
    source = profile if profile is not None else user

    meta = getattr(source, "metadata", None)
    bio = getattr(meta, "bio", None) if meta is not None else None
    if not bio:
        bio = getattr(source, "bio", None) or getattr(user, "bio", None) or ""
    pronouns = getattr(meta, "pronouns", None) if meta is not None else None
    if not pronouns:
        pronouns = getattr(source, "pronouns", None) or getattr(user, "pronouns", None)
    if not pronouns and source is not user:
        # UserProfile may expose the metadata privately on some versions
        inner = getattr(source, "_metadata", None)
        pronouns = getattr(inner, "pronouns", None) if inner is not None else None

    data: Dict[str, Any] = {
        "id": int(getattr(user, "id", 0) or getattr(source, "id", 0) or 0),
        "username": str(getattr(user, "name", "") or getattr(source, "name", "") or ""),
        "global_name": str(
            getattr(user, "global_name", "") or getattr(source, "global_name", "") or ""
        ),
        "display_name": str(
            getattr(user, "display_name", "") or getattr(source, "display_name", "") or ""
        ),
        "nick": str(getattr(user, "nick", "") or getattr(source, "nick", "") or ""),
        "bio": _multiline(bio, MAX_BIO_CHARS),
        "pronouns": _text(pronouns, 60),
        "guild_bio": _multiline(
            getattr(source, "guild_bio", None) or getattr(user, "guild_bio", None),
            MAX_BIO_CHARS,
        ),
        "avatar": _url_of(getattr(user, "display_avatar", None) or getattr(user, "avatar", None)),
        "banner": _url_of(
            getattr(source, "display_banner", None)
            or getattr(source, "banner", None)
            or getattr(user, "display_banner", None)
            or getattr(user, "banner", None)
        ),
        "accent_color": None,
        "account_created": _iso(getattr(user, "created_at", None)),
        "joined_server": _iso(getattr(user, "joined_at", None)),
        "premium_tier": _as_int(getattr(source, "premium_type", 0))
        or _as_int(getattr(user, "premium_type", 0)),
        "bot": bool(getattr(user, "bot", False)),
        "badges": [],
        "connections": [],
        "mutual_guilds": [],
        "mutual_friend_count": None,
    }

    colour = getattr(source, "accent_colour", None) or getattr(source, "accent_color", None)
    value = getattr(colour, "value", colour)
    if isinstance(value, int):
        data["accent_color"] = value

    for badge in (getattr(source, "badges", None) or [])[:MAX_BADGES]:
        label = getattr(badge, "description", "") or str(badge or "")
        if label:
            data["badges"].append(_text(label, 60))

    for connection in (getattr(source, "connections", None) or [])[:MAX_CONNECTIONS]:
        kind = _enum_text(getattr(connection, "type", "") or "")
        name = getattr(connection, "name", "") or ""
        label = f"{kind}: {name}" if kind and name else (name or kind)
        if label:
            data["connections"].append(_text(label, 80))

    for mutual in (getattr(source, "mutual_guilds", None) or []):
        if len(data["mutual_guilds"]) >= MAX_MUTUAL:
            break
        guild_id = getattr(mutual, "id", None)
        guild = None
        if bot is not None and guild_id is not None:
            try:
                guild = bot.get_guild(int(guild_id))
            except Exception:
                guild = None
        label = getattr(guild, "name", None) or f"server {guild_id}"
        nickname = getattr(mutual, "nick", None)
        if nickname:
            label += f" (as {nickname})"
        data["mutual_guilds"].append(label)

    count = getattr(source, "mutual_friends_count", None)
    if isinstance(count, int):
        data["mutual_friend_count"] = count

    return data


def describe(record: Dict[str, Any]) -> str:
    """Human/model readable summary of one stored profile."""
    if not record:
        return "no profile stored for that person"
    lines: List[str] = []

    display = record.get("display_name") or record.get("global_name") or ""
    username = record.get("username") or ""
    header = display or username or "unknown"
    if username and username != header:
        header += f" (@{username})"
    header += f" — id {record.get('id', '?')}"
    if record.get("bot"):
        header += " · bot account"
    lines.append(header)

    if record.get("pronouns"):
        lines.append(f"pronouns: {record['pronouns']}")
    if record.get("bio"):
        lines.append("bio: " + record["bio"])
    else:
        lines.append("bio: (none set)")
    if record.get("guild_bio"):
        lines.append(f"server bio: {record['guild_bio']}")

    extras: List[str] = []
    tier = record.get("premium_tier")
    if isinstance(tier, int) and tier > 0:
        extras.append("Nitro")
    if record.get("badges"):
        extras.append("badges: " + ", ".join(record["badges"][:6]))
    if record.get("connections"):
        extras.append("linked: " + ", ".join(record["connections"]))
    if extras:
        lines.append(" · ".join(extras))

    if record.get("mutual_guilds"):
        prefix = "mutual servers"
        count = record.get("mutual_friend_count")
        if isinstance(count, int):
            prefix += f" (and {count} mutual friend(s))"
        lines.append(prefix + ": " + ", ".join(record["mutual_guilds"]))

    when = []
    if record.get("account_created"):
        when.append("account created " + record["account_created"][:10])
    if record.get("joined_server"):
        when.append("joined here " + record["joined_server"][:10])
    if record.get("fetched_at"):
        when.append("profile looked up " + record["fetched_at"][:10])
    if when:
        lines.append(" · ".join(when))

    return "\n".join(lines)


class ProfileStore:
    """profiles.json — what the bot has seen of everyone's Discord profile."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._profiles: Dict[str, Dict[str, Any]] = {}
        self.load()

    # ── persistence ─────────────────────────────────────────────────
    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            log.warning("profiles file unreadable — starting fresh")
            return
        if isinstance(raw, dict):
            self._profiles = {
                str(k): v
                for k, v in raw.items()
                if str(k).isdigit() and isinstance(v, dict)
            }

    def save(self) -> None:
        try:
            self.path.write_text(
                json.dumps(self._profiles, ensure_ascii=False), encoding="utf-8"
            )
        except OSError:
            log.warning("could not write profiles file %s", self.path)

    # ── records ─────────────────────────────────────────────────────
    def remember(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Store (merge) one snapshot from `snapshot()`. Returns the record."""
        try:
            user_id = int(data.get("id") or 0)
        except (TypeError, ValueError):
            user_id = 0
        if not user_id:
            return {}
        key = str(user_id)
        record = self._profiles.get(key)
        if record is None:
            record = {"id": user_id}
            self._profiles[key] = record
        for field in _FIELDS:
            if field in data and data[field] is not None:
                record[field] = data[field]
        # keep the best name we know even if this fetch left it blank
        if not record.get("display_name"):
            record["display_name"] = record.get("global_name") or record.get("username") or ""
        record["fetched_at"] = _now()
        self.save()
        return record

    def get(self, user_id: int) -> Optional[Dict[str, Any]]:
        try:
            return self._profiles.get(str(int(user_id)))
        except (TypeError, ValueError):
            return None

    def count(self) -> int:
        return len(self._profiles)

    def ids(self) -> List[int]:
        return [int(key) for key in self._profiles]

    def forget(self, user_id: int) -> bool:
        removed = self._profiles.pop(str(int(user_id)), None) is not None
        if removed:
            self.save()
        return removed

    def recent(self, limit: int = 10) -> List[Dict[str, Any]]:
        records = list(self._profiles.values())
        records.sort(key=lambda r: str(r.get("fetched_at") or ""), reverse=True)
        return records[:limit]

    def describe(self, user_id: int) -> str:
        record = self.get(user_id)
        if record is None:
            return "no profile stored for that person"
        return describe(record)

    def block(self, user_id: int, name: str = "") -> str:
        """Short prompt-context line about someone's Discord profile."""
        record = self.get(user_id)
        if not record:
            return ""
        bits: List[str] = []
        if record.get("pronouns"):
            bits.append(f"pronouns {record['pronouns']}")
        bio = " ".join(str(record.get("bio") or "").split())
        if bio:
            if len(bio) > MAX_BLOCK_BIO:
                bio = bio[:MAX_BLOCK_BIO] + "…"
            bits.append(f'bio "{bio}"')
        if record.get("mutual_guilds"):
            bits.append(f"{len(record['mutual_guilds'])} mutual server(s)")
        if record.get("premium_tier"):
            bits.append("Nitro")
        if not bits:
            return ""
        who = name or record.get("display_name") or "them"
        when = str(record.get("fetched_at") or "")[:10]
        stamp = f" (looked up {when})" if when else ""
        return f"{who}'s Discord profile{stamp}: " + "; ".join(bits) + "."
