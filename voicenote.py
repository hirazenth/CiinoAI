"""Real Discord voice messages: text → TTS → Ogg/Opus → flagged attachment.

A Discord voice message is an ordinary attachment message with
``flags = 8192`` (IS_VOICE_MESSAGE) whose attachment carries ``duration_secs``
and a base64 ``waveform``, and is named ``voice-message.ogg`` (Ogg/Opus).
The library has no helper for that, so we build the multipart payload ourselves.
"""
import base64
import io
import json
import logging
import os
import re
import shutil
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import discord
from discord.http import MultipartParameters

import tts

log = logging.getLogger(__name__)

VOICE_MESSAGE_FLAG = 1 << 13  # MessageFlags.voice
MAX_SECONDS = 120
OGG_NAME = "voice-message.ogg"

# ── voice reply mode (off / auto / on) — the owner switches this ──────────
VM_SETTINGS_FILE = Path(
    os.getenv("VM_SETTINGS_FILE", str(Path(__file__).resolve().parent / "vm_settings.json"))
)
VM_REPLY_MODES = ("off", "auto", "on")
_DEFAULT_MODE = os.getenv("VM_REPLY_MODE", "auto").strip().lower()
if _DEFAULT_MODE not in VM_REPLY_MODES:
    _DEFAULT_MODE = "auto"

# "reply with a voice message", "say it out loud", "use your voice", "talk to me"
_ASKED_FOR_VOICE_RE = re.compile(
    r"\b(?:"
    r"(?:reply|answer|respond|say|tell|talk|speak)\b[^.?!]{0,40}"
    r"\b(?:by|in|with|as|using)\s+(?:a\s+)?voice"
    r"|voice\s?(?:message|note)\b[^.?!]{0,24}\b(?:reply|answer|back)\b"
    r"|out\s+loud"
    r"|use\s+your\s+voice"
    r"|(?:can|could|will)\s+you\s+(?:talk|speak|answer)\b"
    r")\b",
    re.IGNORECASE,
)


class VoiceNoteError(RuntimeError):
    """Something went wrong building or sending the voice message."""


@dataclass
class VoiceNote:
    audio: bytes
    duration: float
    waveform: str


def available() -> bool:
    return tts.available() and shutil.which("ffmpeg") is not None


def _ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise VoiceNoteError("ffmpeg is not installed")
    return path


def to_ogg(audio: bytes) -> Optional[bytes]:
    """Any audio → Ogg/Opus mono, what Discord expects for voice messages."""
    if not audio:
        return None
    result = subprocess.run(
        [
            _ffmpeg(), "-hide_banner", "-loglevel", "error",
            "-i", "pipe:0",
            "-vn", "-ac", "1", "-ar", "48000",
            "-c:a", "libopus", "-b:a", "48k", "-application", "voip",
            "-f", "ogg", "pipe:1",
        ],
        input=audio,
        capture_output=True,
        timeout=120,
    )
    if result.returncode != 0 or not result.stdout:
        log.warning("voicenote: ffmpeg failed: %s", (result.stderr or b"")[-200:])
        return None
    return result.stdout


def _pcm(ogg: bytes) -> bytes:
    """Ogg → 16-bit mono 8 kHz PCM, enough for duration + waveform."""
    result = subprocess.run(
        [
            _ffmpeg(), "-hide_banner", "-loglevel", "error",
            "-i", "pipe:0", "-vn", "-ac", "1", "-ar", "8000",
            "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
        ],
        input=ogg,
        capture_output=True,
        timeout=120,
    )
    return result.stdout or b""


def _waveform(pcm: bytes, buckets: int = 200) -> str:
    """Discord's waveform: base64 of ~200 amplitude bytes (0–255)."""
    samples = len(pcm) // 2
    if samples <= 0:
        return base64.b64encode(bytes(buckets)).decode()
    values = struct.unpack(f"<{samples}h", pcm[: samples * 2])
    step = max(1, samples // buckets)
    peaks: list[int] = []
    for index in range(0, samples, step):
        chunk = values[index : index + step]
        peaks.append(max(abs(v) for v in chunk))
    peaks = peaks[:buckets]
    top = max(peaks) or 1
    shaped = bytes(max(1, min(255, int(round(peak * 255 / top)))) for peak in peaks)
    return base64.b64encode(shaped).decode()


def build(text: str, *, voice: Optional[str] = None, **tts_args: Any) -> VoiceNote:
    """Sanitise → TTS → Ogg/Opus, with duration and waveform attached.

    ``tts_args`` (character / extreme / pitch / speed) pick a character voice.
    """
    spoken = tts.sanitize(text)
    if not spoken:
        raise VoiceNoteError("nothing to say")
    audio = tts.synthesize(spoken, voice=voice, **tts_args)
    if not audio:
        raise VoiceNoteError("TTS produced no audio")
    ogg = to_ogg(audio)
    if not ogg:
        raise VoiceNoteError("could not encode audio")
    pcm = _pcm(ogg)
    duration = max(0.1, len(pcm) / 16000.0)
    if duration > MAX_SECONDS:
        raise VoiceNoteError(f"too long ({duration:.0f}s > {MAX_SECONDS}s)")
    return VoiceNote(audio=ogg, duration=duration, waveform=_waveform(pcm))


def payload(note: VoiceNote, *, content: Optional[str] = None) -> dict:
    body: dict = {
        "flags": VOICE_MESSAGE_FLAG,
        "attachments": [
            {
                "id": "0",
                "filename": OGG_NAME,
                "duration_secs": round(note.duration, 2),
                "waveform": note.waveform,
            }
        ],
    }
    if content:
        body["content"] = content
    return body


async def send(
    channel: Any, text: str, *, content: Optional[str] = None, **tts_args: Any
) -> str:
    """Send a voice message into a channel; returns its id.

    ``tts_args`` (character / extreme / pitch / speed) pick a character voice.
    """
    if not available():
        raise VoiceNoteError("TTS or ffmpeg is not installed")
    note = build(text, **tts_args)
    file = discord.File(io.BytesIO(note.audio), filename=OGG_NAME)
    form = [
        {"name": "payload_json", "data": json.dumps(payload(note, content=content))},
        {
            "name": "files[0]",
            "data": file.fp,
            "filename": OGG_NAME,
            "content_type": "audio/ogg",
        },
    ]
    params = MultipartParameters(payload=None, multipart=form, files=[file])
    try:
        data = await channel._state.http.send_message(channel.id, params=params)
    finally:
        file.close()
    message_id = str(data.get("id") or "") if isinstance(data, dict) else ""
    log.info("🎤 voice message sent in #%s (%.1fs audio)", getattr(channel, "name", channel.id), note.duration)
    return message_id


# ── reply mode: off / auto / on ──────────────────────────────────────────
_reply_mode: Optional[str] = None


def _mode_hint(mode: str) -> str:
    if mode == "on":
        return "every reply is a voice message"
    if mode == "off":
        return "replies are text only"
    return "voice reply when you send a voice message or ask me to talk"


def reply_mode() -> str:
    """Current voice reply mode, read from disk once and cached."""
    global _reply_mode
    if _reply_mode is None:
        mode = _DEFAULT_MODE
        try:
            if VM_SETTINGS_FILE.exists():
                data = json.loads(VM_SETTINGS_FILE.read_text("utf-8"))
                candidate = str(data.get("reply_mode", "")).lower()
                if candidate in VM_REPLY_MODES:
                    mode = candidate
        except Exception:  # noqa: BLE001 - a broken file must not stop the bot
            log.warning("could not read %s — using reply mode '%s'", VM_SETTINGS_FILE.name, mode)
        _reply_mode = mode
    return _reply_mode


def set_reply_mode(mode: str) -> str:
    """Persist a new voice reply mode; returns a human-readable answer."""
    global _reply_mode
    mode = (mode or "").strip().lower()
    if mode in ("always", "yes", "true", "all"):
        mode = "on"
    if mode in ("never", "no", "false", "text"):
        mode = "off"
    if mode not in VM_REPLY_MODES:
        return f"unknown mode '{mode}' — use on, off or auto"
    _reply_mode = mode
    try:
        payload_data: dict = {}
        if VM_SETTINGS_FILE.exists():
            payload_data = json.loads(VM_SETTINGS_FILE.read_text("utf-8")) or {}
        payload_data["reply_mode"] = mode
        VM_SETTINGS_FILE.write_text(json.dumps(payload_data, indent=2), "utf-8")
    except Exception:  # noqa: BLE001
        log.warning("could not save %s", VM_SETTINGS_FILE.name)
    log.info("🎤 voice reply mode → %s", mode)
    return f"voice reply mode: **{mode}** — {_mode_hint(mode)}"


def mode_hint() -> str:
    return _mode_hint(reply_mode())


def wants_voice_reply(incoming_voice: bool, user_text: str = "") -> bool:
    """Should this reply go out as a real voice message?"""
    mode = reply_mode()
    if mode == "on":
        return True
    if mode == "off":
        return False
    return bool(incoming_voice) or bool(_ASKED_FOR_VOICE_RE.search(user_text or ""))
