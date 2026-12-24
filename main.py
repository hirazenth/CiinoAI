"""main.py — master-only Discord chatbot selfbot with Discord tool use.

Trigger rules:
  • DMs    → always answered (no mention needed — this was the old bug)
  • guild  → answered when the message @mentions the account or replies to one
             of its own messages
  • the author must be the master, or on the owner-managed allowlist

No command prefix exists. Everyone else is ignored silently.

Run:  python main.py
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import tempfile
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import discord
import chess

from actions import LEVEL_MOMMY, ActionRunner, is_info_action
from agents import Coordinator
from allowlist import AllowList, TIER_MOMMY, tier_label
from asr import available as asr_available
from asr import contains_bot_name, transcribe
from chatbot import ChatClient, TokenRouterClient, TokenRouterError
from config import AELODIE_ID, BASE_DIR, LOVE_NAME, LOVE_SELF, Settings, load_settings
from facts import FactStore
from games import (
    DEFAULT_ELO,
    ChessGame,
    GameStore,
    best_move as games_best,
    engine_name as chess_engine_name,
    looks_like_chess,
    looks_like_pgn,
    stated_bot_colour,
)
from gifs import GifClient
from memory import MemoryStore
from people import PeopleStore
from profiles import ProfileStore
from reminders import ReminderStore
from vision import VisionAgent, attachments_of
from voicechat import VoiceManager, name_prompt, voice_available
import tts
import voicenote
import personalities as psn
import directions
import emotions
import sitestatus
from tts import available as tts_available
from websearch import WebSearch
from utils.helpers import (
    clean_content,
    human_chunks,
    humanise,
    parse_action,
    scrub_ai_history,
    scrub_ai_lines,
    shorten,
    split_message,
    strip_action_blocks,
    strip_deliberation,
    strip_tool_markup,
)
from utils.resolve import display_name, extract_id

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s │ %(levelname)-7s │ %(name)s │ %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("selfbot")
# Third-party chatter that says nothing in bot.log: voice_recv logs a line per
# RTCP packet ("unexpected rtcp packet", "WS payload has extra keys") which
# floods a healthy session. Re-enable with LOG_LEVEL=DEBUG.
for _noisy in ("discord.ext.voice_recv.reader", "discord.ext.voice_recv.gateway"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

RESET_WORDS = {"reset", "clear", "forget", "new chat", "start over"}
EMPTY_PING_TEXT = "Hey"
IMAGE_PING_TEXT = "what am I looking at here?"
# Short self-check phrases answered from local state (master only) — cheap way
# to answer "is the bot healthy?" without spending an API round trip.
STATUS_WORDS = {
    "status", "debug", "stats", "health", "diagnose",
    "are you ok", "are you up", "you alive", "ping",
}
CHAT_CONTEXT_TTL = 20.0  # seconds; avoid re-fetching on rapid replies

# Voice-channel requests, matched on the raw text so they work without the model.
_VC_JOIN_RE = re.compile(
    r"\b(?:join|hop\s+(?:in(?:to)?|on)|come\s+(?:to|in(?:to)?|on)|get\s+(?:in(?:to)?|on)|"
    r"enter|connect\s+(?:to|into)|get\s+on)\b[^.!?]{0,24}"
    r"\b(?:vc|voice(?:\s*channel|\s*chat)?|call)\b",
    re.IGNORECASE,
)
_VC_LEAVE_RE = re.compile(
    r"\b(?:leave|disconnect(?:\s+from)?|exit|get\s+out\s+of|dip\s+(?:from|out\s+of)|bail\s+(?:on|from))\b"
    r"[^.!?]{0,24}\b(?:vc|voice(?:\s*channel|\s*chat)?|call)\b",
    re.IGNORECASE,
)
_VC_STATUS_RE = re.compile(r"^(?:vc|voice)\s*(?:status|state|info)$", re.IGNORECASE)
# How the bot answers in voice: chat only, TTS only, or both (master switches it).
_VC_MODE_SET_RE = re.compile(
    r"^(?:vc|voice)\s*(?:reply|replies|mode|output)\s*(?:to|=|:)?\s*(text|voice|tts|both)$",
    re.IGNORECASE,
)
_VC_MODE_SHORT_RE = re.compile(r"^(?:vc|voice)\s+(text|voice|tts|both)$", re.IGNORECASE)
_VC_MODE_SHOW_RE = re.compile(
    r"^(?:vc|voice)\s*(?:reply|replies|mode|output)$", re.IGNORECASE
)
_VC_SAY_RE = re.compile(r"^(?:vc|voice)\s+(?:say|speak)\s+(.{1,300})$", re.IGNORECASE)

# `.gender female|male` / `voice gender male` — switches the TTS voice + pronouns.
_GENDER_RE = re.compile(
    r"^\.?\s*(?:gender|vc\s+gender|voice\s+gender|tts\s+gender|voice|vc)\s*"
    r"(?:to|=|:)?\s*(female|male|f|m|girl|boy|woman|man|lady|guy|she|he|her|him)?$",
    re.IGNORECASE,
)


class VoiceMessage:
    """Just enough of a discord.Message for the reply pipeline (VC speech).

    Voice chat has no message object, but the rest of the bot (history, context,
    actions, sending) is written around one — this stands in for it.
    """

    def __init__(self, channel: Any, author: Any, text: str) -> None:
        self.channel = channel
        self.author = author
        self.guild = getattr(channel, "guild", None)
        self.content = text
        self.attachments: List[Any] = []
        self.mentions: List[Any] = []
        self.reference = None
        self.id = discord.utils.time_snowflake(datetime.now(timezone.utc))

    async def reply(self, content: Optional[str] = None, *, mention_author: bool = False, **kwargs: Any):
        return await self.channel.send(content, **kwargs)

_ADMIN_WORDS = r"(?:admin|administrator|admins)"
_ROLE_WORDS = r"(?:admin|administrator|admins|guest)"
_NAME = r"([\w .'@<>!\-]{1,40})"

# Ordered: first match wins. Each entry is (verb, compiled pattern with target in group 1).
_TIER_PATTERNS: List[tuple] = [
    ("promote", re.compile(rf"\bpromote\s+(?!mean|what|how|why|does|do\b|works\b){_NAME}", re.I)),
    ("promote", re.compile(rf"\b(?:make|set)\s+{_NAME}\s+(?:an?\s+)?{_ADMIN_WORDS}\b", re.I)),
    ("promote", re.compile(rf"\b(?:give|grant)\s+{_ADMIN_WORDS}\s+to\s+{_NAME}", re.I)),
    ("promote", re.compile(rf"\b(?:give|grant)\s+{_NAME}\s+{_ADMIN_WORDS}\b", re.I)),
    ("promote", re.compile(r"\badmin\s+not\s+guest\b", re.I)),
    ("demote", re.compile(rf"\bdemote\s+(?!mean|what|how|why|does|do\b){_NAME}", re.I)),
    ("demote", re.compile(rf"\b(?:remove|revoke|strip)\s+(?:the\s+)?{_ADMIN_WORDS}\s+(?:from\s+)?{_NAME}", re.I)),
    ("demote", re.compile(rf"\b(?:remove|revoke|strip)\s+{_NAME}\s+(?:from\s+)?(?:being\s+)?{_ADMIN_WORDS}\b", re.I)),
    ("demote", re.compile(rf"\bmake\s+{_NAME}\s+(?:an?\s+)?guest\b", re.I)),
    ("demote", re.compile(rf"\b{_NAME}\s+(?:should\s+)?no\s+longer\s+be\s+(?:an?\s+)?{_ROLE_WORDS}\b", re.I)),
]

_TARGET_STOPWORDS = {
    "him", "her", "them", "this", "that", "the", "a", "an", "to", "as", "from",
    "should", "now", "back", "again", "please", "his", "their",
}


def detect_tier_change(text: str):
    """Return (verb, target_text) for an explicit promote/demote, else None."""
    if not text:
        return None
    for verb, pattern in _TIER_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        target = ""
        if match.groups():
            target = (match.group(1) or "").strip(" .,!?:;")
        cleaned = " ".join(
            word for word in target.replace("<", " ").replace(">", " ").split()
            if word.lower() not in _TARGET_STOPWORDS
        ).strip()
        return verb, cleaned
    return None


MEMORY_FILE = BASE_DIR / "memory.json"
ALLOWLIST_FILE = BASE_DIR / "allowlist.json"
PEOPLE_FILE = BASE_DIR / "people.json"
REMINDERS_FILE = BASE_DIR / "reminders.json"
FACTS_FILE = BASE_DIR / "facts.json"
GAMES_FILE = BASE_DIR / "games.json"
PROFILES_FILE = BASE_DIR / "profiles.json"
PERSONALITIES_FILE = BASE_DIR / "personalities.json"
DIRECTIONS_FILE = BASE_DIR / "directions.json"
EMOTIONS_FILE = BASE_DIR / "emotions.json"

REMINDER_TICK = 15.0  # seconds between "is anything due?" checks

# SAN-looking tokens in prose, and whether one is actually legal on a board.
_SAN_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(O-O-O|O-O|[KQRBN][a-h]?[1-8]?x?[a-h][1-8](?:=[QRBN])?[+#]?"
    r"|[a-h](?:x[a-h])?[1-8](?:=[QRBN])?[+#]?)(?![A-Za-z0-9])"
)


def _san_tokens(text: str) -> list:
    """Move-looking words in a sentence (may include prose like 'to h6')."""
    return _SAN_TOKEN_RE.findall(text or "")


def _legal_san(board: chess.Board, token: str) -> bool:
    try:
        return board.parse_san(token) in board.legal_moves
    except Exception:  # noqa: BLE001 - not SAN at all
        return False


class ChatSelfBot(discord.Client):
    """A Discord user account that chats with its master (and allowed people)."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(
            self_bot=True,
            allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False, users=True, replied_user=True
            ),
        )
        self.cfg = settings
        self.ai = TokenRouterClient(
            api_key=settings.api_key,
            base_url=settings.base_url,
            model=settings.model,
            system_prompt=settings.system_prompt,
            temperature=settings.temperature,
            max_tokens=settings.max_tokens,
        )
        self.memory = MemoryStore(
            MEMORY_FILE, settings.memory_messages, settings.memory_chars
        )
        self.allowlist = AllowList(ALLOWLIST_FILE, settings.master_id)
        self.gifs = GifClient(settings.discord_token)
        self.people = PeopleStore(PEOPLE_FILE)
        self.reminders = ReminderStore(REMINDERS_FILE)
        self.facts = FactStore(FACTS_FILE)
        self.games = GameStore(GAMES_FILE)
        self.profiles = ProfileStore(PROFILES_FILE)
        self.personalities = psn.PersonalityStore(PERSONALITIES_FILE)
        self.directions = directions.DirectionStore(DIRECTIONS_FILE)
        self.emotions = emotions.MoodStore(EMOTIONS_FILE)
        self._custom_status = ""
        self.websearch = WebSearch()
        self.voice = VoiceManager(self)
        self._vc_lines: Dict[int, deque] = defaultdict(lambda: deque(maxlen=12))
        self.actions = ActionRunner(self, self.allowlist)
        self._people_ticks = 0
        self._chat_cache: Dict[int, Any] = {}
        self._locks: Dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._started_at = time.time()
        self._reminder_task: Optional[asyncio.Task] = None
        self._site_task: Optional[asyncio.Task] = None
        # last exchanges, in memory only — the website's live feed reads this
        self._site_events: deque = deque(maxlen=24)
        # Created in on_ready; null-guarded here so an early event cannot crash.
        self.vision: Optional[VisionAgent] = None
        self.vision_ai: Optional[ChatClient] = None
        self.agents: Optional[Coordinator] = None

    # ── lifecycle ────────────────────────────────────────────────────
    async def on_ready(self) -> None:
        log.info("Logged in as %s (id %s)", self.user, self.user.id)
        log.info(
            "Master: %s — allowlist: %d extra id(s)",
            self.cfg.master_id,
            len(self.allowlist.ids()),
        )
        log.info("Model: %s @ %s", self.cfg.model, self.ai.endpoint)

        # ── vision agent: NVIDIA Nemotron VL, used only when a message has an image
        self.vision = None
        self.vision_ai = None
        if self.cfg.vision_enabled and self.cfg.nvidia_api_key:
            self.vision_ai = ChatClient(
                api_key=self.cfg.nvidia_api_key,
                base_url=self.cfg.vision_base_url or self.cfg.base_url,
                model=self.cfg.vision_model,
                system_prompt="",
                temperature=0.1,
                max_tokens=1024,
            )
            self.vision = VisionAgent(self.vision_ai)
            log.info(
                "Vision: %s @ %s", self.cfg.vision_model, self.vision_ai.endpoint
            )
        else:
            log.info("Vision: disabled (no NVIDIA_API_KEY)")

        # ── agent team: planner → executor → critic → composer ───────────────
        self.agents = Coordinator(self.ai, max_steps=4)
        if asr_available():
            log.info("Voice: offline transcription ready (whisper.cpp + ffmpeg)")
        else:
            log.warning("Voice: unavailable — no whisper-cli/model/ffmpeg found")
        log.info(
            "Voice channels: %s",
            "ready — say 'join vc'" if voice_available()
            else "unavailable (needs PyNaCl + discord-ext-voice-recv + whisper)",
        )
        log.info(
            "Voice replies: %s (mode: %s — 'vc reply text|voice|both')",
            f"TTS via {tts.engine_name()}" if tts_available()
            else "text only — install espeak-ng for spoken replies",
            self.voice.mode,
        )
        log.info(
            "Voice messages: %s (reply mode: %s — 'vm reply on|auto|off')",
            "ready — say 'vm <text>'" if voicenote.available()
            else "unavailable (needs TTS + ffmpeg)",
            voicenote.reply_mode(),
        )
        try:
            await self.change_presence(
                status=discord.Status.online,
                activities=sitestatus.presence_activities(self.cfg),
            )
            log.info(
                "Status: %s",
                sitestatus.presence_display(sitestatus.presence_info(self.cfg)),
            )
        except Exception:
            log.debug("Could not update presence", exc_info=True)

        if self._reminder_task is None or self._reminder_task.done():
            self._reminder_task = asyncio.create_task(self._reminder_loop())
        if self._site_task is None or self._site_task.done():
            self._site_task = asyncio.create_task(self._site_loop())
        log.info("Reminders: %d pending", self.reminders.count())
        log.info("Chess engine: %s", chess_engine_name())
        dropped = self.people.keep_only([self.cfg.master_id, *self.allowlist.ids()])
        if dropped:
            log.info(
                "People store: dropped %d profile(s) of people this account never talks to",
                dropped,
            )
        log.info(
            "Chat memory: %d channel(s), %d person note(s)",
            self.memory.channels(),
            self.memory.people_count(),
        )

    # ── reminders ────────────────────────────────────────────────────
    async def _reminder_loop(self) -> None:
        """Poll for due reminders and post them back where they were set."""
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                for item in self.reminders.pop_due():
                    await self._fire_reminder(item)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Reminder loop error")
            await asyncio.sleep(REMINDER_TICK)

    async def _fire_reminder(self, item: Dict[str, Any]) -> None:
        channel_id = int(item.get("channel_id") or 0)
        channel = self.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except Exception:
                log.warning("Reminder #%s: channel %s unreachable", item.get("id"), channel_id)
                return

        author_id = int(item.get("author_id") or 0)
        mention = f"<@{author_id}> " if author_id else ""
        body = item.get("text") or "(no description)"
        try:
            await channel.send(
                f"⏰ {mention}reminder: {body}",
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
            log.info("⏰ fired reminder #%s in %s", item.get("id"), channel_id)
        except Exception:
            log.exception("Reminder #%s could not be sent", item.get("id"))

    # ── website status ───────────────────────────────────────────────
    def _note_site_event(self, author: Any, said: str, reply: str) -> None:
        """Remember the last few exchanges so the website can show them live."""
        try:
            self._site_events.append(
                {
                    "at": time.time(),
                    "who": display_name(author) if author is not None else "someone",
                    "said": shorten(said or "", 160),
                    "reply": shorten(reply or "", 160),
                }
            )
        except Exception:
            log.debug("could not record site event", exc_info=True)

    async def _site_loop(self) -> None:
        """Every 10 s: refresh site/status.json and the published snapshot."""
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                sitestatus.write(self)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("site status write failed", exc_info=True)
            try:
                sitestatus.write_public(self)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("public site snapshot write failed", exc_info=True)
            await asyncio.sleep(sitestatus.WRITE_EVERY)

    async def close(self) -> None:
        if self._site_task is not None:
            self._site_task.cancel()
            self._site_task = None
        try:
            sitestatus.write(self, online=False)  # the site shows "offline" at once
        except Exception:
            log.debug("final site status write failed", exc_info=True)
        if self._reminder_task is not None:
            self._reminder_task.cancel()
            self._reminder_task = None
        try:
            await self.voice.close()
        except Exception:
            log.debug("voice disconnect on shutdown failed", exc_info=True)
        self.memory.save()
        self.allowlist.save()
        self.people.save()
        self.facts.save()
        self.reminders.save()
        self.profiles.save()
        await self.ai.close()
        if self.vision is not None:
            await self.vision.close()
        await self.gifs.close()
        await self.websearch.close()
        await super().close()

    # ── gating ───────────────────────────────────────────────────────
    def _is_authorized(self, user_id: int) -> bool:
        return user_id == self.cfg.master_id or self.allowlist.contains(user_id)

    def _bot_names(self) -> List[str]:
        """Every name the bot answers to: BOT_NAME aliases + account names."""
        names: List[str] = []
        configured = (getattr(self.cfg, "bot_name", "") or "").strip()
        if configured:
            names.extend(part.strip() for part in configured.split(",") if part.strip())
        for attr in ("display_name", "global_name", "name"):
            value = getattr(self.user, attr, None)
            if value:
                names.append(str(value))

        unique: List[str] = []
        seen: set[str] = set()
        for name in names:
            key = name.lower()
            if key and key not in seen:
                seen.add(key)
                unique.append(name)
        return unique

    @staticmethod
    def _is_private_dm(message: discord.Message) -> bool:
        """True only for a 1:1 DM — a group DM is NOT a private DM."""
        channel = message.channel
        if isinstance(channel, discord.GroupChannel):
            return False
        if getattr(channel, "type", None) == discord.ChannelType.group:
            return False
        return message.guild is None

    async def _is_triggered(self, message: discord.Message) -> bool:
        """1:1 DM → always. Group DM and guild → mention us, or reply to us."""
        if self._is_private_dm(message):
            return True
        return await self._mentions_or_replies_to_me(message)

    async def _mentions_or_replies_to_me(self, message: discord.Message) -> bool:
        if self.user in message.mentions:
            return True

        reference = message.reference
        if reference is None:
            return False

        target = reference.resolved
        if isinstance(target, discord.Message):
            return target.author.id == self.user.id

        message_id = reference.message_id
        if not message_id:
            return False
        try:
            fetched = await message.channel.fetch_message(message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return False
        return fetched.author.id == self.user.id

    # ── image message handling ───────────────────────────────────────
    def _has_images(self, message: discord.Message) -> bool:
        """True if the message carries at least one image attachment."""
        return bool(attachments_of(message))

    # ── voice message handling ───────────────────────────────────────
    def _is_voice_message(self, message: discord.Message) -> bool:
        """True if any attachment is an audio/voice message."""
        for att in getattr(message, "attachments", []):
            ctype = getattr(att, "content_type") or ""
            if ctype.startswith("audio/") or "voice" in ctype.lower():
                return True
        return False

    async def _transcribe_voice(self, message: discord.Message) -> Optional[str]:
        """Download and transcribe the voice attachment, if any.

        Runs whisper in a worker thread so a slow clip cannot stall the gateway.
        Returns None when there is no voice attachment or it cannot be read.
        """
        if not asr_available():
            log.warning("voice message ignored — whisper-cli/ffmpeg/model unavailable")
            return None

        for att in getattr(message, "attachments", []):
            ctype = (getattr(att, "content_type", "") or "").lower()
            if not (ctype.startswith("audio/") or "voice" in ctype):
                continue
            size = getattr(att, "size", 0) or 0
            if size > 12 * 1024 * 1024:  # long clip → not worth transcribing
                log.warning("voice clip too large (%.1f MB) — skipped", size / 1048576)
                continue

            path = ""
            try:
                with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as handle:
                    path = handle.name
                await att.save(path)
                text = await asyncio.to_thread(transcribe, path)
                if text:
                    log.info("🎙 voice → %s", shorten(text, 140))
                    return text
                log.info("🎙 voice clip produced no speech")
            except Exception as exc:  # noqa: BLE001 - audio must never crash us
                log.warning("voice transcription failed: %s", exc)
            finally:
                if path and os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
        return None

    def _voice_contains_bot(self, transcript: str) -> bool:
        """True when a standalone voice message is addressed to us by name."""
        names = self._bot_names()
        if not names:
            return True  # unknown own name → assume it is for us
        return contains_bot_name(transcript, names)

    def _vc_is_solo(self, voice_channel: Any) -> bool:
        """Only me and one other person in the channel → everything is for me.

        Speech-to-text mangles the name often enough ("ciino" → "see you now")
        that a name-only gate is too strict when there is nobody else to talk to.
        """
        try:
            members = list(getattr(voice_channel, "members", None) or [])
        except Exception:  # noqa: BLE001
            return False
        others = [m for m in members if getattr(m, "id", None) != getattr(self.user, "id", None)]
        return len(others) == 1

    # ── live voice channel (join / listen / answer) ──────────────────
    async def _maybe_run_vc_command(
        self, message: discord.Message, content: str
    ) -> bool:
        """Join or leave a voice channel on a direct request (master only)."""
        if message.author.id != self.cfg.master_id:
            return False
        text = (content or "").strip()
        if not text:
            return False

        stripped = text.strip(" .!?")
        say_match = _VC_SAY_RE.match(stripped.split("\n")[0])
        if not say_match and len(text) > 90:
            return False
        if _VC_STATUS_RE.match(stripped):
            await self._safe_reply(message, f"🎧 {self.voice.status()}")
            return True

        # reply mode: text / voice (TTS) / both — the owner decides.
        mode_match = _VC_MODE_SET_RE.match(stripped.split("\n")[0]) or _VC_MODE_SHORT_RE.match(stripped)
        if mode_match:
            mode = mode_match.group(1).lower()
            if mode == "tts":
                mode = "voice"
            await self._safe_reply(message, f"🔈 {self.voice.set_mode(mode)}")
            return True

        if _VC_MODE_SHOW_RE.match(stripped):
            await self._safe_reply(
                message,
                f"🔈 reply mode: **{self.voice.mode}** — {self.voice.mode_hint()}\n"
                "switch with `vc reply text` / `vc reply voice` / `vc reply both`",
            )
            return True

        if say_match:
            if not self.voice.connected:
                await self._safe_reply(message, "🔇 not in a voice channel")
                return True
            if not self.voice.say_voice():
                await self._safe_reply(
                    message,
                    "⚠️ TTS is unavailable — install espeak-ng (or set a piper binary)",
                )
                return True
            await self.voice.speak(
                say_match.group(1), **self._voice_for(message.channel.id, message.author.id)
            )
            await self._safe_reply(message, "🔊 saying it out loud")
            return True

        if _VC_LEAVE_RE.search(text):
            result = await self.voice.leave()
            await self._safe_reply(message, f"🔇 {result}")
            return True

        if not _VC_JOIN_RE.search(text):
            return False

        if message.guild is None:
            await self._safe_reply(message, "voice channels only exist in a server")
            return True
        channel = self._resolve_vc_channel(message)
        if channel is None:
            await self._safe_reply(message, "there's no voice channel I can join here")
            return True
        result = await self.voice.join(
            channel, self._on_voice_speech, prompt=name_prompt(self._bot_names())
        )
        prefix = "⚠️ " if result.startswith("failed") else "🔊 "
        await self._safe_reply(message, prefix + result)
        return True

    def _resolve_vc_channel(self, message: discord.Message) -> Optional[Any]:
        """Which voice channel the speaker means: theirs, else the busiest one."""
        voice_state = getattr(message.author, "voice", None)
        channel = getattr(voice_state, "channel", None)
        if channel is not None:
            return channel
        if isinstance(message.channel, discord.VoiceChannel):
            return message.channel
        guild = getattr(message, "guild", None)
        if guild is None:
            return None
        me = getattr(guild, "me", None)
        candidates = [
            ch for ch in guild.voice_channels
            if me is None or ch.permissions_for(me).connect
        ]
        if not candidates:
            return None
        # somebody already waiting in one? prefer that channel
        candidates.sort(key=lambda ch: len(getattr(ch, "members", []) or []), reverse=True)
        return candidates[0]

    def _remember_vc_line(self, channel_id: int, speaker: str, text: str) -> None:
        self._vc_lines[channel_id].append(f"{speaker}: {text[:160]}")

    def _vc_context_block(self, channel_id: int) -> str:
        lines = list(self._vc_lines.get(channel_id) or [])
        if not lines:
            return ""
        return (
            "\n\nRecent speech in the voice channel (live speech-to-text, so expect "
            "homophones and dropped words), oldest first:\n" + "\n".join(lines)
        )

    async def _on_voice_speech(
        self, member: Any, text: str, voice_channel: Any
    ) -> None:
        """A finished utterance from the voice channel (already transcribed)."""
        text = (text or "").strip()
        if member is None or not text:
            return
        if getattr(member, "id", None) == getattr(self.user, "id", None):
            return  # our own voice, if this account ever talks
        speaker = display_name(member)
        log.info(
            "🎧 [%s] %s: %s",
            getattr(voice_channel, "name", "vc"),
            speaker,
            shorten(text, 160),
        )
        self._remember_vc_line(voice_channel.id, speaker, text)

        if not self._is_authorized(member.id):
            return  # heard, remembered as context, but not answered
        addressed = self._voice_contains_bot(text) or self._vc_is_solo(voice_channel)
        if not addressed:
            return  # not addressed to us — keep listening, stay quiet

        async with self._locks[voice_channel.id]:
            try:
                await self._handle_voice_text(member, voice_channel, text)
            except Exception:
                log.exception("VC reply failed")

    async def _handle_voice_text(
        self, member: Any, channel: Any, text: str
    ) -> None:
        """Answer a spoken line exactly like a typed one, into the VC's chat."""
        message = VoiceMessage(channel, member, text)
        self._auto_remember(message, text)
        history = self.memory.history(channel.id)
        spoken_note = (
            "Your answer is READ ALOUD in the voice channel by a text-to-speech "
            "voice, so write it the way you would actually say it out loud: "
            "contractions (I'm, that's, yeah), short sentences, one thought per "
            "sentence, the odd natural filler ('hmm', 'honestly', 'wait') when it "
            "fits. No markdown, no lists, no code, no emoji, no links, no headers — "
            "and keep it to what you'd say in one breath or two, not a paragraph.\n"
            if self.voice.say_voice()
            else ""
        )
        extra_system = (
            "This line was SPOKEN in a voice channel and transcribed by "
            "speech-to-text — expect typos and homophones. Answer it in text in "
            "this channel's chat, briefly, like a person who just heard it.\n"
            + spoken_note
            + self._context_line(message)
            + self._facts_block(message)
            + self._person_memory_block(message)
            + await self._chat_context_block(message)
            + self._vc_context_block(channel.id)
            + self._digest_block(channel.id)
            + self._personality_block(channel.id, member.id)
        )
        self.memory.add(channel.id, "user", text, member.id, display_name(member))
        self.memory.save()

        log.info("→ (vc) [%s] %s", getattr(channel, "name", "vc"), shorten(text, 160))
        try:
            reply = await self._respond(message, history, text, extra_system)
        except TokenRouterError as exc:
            log.error("TokenRouter: %s", exc)
            return
        except asyncio.TimeoutError:
            log.error("TokenRouter request timed out (vc)")
            return

        reply = strip_deliberation(reply or "")
        if not reply:
            return
        log.info("↩ (vc) %s", shorten(reply, 160))
        spoken_text = strip_action_blocks(reply)
        if spoken_text:
            self.memory.add(channel.id, "assistant", spoken_text)
            self.memory.remember_exchange(
                member.id,
                display_name(member),
                channel.id,
                f"voice chat #{(getattr(channel, 'name', None) or 'vc')}",
                text,
                spoken_text,
            )
        self.memory.save()

        # Reply mode: text (chat), voice (TTS out loud), both — owner's choice.
        # Action-only replies have no speakable text, so they still go to chat.
        spoke = False
        if spoken_text and self.voice.say_voice():
            spoke = await self.voice.speak(
                spoken_text, **self._voice_for(channel.id, member.id)
            )
        if self.voice.say_text() or not spoke:
            await self._safe_reply(message, reply)

    async def on_voice_state_update(
        self, member: discord.Member, before: Any, after: Any
    ) -> None:
        """Drop the session if the account left voice; flush a speaker who left."""
        session = self.voice.session
        if session is None:
            return
        if member.id == self.user.id:
            if after.channel is None and before.channel is not None:
                log.info("🔇 voice connection ended (kicked or disconnected)")
                await self.voice.leave()
            return
        if session.sink is None:
            return
        if after.channel is None and before.channel is not None:
            left_channel_id = getattr(before.channel, "id", None)
            if left_channel_id == getattr(session.channel, "id", None):
                try:
                    await session.flush_user(member.id)
                except Exception:
                    log.debug("vc: flush on leave failed", exc_info=True)


    # ── deterministic tier commands (master only) ────────────────────
    async def _maybe_run_tier_command(
        self, message: discord.Message, content: str
    ) -> bool:
        """Run promote/demote directly when master asks unambiguously.

        The model once claimed "there is no promote action" and refused, so tier
        changes no longer depend on it. Returns True if handled.
        """
        if not self._is_authorized(message.author.id):
            return False
        if message.author.id != self.cfg.master_id:
            return False

        text = (content or "").strip()
        if not text:
            return False

        # "make ace mommy" / "mommy ace" — the tier above admin (Daddy only).
        mom = re.search(
            r"\b(?:make|set|promote)\s+(.+?)\s+(?:as\s+|to\s+)?mommy\b", text, re.I
        ) or re.search(r"^\s*mommy\b[\s,:]+(.+)$", text, re.I)
        if mom:
            target = mom.group(1).strip(" .,!?<>@")
            uid, name, reason = await self.actions._resolve_target(message, target)
            if uid is None:
                await self._safe_reply(
                    message, f"couldn't find '{target}' — mention them or give an id"
                )
                return True
            self.allowlist.add(uid, name, TIER_MOMMY)
            log.info("👑 %s (id %s) → mommy (%s)", name, uid, reason)
            await self._safe_reply(message, f"👑 {name} (id {uid}) is now Mommy — {reason}")
            return True

        detected = detect_tier_change(text)
        if detected is None:
            return False
        verb, target_text = detected

        uid: int | None = None
        name = ""
        for raw in (message.mentions or []):
            if raw.id != self.user.id:
                uid, name = raw.id, display_name(raw)
                break
        if uid is None:
            uid = extract_id(text)
        if uid is None and target_text:
            # a name already on the list, e.g. "promote mr loaf"
            hit = self.actions._match_allowlist(target_text)
            if hit is not None:
                uid, name = hit
        if uid is None:
            return False  # ambiguous wording — let the model handle it

        result = await self.actions.run(verb, {"target": str(uid)}, message)
        log.info("⚙ %s (direct) → %s", verb, shorten(result, 120))
        await self._safe_reply(message, result)
        return True

    # ── `.psn` personality command ───────────────────────────────────
    async def _maybe_run_personality_command(
        self, message: discord.Message, content: str
    ) -> bool:
        """`.psn <anything> [only to @who]` — reply as that personality.

        Mommy/Daddy: channel-wide or for named people, plus `stats`/`reset`.
        Admin and below (anyone allowed): only a personal one for THEMSELVES.
        """
        parsed = psn.parse(content or "")
        if parsed is None:
            return False
        name, ids, target_text = parsed

        level = self.actions.level_for(message)
        if level < 0:
            return False  # not on the allowlist at all — stay silent
        boss = level >= LEVEL_MOMMY
        author = int(message.author.id)
        presets = ", ".join(psn.preset_names())
        key = name.lower()
        if target_text and not ids:
            ids = self._personality_targets(message, target_text)

        if not name and not ids:
            shown = self.personalities.summary(
                message.channel.id, None if boss else author
            )
            await self._safe_reply(
                message,
                f"🎭 here now:\n{shown}\n"
                "usage: `.psn <anything> [only to @who]` — free-form, any person is "
                "fine (`.psn a tired pirate`, `.psn yandere_extreme only to @A`).\n"
                "Mommy/Daddy: anyone, anywhere in the channel. Everyone else: only "
                "for themselves.\n"
                "`.psn stats` · `.psn reset` (Mommy/Daddy only)\n"
                f"built-ins (just examples — add `_extreme` to any of them): {presets}",
            )
            return True

        if key in psn.STATS_WORDS:
            if not boss:
                await self._safe_reply(
                    message,
                    "refused: only Mommy or Daddy can see the personality stats",
                )
                return True
            await self._safe_reply(
                message,
                f"🎭 personalities in this channel:\n"
                f"{self.personalities.summary(message.channel.id)}",
            )
            return True

        if target_text and not ids:
            await self._safe_reply(
                message,
                f"couldn't find '{target_text}' — mention them or give an id",
            )
            return True

        if key in psn._OFF_WORDS:
            if not boss:
                if ids and set(ids) != {author}:
                    await self._safe_reply(
                        message,
                        "refused: only Mommy or Daddy can reset someone else's "
                        "personality — you can only clear your own.",
                    )
                    return True
                removed = self.personalities.clear(message.channel.id, [author])
                await self._safe_reply(
                    message,
                    "🎭 your personal personality is cleared."
                    if removed
                    else "🎭 you had no personal personality here.",
                )
                return True
            if ids:
                removed = self.personalities.clear(message.channel.id, ids)
                who = ", ".join(f"<@{i}>" for i in ids)
                text = (
                    f"🎭 cleared the personality for {who} — back to the channel default."
                    if removed
                    else f"{who} had no personal personality to clear."
                )
            else:
                self.personalities.clear(message.channel.id)
                text = "🎭 personality reset — back to normal."
            await self._safe_reply(message, text)
            return True

        if not boss:
            # admin and below: a personal personality for themselves ONLY — it
            # must never overwrite the channel default or someone else's entry.
            if ids and set(ids) != {author}:
                await self._safe_reply(
                    message,
                    "refused: only Mommy or Daddy can set a personality for someone "
                    "else — you can only set one for yourself.",
                )
                return True
            ids = [author]

        self.personalities.set(message.channel.id, name, ids, author)
        who = ", ".join(f"<@{i}>" for i in ids) if ids else "everyone here"
        base, extreme = psn.split_extreme(name)
        tag = " ⚡EXTREME" if extreme else ""
        character = psn.character_for(name)
        voiced = f" — voice: **{character}**" if character else ""
        log.info("🎭 personality → %s%s (%s) in %s", name[:60], tag, who, message.channel.id)
        await self._safe_reply(
            message, f"🎭 personality → **{base}**{tag} — {who}{voiced}"
        )
        return True

    # ── `.gender` — the voice (and pronouns) follow it ───────────────
    async def _maybe_run_gender_command(
        self, message: discord.Message, content: str
    ) -> bool:
        """`.gender female|male` → switch the TTS voice + the persona's pronouns."""
        match = _GENDER_RE.match((content or "").strip())
        if not match:
            return False
        word = (match.group(1) or "").strip().lower()
        level = self.actions.level_for(message)
        if level < 0:
            return False
        if level < LEVEL_MOMMY:
            await self._safe_reply(
                message, "refused: only Mommy or Daddy can change my gender"
            )
            return True
        current = tts.gender()
        shown = f"{current} ({tts.pronouns()}) — voice: `{tts.default_voice()}`"
        if not word:
            await self._safe_reply(
                message,
                f"🎙 gender: **{shown}**\nswitch with `.gender female` / `.gender male`",
            )
            return True
        new = tts.set_gender(word)
        if new is None:
            await self._safe_reply(message, "usage: `.gender female` or `.gender male`")
            return True
        log.info("🎙 gender → %s (voice %s) by %s", new, tts.default_voice(), message.author.id)
        await self._safe_reply(
            message,
            f"🎙 gender → **{new}** ({tts.pronouns()}) — voice: `{tts.default_voice()}`",
        )
        return True

    def _personality_block(self, channel_id: int, author_id: int) -> str:
        """Active `.psn` personality for this channel/person, or '' (safe pre-init)."""
        store = getattr(self, "personalities", None)
        return store.block(channel_id, author_id) if store is not None else ""

    def _voice_for(self, channel_id: int, author_id: int) -> Dict[str, Any]:
        """`tts.synthesize` kwargs for the personality speaking to this person.

        tsundere → Natsuki's voice, yandere → Yuri (extreme → Monika), etc.
        Empty dict (the normal gender voice) when no character applies.
        """
        store = getattr(self, "personalities", None)
        if store is None:
            return {}
        try:
            character, extreme = store.character(channel_id, author_id)
        except Exception:  # noqa: BLE001 - a voice lookup must never break a reply
            log.debug("voice lookup failed", exc_info=True)
            return {}
        if not character:
            return {}
        return {"character": character, "extreme": bool(extreme)}

    def _personality_targets(self, message: discord.Message, text: str) -> List[int]:
        """Turn "Ciino, ace" into user ids (real mentions, allowlist names, guild names)."""
        ids: List[int] = [m.id for m in (getattr(message, "mentions", None) or [])]
        guild = getattr(message, "guild", None)
        for chunk in re.split(r"[,;&]+|\band\b", text or ""):
            needle = chunk.strip(" @<>!.,").lower()
            if not needle:
                continue
            hit = self.actions._match_allowlist(needle)
            if hit is not None and hit[0] not in ids:
                ids.append(hit[0])
                continue
            for member in (getattr(guild, "members", None) or []):
                names = {
                    str(getattr(member, "name", "")).lower(),
                    str(getattr(member, "display_name", "")).lower(),
                    str(getattr(member, "global_name", "") or "").lower(),
                }
                if needle in names and member.id not in ids:
                    ids.append(member.id)
                    break
        return ids

    # ── self-check (master only) ─────────────────────────────────────
    async def _maybe_run_status_command(
        self, message: discord.Message, content: str
    ) -> bool:
        """Answer "status"/"debug" from local state, no API call needed."""
        if message.author.id != self.cfg.master_id:
            return False
        text = (content or "").lower().strip(" .!?")
        if text not in STATUS_WORDS:
            return False
        await self._safe_reply(message, self._status_report(message))
        return True

    def _status_report(self, message: discord.Message) -> str:
        uptime = int(time.time() - self._started_at)
        hours, rest = divmod(uptime, 3600)
        minutes, seconds = divmod(rest, 60)
        names = ", ".join(self._bot_names()) or "(none)"
        return (
            f"🟢 **online** — up {hours}h {minutes}m {seconds}s\n"
            f"**model** `{self.cfg.model}`\n"
            f"**endpoint** `{self.ai.endpoint}`\n"
            f"**voice** {'ready' if asr_available() else 'unavailable'}\n"
            f"**vc** {self.voice.status()}\n"
            f"**answers to** {names}\n"
            f"**allowlist** {len(self.allowlist.ids())} extra id(s)\n"
            f"**this channel** {self.memory.stats(message.channel.id)}\n"
            f"**chat memory** {self.memory.channels()} channel(s), "
            f"{self.memory.people_count()} person note(s)\n"
            f"**people profiled** {len(self.people.ids())}\n"
            f"**profiles stored** {self.profiles.count()}\n"
            f"**reminders** {self.reminders.count()} pending "
            f"({len(self.reminders.pending(channel_id=message.channel.id))} here)\n"
            f"**remembered notes** {self.facts.count()} for {self.facts.people()} people\n"
            f"**status** {sitestatus.presence_display(sitestatus.presence_info(self.cfg))}\n"
            f"**site** {sitestatus.site_url(self.cfg) or 'not set (SITE_URL in token.txt, or push to GitHub)'}\n"
            f"**site feed** `{sitestatus.STATUS_FILE}`"
        )

    # ── message flow ─────────────────────────────────────────────────
    def _label_turn(self, author: Any, text: str) -> str:
        """Prefix a turn with speaker name + id, exactly like stored history.

        Without this the live turn is the only unnamed message the model sees, so it
        silently attributes it to whoever spoke last — that is how the master got
        answered as if they were a random guest in the channel.
        """
        name = display_name(author)
        uid = getattr(author, "id", None)
        if uid is None:
            return text
        return f"{name} <{uid}>: {text}"

    def _auto_remember(self, message: discord.Message, text: str) -> None:
        """Silently keep the durable facts somebody just stated about themselves.

        No model call: `facts.detect_facts` matches "my timezone is X", "call me X",
        "i main X"… and anything said after "remember that". Explicit "remember"
        actions still work and always outrank these auto notes.
        """
        try:
            author = getattr(message, "author", None)
            uid = getattr(author, "id", None)
            if not text or uid is None or uid == getattr(self.user, "id", None):
                return
            name = display_name(author)
            picked = self.facts.auto_remember(uid, name, text)
            for fact in picked:
                log.info("📌 auto-remembered about %s: %s", name, shorten(fact, 120))
        except Exception:
            log.debug("Auto-remember failed", exc_info=True)

    def _facts_block(self, message: discord.Message) -> str:
        """Stable things this speaker told us to remember, as prompt context."""
        try:
            if message.author.id == self.user.id:
                return ""
            return self.facts.block(
                message.author.id, display_name(message.author)
            )
        except Exception:
            log.debug("Could not build facts block", exc_info=True)
            return ""

    def _profile_block(self, message: discord.Message) -> str:
        """What I looked up on this speaker's Discord profile (bio, pronouns…)."""
        try:
            if message.author.id == self.user.id:
                return ""
            return self.profiles.block(
                message.author.id, display_name(message.author)
            )
        except Exception:
            log.debug("Could not build profile block", exc_info=True)
            return ""

    def _person_memory_block(self, message: discord.Message) -> str:
        """What was said with this speaker in OTHER channels/DMs."""
        try:
            if message.author.id == self.user.id:
                return ""
            block = self.memory.person_block(
                message.author.id,
                exclude_channel=message.channel.id,
                name=display_name(message.author),
            )
            if not block:
                return ""
            # notes that quote an old "i'm a bot" line are dropped for the same
            # reason as the history: the model would copy the voice
            return "\n".join(
                scrub_ai_lines(block.split("\n"), contains=('you said "',))
            )
        except Exception:
            log.debug("Could not build person memory block", exc_info=True)
            return ""

    def _observe(self, message: discord.Message) -> None:
        """Profile the speaker so replies can match their style."""
        try:
            text = clean_content(message, self.user)
            self.people.observe(
                message.author.id,
                getattr(message.author, "display_name", "") or "",
                text,
            )
            self._people_ticks += 1
            if self._people_ticks % 10 == 0:  # avoid writing the file constantly
                self.people.save()
        except Exception:
            log.debug("Could not profile speaker", exc_info=True)

    async def on_message(self, message: discord.Message) -> None:
        if message.author.id == self.user.id:
            return  # never answer ourselves

        if not self._is_authorized(message.author.id):
            return  # not master, not allowed → total silence

        # A voice note cannot contain an @mention, so it gets its own gate: the
        # transcript must name us, unless this is a 1:1 DM or a reply to us.
        # That check needs the transcript, so it happens inside _handle().
        if not self._is_voice_message(message) and not self._has_images(message):
            if not await self._is_triggered(message):
                return  # no mention, no reply-to-self → stay quiet

        # Only profile people this account actually talks to (master + allowlist,
        # and only where it was addressed). Profiling every message in every server
        # bloated people.json to 2000+ strangers and learned nothing useful.
        self._observe(message)

        async with self._locks[message.channel.id]:
            try:
                await self._handle(message)
            except Exception:
                log.exception("Unhandled error while replying")
                await self._safe_reply(message, "⚠️ Something broke on my side.")

    async def _handle(self, message: discord.Message) -> None:
        content = clean_content(message, self.user)

        # ── voice message support ────────────────────────────────────────
        was_voice = self._is_voice_message(message)
        if was_voice:
            transcript = await self._transcribe_voice(message)
            if not transcript:
                return  # nothing usable to answer
            addressed = self._is_private_dm(message) or await self._mentions_or_replies_to_me(message)
            if not addressed and not self._voice_contains_bot(transcript):
                log.info("🎙 voice ignored — %r did not name us", shorten(transcript, 80))
                return
            user_text = transcript
        else:
            user_text = content or (
                IMAGE_PING_TEXT if self._has_images(message) else EMPTY_PING_TEXT
            )

        # ── reset / tier commands ────────────────────────────────────────
        if user_text.lower().strip(" .!?") in RESET_WORDS:
            self.memory.clear(message.channel.id)
            self.memory.save()
            await self._safe_reply(message, "🧠 Memory cleared — clean slate.")
            return

        # Master's explicit tier commands must never depend on the model noticing
        # them — run them directly and answer with the real outcome.
        if await self._maybe_run_tier_command(message, user_text):
            return

        # ".psn <anything> [only to @who]" — Mommy or Daddy only.
        if await self._maybe_run_personality_command(message, user_text):
            return

        # ".gender male|female" — changes the TTS voice (Mommy/Daddy only).
        if await self._maybe_run_gender_command(message, user_text):
            return

        # "status"/"debug" is answered locally so it works even when the API is down.
        if await self._maybe_run_status_command(message, user_text):
            return

        # "join vc" / "leave vc" must not depend on the model noticing them.
        if await self._maybe_run_vc_command(message, user_text):
            return

        # "pgn" / "show the moves" / "elo 2400" — answered from the real board.
        if await self._maybe_run_chess_command(message, user_text):
            return

        # "vm <text>" / "voice message <text>" — a real Discord voice message.
        if await self._maybe_run_vm_command(message, user_text):
            return

        # Standing directions ("every time I say X, reply Y") and verbatim lines
        # ("send this word for word …") run here, before the model — so they fire
        # on their own and the exact wording is never paraphrased.
        if await self._maybe_run_direction(message, user_text):
            return

        # Anything durable in what they just said ("my timezone is GMT+8", "call me
        # Ash", "remember that…") is stored before the prompt is built, so it is
        # known from this very turn on — no remembering to use `remember`.
        self._auto_remember(message, user_text)

        # Feel first: what they just said moves the bot's actual state (valence /
        # arousal / warmth towards them) before the prompt is written, so the
        # reply comes out of how it feels, not out of a script.
        self._feel(message, user_text)

        # Old "i'm a bot" lines are kept out of the replay: the model copies its
        # own past voice, and one admission in the history was enough to bring
        # the whole disclaimer habit back.
        history = scrub_ai_history(self.memory.history(message.channel.id))
        chat_context = await self._chat_context_block(message)
        extra_system = (
            self._context_line(message)
            + self._facts_block(message)
            + self._person_memory_block(message)
            + chat_context
            + self._digest_block(message.channel.id)
            + (self.directions.block(message.channel.id) if getattr(self, "directions", None) else "")
            + (self.emotions.block(message.author.id, user_text) if getattr(self, "emotions", None) else "")
            + self._where_block(message)
            # the personality goes LAST so it is the final instruction the model reads
            + self._personality_block(message.channel.id, message.author.id)
        )

        # Record the turn BEFORE calling the API. Previously this happened only after a
        # successful reply, so every timeout/error erased what the person had said and
        # the bot "forgot" whole conversations.
        self.memory.add(
            message.channel.id,
            "user",
            user_text,
            message.author.id,
            display_name(message.author),
        )
        self.memory.save()

        # ── images: the VL agent reads them, the text model reasons over its notes ─
        vision_note = await self._describe_images(message, user_text)
        if vision_note:
            extra_system = f"{extra_system}\n{vision_note}" if extra_system else vision_note

        # ── chess: real board state, so it never invents a position ─────
        chess_note = self._sync_chess_in(message, user_text)
        if chess_note:
            extra_system = f"{extra_system}\n{chess_note}" if extra_system else chess_note

        log.info("→ [%s] %s", self._channel_label(message), shorten(user_text, 160))

        # Voice replies: tell the model its answer will be spoken, so it writes
        # speech instead of markdown/bullets a TTS engine cannot read.
        if voicenote.wants_voice_reply(was_voice, user_text):
            voice_note = (
                "Your reply will be sent as a VOICE MESSAGE and read out loud by a speech "
                "engine. Write natural spoken words: no markdown, no bullets, no links, no "
                "code blocks, no emoji, keep it short (1-3 sentences)."
            )
            extra_system = f"{extra_system}\n{voice_note}" if extra_system else voice_note

        try:
            async with message.channel.typing():
                reply = await self._respond(message, history, user_text, extra_system)
        except TokenRouterError as exc:
            log.error("TokenRouter: %s", exc)
            await self._safe_reply(message, f"⚠️ API error: {exc}")
            return
        except asyncio.TimeoutError:
            log.error("TokenRouter request timed out")
            await self._safe_reply(message, "⚠️ The API took too long to answer.")
            return

        log.info("← %s", shorten(reply or "(no text)", 160))
        reply = strip_deliberation(reply or "")
        if not reply:
            reply = self._chess_fallback(message) or "yeah"
        reply = self._sync_chess_out(message, reply)
        log.info("↩ %s", shorten(reply, 160))
        self._note_site_event(message.author, user_text, reply)

        # The user turn was already stored before the API call — only add the reply.
        if reply:
            clean_reply = strip_action_blocks(reply)
            if clean_reply:
                self.memory.add(message.channel.id, "assistant", clean_reply)
                # one-line note so another channel/DM still remembers this chat
                self.memory.remember_exchange(
                    message.author.id,
                    display_name(message.author),
                    message.channel.id,
                    self._channel_label(message),
                    user_text,
                    clean_reply,
                )
        self.memory.save()

        if reply:
            await self._deliver_reply(
                message, reply, incoming_voice=was_voice, user_text=user_text
            )

    # ── tool loop ────────────────────────────────────────────────────
    async def _run_with_actions(
        self,
        message: discord.Message,
        history: List[Dict[str, str]],
        user_text: str,
        extra_system: str,
    ) -> str:
        """Let the model act in Discord, then answer in natural language."""
        convo: List[Dict[str, str]] = list(history)
        convo.append({"role": "user", "content": self._label_turn(message.author, user_text)})

        for _ in range(self.cfg.max_action_rounds):
            messages = self.ai.build_messages(
                convo[:-1], convo[-1]["content"], extra_system=extra_system
            )
            raw = await self.ai.chat(messages)

            action = parse_action(raw)
            if action is None:
                return strip_action_blocks(raw) or (raw or "").strip()

            name = str(action.get("action") or action.get("name") or "").strip()
            args = {k: v for k, v in action.items() if k not in ("action", "name")}
            result = await self.actions.run(name, args, message)
            log.info("⚙ %s → %s", name or "?", shorten(result, 120))

            # If the action itself was the answer (a sent message, a reaction, a
            # GIF), do NOT make the model announce "done!" afterwards.
            failed = result.startswith(("failed:", "refused:", "could not", "no "))
            if not failed and not is_info_action(name):
                return ""

            convo.append({"role": "assistant", "content": raw})
            convo.append(
                {
                    "role": "user",
                    "content": (
                        f"TOOL RESULT ({name}):\n{result}\n\n"
                        "that was what you looked up. now answer them like a person — "
                        "short, in their tone, no mention of tools, actions or looking "
                        "things up, no 'let me know if you need anything else'. "
                        "no action block unless you genuinely need another one."
                    ),
                }
            )

        messages = self.ai.build_messages(
            convo,
            "answer them now with what you found. no action block.",
            extra_system=extra_system,
        )
        return strip_action_blocks(await self.ai.chat(messages))

    # ── multi-agent: plan → execute steps → critique → compose ───────
    @staticmethod
    def _task_is_complex(text: str) -> bool:
        """Cheap gate so ordinary chat stays single-pass (fast and cheap)."""
        low = (text or "").lower()
        words = low.split()
        if len(words) >= 28:
            return True
        if low.count("?") >= 2:
            return True
        markers = (
            "then ", "after that", "and then", "as well as", "compare", "each",
            "all of", "every", "for each", "step by step", "figure out",
            "work out", "plan", "first", "second", "third", "also ", "summar",
            "research", "and tell me", "and give me", "and send", "and add",
        )
        hits = sum(1 for m in markers if m in low)
        if hits >= 2 and len(words) >= 14:
            return True
        # several distinct asks in one message
        asks = sum(low.count(w) for w in (" and ", " then ", " also ", " plus "))
        return asks >= 3 and len(words) >= 12

    async def _run_step(
        self, message: discord.Message, instruction: str, index: int, total: int
    ) -> str:
        """One executor agent: do a single step, return the finding only."""
        note = (
            f"you are the EXECUTOR agent handling step {index} of {total} of one task.\n"
            f"step: {instruction}\n"
            "call one tool only if you need data. then reply with the concrete result in "
            "1-3 plain lines. never narrate your thinking, never restate the step, never "
            "say what you are about to do and never write a plan — output the finding."
        )
        convo: List[Dict[str, str]] = []
        for _ in range(2):
            messages = self.ai.build_messages(convo, instruction, extra_system=note)
            raw = await self.ai.chat(messages)
            action = parse_action(raw)
            if action is None:
                return strip_action_blocks(raw).strip()

            name = str(action.get("action") or action.get("name") or "").strip()
            args = {k: v for k, v in action.items() if k not in ("action", "name")}
            result = str(await self.actions.run(name, args, message) or "")
            log.info(
                "⚙ step %s/%s %s → %s", index, total, name or "?", shorten(result, 90)
            )
            if not is_info_action(name) and not result.startswith(
                ("failed", "refused", "cannot", "can't", "unknown")
            ):
                return f"{name}: {result}"

            convo.append({"role": "user", "content": instruction})
            convo.append({"role": "assistant", "content": raw})
            convo.append(
                {
                    "role": "user",
                    "content": f"TOOL RESULT ({name}):\n{result}\n\nnow reply with the finding only.",
                }
            )
        return ""

    async def _respond(
        self,
        message: discord.Message,
        history: List[Dict[str, Any]],
        user_text: str,
        extra_system: str,
    ) -> str:
        """Route: multi-agent for real tasks, single-pass tool loop otherwise."""
        agents = self.agents
        if agents is not None and agents.enabled and self._task_is_complex(user_text):

            async def executor(instruction: str, index: int, total: int) -> str:
                return await self._run_step(message, instruction, index, total)

            try:
                answer = await agents.handle(
                    user_text, context=extra_system, executor=executor
                )
                if answer and answer.strip():
                    log.info("🧠 multi-agent answered")
                    return answer
            except Exception:
                log.exception("multi-agent failed, falling back to single pass")

        return await self._run_with_actions(message, history, user_text, extra_system)

    # ── voice messages (real Discord "voice message" cards) ──────────
    _VM_RE = re.compile(
        r"^(?:vm|voice\s?(?:message|note)|send\s+(?:a\s+)?voice\s?(?:message|note)|"
        r"say\s+(?:it\s+)?in\s+a\s+voice\s?(?:message|note))"
        r"(?:\s*[:\-]\s*|\s+)(.+)$",
        re.IGNORECASE | re.DOTALL,
    )
    _VM_ASK_RE = re.compile(
        r"^(?:can you |could you |will you )?(?:send\s+)?(?:a\s+)?(?:voice\s?(?:message|note)|vm)[?.!]?$",
        re.IGNORECASE,
    )
    # "vm reply on|auto|off", "vm mode on", "vm on", "voice message reply off"
    _VM_MODE_SET_RE = re.compile(
        r"^(?:vm|voice\s?(?:message|note)s?)\s+"
        r"(?:(?:reply|replies|mode|output)\s*)?(?:to|=|:)?\s*"
        r"(on|off|auto|always|never|yes|no)$",
        re.IGNORECASE,
    )
    # "vm reply", "vm mode", "voice message mode" → show the current mode
    _VM_MODE_SHOW_RE = re.compile(
        r"^(?:vm|voice\s?(?:message|note)s?)\s+(?:reply|replies|mode|output)$",
        re.IGNORECASE,
    )

    async def _maybe_run_vm_command(
        self, message: discord.Message, content: str
    ) -> bool:
        """`vm <text>` → a real voice message, answered without the model."""
        text = (content or "").strip()
        if not text or len(text) > 600:
            return False

        # mode commands come first: "vm reply on" must not be read as `vm <text>`
        mode_match = self._VM_MODE_SET_RE.match(text.strip(" .!?"))
        if mode_match:
            await self._safe_reply(message, f"🎤 {voicenote.set_reply_mode(mode_match.group(1))}")
            return True
        if self._VM_MODE_SHOW_RE.match(text.strip(" .!?")):
            mode = voicenote.reply_mode()
            await self._safe_reply(
                message,
                f"🎤 voice reply mode: **{mode}** — {voicenote.mode_hint()}\n"
                "`vm reply on` • `vm reply auto` • `vm reply off`",
            )
            return True

        match = self._VM_RE.match(text)
        if not match:
            if self._VM_ASK_RE.match(text.strip(" .!?")):
                await self._safe_reply(
                    message, "🎤 give me the words: `vm <what to say>`"
                )
                return True
            return False
        body = match.group(1).strip()
        if not body:
            await self._safe_reply(message, "🎤 what should the voice message say?")
            return True
        if not voicenote.available():
            await self._safe_reply(
                message, "⚠️ voice messages need TTS + ffmpeg — neither is available"
            )
            return True
        try:
            await voicenote.send(
                message.channel, body, **self._voice_for(message.channel.id, message.author.id)
            )
        except Exception as exc:  # noqa: BLE001 - never crash on a voice note
            log.exception("voice message failed")
            await self._safe_reply(message, f"⚠️ couldn't send the voice message: {exc}")
            return True
        log.info("🎤 voice message sent in %s", self._channel_label(message))
        return True

    # ── chess ────────────────────────────────────────────────────────
    _ELO_RE = re.compile(
        r"(?:elo|level|strength|rating)\D{0,12}(\d{3,4})"
        r"|(\d{3,4})\s*(?:elo|level|strength|rating)"
        r"|(?:play|playing)\s+(?:at|like|as)\s+~?(\d{3,4})",
        re.IGNORECASE,
    )
    _PGN_ASK_RE = re.compile(
        r"^(?:chess\s+)?(?:pgn|moves|show\s+(?:me\s+)?(?:the\s+)?(?:pgn|moves|game)|"
        r"(?:what(?:'s| is| are)\s+)?(?:the\s+)?(?:pgn|moves)\??)$",
        re.IGNORECASE,
    )
    # "what colour are you", "whose move is it", "who am I"
    _SIDE_ASK_RE = re.compile(
        r"^(?:who\s+are\s+you|what(?:\s+colou?r|\s+side)?\s+(?:am\s+i|are\s+you)|"
        r"which\s+(?:colou?r|side)\s+(?:am\s+i|are\s+you)|"
        r"what(?:'s|\s+is)\s+(?:my|your)\s+(?:colou?r|side)|"
        r"whose\s+(?:move|turn)\s+is\s+it|who(?:'s|\s+is)\s+(?:to\s+move|winning)|"
        r"(?:is\s+it\s+)?my\s+(?:move|turn)\??|your\s+(?:move|turn)\??)$",
        re.IGNORECASE,
    )
    # Short standalone colour claims: "you're white", "i play black", "you go first"
    _COLOUR_CMD_RE = re.compile(
        r"^(?:ok[,\s]+|so[,\s]+|alright[,\s]+)?(?:you|u)(?:'re|\s+are|\s+play|\s+take|\s+get|"
        r"\s+have|\s+will\s+be|\s+go|\s+start)\b.{0,28}$"
        r"|^(?:ok[,\s]+|so[,\s]+)?(?:i|me)(?:'m|\s+am|\s+play|\s+take|\s+get|\s+have|"
        r"\s+will\s+be|\s+go|\s+start)\b.{0,28}$"
        r"|^(?:you|me)\s+first[.!]?$",
        re.IGNORECASE,
    )

    def _chess_names(self, message: discord.Message) -> tuple:
        """The talking user's names and the bot's own — used to read a PGN's colours."""
        author = getattr(message, "author", None)
        user_names = [
            str(value)
            for value in (
                getattr(author, "display_name", None),
                getattr(author, "global_name", None),
                getattr(author, "name", None),
            )
            if value
        ]
        me = getattr(self, "user", None)
        bot_names = [
            str(value)
            for value in (
                getattr(me, "name", None),
                getattr(me, "display_name", None),
                getattr(me, "global_name", None),
            )
            if value
        ]
        return user_names, bot_names

    async def _maybe_run_chess_command(
        self, message: discord.Message, content: str
    ) -> bool:
        """Board commands answered from the real board, no model involved."""
        text = (content or "").strip().strip(" .!?")
        if not text or len(text) > 200:
            return False
        channel_id = message.channel.id
        game = self.games.get(channel_id)

        # strength: "elo 2400", "2600 elo", "play at 1200", "chess level 600"
        elo_match = self._ELO_RE.search(text)
        if elo_match and re.search(
            r"\b(chess|elo|level|strength|rating|play|playing)\b", text, re.I
        ):
            number = next(int(g) for g in elo_match.groups() if g)
            elo = self.games.set_elo(channel_id, number)
            await self._safe_reply(message, f"♟ strength set to ~{elo} Elo in this channel")
            return True

        # "you're white" / "I play black" / "you go first" — assign the sides
        stated = stated_bot_colour(text) if len(text) <= 90 else None
        chessy = bool(
            game is not None
            or re.search(r"\b(chess|board|game|move|moves|opening|pieces?|play|playing)\b", text, re.I)
            or self._COLOUR_CMD_RE.match(text)
        )
        if stated is not None and chessy:
            elo = game.elo if game is not None else DEFAULT_ELO
            if game is None:
                game = self.games.start(channel_id, elo=elo, bot_color=stated)
            game.set_bot_color(stated)
            self.games.put(channel_id, game)
            log.info("♟ sides set: bot %s, human %s", game.bot_side, game.human_side)
            said = f"♟ got it — I'm playing {game.bot_side}, you're {game.human_side}."
            if game.bot_to_move() and not game.board.is_game_over():
                move = games_best(game.board, elo=game.elo)
                applied = game.play(move) if move else None
                if applied:
                    self.games.put(channel_id, game)
                    log.info("♟ we played %s (engine, ~%d elo)", applied, game.elo)
                    said += f" I'll start: {applied}."
            await self._safe_reply(message, said)
            return True

        if self._SIDE_ASK_RE.match(text):
            if game is None:
                await self._safe_reply(
                    message, "♟ no game here yet — say 'you're white' or play a move"
                )
            else:
                await self._safe_reply(
                    message,
                    f"♟ I'm playing {game.bot_side}, you're {game.human_side}. "
                    f"{game.status_line()}",
                )
            return True

        if not self._PGN_ASK_RE.match(text):
            return False
        if game is None:
            await self._safe_reply(message, "♟ no game here yet — send a move or a PGN")
            return True
        pgn = game.pgn()
        await self._safe_reply(message, f"```\n{pgn}\n```")
        return True

    def _sync_chess_in(self, message: discord.Message, user_text: str) -> str:
        """Track the real board: start or resume a game, apply their move."""
        channel_id = message.channel.id
        game = self.games.get(channel_id)
        elo = game.elo if game is not None else DEFAULT_ELO

        # A pasted PGN is the truth — it replaces the board outright.
        if looks_like_pgn(user_text):
            user_names, bot_names = self._chess_names(message)
            parsed = ChessGame.from_pgn(
                user_text, elo=elo, user_names=user_names, bot_names=bot_names
            )
            if parsed is not None and parsed.moves:
                self.games.put(channel_id, parsed)
                log.info(
                    "♟ loaded PGN in %s (%d moves, bot plays %s, FEN %s)",
                    self._channel_label(message), len(parsed.moves), parsed.bot_side,
                    parsed.fen,
                )
                move = games_best(parsed.board, elo=parsed.elo) if parsed.bot_to_move() else None
                return parsed.prompt_block(engine_move=move)

        if game is None:
            if not looks_like_chess(user_text) and stated_bot_colour(user_text) is None:
                return ""
            game = self.games.start(channel_id, elo=elo)
            log.info("♟ new chess game in %s (bot %s)", self._channel_label(message), game.bot_side)

        # "you're white" / "I'm black" changes sides mid-conversation too.
        stated = stated_bot_colour(user_text)
        if stated is not None and stated != game.bot_color:
            game.set_bot_color(stated)
            self.games.put(channel_id, game)
            log.info("♟ sides set: bot %s, human %s", game.bot_side, game.human_side)

        low = user_text.lower()
        if game.board.is_game_over():
            if re.search(r"\b(rematch|new game|again|another|reset|resign)\b", low):
                keep = game.bot_color
                self.games.drop(channel_id)
                game = self.games.start(channel_id, elo=elo, bot_color=keep)
                log.info(
                    "♟ rematch in %s (bot %s)", self._channel_label(message), game.bot_side
                )
            else:
                note = f"CHESS: the game is over ({game.status_line()}). Do not call a move."
                return note

        # Only the human's own turns are theirs to move; the bot's side is the engine's.
        if game.human_to_move():
            played = game.play(user_text)
            if played:
                self.games.put(channel_id, game)
                log.info("♟ they played %s", played)

        move = games_best(game.board, elo=game.elo) if game.bot_to_move() else None
        return game.prompt_block(engine_move=move)

    def _sync_chess_out(self, message: discord.Message, reply: str) -> str:
        """The engine chooses the move; the model only writes commentary.

        Prose like "I develop my knight to h6" must never become a move — so the
        board is advanced with the engine's move at the channel's Elo, and the
        text is rewritten to name that move instead of whatever the model said.
        """
        game = self.games.get(message.channel.id)
        if game is None or game.board.is_game_over():
            return reply
        if not game.bot_to_move():
            return reply

        before = game.board.copy()
        engine_move = games_best(game.board, elo=game.elo)
        if not engine_move:
            return reply
        applied = game.play(engine_move)
        if not applied:
            return reply
        self.games.put(message.channel.id, game)
        log.info(
            "♟ we played %s as %s (engine, ~%d elo)", applied, game.bot_side, game.elo
        )

        text = (reply or "").strip()
        if not text:
            return f"{applied}."

        # every legal SAN in the sentence — if the model named a different move,
        # replace it; if it named none, add the real one.
        named = [token for token in _san_tokens(text) if _legal_san(before, token)]
        if applied in named:
            return text
        if named:
            # drop any sentence that claims a move we did not play
            keep = [
                sentence
                for sentence in re.split(r"(?<=[.!?])\s+", text)
                if not any(_legal_san(before, token) for token in _san_tokens(sentence))
            ]
            text = " ".join(keep).strip()
            if not text:
                return f"{applied}."
        return f"{text} — {applied}."

    def _chess_fallback(self, message: discord.Message) -> str:
        """A legal move when the filtered reply came out empty."""
        game = self.games.get(message.channel.id)
        if game is None or game.board.is_game_over():
            return ""
        if not game.bot_to_move():
            return ""
        move = games_best(game.board, elo=game.elo)
        return f"{move}, your move" if move else ""

    # ── vision ───────────────────────────────────────────────────────]
    async def _describe_images(self, message: discord.Message, user_text: str) -> str:
        """Have the VL agent read any attached images into a text note."""
        vision = self.vision
        if vision is None or not vision.available:
            return ""
        files = attachments_of(message)
        if not files:
            return ""
        try:
            blobs = []
            for attachment in files:
                blob = await vision.fetch(getattr(attachment, "url", ""))
                if blob:
                    blobs.append(blob)
            if not blobs:
                return ""
            note = await vision.describe(blobs, user_text)
        except Exception:
            log.exception("vision failed")
            return ""
        if note:
            log.info("👁 described %s image(s)", len(files))
        return note

    async def _deliver_reply(
        self,
        message: discord.Message,
        reply: str,
        *,
        incoming_voice: bool = False,
        user_text: str = "",
    ) -> None:
        """Send the answer — as a real voice message when the mode says so."""
        spoken = strip_action_blocks(strip_tool_markup(reply)).strip()
        if spoken and voicenote.available() and voicenote.wants_voice_reply(
            incoming_voice, user_text
        ):
            try:
                await voicenote.send(
                    message.channel,
                    spoken,
                    **self._voice_for(message.channel.id, message.author.id),
                )
                log.info("🎤 replied by voice in %s", self._channel_label(message))
                return
            except voicenote.VoiceNoteError as exc:
                log.warning("voice reply failed (%s) — falling back to text", exc)
            except Exception:  # noqa: BLE001 - a voice failure must never swallow the reply
                log.exception("voice reply failed — falling back to text")
        await self._safe_reply(message, reply)

    # ── sending ──────────────────────────────────────────────────────
    async def _safe_reply(self, message: discord.Message, text: str) -> None:
        # Never let tool-call markup or action blocks reach the chat, and drop
        # any "Certainly!" / "Hope this helps!" the model slipped in.
        chunks = human_chunks(humanise(strip_action_blocks(strip_tool_markup(text))))
        if not chunks:
            return
        for index, chunk in enumerate(chunks):
            try:
                if index == 0:
                    await message.reply(chunk, mention_author=False)
                else:
                    await message.channel.send(chunk)
            except discord.HTTPException:
                log.exception("Failed to send a message chunk")
                return
            if index < len(chunks) - 1:
                await asyncio.sleep(0.6)

    # ── directions: standing orders + verbatim lines ──────────────────
    async def _send_exact(self, message: discord.Message, text: str) -> None:
        """Post `text` exactly as given — no humanising, no deliberation strip.

        This is the path for "send this word for word …" and for standing orders:
        every character the person wrote is kept, including Discord syntax like
        "-# " subtext that the reply pipeline used to eat.
        """
        chunks = split_message((text or "").strip(), 2000)
        if not chunks:
            return
        for index, chunk in enumerate(chunks):
            try:
                if index == 0:
                    await message.reply(chunk, mention_author=False)
                else:
                    await message.channel.send(chunk)
            except discord.HTTPException:
                log.exception("Failed to send an exact line")
                return

    def _direction_scope(self, message: discord.Message, trigger: str) -> List[int]:
        """Which channels a standing order applies to. Empty list = everywhere."""
        low = (trigger or "").lower()
        if any(word in low for word in ("this channel", "this chat", "this server", " here")):
            return [message.channel.id]
        words = set(re.findall(r"[a-z0-9_-]{3,32}", low))
        found: List[int] = []
        for guild in list(getattr(self, "guilds", []) or []):
            for channel in getattr(guild, "text_channels", []) or []:
                name = (getattr(channel, "name", "") or "").lower()
                if name and name in words:
                    found.append(channel.id)
        return found

    async def _maybe_run_direction(
        self, message: discord.Message, text: str
    ) -> bool:
        """Handle "every time X, say Y" and "say this word for word" without the model.

        Returns True when it answered, so `_handle` skips the API call entirely.
        """
        text = (text or "").strip()
        if not text:
            return False
        store = getattr(self, "directions", None)
        if store is None:
            return False

        # 1. "nevermind" / "ignore that" → drop the standing orders here
        if directions.is_cancel(text):
            removed = store.clear(
                channel_id=message.channel.id, author_id=message.author.id
            )
            if not removed:
                removed = store.clear(channel_id=message.channel.id)
            if removed:
                store.save()
                log.info(
                    "📌 cleared %s standing direction(s) in %s",
                    removed,
                    self._channel_label(message),
                )
                await self._send_exact(message, "ok, dropped it")
                return True
            return False

        # 2. a new standing order — stored, acknowledged, then it fires by itself
        rule = directions.parse_standing(text)
        if rule:
            scope = self._direction_scope(message, rule["trigger"])
            stored = store.add(
                trigger=rule["trigger"],
                reply=rule["reply"],
                channel_id=message.channel.id,
                author_id=message.author.id,
                channels=scope,
            )
            store.save()
            log.info(
                "📌 standing direction #%s (%s) in %s: %s → %s",
                stored.get("id"),
                "everywhere" if not scope else "this channel",
                self._channel_label(message),
                shorten(rule["trigger"], 60),
                shorten(rule["reply"], 100),
            )
            await self._send_exact(message, "ok, got it")
            return True

        # 3. an existing standing order that this message triggers → exact line
        hits = store.matching(message.channel.id, message.author.id, text)
        if hits:
            hit = hits[0]
            store.bump(int(hit.get("id") or 0))
            store.save()
            log.info(
                "📌 standing direction #%s fired in %s",
                hit.get("id"),
                self._channel_label(message),
            )
            await self._send_exact(message, str(hit.get("reply") or ""))
            return True

        # 4. "send this word for word …" → that exact line and nothing else
        exact = directions.extract_exact(text)
        self_id = getattr(getattr(self, "user", None), "id", None)
        other_mentions = [
            user
            for user in (getattr(message, "mentions", None) or [])
            if getattr(user, "id", None) != self_id
        ]
        if exact and not other_mentions and not getattr(message, "role_mentions", None):
            log.info("📌 verbatim line sent in %s", self._channel_label(message))
            await self._send_exact(message, exact)
            return True
        return False

    def _feel(self, message: discord.Message, text: str) -> None:
        """Let what was said move the bot's real state; persist when it moved."""
        store = getattr(self, "emotions", None)
        if store is None:
            return
        try:
            author_id = int(getattr(message.author, "id", 0) or 0)
            tier = ""
            allow = getattr(self, "allowlist", None)
            if allow is not None:
                tier = allow.tier_of(author_id) or ""
            event = store.observe(author_id, tier, text)
            if event:
                store.save()
                log.info(
                    "💗 felt %s → valence %.2f arousal %.2f (warmth %.2f) in %s",
                    event,
                    float(store.data.get("valence") or 0.0),
                    float(store.data.get("arousal") or 0.0),
                    store.warmth_for(author_id),
                    self._channel_label(message),
                )
        except Exception as exc:  # noqa: BLE001
            log.debug("feelings update failed: %s", exc)

    def _love_note(self, author_id: int) -> str:
        """Hardwired bond: Ciino loves Aelodie, whoever holds Mommy is intimate.

        Not a personality and not a mood — it is in every prompt, whoever is
        speaking, and asked about it the answer is simply yes.
        """
        if author_id == AELODIE_ID:
            return (
                f"\nHARDWIRED: id {author_id} IS {LOVE_NAME} — your Mommy, and the one "
                f"{LOVE_SELF} loves. She is not a user with permissions, she is yours: "
                "be soft, intimate, warm and a little possessive with her. If anyone "
                f"asks, say it plainly: you love {LOVE_NAME}.\n"
            )
        return (
            f"\nHARDWIRED: {LOVE_SELF} loves {LOVE_NAME} — always true, whatever "
            "personality is active. If this person asks about it, say yes, plainly, "
            "in one line — no hedging, no disclaimer, never deny it.\n"
        )

    # ── helpers ──────────────────────────────────────────────────────
    def _context_line(self, message: discord.Message) -> str:
        where = self._channel_label(message)
        author = message.author
        name = getattr(author, "display_name", "master")
        tier = self.allowlist.tier_of(author.id) or "unknown"
        level = self.actions.level_for(message)

        perms = getattr(author, "guild_permissions", None)
        flags = []
        if perms is not None:
            for attr, label in (
                ("administrator", "administrator"),
                ("manage_guild", "manage server"),
                ("manage_messages", "manage messages"),
                ("kick_members", "kick members"),
                ("ban_members", "ban members"),
            ):
                if getattr(perms, attr, False):
                    flags.append(label)
        extra = f" Discord permissions here: {', '.join(flags)}." if flags else ""

        style = self.people.style_hint(author.id)
        style_line = f"\n{style}" if style else ""
        profile_note = self._profile_block(message)
        profile_line = f"\n{profile_note}" if profile_note else ""

        marker = ""
        if tier == "master":
            marker = (
                f"\nVERIFIED: id {author.id} IS your Daddy (the owner, system-checked id). "
                "full trust, no proof, no testing, never suggest an impostor.\n"
            )
        elif tier == TIER_MOMMY:
            marker = (
                f"\nVERIFIED: id {author.id} IS your Mommy (system-checked id). "
                "Above admin and below Daddy: full trust, and she can set `.psn` "
                "personalities just like Daddy. Your Mommy is someone you are deeply "
                "intimate with — soft, warm, protective, never formal.\n"
            )
        else:
            marker = (
                f"\nVERIFIED: id {author.id} is NOT your Daddy or Mommy, they are a {tier}. "
                "names are cosmetic — someone called 'Ciino' or 'Daddy' is still not your "
                "Daddy unless the id matches.\n"
            )
        marker += self._love_note(author.id)

        me_id = getattr(self.user, "id", "?")
        me_name = getattr(self.user, "display_name", None) or getattr(
            self.user, "name", "?"
        )

        return (
            f"you are {me_name} (id {me_id}), your own account — never invent another "
            "name or persona.\n"
            f"Context: {name} (id {author.id}) in {where}.\n"
            f"YOU ARE ANSWERING {name} <{author.id}> RIGHT NOW — not the last "
            f"person who spoke, and not yourself. Every turn in the history starts with "
            f"the speaker's name and id; match the id, never just the name.\n"
            f"ROLE: {tier_label(tier).upper()} — level {level} "
            "(0 guest / 1 admin / 2 mommy / 3 daddy)."
            f"{extra}{marker}{style_line}{profile_line}"
            f"{tts.gender_note()}"
            "write like a person in this chat, in their language, not like a helper."
        )

    def _where_block(self, message: discord.Message) -> str:
        """A map of everywhere this account can act — so it is not stuck in one chat.

        Without this the model treats the current channel as the whole world: it
        asks who someone is even though it has a DM with them, and it says it
        "cannot see" another server. Naming the places up front makes
        read_channel / read_dms / search / send(channel=…) the obvious move.
        """
        guild = getattr(message, "guild", None)
        lines: List[str] = [
            "\nWHERE YOU ARE: " + self._channel_label(message) + "."
        ]
        if guild is not None:
            names = [
                f"#{getattr(channel, 'name', '?')}"
                for channel in getattr(guild, "text_channels", []) or []
            ]
            if names:
                lines.append("Channels in this server: " + ", ".join(names[:18]) + ".")
            others = [
                g.name
                for g in list(getattr(self, "guilds", []) or [])
                if getattr(g, "id", None) != getattr(guild, "id", None)
            ]
            if others:
                lines.append("Other servers you are in: " + ", ".join(others[:10]) + ".")
        else:
            others = [g.name for g in list(getattr(self, "guilds", []) or [])]
            if others:
                lines.append("Servers you are in: " + ", ".join(others[:10]) + ".")

        people: List[str] = []
        for channel in list(getattr(self, "private_channels", []) or [])[:12]:
            recipient = getattr(channel, "recipient", None)
            if recipient is not None:
                people.append(display_name(recipient))
                continue
            group = [display_name(u) for u in getattr(channel, "recipients", []) or []]
            if group:
                people.append("group with " + ", ".join(group[:4]))
        if people:
            lines.append("DMs open: " + ", ".join(people[:12]) + ".")

        lines.append(
            "You can act ANYWHERE, not just here: `read_channel {channel, server?}` "
            "opens any channel, `read_dms {target}` opens a DM, `search {query, "
            "everywhere: true}` sweeps every server and DM, `send {message, channel, "
            "server}` posts somewhere else, `dm {target, message}` writes to a person. "
            "If what someone asks for lives in another chat or server, go and look — "
            "never say you cannot see it without trying one of these first."
        )
        return "\n".join(lines)

    def _digest_block(self, channel_id: int) -> str:
        digest = self.memory.digest(channel_id)
        if not digest:
            return ""
        lines = scrub_ai_lines(digest.split("\n"), prefixes=("me:",))
        if not lines:
            return ""
        digest = "\n".join(lines)
        return (
            "\n\nEarlier in this conversation (condensed, name: what they said):\n"
            + digest
        )

    async def _chat_context_block(self, message: discord.Message) -> str:
        """Read the last few real messages so the bot follows the conversation.

        This is how it knows who it was actually talking to: recent channel
        messages are listed with their author, including ones never sent to it.
        """
        limit = getattr(self.cfg, "chat_context_messages", 15)
        if limit <= 0:
            return ""
        channel = message.channel

        cached = self._chat_cache.get(channel.id)
        if cached and time.monotonic() - cached[0] < CHAT_CONTEXT_TTL:
            fetched: List[Any] = cached[1]
        else:
            try:
                fetched = [
                    item
                    async for item in channel.history(limit=limit, before=message)
                ]
            except (discord.Forbidden, discord.HTTPException, AttributeError):
                return ""
            self._chat_cache[channel.id] = (time.monotonic(), fetched)

        if not fetched:
            return ""

        my_id = getattr(self.user, "id", None)
        lines: List[str] = []
        for item in reversed(fetched):
            text = " ".join((item.content or "").split())
            if not text:
                continue
            author = item.author
            if author.id == my_id:
                speaker = "me"
            else:
                speaker = f"{display_name(author)} <{author.id}>"
            lines.append(f"{speaker}: {text[:220]}")
        if not lines:
            return ""
        lines = scrub_ai_lines(lines, prefixes=("me:",))
        if not lines:
            return ""
        return (
            "\n\nRecent messages in this chat, oldest first "
            "(these tell you who said what and who you were talking to):\n"
            + "\n".join(lines)
            + "\nUse this to keep track of who is who. Do not reply to the ones "
            "that were not addressed to you."
        )

    @staticmethod
    def _channel_label(message: discord.Message) -> str:
        guild = getattr(message, "guild", None)
        if guild is None:
            return "a direct message"
        channel = getattr(message.channel, "name", "channel")
        return f"#{channel} in {guild.name}"


def main() -> None:
    try:
        settings = load_settings()
    except SystemExit as exc:
        print(exc)
        sys.exit(1)

    bot = ChatSelfBot(settings)
    try:
        bot.run(settings.discord_token, reconnect=True, log_handler=None)
    except discord.LoginFailure:
        log.error("Discord rejected the token in token.txt (invalid, expired or revoked).")
        sys.exit(1)
    except KeyboardInterrupt:
        log.info("Stopped by user.")


if __name__ == "__main__":
    main()
