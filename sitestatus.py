"""sitestatus.py — the JSON behind the website (site/status.json).

`build(bot)` turns the bot's live state into a plain dict; `write(bot)` saves it
atomically and `presence_activity(cfg)` builds the Discord presence. Everything
is defensive: a missing store or a half-initialised client yields an empty
section instead of an exception, because this runs inside the bot's own loop.

Privacy: no tokens and no raw ids — names and last digits only.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit

import personalities as psn
import tts

log = logging.getLogger("sitestatus")

ROOT = Path(__file__).resolve().parent
SITE_DIR = Path(os.getenv("SITE_DIR") or (ROOT / "site"))
STATUS_FILE = Path(os.getenv("SITE_STATUS_FILE") or (SITE_DIR / "status.json"))
# the sanitised copy that gets published (sitebuild.py writes it too; the bot
# refreshes it on the same 10 s tick so the published folder is never stale)
PUBLIC_DIR = Path(os.getenv("SITE_PUBLIC_DIR") or (ROOT / "site-public"))
PUBLIC_STATUS_FILE = Path(os.getenv("SITE_PUBLIC_STATUS_FILE") or (PUBLIC_DIR / "status.json"))

WRITE_EVERY = 10.0  # seconds between status.json refreshes
MAX_EVENTS = 10
MAX_PERSONALITIES = 8
MAX_PEOPLE = 12

_ACTIVITY_TYPES = ("playing", "streaming", "listening", "watching", "competing")


# ── small helpers ────────────────────────────────────────────────────────
def _attr(obj: Any, name: str, default: Any = None) -> Any:
    """getattr that also survives a broken property (never raises)."""
    try:
        return getattr(obj, name, default)
    except Exception:  # noqa: BLE001
        return default


def _safe(getter: Callable[[], Any], fallback: Any) -> Any:
    try:
        value = getter()
        return fallback if value is None else value
    except Exception:  # noqa: BLE001 - a half-initialised bot must still render
        return fallback


def _text(value: Any, limit: int = 180) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _tail(value: Any) -> str:
    digits = str(value or "").strip()
    return digits[-4:] if digits else "????"


def _channel_name(bot: Any, channel_id: int) -> str:
    channel = _safe(lambda: bot.get_channel(int(channel_id)), None)
    if channel is None:
        return f"#{_tail(channel_id)}"
    recipient = getattr(channel, "recipient", None)
    if recipient is not None:
        return f"DM · {getattr(recipient, 'name', 'someone')}"
    name = getattr(channel, "name", "") or ""
    guild = getattr(getattr(channel, "guild", None), "name", "") or ""
    if name and guild:
        return f"#{name} · {guild}"
    if name:
        return f"#{name}"
    return f"#{_tail(channel_id)}"


def _person_name(bot: Any, user_id: int) -> str:
    allow = _attr(bot, "allowlist", None)
    name = _safe(lambda: allow.name_of(int(user_id)), "")
    if name:
        return str(name)
    people = _attr(bot, "people", None)
    record = _safe(lambda: people.get(int(user_id)), None)
    if isinstance(record, dict):
        found = str(record.get("name") or "").strip()
        if found:
            return found
    return f"user …{_tail(user_id)}"


# ── discord presence ─────────────────────────────────────────────────────
def clean_url(raw: Any) -> str:
    """'ciino.github.io/ciino' → 'https://ciino.github.io/ciino'; junk → ''.

    SITE_URL is typed by a human, so a bare host gets https:// added. Anything
    that is not a public http(s) link is refused (localhost included): the URL
    ends up as a clickable link in the Discord status, and a link that cannot
    open for anyone else is worse than no link at all.
    """
    text = str(raw or "").strip()
    if not text or any(ch.isspace() for ch in text):
        return ""
    if "://" not in text:
        text = "https://" + text.lstrip("/")
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https"):
        return ""
    if not host or "." not in host or host.startswith(".") or host.endswith("."):
        return ""
    if host == "localhost" or host.endswith(".local") or host.replace(".", "").isdigit():
        return ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


# ── the public website address ───────────────────────────────────────────
def _git_remote_url() -> str:
    """origin's URL straight out of .git/config (no git binary needed)."""
    try:
        text = (ROOT / ".git" / "config").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    in_origin = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_origin = stripped.startswith("[remote ") and "origin" in stripped
            continue
        if in_origin and stripped.lower().startswith("url"):
            return stripped.split("=", 1)[-1].strip()
    return ""


def pages_url() -> str:
    """GitHub Pages address of the repo this runs from, if it has one.

    https://github.com/<user>/<repo>.git  →  https://<user>.github.io/<repo>
    and a <user>.github.io repo maps to the bare https://<user>.github.io
    """
    remote = _git_remote_url().rstrip("/")
    if "github.com" not in remote:
        return ""
    if remote.endswith(".git"):
        remote = remote[: -len(".git")]
    parts = [p for p in remote.split("github.com", 1)[-1].replace(":", "/").split("/") if p]
    if len(parts) < 2:
        return ""
    user, repo = parts[0], parts[1]
    if repo.lower() == f"{user.lower()}.github.io":
        return clean_url(f"https://{user}.github.io")
    return clean_url(f"https://{user}.github.io/{repo}")


def site_url(cfg: Any = None) -> str:
    """The address people are sent to: SITE_URL, else the Pages URL of this repo."""
    return clean_url(getattr(cfg, "site_url", "")) or pages_url()


def presence_info(cfg: Any) -> Dict[str, str]:
    """What the account shows: activity + custom status.

    The activity stays the classic "listening to my master". The site link is
    NOT squeezed into it — it goes into a separate **custom status**
    ("Information at <url>"), which every Discord client renders under the
    name, and which stays clickable while the activity is a listening one.
    A status_type of "streaming" is still honoured if it was set on purpose.
    """
    text = _text(getattr(cfg, "status_text", "") or "my master", 128) or "my master"
    kind = str(getattr(cfg, "status_type", "") or "listening").strip().lower()
    if kind not in _ACTIVITY_TYPES:
        kind = "listening"
    url = site_url(cfg)
    if kind == "streaming" and not url:
        kind = "listening"  # Discord rejects a streaming activity without a url
    # streaming already shows the url itself, every other type gets it as the
    # custom status line instead.
    status = f"Information at {url}" if url and kind != "streaming" else ""
    return {
        "type": kind,
        "text": text,
        "url": url if kind == "streaming" else "",
        "status": status,
    }


def presence_label(info: Dict[str, str]) -> str:
    """'listening to my master' — how the status reads in the Discord client."""
    verb = {
        "playing": "playing",
        "streaming": "streaming",
        "listening": "listening to",
        "watching": "watching",
        "competing": "competing in",
    }.get(info.get("type", "listening"), "listening to")
    return f"{verb} {info.get('text', '')}".strip()


def presence_display(info: Dict[str, str]) -> str:
    """One line for logs / the .status command: activity then custom status."""
    line = presence_label(info)
    if info.get("status"):
        line += f" · {info['status']}"
    return line


def presence_activity(cfg: Any) -> Any:
    """The activity alone (the 'listening to my master' line)."""
    import discord

    info = presence_info(cfg)
    kind = getattr(discord.ActivityType, info["type"], discord.ActivityType.listening)
    if kind is discord.ActivityType.streaming:
        return discord.Activity(type=kind, name=info["text"], url=info["url"])
    return discord.Activity(type=kind, name=info["text"])


def presence_activities(cfg: Any) -> List[Any]:
    """Everything `change_presence` needs: the activity plus the custom status.

    discord.py-self takes a list here and allows exactly one custom activity in
    it, which is how a client shows "listening to my master" AND a status line
    at the same time.
    """
    import discord

    info = presence_info(cfg)
    activities: List[Any] = [presence_activity(cfg)]
    if info.get("status"):
        activities.append(discord.CustomActivity(name=info["status"]))
    return activities


# ── sections ─────────────────────────────────────────────────────────────
def _bot_info(bot: Any, cfg: Any) -> Dict[str, Any]:
    user = _attr(bot, "user", None)
    raw_names = str(getattr(cfg, "bot_name", "") or "")
    aliases = [part.strip() for part in raw_names.split(",") if part.strip()]
    return {
        "name": _safe(lambda: user.name, "") or "ciino",
        "aliases": aliases,
        "gender": _safe(tts.gender, "female"),
        "pronouns": _safe(tts.pronouns, "she/her"),
        "voice": _safe(tts.default_voice, ""),
        "model": str(getattr(cfg, "model", "") or ""),
        "vision_model": (
            str(getattr(cfg, "vision_model", "") or "")
            if getattr(cfg, "vision_enabled", False)
            else ""
        ),
    }


def _personalities(bot: Any) -> List[Dict[str, Any]]:
    store = _attr(bot, "personalities", None)
    if store is None:
        return []
    raw = getattr(store, "_channels", None) or {}
    out: List[Dict[str, Any]] = []
    for key in list(raw):
        if not str(key).lstrip("-").isdigit():
            continue
        rows = _safe(lambda key=key: store.entries(int(key)), [])
        for row in rows:
            name = str(row.get("name") or "").strip()
            if not name:
                continue
            base, extreme = psn.split_extreme(name)
            target = row.get("target")
            personal = row.get("scope") == "user" and target
            out.append(
                {
                    "channel": _channel_name(bot, int(key)),
                    "name": base,
                    "extreme": bool(extreme),
                    "character": psn.character_for(name) or "",
                    "for": _person_name(bot, int(target)) if personal else "everyone",
                    "personal": bool(personal),
                    "since": int(row.get("at") or 0),
                }
            )
    out.sort(key=lambda row: (-row["since"], row["channel"]))
    return out[:MAX_PERSONALITIES]


def _chess(bot: Any) -> List[Dict[str, Any]]:
    store = _attr(bot, "games", None)
    raw = getattr(store, "_games", None) or {}
    out: List[Dict[str, Any]] = []
    for key, entry in dict(raw).items():
        if not isinstance(entry, dict):
            continue
        moves = entry.get("moves") or []
        if not moves:
            continue
        channel = int(key) if str(key).lstrip("-").isdigit() else 0
        out.append(
            {
                "where": _channel_name(bot, channel) if channel else "somewhere",
                "moves": len(moves),
                "last": " ".join(str(move) for move in moves[-6:]),
                "bot_side": str(entry.get("bot_color") or "?"),
                "elo": int(entry.get("elo") or 0),
            }
        )
    out.sort(key=lambda game: -game["moves"])
    return out[:4]


def _reminders(bot: Any) -> List[Dict[str, Any]]:
    store = _attr(bot, "reminders", None)
    items = _safe(lambda: store.all(), [])
    now = time.time()
    out: List[Dict[str, Any]] = []
    for item in sorted(items, key=lambda row: float(row.get("due") or 0)):
        due = float(item.get("due") or 0)
        out.append(
            {
                "text": _text(item.get("text"), 120),
                "due": int(due),
                "in_seconds": max(0, int(due - now)),
                "where": _channel_name(bot, int(item.get("channel_id") or 0)),
            }
        )
    return out[:5]


def _people(bot: Any) -> List[Dict[str, str]]:
    allow = _attr(bot, "allowlist", None)
    entries = _safe(lambda: allow.entries(), {})
    out = [
        {"name": str(info.get("name") or f"user …{_tail(uid)}"), "tier": str(info.get("tier") or "guest")}
        for uid, info in entries.items()
        if isinstance(info, dict)
    ]
    order = {"master": 0, "mommy": 1, "admin": 2, "guest": 3}
    out.sort(key=lambda person: (order.get(person["tier"], 9), person["name"].lower()))
    return out[:MAX_PEOPLE]


def _events(bot: Any) -> List[Dict[str, Any]]:
    raw = _attr(bot, "_site_events", None)
    items = list(raw) if raw is not None else []
    out = []
    for item in reversed(items[-MAX_EVENTS:]):
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "at": int(item.get("at") or 0),
                "who": _text(item.get("who"), 40) or "someone",
                "said": _text(item.get("said"), 200),
                "reply": _text(item.get("reply"), 200),
            }
        )
    return out


def _voice(bot: Any) -> Dict[str, Any]:
    voice = _attr(bot, "voice", None)
    if voice is None:
        return {"connected": False, "channel": "", "mode": ""}
    session = _safe(lambda: voice.session, None)
    channel = getattr(session, "channel", None)
    return {
        "connected": bool(session is not None and _safe(lambda: voice.connected, False)),
        "channel": str(getattr(channel, "name", "") or ""),
        "mode": str(_safe(lambda: voice.mode, "") or ""),
    }


def _library_stats(bot: Any) -> Dict[str, int]:
    memory = _attr(bot, "memory", None)
    facts = _attr(bot, "facts", None)
    profiles = _attr(bot, "profiles", None)
    reminders = _attr(bot, "reminders", None)
    people = _attr(bot, "people", None)
    return {
        "channels": int(_safe(lambda: memory.channels(), 0)),
        "person_notes": int(_safe(lambda: memory.people_count(), 0)),
        "facts": int(_safe(lambda: facts.count(), 0)),
        "profiles": int(_safe(lambda: profiles.count(), 0)),
        "reminders": int(_safe(lambda: reminders.count(), 0)),
        "people": int(_safe(lambda: people.count(), 0)),
        "chess": len(_chess(bot)),
    }


# ── public API ───────────────────────────────────────────────────────────
def build(bot: Any, *, online: bool = True) -> Dict[str, Any]:
    """Snapshot of everything the website shows."""
    now = time.time()
    cfg = _attr(bot, "cfg", None)
    started_at = float(_attr(bot, "_started_at", now) or now)
    presence = presence_info(cfg)
    return {
        "online": bool(online),
        "updated_at": round(now, 3),
        "started_at": round(started_at, 3),
        "uptime_seconds": max(0, int(now - started_at)) if online else 0,
        "bot": _bot_info(bot, cfg),
        "presence": {**presence, "label": presence_label(presence)},
        "voice": _voice(bot),
        "stats": _library_stats(bot),
        "personalities": _personalities(bot),
        "chess": _chess(bot),
        "reminders": _reminders(bot),
        "people": _people(bot),
        "events": _events(bot),
    }


# ── public snapshot (what GitHub Pages is allowed to show) ───────────────
PUBLIC_TIERS = ("master", "mommy", "admin", "guest")
_MENTION_RE = re.compile(r"<@[!&]?\d+>")


def public_name(raw: Any) -> str:
    """A personality name safe to print: no @mentions, no raw ids, one line."""
    text = _MENTION_RE.sub(" ", str(raw or ""))
    return " ".join(text.split())[:60]


def public_snapshot(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Strip everything private out of a payload for the public website.

    The live payload is written for a page only the owner opens: it names people,
    channels and reminders, and replays DM lines. The public page keeps the shape
    of the story — which faces she wears, how much she remembers, what is on the
    board — and drops every name, message and target.
    """
    payload = payload if isinstance(payload, dict) else {}
    stats = payload.get("stats") or {}
    bot = payload.get("bot") or {}
    voice = payload.get("voice") or {}

    tiers = {tier: 0 for tier in PUBLIC_TIERS}
    for row in payload.get("people") or []:
        if not isinstance(row, dict):
            continue
        tier = str(row.get("tier") or "guest").lower()
        tiers[tier if tier in tiers else "guest"] += 1

    faces = []
    for row in payload.get("personalities") or []:
        if not isinstance(row, dict):
            continue
        name = public_name(row.get("name"))
        if not name:
            continue
        faces.append(
            {
                "name": name,
                "extreme": bool(row.get("extreme")),
                "character": str(row.get("character") or ""),
                "personal": bool(row.get("personal")),
            }
        )

    boards = [
        {"moves": int(game.get("moves") or 0), "elo": int(game.get("elo") or 0)}
        for game in payload.get("chess") or []
        if isinstance(game, dict)
    ]

    aliases = [str(a) for a in bot.get("aliases") or []][:6]
    # the Discord login is the selfbot's account — the public page calls her by
    # her nickname (an alias), never by the account name
    nickname = "ciino"
    if "ciino" in [a.lower() for a in aliases]:
        nickname = "ciino"
    elif aliases:
        nickname = aliases[0]

    return {
        "public": True,
        "online": bool(payload.get("online")),
        "updated_at": payload.get("updated_at") or 0,
        "started_at": 0,
        "uptime_seconds": 0,
        "bot": {
            "name": nickname,
            "aliases": aliases,
            "gender": str(bot.get("gender") or "female"),
            "pronouns": str(bot.get("pronouns") or "she/her"),
            "voice": str(bot.get("voice") or ""),
            "model": str(bot.get("model") or ""),
            "vision_model": str(bot.get("vision_model") or ""),
        },
        "presence": dict(payload.get("presence") or {}),
        "voice": {
            "connected": bool(voice.get("connected")),
            "channel": "",
            "mode": str(voice.get("mode") or ""),
        },
        "stats": {
            "channels": int(stats.get("channels") or 0),
            "person_notes": int(stats.get("person_notes") or 0),
            "facts": int(stats.get("facts") or 0),
            "profiles": int(stats.get("profiles") or 0),
            "reminders": int(stats.get("reminders") or 0),
            "people": int(stats.get("people") or 0),
            "chess": len(boards),
        },
        "personalities": faces[:MAX_PERSONALITIES],
        "chess": boards[:4],
        "reminders": [],
        "people": [],
        "tiers": tiers,
        "events": [],
    }


def _atomic_write(path: Path, blob: str) -> Path:
    """Temp file + rename, so a polling page never reads half a payload."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_path = tempfile.mkstemp(
        dir=str(path.parent), prefix=".status-", suffix=".tmp"
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(blob)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return path


def write(bot: Any, *, online: bool = True) -> Path:
    """Write site/status.json atomically (temp file + rename)."""
    payload = build(bot, online=online)
    blob = json.dumps(payload, ensure_ascii=False, indent=2)
    return _atomic_write(STATUS_FILE, blob)


def write_public(bot: Any, *, online: bool = True) -> Optional[Path]:
    """Refresh the published snapshot (site-public/status.json) — safe to publish.

    Runs on the bot's same 10 s tick as `write()`, so "taken … ago" on the public
    page tracks the bot instead of the last push. Returns None when there is no
    public folder next to the bot (a bare install without the website).
    """
    if not PUBLIC_STATUS_FILE.parent.is_dir():
        return None
    snapshot = public_snapshot(build(bot, online=online))
    blob = json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n"
    return _atomic_write(PUBLIC_STATUS_FILE, blob)
