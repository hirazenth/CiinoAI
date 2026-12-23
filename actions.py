"""actions.py — everything the account can do inside Discord, with permission tiers.

The model never touches Discord directly. It emits a fenced ```action block,
this module executes it, and main.py decides whether to stay silent (the action
was the answer) or let the model summarise the result.

Permission levels
  0 guest  — chat-level: send, ping, dm, react, gif, typing, reads
  1 admin  — moderation: purge, delete, kick, ban, pin, slowmode, roles, invites
  2 master — structural: create/delete/rename servers & channels, allowlist

A person's level comes from allowlist.json (master/admin/guest) and is also
raised to admin when Discord itself gives them administrator / manage_messages /
manage_guild / kick_members / ban_members in that server.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
import discord

import profiles

from allowlist import TIER_ADMIN, TIER_GUEST, TIER_MASTER, TIER_MOMMY, ASSIGNABLE_TIERS
from reminders import (
    MAX_DELAY,
    MAX_PER_CHANNEL,
    MIN_DELAY,
    describe_delay,
    parse_when,
    split_when,
)
from utils.resolve import display_name, extract_id, name_score, normalize, resolve_user
import voicenote

log = logging.getLogger("actions")

MAX_SEND = 10
MAX_PURGE = 100
SNIPPET = 180

LEVEL_GUEST = 0
LEVEL_ADMIN = 1
LEVEL_MOMMY = 2
LEVEL_MASTER = 3  # Daddy — the owner, above Mommy

ACTION_LEVEL: Dict[str, int] = {
    # ── guest-safe ──────────────────────────────────────────────────
    "send": LEVEL_GUEST,
    "ping": LEVEL_GUEST,
    "dm": LEVEL_GUEST,
    "react": LEVEL_GUEST,
    "unreact": LEVEL_GUEST,
    "gif": LEVEL_GUEST,
    "typing": LEVEL_GUEST,
    "command": LEVEL_GUEST,
    "read_channel": LEVEL_GUEST,
    "read_dms": LEVEL_GUEST,
    "list_members": LEVEL_GUEST,
    "list_servers": LEVEL_GUEST,
    "list_channels": LEVEL_GUEST,
    "search": LEVEL_GUEST,
    "whois": LEVEL_GUEST,
    "people": LEVEL_GUEST,
    "profile": LEVEL_GUEST,
    "view_profile": LEVEL_GUEST,
    "my_profile": LEVEL_GUEST,
    "search_web": LEVEL_GUEST,
    "research": LEVEL_GUEST,
    "wikipedia": LEVEL_GUEST,
    "read_url": LEVEL_GUEST,
    "set_style": LEVEL_MASTER,
    # Anyone allowed may set a personality FOR THEMSELVES; the handler itself
    # refuses channel-wide / other-people targets unless Mommy or Daddy.
    "set_personality": LEVEL_GUEST,
    "personality": LEVEL_GUEST,
    "serverinfo": LEVEL_GUEST,
    "remind": LEVEL_GUEST,
    "reminders": LEVEL_GUEST,
    "cancel_reminder": LEVEL_GUEST,
    "remember": LEVEL_GUEST,
    "recall": LEVEL_GUEST,
    "forget_fact": LEVEL_GUEST,
    # ── admin: the harmful ones ─────────────────────────────────────
    "delete": LEVEL_ADMIN,
    "purge": LEVEL_ADMIN,
    "edit": LEVEL_ADMIN,
    "pin": LEVEL_ADMIN,
    "unpin": LEVEL_ADMIN,
    "slowmode": LEVEL_ADMIN,
    "nickname": LEVEL_ADMIN,
    "create_thread": LEVEL_ADMIN,
    "create_invite": LEVEL_ADMIN,
    "create_channel": LEVEL_ADMIN,
    "kick": LEVEL_ADMIN,
    "ban": LEVEL_ADMIN,
    "unban": LEVEL_ADMIN,
    "add_role": LEVEL_ADMIN,
    "remove_role": LEVEL_ADMIN,
    # ── master only ─────────────────────────────────────────────────
    "create_server": LEVEL_MASTER,
    "delete_channel": LEVEL_MASTER,
    "rename_channel": LEVEL_MASTER,
    "join_vc": LEVEL_MASTER,
    "leave_vc": LEVEL_MASTER,
    "speak": LEVEL_MASTER,
    "voice_note": LEVEL_MASTER,
    "vc_mode": LEVEL_MASTER,
    "set_profile": LEVEL_MASTER,
    "edit_profile": LEVEL_MASTER,
    "set_bio": LEVEL_MASTER,
    "set_status": LEVEL_MASTER,
    "allow": LEVEL_MASTER,
    "deny": LEVEL_MASTER,
    "allowlist": LEVEL_MASTER,
    "promote": LEVEL_MASTER,
    "make_admin": LEVEL_MASTER,
    "set_admin": LEVEL_MASTER,
    "grant_admin": LEVEL_MASTER,
    "demote": LEVEL_MASTER,
    "unadmin": LEVEL_MASTER,
    "make_guest": LEVEL_MASTER,
    "revoke_admin": LEVEL_MASTER,
}

# Results the model must read out / summarise instead of staying silent.
INFO_ACTIONS = {
    "join_vc",
    "leave_vc",
    "vc_mode",
    "voice_note",
    "read_channel",
    "read_dms",
    "list_members",
    "list_servers",
    "list_channels",
    "search",
    "whois",
    "serverinfo",
    "allowlist",
    "allow",
    "deny",
    "promote",
    "make_admin",
    "set_admin",
    "grant_admin",
    "demote",
    "unadmin",
    "make_guest",
    "revoke_admin",
    "people",
    "profile",
    "view_profile",
    "my_profile",
    "set_profile",
    "edit_profile",
    "set_bio",
    "set_status",
    "search_web",
    "research",
    "wikipedia",
    "read_url",
    "set_style",
    "remind",
    "reminders",
    "cancel_reminder",
    "remember",
    "recall",
    "forget_fact",
}

_CUSTOM_EMOJI_RE = re.compile(r"^<a?:(\w+):(\d+)>$")
_PLAIN_CUSTOM_RE = re.compile(r"^(\w+):(\d+)$")


def normalize_emoji(raw: Any) -> str:
    """Accept 🔥, <:name:id>, <a:name:id> or name:id."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if _CUSTOM_EMOJI_RE.match(text):
        return text
    match = _PLAIN_CUSTOM_RE.match(text)
    if match:
        return f"<:{match.group(1)}:{match.group(2)}>"
    return text


def is_info_action(name: str) -> bool:
    return (name or "").strip().lower() in INFO_ACTIONS


class _NamedUser:
    """Shim so allowlist entries can be scored with the same name matcher."""

    def __init__(self, user_id: int, name: str) -> None:
        self.id = user_id
        self.name = name
        self.display_name = name
        self.global_name = name
        self.nick = None


class ActionRunner:
    def __init__(self, bot: Any, allowlist: Any) -> None:
        self.bot = bot
        self.allowlist = allowlist

    # ── permissions ─────────────────────────────────────────────────
    def level_for(self, message: discord.Message) -> int:
        """Effective permission level of whoever wrote this message."""
        tier = self.allowlist.tier_of(message.author.id)
        if tier == TIER_MASTER:
            return LEVEL_MASTER
        if tier == TIER_MOMMY:
            return LEVEL_MOMMY
        if tier == TIER_ADMIN:
            level = LEVEL_ADMIN
        elif tier == TIER_GUEST:
            level = LEVEL_GUEST
        else:
            return -1  # not allowed at all

        # Recognise Discord's own admins/mods, but only for people master allowed.
        perms = getattr(message.author, "guild_permissions", None)
        if perms is not None:
            elevated = any(
                getattr(perms, attr, False)
                for attr in (
                    "administrator",
                    "manage_guild",
                    "manage_messages",
                    "kick_members",
                    "ban_members",
                )
            )
            if elevated:
                level = max(level, LEVEL_ADMIN)
        return level

    def _is_owner(self, message: discord.Message) -> bool:
        return message.author.id == self.bot.cfg.master_id

    # ── dispatch ────────────────────────────────────────────────────
    async def run(self, name: str, args: Dict[str, Any], message: discord.Message) -> str:
        name = (name or "").strip().lower()
        handlers = {
            # messaging
            "send": self._send,
            "ping": self._ping,
            "dm": self._dm,
            "react": self._react,
            "unreact": self._unreact,
            "edit": self._edit,
            "delete": self._delete,
            "purge": self._purge,
            "gif": self._gif,
            "typing": self._typing,
            # reading
            "read_channel": self._read_channel,
            "read_dms": self._read_dms,
            "list_members": self._list_members,
            "list_servers": self._list_servers,
            "list_channels": self._list_channels,
            "search": self._search,
            "whois": self._whois,
            "serverinfo": self._serverinfo,
            # web + people
            "search_web": self._search_web,
            "research": self._research,
            "wikipedia": self._wikipedia,
            "read_url": self._read_url,
            "people": self._people,
            "profile": self._profile,
            "view_profile": self._view_profile,
            "my_profile": self._my_profile,
            "set_profile": self._set_profile,
            "edit_profile": self._set_profile,
            "set_bio": self._set_profile,
            "set_status": self._set_status,
            "set_style": self._set_style,
            "set_personality": self._set_personality,
            "personality": self._set_personality,
            # reminders + durable facts
            "remind": self._remind,
            "reminders": self._reminders,
            "cancel_reminder": self._cancel_reminder,
            "remember": self._remember,
            "recall": self._recall,
            "forget_fact": self._forget_fact,
            # servers & channels
            "create_server": self._create_server,
            "create_channel": self._create_channel,
            "delete_channel": self._delete_channel,
            "rename_channel": self._rename_channel,
            "create_invite": self._create_invite,
            "create_thread": self._create_thread,
            "join_vc": self._join_vc,
            "leave_vc": self._leave_vc,
            "speak": self._speak,
            "voice_note": self._voice_note,
            "vc_mode": self._vc_mode,
            # moderation
            "kick": self._kick,
            "ban": self._ban,
            "unban": self._unban,
            "add_role": self._add_role,
            "remove_role": self._remove_role,
            "nickname": self._nickname,
            "slowmode": self._slowmode,
            "pin": self._pin,
            "unpin": self._unpin,
            # people
            "allow": self._allow,
            "deny": self._deny,
            "promote": self._promote,
            "make_admin": self._promote,
            "set_admin": self._promote,
            "grant_admin": self._promote,
            "demote": self._demote,
            "unadmin": self._demote,
            "make_guest": self._demote,
            "revoke_admin": self._demote,
            "allowlist": self._show_allowlist,
            "command": self._command,
        }
        handler = handlers.get(name)
        if handler is None:
            return f"failed: unknown action '{name}'"

        required = ACTION_LEVEL.get(name, LEVEL_MASTER)
        level = self.level_for(message)
        if level < 0:
            return f"refused: '{name}' — you are not on the allowlist"
        if level < required:
            if required >= LEVEL_MASTER:
                return f"refused: only Daddy can use '{name}'"
            if required >= LEVEL_MOMMY:
                return f"refused: only Mommy or Daddy can use '{name}'"
            return f"refused: only Daddy or admins can use '{name}'"

        try:
            return await handler(args, message)
        except discord.Forbidden:
            return (
                f"failed: nothing happened — Discord refused '{name}' because this "
                "account lacks the permission needed here. Tell the person it did "
                "not work and which permission is missing."
            )
        except discord.HTTPException as exc:
            return (
                f"failed: '{name}' did not work — Discord API error {exc.status}. "
                "Tell them it failed."
            )
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("action %s crashed", name)
            return f"failed: {type(exc).__name__}: {exc}"

    # ── small helpers ───────────────────────────────────────────────
    @staticmethod
    def _limit(args: Dict[str, Any], default: int, maximum: int) -> int:
        try:
            value = int(args.get("limit") or args.get("count") or default)
        except (TypeError, ValueError):
            value = default
        return max(1, min(value, maximum))

    @staticmethod
    def _channel_name(channel: Any) -> str:
        name = getattr(channel, "name", None)
        if name:
            return name
        recipient = getattr(channel, "recipient", None)
        if recipient is not None:
            return f"DM with {display_name(recipient)}"
        return "DM"

    @staticmethod
    def _channel_label(channel: Any) -> str:
        """`#general in Some Server` / `DM with X` — how a channel is named to the model."""
        guild = getattr(channel, "guild", None)
        name = getattr(channel, "name", None)
        recipient = getattr(channel, "recipient", None)
        if guild is not None:
            return f"#{name} in {guild.name}" if name else "a channel"
        if recipient is not None:
            return f"DM with {display_name(recipient)}"
        if name:
            return f"#{name}"
        return "a DM"

    def _guilds(self) -> List[Any]:
        try:
            return list(self.bot.guilds)
        except Exception:  # pragma: no cover - defensive
            return []

    def _find_guild(self, spec: Any, message: Optional[discord.Message] = None) -> Optional[Any]:
        """Any server by id, exact name or partial name ('current'/'here' too)."""
        text = str(spec or "").strip().lstrip("#")
        current = getattr(message, "guild", None) if message is not None else None
        if not text or text.lower() in {"this", "here", "current", "this server"}:
            return current
        if text.isdigit():
            guild = self.bot.get_guild(int(text))
            if guild is not None:
                return guild
        lowered = text.lower()
        guilds = self._guilds()
        if current is not None and lowered == (getattr(current, "name", "") or "").lower():
            return current
        for guild in guilds:
            if (getattr(guild, "name", "") or "").lower() == lowered:
                return guild
        matches = [g for g in guilds if lowered in (getattr(g, "name", "") or "").lower()]
        if len(matches) == 1:
            return matches[0]
        if current is not None and current in matches:
            return current
        return matches[0] if matches else None

    @staticmethod
    def _split_channel_spec(spec: str, server: Any) -> Tuple[str, Any]:
        """'general in Wifiesland' / 'Wifiesland/general' → (channel, server)."""
        text = (spec or "").strip().lstrip("#")
        for separator in (" in ", " @ ", " / "):
            if separator in text.lower():
                head, tail = text.split(separator, 1)
                # "#general in Server" is the common form; "#Server/general" the other
                if separator == " in ":
                    return head.strip(), tail.strip()
                return tail.strip(), head.strip()
        if "/" in text and not text.startswith("http"):
            head, tail = text.split("/", 1)
            if head.strip() and tail.strip():
                return tail.strip(), head.strip()
        return text, server

    async def _find_channel(
        self, message: discord.Message, spec: Any, server: Any = None
    ) -> Optional[Any]:
        """Find a channel ANYWHERE: this server, another server, or a DM.

        Accepts an id, a bare name, "name in Server", "Server/name", or a
        person's name for a direct message.
        """
        raw = str(spec or "").strip()
        if not raw:
            if server:
                guild = self._find_guild(server, message)
                if guild is not None:
                    for channel in guild.text_channels:
                        return channel
                return None
            return message.channel

        spec_text, server_spec = self._split_channel_spec(raw, server)
        spec_text = spec_text.strip().lstrip("#")
        guild = self._find_guild(server_spec, message) if server_spec else None
        if server_spec and guild is None:
            return None

        if spec_text.isdigit():
            channel = self.bot.get_channel(int(spec_text))
            if channel is not None:
                return channel
            try:
                return await self.bot.fetch_channel(int(spec_text))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        lowered = spec_text.lower()

        # direct-message channel by the other person's name
        if not spec_text:
            return None
        for channel in list(getattr(self.bot, "private_channels", []) or []):
            recipient = getattr(channel, "recipient", None)
            if recipient is not None and name_score(lowered, recipient) >= 0.8:
                return channel
        if any(word in lowered for word in ("dm", "direct", "private")):
            wanted = lowered.replace("dm", " ").replace("with", " ").strip()
            if wanted:
                for channel in list(getattr(self.bot, "private_channels", []) or []):
                    recipient = getattr(channel, "recipient", None)
                    if recipient is not None and name_score(wanted, recipient) >= 0.6:
                        return channel

        # server channels: the named server first, then the current one, then all
        candidates: List[Any] = []
        if guild is not None:
            candidates.append(guild)
        current = getattr(message, "guild", None)
        if current is not None and current is not guild:
            candidates.append(current)
        for other in self._guilds():
            if other not in candidates:
                candidates.append(other)

        for target in candidates:
            for channel in getattr(target, "channels", []) or []:
                if (getattr(channel, "name", "") or "").lower() == lowered:
                    return channel
        for target in candidates:
            for channel in getattr(target, "channels", []) or []:
                if lowered in (getattr(channel, "name", "") or "").lower():
                    return channel
        return None

    async def _resolve_message(
        self, message: discord.Message, args: Dict[str, Any], fallback: bool = False
    ) -> Optional[discord.Message]:
        """Explicit id → the replied-to message → (optionally) the trigger itself."""
        raw_id = args.get("message_id") or args.get("id")
        if raw_id:
            try:
                wanted = int(raw_id)
            except (TypeError, ValueError):
                return None
            try:
                return await message.channel.fetch_message(wanted)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None
        reference = message.reference
        if reference is not None:
            if isinstance(reference.resolved, discord.Message):
                return reference.resolved
            if reference.message_id:
                try:
                    return await message.channel.fetch_message(reference.message_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    return None
        return message if fallback else None

    @staticmethod
    def _find_role(guild: Any, spec: Any) -> Optional[Any]:
        spec = str(spec or "").strip().lstrip("@")
        if not spec or guild is None:
            return None
        if spec.isdigit():
            role = guild.get_role(int(spec))
            if role is not None:
                return role
        lowered = spec.lower()
        for role in guild.roles:
            if role.name.lower() == lowered:
                return role
        for role in guild.roles:
            if lowered in role.name.lower():
                return role
        return None

    async def _transcript(self, channel: Any, limit: int) -> str:
        lines: List[str] = []
        try:
            async for msg in channel.history(limit=limit):
                author = display_name(getattr(msg, "author", None))
                content = (msg.content or "").replace("\n", " ").strip()
                if not content and msg.attachments:
                    content = f"[{len(msg.attachments)} attachment(s)]"
                if not content:
                    continue
                if len(content) > SNIPPET:
                    content = content[: SNIPPET - 1] + "…"
                lines.append(f"{author}: {content}")
        except (discord.Forbidden, discord.HTTPException) as exc:
            return f"failed: cannot read #{self._channel_name(channel)} ({exc})"
        lines.reverse()
        return "\n".join(lines) or "(no readable messages)"

    # ── messaging ───────────────────────────────────────────────────
    async def _send(self, args: Dict[str, Any], message: discord.Message) -> str:
        raw = args.get("messages")
        if isinstance(raw, str):
            texts = [raw]
        elif isinstance(raw, list):
            texts = [str(item) for item in raw]
        else:
            texts = []
        if not texts:
            single = args.get("text") or args.get("message") or ""
            texts = [str(single)] if str(single).strip() else []
        texts = [text.strip() for text in texts if text and text.strip()]
        if not texts:
            return "failed: nothing to send"

        # A different channel/server/DM can be the destination: `send` used to
        # only ever post here, which is what kept the bot stuck in one chat.
        target_channel = message.channel
        channel_spec = str(
            args.get("channel") or args.get("where") or args.get("in") or ""
        ).strip()
        server = args.get("server") or args.get("guild")
        if channel_spec and channel_spec.lower() not in {"here", "this", "current"}:
            found = await self._find_channel(message, channel_spec, server)
            if found is None:
                return (
                    f"failed: no channel called '{channel_spec}'"
                    + (f" in '{server}'" if server else "")
                    + " — try list_channels first"
                )
            target_channel = found

        try:
            count = int(args.get("count") or len(texts))
        except (TypeError, ValueError):
            count = len(texts)
        count = max(1, min(count, MAX_SEND))

        sent = 0
        for index in range(count):
            body = texts[index % len(texts)]
            await target_channel.send(body[:2000])
            sent += 1
            if index < count - 1:
                await asyncio.sleep(0.7)
        return f"sent {sent} message(s) in {self._channel_label(target_channel)}"

    async def _ping(self, args: Dict[str, Any], message: discord.Message) -> str:
        target = args.get("target") or args.get("user") or args.get("who") or ""
        text = str(args.get("message") or args.get("text") or "").strip()
        user, reason = await resolve_user(self.bot, message, str(target))
        if user is None:
            return f"could not tell who you mean ({reason})"
        content = f"<@{user.id}>"
        if text:
            content = f"{content} {text}"
        await message.channel.send(content[:2000])
        return f"pinged {display_name(user)} (id {user.id}) — matched by {reason}"

    async def _dm(self, args: Dict[str, Any], message: discord.Message) -> str:
        target = args.get("target") or args.get("user") or ""
        text = str(args.get("message") or args.get("text") or "").strip()
        if not text:
            return "failed: no message text"
        user, reason = await resolve_user(self.bot, message, str(target))
        if user is None:
            return f"could not identify ({reason})"
        try:
            dm = await user.create_dm()
            await dm.send(text[:2000])
        except discord.Forbidden:
            return f"failed: {display_name(user)} has DMs closed"
        return f"DM sent to {display_name(user)}"

    async def _react(self, args: Dict[str, Any], message: discord.Message) -> str:
        emoji = normalize_emoji(args.get("emoji") or args.get("reaction"))
        if not emoji:
            return "failed: no emoji given"
        target = await self._resolve_message(message, args, fallback=True)
        if target is None:
            return "failed: could not find the message to react to"
        try:
            await target.add_reaction(emoji)
        except discord.HTTPException as exc:
            return f"failed: Discord rejected the emoji ({exc.status})"
        return f"reacted {emoji} to {display_name(target.author)}'s message"

    async def _unreact(self, args: Dict[str, Any], message: discord.Message) -> str:
        emoji = normalize_emoji(args.get("emoji") or args.get("reaction"))
        if not emoji:
            return "failed: no emoji given"
        target = await self._resolve_message(message, args, fallback=True)
        if target is None:
            return "failed: could not find the message"
        try:
            await target.remove_reaction(emoji, self.bot.user)
        except discord.HTTPException as exc:
            return f"failed: could not remove the reaction ({exc.status})"
        return f"removed {emoji} from {display_name(target.author)}'s message"

    async def _edit(self, args: Dict[str, Any], message: discord.Message) -> str:
        text = str(args.get("text") or args.get("message") or "").strip()
        if not text:
            return "failed: no new text"
        target = await self._resolve_message(message, args)
        if target is None:
            return "failed: could not find the message to edit"
        if target.author.id != self.bot.user.id:
            return "refused: I can only edit my own messages"
        await target.edit(content=text[:2000])
        return "edited my message"

    async def _delete(self, args: Dict[str, Any], message: discord.Message) -> str:
        target = await self._resolve_message(message, args)
        if target is None:
            return "failed: could not find the message to delete"
        author = display_name(target.author)
        try:
            await target.delete()
        except discord.Forbidden:
            return (
                f"failed: could NOT delete {author}'s message — this account lacks "
                "the 'Manage Messages' permission in this channel, so nothing was "
                "deleted. Tell them clearly that you don't have permission."
            )
        return f"deleted {author}'s message"

    async def _purge(self, args: Dict[str, Any], message: discord.Message) -> str:
        count = self._limit(args, 10, MAX_PURGE)
        author_id: Optional[int] = None
        target = args.get("target") or args.get("user")
        if target:
            user, _ = await resolve_user(self.bot, message, str(target))
            if user is not None:
                author_id = user.id

        deleted = 0
        async for msg in message.channel.history(limit=count + 1):
            if author_id is not None and msg.author.id != author_id:
                continue
            try:
                await msg.delete()
                deleted += 1
                await asyncio.sleep(0.4)
            except (discord.NotFound, discord.HTTPException):
                continue
        scope = "their" if author_id else "recent"
        return f"deleted {deleted} {scope} message(s) in #{self._channel_name(message.channel)}"

    async def _gif(self, args: Dict[str, Any], message: discord.Message) -> str:
        query = str(args.get("query") or args.get("q") or args.get("gif") or "").strip()
        if not query:
            return "failed: no GIF search terms"
        client = getattr(self.bot, "gifs", None)
        if client is None:
            return "failed: GIF search is not available"
        try:
            url = await client.pick(query)
        except Exception as exc:
            return f"failed: GIF search error ({exc})"
        await message.channel.send(url)
        return f"sent a '{query}' GIF"

    async def _typing(self, args: Dict[str, Any], message: discord.Message) -> str:
        try:
            seconds = float(args.get("seconds") or args.get("duration") or 3)
        except (TypeError, ValueError):
            seconds = 3.0
        seconds = max(1.0, min(seconds, 8.0))
        async with message.channel.typing():
            await asyncio.sleep(seconds)
        return f"showed typing for {seconds:.0f}s"

    # ── reading ─────────────────────────────────────────────────────
    MAX_SEARCH_CHANNELS = 25

    async def _dm_channel(
        self, message: discord.Message, query: str
    ) -> Tuple[Optional[Any], str]:
        """The DM channel with a person (existing if possible, opened otherwise)."""
        user, why = await resolve_user(self.bot, message, query)
        if user is None:
            return None, why
        for channel in list(getattr(self.bot, "private_channels", []) or []):
            recipient = getattr(channel, "recipient", None)
            if recipient is not None and recipient.id == user.id:
                return channel, "existing dm"
        existing = getattr(user, "dm_channel", None)
        if existing is not None:
            return existing, "existing dm"
        try:
            return await user.create_dm(), "opened dm"
        except (discord.HTTPException, AttributeError) as exc:
            return None, f"no DM channel with {display_name(user)} ({exc})"

    async def _read_channel(self, args: Dict[str, Any], message: discord.Message) -> str:
        server = args.get("server") or args.get("guild") or args.get("in")
        channel_spec = args.get("channel") or args.get("where") or args.get("name")
        if server and not channel_spec:
            guild = self._find_guild(server, message)
            if guild is None:
                return f"failed: no server called '{server}'"
            options = [f"#{c.name}" for c in getattr(guild, "text_channels", []) or []][:25]
            return f"{guild.name} channels: " + (", ".join(options) or "(none readable)")
        channel = await self._find_channel(message, channel_spec, server)
        if channel is None:
            guild = self._find_guild(server, message) if server else getattr(message, "guild", None)
            known = [f"#{c.name}" for c in getattr(guild, "channels", []) or []][:25] if guild else []
            hint = f" — channels there: {', '.join(known)}" if known else ""
            return f"failed: no channel called '{channel_spec}'{hint}"
        limit = self._limit(args, 15, 100)
        body = await self._transcript(channel, limit)
        if body.startswith("failed:"):
            return (
                f"{body} — this account has no access to "
                f"{self._channel_label(channel)}; try list_channels {server or ''}".rstrip()
            )
        return f"{self._channel_label(channel)}:\n{body}"

    async def _read_dms(self, args: Dict[str, Any], message: discord.Message) -> str:
        target = (
            args.get("target")
            or args.get("user")
            or args.get("with")
            or args.get("person")
            or ""
        )
        if str(target).strip():
            dm, why = await self._dm_channel(message, str(target))
            if dm is None:
                return f"could not open a DM ({why})"
            limit = self._limit(args, 25, 100)
            body = await self._transcript(dm, limit)
            if body.startswith("failed:"):
                return body
            return f"{self._channel_label(dm)}:\n{body}"

        limit = self._limit(args, 10, 20)
        channels = list(getattr(self.bot, "private_channels", []) or [])
        if not channels:
            return "no open DM channels visible"
        lines: List[str] = []
        for channel in channels[:limit]:
            recipient = getattr(channel, "recipient", None)
            name = display_name(recipient) if recipient is not None else "DM"
            try:
                recent = [msg async for msg in channel.history(limit=1)]
            except (discord.Forbidden, discord.HTTPException):
                recent = []
            snippet = ""
            if recent:
                snippet = (recent[0].content or "").replace("\n", " ")[:100]
            lines.append(f"{name} (id {channel.id}): {snippet or '(empty)'}")
        return "\n".join(lines)

    async def _list_members(self, args: Dict[str, Any], message: discord.Message) -> str:
        server = args.get("server") or args.get("guild") or args.get("in")
        guild = self._find_guild(server, message)
        if guild is None:
            if server:
                return f"failed: no server called '{server}'"
            return "this is a DM — there is no member list here"
        query = normalize(str(args.get("query") or args.get("name") or ""))
        limit = self._limit(args, 20, 50)
        members = list(guild.members)
        if query and not any(name_score(query, m) >= 0.5 for m in members):
            # the local member cache is partial — ask the gateway for a search
            try:
                found = await asyncio.wait_for(
                    guild.query_members(query=query, limit=limit), timeout=8
                )
                if found:
                    members = list(found)
            except Exception:
                log.debug("member search failed in %s", getattr(guild, "name", "?"))
        if query:
            members = [m for m in members if name_score(query, m) >= 0.4]
            members.sort(key=lambda m: name_score(query, m), reverse=True)
        if not members:
            return f"no members matched in {guild.name} (the member cache can be partial)"
        return "\n".join(f"{display_name(m)} — {m.id}" for m in members[:limit])

    async def _list_servers(self, args: Dict[str, Any], message: discord.Message) -> str:
        guilds = self._guilds()
        if not guilds:
            return "this account is not in any server"
        lines = []
        for guild in guilds[: self._limit(args, 40, 100)]:
            channels = len(getattr(guild, "channels", []) or [])
            lines.append(
                f"{guild.name} — id {guild.id} ({channels} channel(s), "
                f"{getattr(guild, 'member_count', '?')} members)"
            )
        return "\n".join(lines)

    async def _list_channels(self, args: Dict[str, Any], message: discord.Message) -> str:
        server = args.get("server") or args.get("guild") or args.get("in")
        guild = self._find_guild(server, message)
        if guild is None:
            if server:
                return f"failed: no server called '{server}'"
            return "this is a DM — say which server, or use `read_dms`"
        lines = []
        for channel in getattr(guild, "channels", []) or []:
            kind = getattr(getattr(channel, "type", None), "name", "channel")
            lines.append(f"#{getattr(channel, 'name', '?')} — id {channel.id} ({kind})")
        return f"{guild.name}:\n" + ("\n".join(lines[:120]) or "(no channels)")

    async def _search(self, args: Dict[str, Any], message: discord.Message) -> str:
        query = normalize(str(args.get("query") or args.get("q") or ""))
        if not query:
            return "failed: no search text"
        scope = str(args.get("server") or args.get("guild") or args.get("scope") or "").strip()
        everywhere = bool(args.get("everywhere") or args.get("all")) or scope.lower() in {
            "all", "everywhere", "*",
        }

        channels: List[Any] = []
        if everywhere:
            for guild in self._guilds():
                channels.extend(getattr(guild, "text_channels", []) or [])
            channels = channels[: self.MAX_SEARCH_CHANNELS]
            if not channels:
                return "failed: no channels to search"
        elif scope:
            guild = self._find_guild(scope, message)
            if guild is None:
                return f"failed: no server called '{scope}'"
            channels = list(getattr(guild, "text_channels", []) or [])[: self.MAX_SEARCH_CHANNELS]
            if not channels:
                return f"{guild.name} has no readable text channels"
        else:
            channel = await self._find_channel(message, args.get("channel"))
            channels = [channel or message.channel]

        scan = self._limit(args, 200, 500)
        if len(channels) > 1:
            scan = max(20, min(120, scan // min(len(channels), 6)))
        hits: List[str] = []
        multi = bool(everywhere or scope) or len(channels) > 1
        for channel in channels:
            try:
                async for msg in channel.history(limit=scan):
                    if query in normalize(msg.content or ""):
                        author = display_name(getattr(msg, "author", None))
                        snippet = (msg.content or "").replace("\n", " ")[:SNIPPET]
                        where = f"[{self._channel_label(channel)}] " if multi else ""
                        hits.append(f"{where}{author}: {snippet}")
                    if len(hits) >= 10:
                        break
            except (discord.Forbidden, discord.HTTPException, AttributeError):
                continue
            if len(hits) >= 10:
                break
        if not hits:
            where = "anywhere" if everywhere else (
                f"in {scope}" if scope else f"in #{self._channel_name(channels[0])}"
            )
            return f"no messages matching '{query}' {where}"
        return "\n".join(reversed(hits))

    async def _whois(self, args: Dict[str, Any], message: discord.Message) -> str:
        target = args.get("target") or args.get("user") or ""
        user, reason = await resolve_user(self.bot, message, str(target))
        if user is None:
            return f"could not identify ({reason})"
        parts = [
            f"name: {display_name(user)}",
            f"username: {getattr(user, 'name', '?')}",
            f"id: {user.id}",
        ]
        tier = self.allowlist.tier_of(user.id)
        if tier is not None:
            parts.append(f"role here: {tier}")
        created = getattr(user, "created_at", None)
        if created is not None:
            parts.append(f"account created: {created:%Y-%m-%d}")
        joined = getattr(user, "joined_at", None)
        if joined is not None:
            parts.append(f"joined server: {joined:%Y-%m-%d}")
        roles = [r.name for r in getattr(user, "roles", []) if r.name != "@everyone"]
        if roles:
            parts.append("roles: " + ", ".join(roles[:8]))
        stored = self._profile_store()
        record = stored.get(user.id) if stored is not None else None
        if record:
            if record.get("pronouns"):
                parts.append(f"pronouns: {record['pronouns']}")
            bio = " ".join(str(record.get("bio") or "").split())
            if bio:
                parts.append("bio: " + (bio[:160] + "…" if len(bio) > 160 else bio))
        return " | ".join(parts)

    async def _serverinfo(self, args: Dict[str, Any], message: discord.Message) -> str:
        server = args.get("server") or args.get("guild") or args.get("in")
        guild = self._find_guild(server, message)
        if guild is None:
            if server:
                return f"failed: no server called '{server}'"
            return "this is a DM — there is no server here"
        owner = getattr(guild, "owner", None)
        created = getattr(guild, "created_at", None)
        parts = [
            f"server: {guild.name}",
            f"id: {guild.id}",
            f"members: {guild.member_count}",
            f"channels: {len(guild.channels)}",
        ]
        if owner is not None:
            parts.append(f"owner: {display_name(owner)}")
        if created is not None:
            parts.append(f"created: {created:%Y-%m-%d}")
        return " | ".join(parts)

    # ── web + people ────────────────────────────────────────────────
    async def _search_web(self, args: Dict[str, Any], message: discord.Message) -> str:
        query = str(args.get("query") or args.get("q") or "").strip()
        if not query:
            return "failed: no search terms"
        search = getattr(self.bot, "websearch", None)
        if search is None:
            return "failed: web search is not available"
        return await search.search_text(query, self._limit(args, 5, 8))

    async def _research(self, args: Dict[str, Any], message: discord.Message) -> str:
        query = (args.get("query") or args.get("q") or "").strip()
        if not query:
            return "failed: no search text"
        pages = self._limit(args, 2, 3)
        web = getattr(self.bot, "websearch", None)
        if web is None:
            return "failed: search is not wired up"
        return await web.research(query, pages)

    async def _wikipedia(self, args: Dict[str, Any], message: discord.Message) -> str:
        query = str(args.get("query") or args.get("q") or "").strip()
        if not query:
            return "failed: no search terms"
        search = getattr(self.bot, "websearch", None)
        if search is None:
            return "failed: web search is not available"
        return await search.wiki(query)

    async def _read_url(self, args: Dict[str, Any], message: discord.Message) -> str:
        url = str(args.get("url") or args.get("link") or "").strip()
        if not url:
            return "failed: no url given"
        search = getattr(self.bot, "websearch", None)
        if search is None:
            return "failed: web search is not available"
        return await search.fetch(url)

    async def _people(self, args: Dict[str, Any], message: discord.Message) -> str:
        store = getattr(self.bot, "people", None)
        if store is None:
            return "failed: people store not available"
        if not self._is_owner(message):
            return store.describe(message.author.id)
        records = store.recent_speakers(self._limit(args, 10, 20))
        if not records:
            return "nobody has talked to me yet"
        lines = []
        for record in records:
            lines.append(
                f"{record.get('name') or 'unknown'} — {record.get('id')} "
                f"({record.get('messages', 0)} msgs, last seen {record.get('last_seen', '')})"
            )
        return "\n".join(lines)

    async def _profile(self, args: Dict[str, Any], message: discord.Message) -> str:
        store = getattr(self.bot, "people", None)
        if store is None:
            return "failed: people store not available"
        target = args.get("target") or args.get("user")
        if not target:
            user_id = message.author.id
            name = display_name(message.author)
        else:
            user, why = await resolve_user(self.bot, message, str(target))
            if user is None:
                return f"could not identify ({why})"
            user_id = user.id
            name = display_name(user)
        hint = store.style_hint(user_id) or "(not enough data yet)"
        text = f"{store.describe(user_id)}\nHow I'd match {name}: {hint}"
        stored = self._profile_store()
        record = stored.get(user_id) if stored is not None else None
        if record:
            text += "\n" + profiles.describe(record)
        return text

    async def _set_style(self, args: Dict[str, Any], message: discord.Message) -> str:
        if not self._is_owner(message):
            return "refused: only Daddy can set style notes"
        store = getattr(self.bot, "people", None)
        if store is None:
            return "failed: people store not available"
        note = str(args.get("note") or args.get("style") or args.get("text") or "").strip()
        target = args.get("target") or args.get("user")
        if target:
            user, why = await resolve_user(self.bot, message, str(target))
            if user is None:
                return f"could not identify ({why})"
            store.set_note(user.id, note, display_name(user))
            return f"style note for {display_name(user)} set to: {note or '(cleared)'}"
        store.set_note(message.author.id, note, display_name(message.author))
        return f"style note for you set to: {note or '(cleared)'}"

    # ── profiles: my own, and everyone else's ──────────────────────
    IMAGE_MAX_BYTES = 8 * 1024 * 1024
    IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")

    _PRESENCE_WORDS = {
        "online": discord.Status.online,
        "available": discord.Status.online,
        "idle": discord.Status.idle,
        "away": discord.Status.idle,
        "dnd": discord.Status.dnd,
        "do not disturb": discord.Status.dnd,
        "donotdisturb": discord.Status.dnd,
        "invisible": discord.Status.invisible,
        "offline": discord.Status.invisible,
    }
    _ACTIVITY_KINDS = {
        "playing": discord.ActivityType.playing,
        "game": discord.ActivityType.playing,
        "listening": discord.ActivityType.listening,
        "listening to": discord.ActivityType.listening,
        "watching": discord.ActivityType.watching,
        "competing": discord.ActivityType.competing,
    }
    _CLEAR_WORDS = {"clear", "none", "remove", "reset", "default", "delete", "wipe"}

    @staticmethod
    def _first(args: Dict[str, Any], *keys: str) -> Optional[str]:
        for key in keys:
            if key in args and args[key] is not None:
                value = args[key]
                return value if isinstance(value, str) else str(value)
        return None

    def _profile_store(self) -> Any:
        return getattr(self.bot, "profiles", None)

    def _presence_line(self) -> str:
        bot = self.bot
        status = getattr(bot, "status", None)
        status_name = getattr(status, "name", None) or str(status or "unknown")
        parts = [status_name]
        activity = getattr(bot, "activity", None)
        if activity is not None:
            name = getattr(activity, "name", None) or ""
            kind = getattr(getattr(activity, "type", None), "name", "activity")
            emoji = getattr(activity, "emoji", None)
            if emoji is not None:
                name = f"{emoji} {name}".strip()
            if kind == "custom":
                parts.append(f"custom status: {name or '(empty)'}")
            else:
                parts.append(f"{kind} {name}".strip())
        return " · ".join(parts)

    async def _view_profile(self, args: Dict[str, Any], message: discord.Message) -> str:
        """Fetch someone's real Discord profile (bio, pronouns, servers…) and remember it."""
        target = self._first(args, "target", "user", "who", "member", "person")
        query = (target or "").strip()
        if not query or query.lower() in {"me", "self", "myself"}:
            user, why = message.author, "you"
        else:
            user, why = await resolve_user(self.bot, message, query)
        if user is None:
            return f"could not identify ({why})"

        profile = None
        note = ""
        try:
            profile = await user.profile(
                with_mutual_guilds=True, with_mutual_friends=False
            )
        except discord.NotFound:
            note = "(Discord returned no profile — they may have blocked this account or share no server with it)"
        except discord.Forbidden:
            note = "(Discord refused the profile lookup)"
        except Exception as exc:
            note = f"(profile lookup failed: {type(exc).__name__})"

        data = profiles.snapshot(user, profile, self.bot)
        store = self._profile_store()
        if store is not None:
            data = store.remember(data) or data
        text = profiles.describe(data)
        if note:
            text += "\n" + note
        return text

    async def _my_profile(self, args: Dict[str, Any], message: discord.Message) -> str:
        me = self.bot.user
        if me is None:
            return "failed: not logged in yet"
        profile = None
        try:
            profile = await me.profile(
                with_mutual_guilds=False, with_mutual_friends=False
            )
        except Exception:
            profile = None
        data = profiles.snapshot(me, profile, self.bot)
        store = self._profile_store()
        if store is not None and profile is not None:
            data = store.remember(data) or data
        return profiles.describe(data) + "\npresence: " + self._presence_line()

    async def _set_profile(self, args: Dict[str, Any], message: discord.Message) -> str:
        """Change my own Discord profile: bio, display name, pronouns, avatar, banner."""
        if not self._is_owner(message):
            return "refused: only Daddy can change my profile"
        me = self.bot.user
        if me is None:
            return "failed: not logged in yet"

        payload: Dict[str, Any] = {}
        changes: List[str] = []

        bio = self._first(args, "bio", "about", "about_me", "aboutme", "text", "message")
        if bio is not None:
            bio = str(bio).strip()[:190]
            payload["bio"] = bio
            changes.append("bio → " + (f'"{bio}"' if bio else "(cleared)"))

        display = self._first(args, "global_name", "display_name", "display", "name", "nick")
        if display is not None:
            display = str(display).strip()[:32]
            payload["global_name"] = display or None
            changes.append("display name → " + (display or "(cleared)"))

        pronouns = self._first(args, "pronouns", "pronoun")
        if pronouns is not None:
            pronouns = str(pronouns).strip()[:60]
            payload["pronouns"] = pronouns
            changes.append("pronouns → " + (pronouns or "(cleared)"))

        colour = self._first(args, "accent_color", "accent_colour", "color", "colour")
        if colour is not None and colour.strip():
            number = self._parse_colour(colour)
            if number is None:
                return f"failed: '{colour}' is not a colour — use a hex value like #ff8800"
            payload["accent_color"] = number
            changes.append(f"accent colour → {colour}")

        for field, keys in (
            ("avatar", ("avatar", "avatar_url", "pfp", "profile_picture", "picture")),
            ("banner", ("banner", "banner_url")),
        ):
            value = self._first(args, *keys)
            if value is None:
                continue
            blob, error = await self._image_from(value, message)
            if error:
                return f"failed: {field} {error}"
            payload[field] = discord.utils._bytes_to_base64_data(blob) if blob else None
            changes.append(f"{field} → " + ("new image" if blob else "(cleared)"))

        if not payload:
            return (
                "failed: nothing to change — give a bio, global_name, pronouns, "
                "avatar, banner or accent_color"
            )

        result = await self.bot.http.edit_profile(payload)
        if isinstance(result, dict) and result.get("message"):
            return f"failed: Discord rejected the profile change ({result['message']})"

        # discord.py-self builds a fresh user from the response; keep the live one in sync
        if "bio" in payload:
            try:
                me.bio = payload["bio"] or None
            except Exception:
                pass
        if "global_name" in payload:
            try:
                me.global_name = payload["global_name"] or None
            except Exception:
                pass

        store = self._profile_store()
        if store is not None:
            data = profiles.snapshot(me, None, self.bot)
            if "bio" in payload:
                data["bio"] = payload["bio"]
            if "global_name" in payload:
                data["global_name"] = payload["global_name"] or ""
            if "pronouns" in payload:
                data["pronouns"] = payload["pronouns"]
            if "accent_color" in payload:
                data["accent_color"] = payload["accent_color"]
            store.remember(data)

        return "updated my Discord profile: " + "; ".join(changes)

    async def _set_status(self, args: Dict[str, Any], message: discord.Message) -> str:
        """Change my presence and custom status (or a playing/listening activity)."""
        if not self._is_owner(message):
            return "refused: only Daddy can change my status"
        bot = self.bot

        presence_raw = self._first(args, "presence", "state", "online_status", "availability")
        text = self._first(
            args, "text", "custom_status", "status_text", "activity", "message", "name"
        )
        status_raw = self._first(args, "status")
        if status_raw is not None:
            lowered = status_raw.strip().lower()
            if presence_raw is None and lowered in self._PRESENCE_WORDS:
                presence_raw = status_raw
            elif text is None:
                text = status_raw

        kind_raw = (self._first(args, "type", "kind", "activity_type") or "custom").strip().lower()
        emoji_raw = args.get("emoji") or args.get("activity_emoji")

        status = getattr(bot, "status", None) or discord.Status.online
        if presence_raw is not None:
            mapped = self._PRESENCE_WORDS.get(
                str(presence_raw).strip().lower().replace("-", " ")
            )
            if mapped is None:
                return (
                    f"failed: unknown status '{presence_raw}' — "
                    "use online, idle, dnd or invisible"
                )
            status = mapped

        body = "" if text is None else str(text).strip()
        clearing = bool(args.get("clear")) or (
            body.strip().lower() in self._CLEAR_WORDS and not emoji_raw
        )

        if kind_raw in {"", "custom", "status", "text"}:
            if clearing or (text is not None and not body and not emoji_raw):
                activity = None
                label = "cleared my custom status"
            else:
                name = body[:128]
                activity = discord.CustomActivity(
                    name=name or None,
                    emoji=str(emoji_raw) if emoji_raw else None,
                )
                label = f'set custom status "{name}"' if name else "set my custom status"
                if emoji_raw:
                    label += f" with emoji {emoji_raw}"
        else:
            activity_type = self._ACTIVITY_KINDS.get(kind_raw)
            if activity_type is None:
                return (
                    f"failed: unknown activity type '{kind_raw}' — "
                    "use custom, playing, listening, watching or competing"
                )
            if not body:
                return f"failed: no {kind_raw} text given"
            activity = discord.Activity(type=activity_type, name=body[:128])
            label = f"set {kind_raw} → {body[:128]}"
            clearing = False

        await bot.change_presence(status=status, activity=activity)
        bot._custom_status = "" if clearing else body

        state = getattr(status, "name", None) or str(status)
        return f"{label} (presence: {state})"

    @staticmethod
    def _parse_colour(raw: str) -> Optional[int]:
        text = str(raw).strip().lstrip("#")
        if text.lower().startswith("0x"):
            text = text[2:]
        try:
            number = int(text, 16)
        except ValueError:
            return None
        if not 0 <= number <= 0xFFFFFF:
            return None
        return number

    async def _download_image(self, url: str) -> Tuple[bytes, str]:
        timeout = aiohttp.ClientTimeout(total=30)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return b"", f"download failed (HTTP {resp.status})"
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if ctype and not ctype.startswith("image/"):
                        return b"", f"that link is not an image ({ctype.split(';')[0]})"
                    blob = await resp.content.read(self.IMAGE_MAX_BYTES + 1)
        except asyncio.TimeoutError:
            return b"", "download timed out"
        except Exception as exc:
            return b"", f"download failed ({type(exc).__name__})"
        if len(blob) > self.IMAGE_MAX_BYTES:
            return b"", "image is too large (max 8 MB)"
        if not blob:
            return b"", "the link returned nothing"
        return blob, ""

    @staticmethod
    def _looks_like_image(attachment: Any) -> bool:
        ctype = (getattr(attachment, "content_type", "") or "").lower()
        name = (getattr(attachment, "filename", "") or "").lower()
        return ctype.startswith("image/") or name.endswith(
            ActionRunner.IMAGE_EXTENSIONS
        )

    async def _image_from(self, value: str, message: discord.Message) -> Tuple[Optional[bytes], str]:
        """Resolve an avatar/banner argument to bytes (None = clear it)."""
        text = str(value or "").strip()
        if text.lower() in self._CLEAR_WORDS:
            return None, ""
        if text.lower().startswith(("http://", "https://")):
            return await self._download_image(text)
        # otherwise: take the image attached to the message that asked for it
        attachments = [
            a for a in (getattr(message, "attachments", None) or [])
            if self._looks_like_image(a)
        ]
        if not attachments:
            return None, (
                "no image found — give an https link or attach an image to the message"
            )
        attachment = attachments[0]
        size = int(getattr(attachment, "size", 0) or 0)
        if size > self.IMAGE_MAX_BYTES:
            return None, "the attached image is too large (max 8 MB)"
        try:
            blob = await attachment.read()
        except Exception as exc:
            return None, f"could not read the attachment ({type(exc).__name__})"
        if len(blob) > self.IMAGE_MAX_BYTES:
            return None, "the attached image is too large (max 8 MB)"
        return blob, ""

    # ── reminders ──────────────────────────────────────────────────
    def _reminder_store(self) -> Any:
        return getattr(self.bot, "reminders", None)

    async def _remind(self, args: Dict[str, Any], message: discord.Message) -> str:
        store = self._reminder_store()
        if store is None:
            return "failed: reminders are not available"

        text = str(
            args.get("text")
            or args.get("message")
            or args.get("what")
            or args.get("task")
            or ""
        ).strip()
        when_raw = str(
            args.get("when")
            or args.get("in")
            or args.get("time")
            or args.get("at")
            or args.get("delay")
            or ""
        ).strip()

        due = parse_when(when_raw) if when_raw else None
        if due is None:
            # The whole sentence may have arrived in one field.
            combined = f"{when_raw} {text}".strip() or text
            due, cleaned = split_when(combined)
            if due is not None and cleaned:
                text = cleaned

        if due is None:
            return (
                "failed: I could not work out when that is. Use a time like "
                "'in 10 minutes', 'at 18:30', 'tomorrow at 9' or 'friday at 7pm'."
            )

        delay = (due - datetime.now()).total_seconds()
        if delay < MIN_DELAY:
            return "failed: that time is too soon — it has already passed or is only seconds away."
        if delay > MAX_DELAY:
            return "failed: that is more than a year away, so I will not keep it."

        if len(store.pending(channel_id=message.channel.id)) >= MAX_PER_CHANNEL:
            return "failed: this channel already has too many reminders pending."

        body = text or "(no description)"
        item = store.add(
            message.channel.id,
            message.author.id,
            body,
            due,
            getattr(getattr(message, "guild", None), "id", None),
        )
        stamp = datetime.fromtimestamp(item["due"]).strftime("%a %d %b %H:%M")
        return f"⏰ Reminder `#{item['id']}` set for {stamp} (in {describe_delay(due)}) — {body}"

    async def _reminders(self, args: Dict[str, Any], message: discord.Message) -> str:
        store = self._reminder_store()
        if store is None:
            return "failed: reminders are not available"
        wanted = str(args.get("scope") or args.get("which") or "").strip().lower()
        show_all = wanted in ("all", "everywhere", "everyone") and self._is_owner(message)
        if show_all:
            return store.listing(store.all())
        return store.listing(store.pending(channel_id=message.channel.id))

    async def _cancel_reminder(self, args: Dict[str, Any], message: discord.Message) -> str:
        store = self._reminder_store()
        if store is None:
            return "failed: reminders are not available"
        raw = str(
            args.get("id") or args.get("reminder") or args.get("number") or args.get("which") or ""
        ).strip().lstrip("#")
        if not raw.isdigit():
            return "failed: which reminder? Give me its number from the list."
        # Master can cancel anyone's; everyone else only their own.
        owner = None if self._is_owner(message) else message.author.id
        item = store.cancel(int(raw), owner)
        if item is None:
            return f"failed: no reminder `#{raw}` of yours found."
        return f"🗑 Cancelled `#{item['id']}` — {item.get('text')}"

    # ── remembered facts ───────────────────────────────────────────
    def _fact_store(self) -> Any:
        return getattr(self.bot, "facts", None)

    async def _remember(self, args: Dict[str, Any], message: discord.Message) -> str:
        store = self._fact_store()
        if store is None:
            return "failed: memory notes are not available"
        fact = str(
            args.get("fact") or args.get("text") or args.get("note") or args.get("what") or ""
        ).strip()
        if not fact:
            return "failed: there is nothing to remember"

        target = args.get("target") or args.get("user")
        if target and self._is_owner(message):
            user, why = await resolve_user(self.bot, message, str(target))
            if user is None:
                return f"could not identify ({why})"
            return store.remember(user.id, fact, display_name(user))
        return store.remember(message.author.id, fact, display_name(message.author))

    async def _recall(self, args: Dict[str, Any], message: discord.Message) -> str:
        store = self._fact_store()
        if store is None:
            return "failed: memory notes are not available"
        target = args.get("target") or args.get("user")
        if target:
            if not self._is_owner(message):
                return "refused: only Daddy can read someone else's notes"
            user, why = await resolve_user(self.bot, message, str(target))
            if user is None:
                return f"could not identify ({why})"
            return store.listing(user.id, display_name(user))
        return store.listing(message.author.id, display_name(message.author))

    async def _forget_fact(self, args: Dict[str, Any], message: discord.Message) -> str:
        store = self._fact_store()
        if store is None:
            return "failed: memory notes are not available"
        which = str(
            args.get("fact") or args.get("text") or args.get("id") or args.get("which") or ""
        ).strip()

        target = args.get("target") or args.get("user")
        user_id = message.author.id
        if target and self._is_owner(message):
            user, why = await resolve_user(self.bot, message, str(target))
            if user is None:
                return f"could not identify ({why})"
            user_id = user.id

        if which.lower() in ("all", "everything", "every note"):
            removed = store.clear(user_id)
            return f"🗑 Forgot {removed} note(s)." if removed else "There was nothing to forget."
        if not which:
            return "failed: which note? Give me its number or part of its text."

        return store.forget(user_id, which)

    # ── servers and channels ────────────────────────────────────────
    async def _create_server(self, args: Dict[str, Any], message: discord.Message) -> str:
        name = str(args.get("name") or args.get("server") or "").strip()
        if not name:
            return "failed: no server name"
        guild = await self.bot.create_guild(name=name[:100])
        channel = None
        try:
            channel = await guild.create_text_channel("general")
        except discord.HTTPException:
            pass
        invite_url = ""
        if channel is not None:
            try:
                invite = await channel.create_invite(max_age=0, max_uses=0, unique=False)
                invite_url = invite.url
            except discord.HTTPException:
                invite_url = ""
        if invite_url:
            try:
                master = self.bot.get_user(self.bot.cfg.master_id)
                if master is not None:
                    dm = await master.create_dm()
                    await dm.send(f"Your new server **{guild.name}**: {invite_url}")
            except discord.HTTPException:
                pass
        if invite_url:
            return f"created server '{guild.name}' and DM'd Daddy the invite {invite_url}"
        return f"created server '{guild.name}' (id {guild.id}), no invite created"

    async def _create_channel(self, args: Dict[str, Any], message: discord.Message) -> str:
        guild = getattr(message, "guild", None)
        if guild is None:
            return "failed: this is a DM — channels need a server"
        name = str(args.get("name") or args.get("channel") or "").strip()
        if not name:
            return "failed: no channel name"
        kind = str(args.get("type") or "text").strip().lower()
        if kind in ("voice", "vc"):
            channel = await guild.create_voice_channel(name[:100])
        elif kind in ("category", "group"):
            channel = await guild.create_category(name[:100])
        else:
            kind = "text"
            channel = await guild.create_text_channel(name[:100])
        return f"created #{channel.name} ({kind}) in {guild.name}"

    async def _delete_channel(self, args: Dict[str, Any], message: discord.Message) -> str:
        channel = await self._find_channel(message, args.get("channel"))
        if channel is None:
            return f"failed: no channel called '{args.get('channel')}'"
        name = self._channel_name(channel)
        await channel.delete()
        return f"deleted #{name}"

    async def _rename_channel(self, args: Dict[str, Any], message: discord.Message) -> str:
        channel = await self._find_channel(message, args.get("channel"))
        if channel is None:
            return "failed: channel not found"
        name = str(args.get("name") or "").strip()
        if not name:
            return "failed: no new name"
        old = self._channel_name(channel)
        await channel.edit(name=name[:100])
        return f"renamed #{old} to #{name}"

    async def _create_invite(self, args: Dict[str, Any], message: discord.Message) -> str:
        channel = await self._find_channel(message, args.get("channel"))
        if channel is None:
            return "failed: channel not found"
        try:
            max_age = int(args.get("max_age") or 0)
        except (TypeError, ValueError):
            max_age = 0
        try:
            max_uses = int(args.get("max_uses") or 0)
        except (TypeError, ValueError):
            max_uses = 0
        invite = await channel.create_invite(
            max_age=max(0, max_age), max_uses=max(0, max_uses), unique=False
        )
        return f"invite for #{self._channel_name(channel)}: {invite.url}"

    async def _create_thread(self, args: Dict[str, Any], message: discord.Message) -> str:
        name = str(args.get("name") or "").strip()
        if not name:
            return "failed: no thread name"
        target = await self._resolve_message(message, args, fallback=True)
        if target is None:
            return "failed: no message to start a thread from"
        thread = await target.create_thread(name=name[:100])
        return f"created thread '{thread.name}'"

    # ── live voice channel ──────────────────────────────────────────
    async def _join_vc(self, args: Dict[str, Any], message: discord.Message) -> str:
        guild = getattr(message, "guild", None)
        if guild is None:
            return "failed: voice channels need a server"
        want = str(args.get("channel") or args.get("name") or "").strip().lower()
        channel = None
        if want:
            for ch in getattr(guild, "voice_channels", []):
                if ch.name.lower() == want or want in ch.name.lower():
                    channel = ch
                    break
        if channel is None:
            channel = self.bot._resolve_vc_channel(message)
        if channel is None:
            return "failed: no voice channel to join here"
        return await self.bot.voice.join(channel, self.bot._on_voice_speech)

    async def _leave_vc(self, args: Dict[str, Any], message: discord.Message) -> str:
        return await self.bot.voice.leave()

    def _voice_args(self, message: discord.Message) -> Dict[str, Any]:
        """Character-voice kwargs (tsundere → Natsuki, …) for this speaker."""
        lookup = getattr(self.bot, "_voice_for", None)
        if lookup is None:
            return {}
        try:
            return dict(lookup(message.channel.id, message.author.id))
        except Exception:  # noqa: BLE001 - a voice lookup must never break an action
            return {}

    async def _speak(self, args: Dict[str, Any], message: discord.Message) -> str:
        text = str(args.get("text") or args.get("message") or "").strip()
        if not text:
            return "failed: nothing to say"
        if not self.bot.voice.connected:
            return "failed: not in a voice channel"
        if not self.bot.voice.say_voice():
            return "failed: TTS is unavailable or reply mode is text-only"
        ok = await self.bot.voice.speak(text, **self._voice_args(message))
        return "speaking it out loud in the voice channel" if ok else "failed: could not queue speech"

    async def _voice_note(self, args: Dict[str, Any], message: discord.Message) -> str:
        text = str(args.get("text") or args.get("message") or "").strip()
        if not text:
            return "failed: nothing to say"
        try:
            await voicenote.send(
                message.channel,
                text,
                content=str(args.get("caption") or "") or None,
                **self._voice_args(message),
            )
        except Exception as exc:  # noqa: BLE001
            return f"failed: could not send the voice message ({exc})"
        return f"sent a voice message in #{self._channel_name(message.channel)}"

    async def _vc_mode(self, args: Dict[str, Any], message: discord.Message) -> str:
        mode = str(args.get("mode") or args.get("value") or "").strip().lower()
        if mode in ("tts", "spoken", "audio"):
            mode = "voice"
        return self.bot.voice.set_mode(mode)

    # ── moderation ──────────────────────────────────────────────────
    async def _kick(self, args: Dict[str, Any], message: discord.Message) -> str:
        target = args.get("target") or args.get("user") or ""
        reason = str(args.get("reason") or "").strip() or None
        user, why = await resolve_user(self.bot, message, str(target))
        if not isinstance(user, discord.Member):
            return f"failed: could not find a member ({why})"
        await user.kick(reason=reason)
        return f"kicked {display_name(user)}"

    async def _ban(self, args: Dict[str, Any], message: discord.Message) -> str:
        guild = getattr(message, "guild", None)
        if guild is None:
            return "failed: bans need a server"
        target = args.get("target") or args.get("user") or ""
        reason = str(args.get("reason") or "").strip() or None
        user, why = await resolve_user(self.bot, message, str(target))
        if user is None:
            return f"failed: could not identify ({why})"
        await guild.ban(user, reason=reason, delete_message_days=0)
        return f"banned {display_name(user)}"

    async def _unban(self, args: Dict[str, Any], message: discord.Message) -> str:
        guild = getattr(message, "guild", None)
        if guild is None:
            return "failed: bans need a server"
        raw = str(args.get("user_id") or args.get("target") or args.get("user") or "")
        digits = re.sub(r"\D", "", raw)
        if not digits:
            return "failed: need the user id to unban"
        await guild.unban(discord.Object(id=int(digits)))
        return f"lifted the ban for id {digits}"

    async def _add_role(self, args: Dict[str, Any], message: discord.Message) -> str:
        target = args.get("target") or args.get("user") or ""
        user, why = await resolve_user(self.bot, message, str(target))
        if not isinstance(user, discord.Member):
            return f"failed: could not find a member ({why})"
        role = self._find_role(user.guild, args.get("role"))
        if role is None:
            return f"failed: no role called '{args.get('role')}'"
        await user.add_roles(role)
        return f"gave {role.name} to {display_name(user)}"

    async def _remove_role(self, args: Dict[str, Any], message: discord.Message) -> str:
        target = args.get("target") or args.get("user") or ""
        user, why = await resolve_user(self.bot, message, str(target))
        if not isinstance(user, discord.Member):
            return f"failed: could not find a member ({why})"
        role = self._find_role(user.guild, args.get("role"))
        if role is None:
            return f"failed: no role called '{args.get('role')}'"
        await user.remove_roles(role)
        return f"removed {role.name} from {display_name(user)}"

    async def _nickname(self, args: Dict[str, Any], message: discord.Message) -> str:
        target = args.get("target") or args.get("user") or ""
        name = str(
            args.get("name") or args.get("nickname") or args.get("nick") or ""
        ).strip()
        if str(target).strip().lower() in {"me", "myself", "self", "you", "yourself", "my"}:
            guild = getattr(message, "guild", None)
            me = self.bot.user
            if guild is None or me is None:
                return "failed: there is no server here to set a nickname in"
            member = guild.get_member(me.id)
            if member is None:
                return "failed: I could not find myself in this server"
            await member.edit(nick=name[:32] or None)
            return f"set my nickname in this server to {name or '(cleared)'}"
        user, why = await resolve_user(self.bot, message, str(target))
        if not isinstance(user, discord.Member):
            return f"failed: could not find a member ({why})"
        await user.edit(nick=name[:32] or None)
        return f"set {display_name(user)}'s nickname to {name or '(cleared)'}"

    async def _slowmode(self, args: Dict[str, Any], message: discord.Message) -> str:
        channel = await self._find_channel(message, args.get("channel"))
        if channel is None:
            return "failed: channel not found"
        try:
            seconds = int(args.get("seconds") or args.get("duration") or 0)
        except (TypeError, ValueError):
            seconds = 0
        seconds = max(0, min(seconds, 21600))
        await channel.edit(slowmode_delay=seconds)
        return f"slowmode in #{self._channel_name(channel)} set to {seconds}s"

    async def _pin(self, args: Dict[str, Any], message: discord.Message) -> str:
        target = await self._resolve_message(message, args, fallback=True)
        if target is None:
            return "failed: no message to pin"
        await target.pin()
        return "pinned the message"

    async def _unpin(self, args: Dict[str, Any], message: discord.Message) -> str:
        target = await self._resolve_message(message, args, fallback=True)
        if target is None:
            return "failed: no message to unpin"
        await target.unpin()
        return "unpinned the message"

    # ── people: master only ─────────────────────────────────────────
    async def _allow(self, args: Dict[str, Any], message: discord.Message) -> str:
        if not self._is_owner(message):
            return "refused: only Daddy can change who I answer"
        raw = (
            args.get("target")
            or args.get("user")
            or args.get("id")
            or args.get("name")
            or args.get("who")
            or ""
        )
        tier = str(args.get("tier") or args.get("role") or TIER_GUEST).strip().lower()
        if tier in ("mod", "moderator", "admin"):
            tier = TIER_ADMIN
        if tier not in ASSIGNABLE_TIERS:
            tier = TIER_GUEST
        uid, name, reason = await self._resolve_target(message, raw)
        if uid is None:
            return f"could not tell who to add ({reason})"
        if uid == getattr(self.bot.user, "id", None):
            return "refused: that is me"
        if uid == self.bot.cfg.master_id:
            return "already answered — that is Daddy"
        added = self.allowlist.add(uid, name, tier)
        state = "added" if added else "updated"
        return f"{state}: {name} (id {uid}) as {tier} — matched by {reason}"

    async def _deny(self, args: Dict[str, Any], message: discord.Message) -> str:
        if not self._is_owner(message):
            return "refused: only Daddy can change who I answer"
        raw = (
            args.get("target")
            or args.get("user")
            or args.get("id")
            or args.get("name")
            or args.get("who")
            or ""
        )
        uid, name, reason = await self._resolve_target(message, raw)
        if uid is None:
            return f"could not tell who to remove ({reason})"
        if uid == self.bot.cfg.master_id:
            return "refused: Daddy cannot be removed"
        removed = self.allowlist.remove(uid)
        return (
            f"removed {name} (id {uid}) from the list — matched by {reason}"
            if removed
            else f"{name} (id {uid}) was not on the list"
        )

    # ── target resolution (works even with a cold member cache) ─────
    def _match_allowlist(self, query: str) -> Optional[Tuple[int, str]]:
        """Find someone already on the list by name or by a bare id."""
        q = normalize(query)
        if not q:
            return None
        raw = str(query or "").strip().strip("<@!>")
        if raw.isdigit():
            uid = int(raw)
            stored = self.allowlist.name_of(uid)
            if stored or self.allowlist.contains(uid):
                return uid, stored or str(uid)
        best_score, best = 0.0, None
        for uid, entry in self.allowlist.entries().items():
            name = str(entry.get("name") or "")
            if not name:
                continue
            score = name_score(q, _NamedUser(uid, name))
            if score >= 0.6 and score > best_score:
                best_score, best = score, (uid, name)
        return best

    async def _resolve_target(
        self, message: discord.Message, raw: Any
    ) -> Tuple[Optional[int], str, str]:
        """Return (user_id, name, reason) without needing the member cache.

        Order: mention → raw id → allowlist name → live member/history lookup.
        The allowlist step is what makes "promote <guest>" work reliably, since
        a promoted user is already listed and so their name is known.
        """
        text = str(raw or "").strip()

        for user in getattr(message, "mentions", []) or []:
            if user.id != getattr(self.bot.user, "id", None):
                return user.id, display_name(user), "the mention in your message"

        maybe_id = extract_id(text)
        if maybe_id:
            stored = self.allowlist.name_of(maybe_id)
            return maybe_id, stored or str(maybe_id), f"id {maybe_id}"

        hit = self._match_allowlist(text)
        if hit is not None:
            return hit[0], hit[1], f"the list entry '{hit[1]}'"

        user, reason = await resolve_user(self.bot, message, text)
        if user is None:
            return None, "", reason
        return user.id, display_name(user), reason

    # ── permissions inside the allowlist ────────────────────────────
    async def _promote(self, args: Dict[str, Any], message: discord.Message) -> str:
        if not self._is_owner(message):
            return "refused: only Daddy can promote someone to admin"
        raw = (
            args.get("target")
            or args.get("user")
            or args.get("id")
            or args.get("name")
            or args.get("who")
            or ""
        )
        uid, name, reason = await self._resolve_target(message, raw)
        if uid is None:
            return (
                f"could not tell who to promote ({reason}) — "
                "give a name, an id or a mention"
            )
        if uid == self.bot.cfg.master_id:
            return "that is Daddy already"
        if uid == getattr(self.bot.user, "id", None):
            return "refused: that is me"
        if not self.allowlist.contains(uid):
            if self.allowlist.add(uid, name, TIER_ADMIN):
                return f"added {name} (id {uid}) as admin — matched by {reason}"
            return f"failed: could not add {name} (id {uid})"
        if not self.allowlist.set_tier(uid, TIER_ADMIN):
            return f"failed: could not promote {name} (id {uid})"
        return f"promoted {name} (id {uid}) to admin — matched by {reason}"

    async def _demote(self, args: Dict[str, Any], message: discord.Message) -> str:
        if not self._is_owner(message):
            return "refused: only Daddy can demote an admin"
        raw = (
            args.get("target")
            or args.get("user")
            or args.get("id")
            or args.get("name")
            or args.get("who")
            or ""
        )
        uid, name, reason = await self._resolve_target(message, raw)
        if uid is None:
            return f"could not tell who to demote ({reason})"
        if uid == self.bot.cfg.master_id:
            return "refused: Daddy cannot be demoted"
        if not self.allowlist.contains(uid):
            return f"{name} (id {uid}) is not on the list"
        if not self.allowlist.set_tier(uid, TIER_GUEST):
            return f"failed: could not demote {name} (id {uid})"
        return f"demoted {name} (id {uid}) back to guest — matched by {reason}"

    async def _show_allowlist(self, args: Dict[str, Any], message: discord.Message) -> str:
        if not self._is_owner(message):
            return "refused: only Daddy can see the list"
        entries = self.allowlist.entries()
        if not entries:
            return "the list is empty — I only answer Daddy"
        lines = []
        for uid, entry in entries.items():
            name = entry.get("name") or "unnamed"
            tier = entry.get("tier") or TIER_GUEST
            lines.append(f"{name} — {uid} ({tier})")
        return "\n".join(lines)

    async def _set_personality(self, args: Dict[str, Any], message: discord.Message) -> str:
        """Set/clear a personality. Mommy/Daddy: anyone here; others: themselves only."""
        bot = self.bot
        boss = self.level_for(message) >= LEVEL_MOMMY
        author = int(message.author.id)
        name = str(
            args.get("personality") or args.get("name") or args.get("text") or ""
        ).strip()
        channel_id = int(getattr(message.channel, "id", 0) or 0)
        clearing = (not name) or name.lower() in {
            "off", "reset", "clear", "none", "default", "normal", "stop", "remove",
        }
        raw = args.get("targets") or args.get("to") or args.get("target") or []
        if isinstance(raw, str):
            ids = [int(x) for x in re.findall(r"\d{5,}", raw)]
            if not ids:
                ids = bot._personality_targets(message, raw)
        elif isinstance(raw, (list, tuple)):
            ids = [int(x) for x in raw if str(x).isdigit()]
        else:
            ids = [int(raw)] if str(raw).isdigit() else []

        if not boss:
            # Admin and below: their own personal entry only — never the channel
            # default, never someone else's.
            if ids and set(ids) != {author}:
                return "refused: only Mommy or Daddy can set a personality for someone else"
            if clearing:
                removed = bot.personalities.clear(channel_id, [author])
                return "your personal personality is cleared" if removed else "you had no personal personality"
            bot.personalities.set(channel_id, name, [author], author)
            return f"personality set to '{name}' — just for you"

        if clearing:
            bot.personalities.clear(channel_id, ids or None)
            return "personality cleared — back to normal"
        bot.personalities.set(channel_id, name, ids, author)
        who = ", ".join(f"<@{i}>" for i in ids) if ids else "everyone here"
        return f"personality set to '{name}' — {who}"

    async def _command(self, args: Dict[str, Any], message: discord.Message) -> str:
        text = str(args.get("text") or args.get("command") or "").strip()
        if not text:
            return "failed: no command text"
        await message.channel.send(text[:2000])
        return f"sent '{text[:60]}' as a plain message in #{self._channel_name(message.channel)}"
