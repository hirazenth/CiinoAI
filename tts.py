"""Text-to-speech for voice-channel replies.

Engine chain (first one that works wins, so speech never goes silent):

1. **edge-tts** (neural, natural sounding, needs network) — default.
2. **piper** binary — optional, offline, if installed and ``VC_TTS_ENGINE=piper``.
3. **espeak-ng** — offline fallback, robotic but always there.

``synthesize()`` returns playable bytes (WAV/MP3); ``is_audio()``/``suffix_of()``
sniff the format so the player does not care which engine answered.

What makes it sound like a person rather than a loudspeaker:

* a **multilingual neural voice** (speaks whatever language the reply is in),
* **one sentence at a time**, joined with real pauses of varying length —
  reading a whole paragraph in one breath is what sounds robotic,
* a little **rate/pitch jitter** per sentence, so it is never metronomic,
* chat shorthand turned into words ("idk" → "I don't know", "lol" → "haha",
  "20ms" → "20 milliseconds"), because the model writes chat, not speech,
* a light **EQ + compression** pass (warmth + even loudness) on the result.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import random
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

log = logging.getLogger(__name__)

# "auto" = edge-tts → espeak; or force one of: edge, piper, espeak
TTS_ENGINE = os.getenv("VC_TTS_ENGINE", "auto").lower()

# ── voice gender ─────────────────────────────────────────────────────
# The voice follows the bot's gender: female ("she") by default, male after
# `.gender male`. Both are multilingual NEURAL voices, so switching keeps the
# voice just as human — only the speaker changes.
GENDERS = ("female", "male")
_GENDER_WORDS = {
    "f": "female", "female": "female", "girl": "female", "woman": "female",
    "lady": "female", "she": "female", "her": "female", "hers": "female",
    "m": "male", "male": "male", "boy": "male", "man": "male", "guy": "male",
    "he": "male", "him": "male", "his": "male",
}
VOICES = {
    "female": {
        "edge": os.getenv("VC_TTS_VOICE_FEMALE", "en-US-AvaMultilingualNeural"),
        "espeak": os.getenv("VC_TTS_ESPEAK_FEMALE", "en-us+f3"),
        "pitch": os.getenv("VC_TTS_PITCH_FEMALE", "+0Hz"),
    },
    "male": {
        "edge": os.getenv("VC_TTS_VOICE_MALE", "en-US-AndrewMultilingualNeural"),
        "espeak": os.getenv("VC_TTS_ESPEAK_MALE", "en-us+m3"),
        "pitch": os.getenv("VC_TTS_PITCH_MALE", "-2Hz"),
    },
}
TTS_SETTINGS_FILE = Path(
    os.getenv("TTS_SETTINGS_FILE", str(Path(__file__).with_name("tts_settings.json")))
)
_gender = (os.getenv("VC_TTS_GENDER", "female").strip().lower() or "female")
if _gender not in GENDERS:
    _gender = "female"

# Multilingual voices keep their natural prosody and can speak other languages,
# which matters because replies mirror the speaker's language.
# VC_TTS_VOICE forces one specific voice for everything (overrides gender).
EDGE_VOICE = os.getenv("VC_TTS_VOICE", "").strip()
EDGE_RATE = os.getenv("VC_TTS_RATE", "+5%")
EDGE_PITCH = os.getenv("VC_TTS_PITCH", "+0Hz")
ESPEAK_VOICE = os.getenv("VC_TTS_ESPEAK_VOICE", "").strip()
ESPEAK_SPEED = os.getenv("VC_TTS_SPEED", "160")  # words per minute
MAX_CHARS = int(os.getenv("VC_TTS_MAX_CHARS", "420"))
TTS_TIMEOUT = float(os.getenv("VC_TTS_TIMEOUT", "20"))
# Human pacing — turn off with VC_TTS_HUMAN=0 to get one flat sentence-block.
HUMAN = os.getenv("VC_TTS_HUMAN", "1").lower() not in ("0", "false", "no", "off")
PAUSE_MIN = float(os.getenv("VC_TTS_PAUSE_MIN", "0.13"))
PAUSE_MAX = float(os.getenv("VC_TTS_PAUSE_MAX", "0.26"))
PAUSE_LONG = float(os.getenv("VC_TTS_PAUSE_LONG", "0.34"))  # after ? !
JITTER_RATE = int(os.getenv("VC_TTS_JITTER_RATE", "3"))  # ± percent per sentence
JITTER_PITCH = int(os.getenv("VC_TTS_JITTER_PITCH", "3"))  # ± Hz per sentence
# Voice shaping: warmth (low shelf), presence, gentle compression.
TTS_FILTER = os.getenv(
    "VC_TTS_FILTER",
    "highpass=f=70,"
    "equalizer=f=190:t=q:w=0.9:g=1.6,"
    "equalizer=f=3600:t=q:w=1.3:g=1.4,"
    "acompressor=threshold=-19dB:ratio=2.6:attack=12:release=190:makeup=2,"
    "alimiter=limit=0.94",
)
PCM_RATE = 24000  # mono 24 kHz: plenty for speech, cheap to stitch


# ── gender (the voice, and the persona's pronouns) ───────────────────
def gender() -> str:
    """Current voice gender: 'female' (default) or 'male'."""
    return _gender


def normalise_gender(word: str) -> Optional[str]:
    """'f' / 'girl' / 'she' / 'male' / 'man' … → 'female' | 'male' | None."""
    return _GENDER_WORDS.get((word or "").strip().lower())


def _load_gender() -> None:
    global _gender
    try:
        if TTS_SETTINGS_FILE.exists():
            data = json.loads(TTS_SETTINGS_FILE.read_text("utf-8"))
            saved = str(data.get("gender", "")).lower()
            if saved in GENDERS:
                _gender = saved
    except Exception:  # noqa: BLE001 - a broken file must not stop the bot
        log.warning("could not read %s — keeping voice gender '%s'",
                    TTS_SETTINGS_FILE.name, _gender)


def _save_gender() -> None:
    try:
        TTS_SETTINGS_FILE.write_text(json.dumps({"gender": _gender}, indent=2), "utf-8")
    except OSError:
        log.warning("could not save %s", TTS_SETTINGS_FILE.name)


def set_gender(word: str) -> Optional[str]:
    """Switch the voice gender ("male"/"female" or an alias). None if unknown."""
    global _gender
    new = normalise_gender(word)
    if new is None:
        return None
    _gender = new
    _save_gender()
    log.info("🎙 tts voice gender → %s (%s)", new, VOICES[new]["edge"])
    return new


def pronouns(g: Optional[str] = None) -> str:
    """'she/her' or 'he/him' for the current (or given) gender."""
    return "she/her" if (g or _gender) == "female" else "he/him"


def gender_note() -> str:
    """System-prompt line so the persona's pronouns match the voice."""
    g = _gender
    who = "a girl (she/her)" if g == "female" else "a guy (he/him)"
    return (
        f"\nYOUR VOICE AND GENDER: you are {who} — your spoken voice is {g}. "
        "Refer to yourself with those pronouns and let others describe you that way.\n"
    )


def default_voice() -> str:
    """edge-tts voice for the current gender (VC_TTS_VOICE overrides)."""
    if EDGE_VOICE:
        return EDGE_VOICE
    return VOICES[_gender]["edge"]


def default_espeak_voice() -> str:
    if ESPEAK_VOICE:
        return ESPEAK_VOICE
    return VOICES[_gender]["espeak"]


# ── character voices (personality → voice) ───────────────────────────
# The closest neural voices to the DDLC cast: Natsuki bright, quick and a bit
# sharp; Yuri soft, low and slow; Monika smooth and confident; Sayori bouncy.
# Each can be overridden with VC_TTS_<NAME>_VOICE / _PITCH / _RATE / _FILTER,
# or every voice at once with the plain VC_TTS_VOICE / _PITCH / _RATE.
CHARACTERS: Dict[str, Dict[str, str]] = {
    "natsuki": {
        "voice": os.getenv("VC_TTS_VOICE_NATSUKI", "en-US-EmmaMultilingualNeural"),
        "pitch": os.getenv("VC_TTS_PITCH_NATSUKI", "+26Hz"),
        "rate": os.getenv("VC_TTS_RATE_NATSUKI", "+10%"),
        "espeak": os.getenv("VC_TTS_ESPEAK_NATSUKI", "en-us+f5"),
        "filter": os.getenv(
            "VC_TTS_FILTER_NATSUKI",
            "highpass=f=130,"
            "equalizer=f=3100:t=q:w=1.2:g=2.4,"
            "acompressor=threshold=-18dB:ratio=2.8:attack=8:release=130:makeup=2,"
            "alimiter=limit=0.94",
        ),
    },
    "yuri": {
        "voice": os.getenv("VC_TTS_VOICE_YURI", "en-US-AvaMultilingualNeural"),
        "pitch": os.getenv("VC_TTS_PITCH_YURI", "-16Hz"),
        "rate": os.getenv("VC_TTS_RATE_YURI", "-11%"),
        "espeak": os.getenv("VC_TTS_ESPEAK_YURI", "en-us+f2"),
        "filter": os.getenv(
            "VC_TTS_FILTER_YURI",
            "highpass=f=65,"
            "equalizer=f=210:t=q:w=0.8:g=2.0,"
            "equalizer=f=2600:t=q:w=1.4:g=0.4,"
            "acompressor=threshold=-21dB:ratio=2.2:attack=25:release=240:makeup=2,"
            "alimiter=limit=0.94",
        ),
    },
    "monika": {
        "voice": os.getenv("VC_TTS_VOICE_MONIKA", "en-US-AvaMultilingualNeural"),
        "pitch": os.getenv("VC_TTS_PITCH_MONIKA", "+10Hz"),
        "rate": os.getenv("VC_TTS_RATE_MONIKA", "+2%"),
        "espeak": os.getenv("VC_TTS_ESPEAK_MONIKA", "en-us+f4"),
        "filter": os.getenv(
            "VC_TTS_FILTER_MONIKA",
            "highpass=f=85,"
            "equalizer=f=260:t=q:w=0.9:g=1.2,"
            "equalizer=f=3300:t=q:w=1.3:g=1.6,"
            "acompressor=threshold=-19dB:ratio=2.4:attack=12:release=180:makeup=2,"
            "alimiter=limit=0.94",
        ),
    },
    "sayori": {
        "voice": os.getenv("VC_TTS_VOICE_SAYORI", "en-US-EmmaMultilingualNeural"),
        "pitch": os.getenv("VC_TTS_PITCH_SAYORI", "+18Hz"),
        "rate": os.getenv("VC_TTS_RATE_SAYORI", "+7%"),
        "espeak": os.getenv("VC_TTS_ESPEAK_SAYORI", "en-us+f5"),
        "filter": os.getenv("VC_TTS_FILTER_SAYORI", ""),
    },
}
# What `_extreme` does to a character voice: more of the same character
# (Natsuki higher/faster, Yuri lower/slower).
_EXTREME_PITCH_STEP = int(os.getenv("VC_TTS_EXTREME_PITCH", "6"))  # Hz
_EXTREME_RATE_STEP = int(os.getenv("VC_TTS_EXTREME_RATE", "4"))  # percent


def _push(value: str, step: int, unit: str) -> str:
    """Shift a '+28Hz' / '-11%' offset further from zero by ``step``."""
    number = _number(value, 0)
    if number > 0:
        number += step
    elif number < 0:
        number -= step
    else:
        number = step
    return f"{number:+d}{unit}"


def character_spec(character: Optional[str], extreme: bool = False) -> Dict[str, str]:
    """Resolved {voice, pitch, rate, espeak, filter} for a character, or {}."""
    spec = CHARACTERS.get((character or "").strip().lower())
    if not spec:
        return {}
    out = {key: value for key, value in spec.items() if value is not None}
    if extreme:
        out["pitch"] = _push(out.get("pitch", "+0Hz"), _EXTREME_PITCH_STEP, "Hz")
        out["rate"] = _push(out.get("rate", "+0%"), _EXTREME_RATE_STEP, "%")
    return out


def character_voice(character: Optional[str], extreme: bool = False) -> str:
    """The edge-tts voice id a character uses ('' when unknown)."""
    return character_spec(character, extreme).get("voice", "")


def default_pitch() -> str:
    """Pitch offset for the current gender (a female voice sits a touch higher)."""
    if os.getenv("VC_TTS_PITCH"):
        return EDGE_PITCH
    return VOICES[_gender].get("pitch", EDGE_PITCH)


_load_gender()


def _ffmpeg() -> Optional[str]:
    return shutil.which("ffmpeg") or ("/usr/bin/ffmpeg" if os.path.exists("/usr/bin/ffmpeg") else None)


def _espeak() -> Optional[str]:
    return shutil.which("espeak-ng") or shutil.which("espeak")


def _piper() -> Optional[str]:
    return shutil.which("piper")


def _edge() -> bool:
    try:
        return importlib.util.find_spec("edge_tts") is not None
    except Exception:  # noqa: BLE001
        return False


def _chain() -> list[str]:
    """Engines to try, in order, for the configured mode."""
    have = {"edge": _edge(), "piper": _piper() is not None, "espeak": _espeak() is not None}
    if TTS_ENGINE in have:
        order = [TTS_ENGINE]
    else:
        order = ["edge", "piper", "espeak"]
    return [name for name in order if have[name]]


def available() -> bool:
    """True when some TTS engine is usable."""
    return bool(_chain())


def engine_name() -> str:
    order = _chain()
    if not order:
        return "none"
    return {"edge": "edge-tts (neural)", "piper": "piper", "espeak": "espeak-ng"}[order[0]]


# ── audio sniffing (player picks the right temp suffix) ──────────────
def is_audio(data: bytes) -> bool:
    return bool(data) and (
        data[:4] == b"RIFF"
        or data[:3] == b"ID3"
        or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")
    )


def suffix_of(data: bytes) -> str:
    return ".wav" if data[:4] == b"RIFF" else ".mp3"


# ── text normalisation: what the model writes ≠ what should be read out ──
_CODE_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_MENTION_RE = re.compile(r"<[@#!&:][^>]*>")
_MD_EMPHASIS_RE = re.compile(r"\*\*|__|~~|[*_`]")
_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\uFE0F\u200d]+"
)
# Keep letters of *any* language (replies mirror the speaker's language).
_SPEAKABLE_RE = re.compile(r"[^\w\s.,'’!?;:\-]")
_SPACE_RE = re.compile(r"\s+")
_BULLET_RE = re.compile(r"(?:^|\s)[-:•*]+\s*")
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")


def sanitize(text: str) -> str:
    """Turn chat/Markdown text into something worth hearing."""
    if not text:
        return ""
    out = _CODE_BLOCK_RE.sub(" ", text)
    out = _INLINE_CODE_RE.sub(" ", out)
    out = _URL_RE.sub(" ", out)
    out = _MENTION_RE.sub(" ", out)
    out = _EMOJI_RE.sub(" ", out)
    out = _MD_EMPHASIS_RE.sub("", out)
    out = out.replace("—", ", ").replace("–", ", ")
    out = expand_speech(out)
    out = _SPEAKABLE_RE.sub(" ", out)
    out = _SPACE_RE.sub(" ", out).strip()
    out = _BULLET_RE.sub(" ", out)
    out = _SPACE_RE.sub(" ", out).strip()
    out = auto_punctuate(out)
    if len(out) > MAX_CHARS:
        cut = out[:MAX_CHARS]
        stop = max(cut.rfind("."), cut.rfind("!"), cut.rfind("?"))
        out = cut[: stop + 1] if stop > MAX_CHARS // 2 else cut
        out = out.rstrip(" ,;:-") + "…"
    return out


# ── chat shorthand → spoken words ────────────────────────────────────
# Word-for-word swaps. Anything that is *already* a spoken word is left alone.
_SHORTHAND = {
    "lol": "haha", "lmao": "haha", "lmfao": "haha", "rofl": "haha",
    "haha": "haha", "hehe": "hehe",
    "idk": "I don't know", "idc": "I don't care", "ikr": "I know, right",
    "imo": "in my opinion", "imho": "in my opinion",
    "tbh": "to be honest", "ngl": "not gonna lie",
    "brb": "be right back", "afk": "away from keyboard",
    "omg": "oh my god", "omw": "on my way", "nvm": "never mind",
    "rn": "right now", "fr": "for real", "ofc": "of course", "np": "no problem",
    "gn": "good night", "gm": "good morning", "gg": "good game",
    "thx": "thanks", "ty": "thanks", "pls": "please", "plz": "please",
    "u": "you", "ur": "your", "r": "are", "kinda": "kind of",
    "dm": "direct message", "dms": "direct messages", "vc": "voice chat",
    "irl": "in real life", "asap": "as soon as possible",
    "fyi": "for your information", "btw": "by the way", "ppl": "people",
    "msg": "message", "aka": "also known as",
    "eg": "for example", "ie": "that is", "etc": "et cetera", "vs": "versus",
    "ms": "milliseconds", "km": "kilometers", "kg": "kilograms",
    "mb": "megabytes", "gb": "gigabytes", "hz": "hertz",
    "fps": "frames per second", "api": "A P I", "url": "U R L",
    "ai": "A I", "id": "I D", "ip": "I P", "pc": "P C",
}
_SHORTHAND_RE = re.compile(
    r"\b(" + "|".join(sorted(_SHORTHAND, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)
# "e.g." / "i.e." carry dots, so they need their own pass.
_DOT_ABBR_RE = re.compile(r"\b(e\.g\.|i\.e\.)", re.IGNORECASE)
_AMP_RE = re.compile(r"\s*&\s*")
_PCT_RE = re.compile(r"(\d)\s*%")
_NUM_UNIT_RE = re.compile(r"(\d)\s*(ms|km|kg|mb|gb)\b", re.IGNORECASE)
_LONG_RUN_RE = re.compile(r"([!?.])\1{1,}")  # "!!!" → "!"
_HASHTAG_RE = re.compile(r"(?<!\w)#(\w+)")


def expand_speech(text: str) -> str:
    """Turn chat shorthand into words a voice can actually say."""
    out = _DOT_ABBR_RE.sub(lambda m: "for example" if m.group(1).lower() == "e.g." else "that is", text)
    out = _AMP_RE.sub(" and ", out)
    out = _PCT_RE.sub(r"\1 percent", out)
    out = _NUM_UNIT_RE.sub(lambda m: f"{m.group(1)} {_SHORTHAND[m.group(2).lower()]}", out)
    out = _HASHTAG_RE.sub(r"\1", out)

    def _swap(m: "re.Match[str]") -> str:
        word = m.group(1)
        return _SHORTHAND[word.lower()]

    out = _SHORTHAND_RE.sub(_swap, out)
    out = _LONG_RUN_RE.sub(r"\1", out)
    return out


# ── auto punctuation: make text read like speech, not like a log ─────
_SENTENCE_START = re.compile(r"(^|[.!?]\s+)([a-z])")


def auto_punctuate(text: str) -> str:
    """Capitalise sentence starts and close an unterminated sentence.

    Whisper's tiny model and chat shorthand both drop punctuation; without it
    the TTS voice runs sentences together.
    """
    out = (text or "").strip()
    if not out:
        return ""
    out = _SPACE_RE.sub(" ", out)
    out = _SENTENCE_START.sub(lambda m: m.group(1) + m.group(2).upper(), out)
    # a lone "i" should be "I"
    out = re.sub(r"\bi\b", "I", out)
    # whisper often glues clauses with "..." or "--"; make them commas
    out = re.sub(r"\.{2,}", ", ", out)
    out = re.sub(r"\s*--\s*", ", ", out)
    if out[-1] not in ".!?":
        out = out.rstrip(" ,;:-") + "."
    return out


def split_sentences(text: str) -> List[str]:
    """Break speech into sentences (long ones at a comma) for natural pacing."""
    chunks: List[str] = []
    for raw in _SENTENCE_RE.split((text or "").strip()):
        chunk = raw.strip()
        if not chunk:
            continue
        while len(chunk) > 170:  # a wall of text → cut at the last comma
            head = chunk[:170]
            cut = max(head.rfind(","), head.rfind(";"), head.rfind(":"))
            if cut < 60:
                cut = head.rfind(" ")
            if cut < 20:
                break
            chunks.append(chunk[: cut + 1].strip())
            chunk = chunk[cut + 1 :].strip()
        if chunk:
            chunks.append(chunk)
    return chunks or [text]


# ── engines ──────────────────────────────────────────────────────────
async def _edge_audio(spoken: str, voice: Optional[str], rate: str, pitch: str) -> bytes:
    """One edge-tts request → MP3 bytes (async)."""
    import edge_tts

    comm = edge_tts.Communicate(spoken, voice or default_voice(), rate=rate, pitch=pitch)
    chunk = bytearray()
    async for part in comm.stream():
        if part["type"] == "audio":
            chunk.extend(part["data"])
    return bytes(chunk)


async def _edge_with_retry(
    spoken: str,
    voice: Optional[str],
    rate: str,
    pitch: str,
    attempts: int = 3,
) -> bytes:
    """edge-tts with a couple of retries — the service drops connections a lot.

    ``ConnectionClosedBeforeAudio`` is usually transient (voice busy, rate
    limit); without a retry the reply would silently fall back to espeak.
    """
    last: Optional[BaseException] = None
    for attempt in range(attempts):
        try:
            data = await asyncio.wait_for(
                _edge_audio(spoken, voice, rate, pitch), timeout=TTS_TIMEOUT
            )
            if data:
                return data
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - retried, then reported
            last = exc
            log.debug("tts: edge attempt %d failed: %s", attempt + 1, exc)
        await asyncio.sleep(0.25 * (attempt + 1))
    if last is not None:
        raise last
    return b""


def _edge_stream(spoken: str, voice: Optional[str], rate: str, pitch: str) -> bytes:
    """Same request, callable from sync code."""
    return _run_coro(_edge_with_retry(spoken, voice, rate, pitch))


def _edge_speak(
    spoken: str, voice: Optional[str], rate: Optional[str], pitch: Optional[str] = None
) -> Optional[bytes]:
    """edge-tts (neural voice) → MP3 bytes."""
    if not _edge():
        return None
    data = _edge_stream(spoken, voice, rate or EDGE_RATE, pitch or default_pitch())
    return data if is_audio(data) else None


def _run_coro(coro):
    """Run an edge-tts coroutine from sync code, even inside a running loop.

    Called from the bot's event loop, ``asyncio.run`` raises — which used to
    silently demote the neural voice to espeak. In that case the coroutine is
    driven on a private loop in a worker thread.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _number(value: str, default: int = 0) -> int:
    match = re.search(r"[+-]?\d+", str(value or ""))
    return int(match.group(0)) if match else default


def _speak_chunks(
    chunks: List[str],
    voice: Optional[str],
    speed: Optional[str],
    pitch: Optional[str] = None,
    flt: Optional[str] = None,
) -> Optional[bytes]:
    """Synthesise each sentence, jitter its pitch/rate, stitch with pauses."""
    if not _edge() or not _ffmpeg():
        return None  # pacing needs edge-tts; the caller falls back to one block
    base_rate = _number(EDGE_RATE if speed is None else speed, 0)
    base_pitch = _number(pitch or default_pitch(), 0)

    async def _all() -> List[bytes]:
        gate = asyncio.Semaphore(3)  # don't hammer the service with 8 requests

        async def _one(chunk: str) -> bytes:
            rate = f"{base_rate + random.randint(-JITTER_RATE, JITTER_RATE):+d}%"
            pitch = f"{base_pitch + random.randint(-JITTER_PITCH, JITTER_PITCH):+d}Hz"
            async with gate:
                return await _edge_with_retry(chunk, voice, rate, pitch, attempts=2)

        return list(await asyncio.gather(*(_one(chunk) for chunk in chunks)))

    try:
        budget = max(TTS_TIMEOUT, 15.0) * 2  # first edge call can be slow to warm up
        parts = _run_coro(asyncio.wait_for(_all(), timeout=budget))
    except Exception:  # noqa: BLE001 - fall back to a single request
        log.debug("tts: per-sentence synthesis failed", exc_info=True)
        return None
    if not all(is_audio(part) for part in parts):
        return None
    return _concat_with_pauses(parts, chunks, flt)


def _decode_pcm(audio: bytes) -> Optional[bytes]:
    """MP3/WAV bytes → raw mono PCM at PCM_RATE (None when ffmpeg cannot)."""
    ffmpeg = _ffmpeg()
    if ffmpeg is None:
        return None
    try:
        proc = subprocess.run(
            [
                ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                "-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", str(PCM_RATE), "pipe:1",
            ],
            input=audio,
            capture_output=True,
            timeout=TTS_TIMEOUT,
        )
    except Exception:  # noqa: BLE001
        return None
    return proc.stdout if proc.returncode == 0 and proc.stdout else None


def _trim_silence(pcm: bytes, keep_ms: float = 35.0) -> bytes:
    """Cut the lead-in/lead-out silence edge-tts leaves on every clip.

    Each sentence comes back with its own half-second of padding; without
    trimming, the pause between sentences stacks up to something like 1.5 s.
    """
    step = int(PCM_RATE * 0.02) * 2  # 20 ms of 16-bit mono
    if len(pcm) < step * 2:
        return pcm
    frames = [pcm[i : i + step] for i in range(0, len(pcm), step)]
    levels = []
    for frame in frames:
        total = 0
        count = 0
        for i in range(0, len(frame) - 1, 2):
            value = int.from_bytes(frame[i : i + 2], "little", signed=True)
            total += value * value
            count += 1
        levels.append((total / count) ** 0.5 if count else 0.0)
    peak = max(levels) if levels else 0.0
    if peak <= 0:
        return pcm
    floor = max(peak * 0.02, 60.0)
    start = 0
    while start < len(levels) and levels[start] < floor:
        start += 1
    end = len(levels)
    while end > start and levels[end - 1] < floor:
        end -= 1
    if end <= start:
        return pcm
    keep = int(keep_ms / 20)  # frames of padding kept on each side
    first = max(0, start - keep)
    last = min(len(frames), end + keep)
    return b"".join(frames[first:last])


def _concat_with_pauses(
    parts: List[bytes], chunks: List[str], flt: Optional[str] = None
) -> Optional[bytes]:
    """Stitch sentence clips with human-ish gaps, then shape the tone."""
    pcm_parts: List[bytes] = []
    for index, part in enumerate(parts):
        pcm = _decode_pcm(part)
        if not pcm:
            return None
        pcm_parts.append(_trim_silence(pcm))
        if index < len(parts) - 1:
            ends_loud = chunks[index].rstrip().endswith(("?", "!"))
            gap = (
                random.uniform(PAUSE_LONG * 0.8, PAUSE_LONG)
                if ends_loud
                else random.uniform(PAUSE_MIN, PAUSE_MAX)
            )
            pcm_parts.append(b"\x00\x00" * int(PCM_RATE * gap))
    return _encode_wav(b"".join(pcm_parts), flt)


def _encode_wav(pcm: bytes, flt: Optional[str] = None) -> Optional[bytes]:
    """Raw mono PCM → WAV, with the warmth/presence/compression filter."""
    ffmpeg = _ffmpeg()
    if ffmpeg is None:
        return None
    filt = TTS_FILTER if flt is None else flt
    cmd = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
        "-f", "s16le", "-ar", str(PCM_RATE), "-ac", "1", "-i", "pipe:0",
    ]
    if filt.strip():
        cmd += ["-af", filt]
    cmd += ["-ar", str(PCM_RATE), "-ac", "1", "-c:a", "pcm_s16le", "-f", "wav", "pipe:1"]
    try:
        proc = subprocess.run(cmd, input=pcm, capture_output=True, timeout=TTS_TIMEOUT)
    except Exception:  # noqa: BLE001
        return None
    if proc.returncode != 0 or not proc.stdout[:4] == b"RIFF":
        log.debug("tts: ffmpeg shaping failed: %s", (proc.stderr or b"")[-200:])
        return None
    return proc.stdout


def _subprocess_speak(
    engine: str,
    spoken: str,
    voice: Optional[str],
    speed: Optional[str],
    espeak_voice: Optional[str] = None,
) -> Optional[bytes]:
    path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
            path = handle.name
        if engine == "piper":
            model = os.getenv("VC_TTS_MODEL", "")
            cmd = [_piper() or "piper"]
            if model:
                cmd += ["--model", model]
            cmd += ["--output_file", path]
        else:
            # An edge-tts id ("en-US-…Neural") is not an espeak voice.
            named = voice if (voice and "Neural" not in voice) else None
            cmd = [
                _espeak() or "espeak",
                "-v", espeak_voice or named or default_espeak_voice(),
                "-s", str(speed or ESPEAK_SPEED),
                "-w", path,
                spoken,
            ]
        proc = subprocess.run(
            cmd, input=spoken.encode("utf-8"), capture_output=True, timeout=TTS_TIMEOUT
        )
        if proc.returncode != 0:
            log.debug("tts %s failed: %s", engine, (proc.stderr or b"")[-160:])
            return None
        with open(path, "rb") as handle:
            data = handle.read()
        return data or None
    except Exception:  # noqa: BLE001
        log.debug("tts %s crashed", engine, exc_info=True)
        return None
    finally:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


def synthesize(
    text: str,
    *,
    voice: Optional[str] = None,
    speed: Optional[str] = None,
    pitch: Optional[str] = None,
    character: Optional[str] = None,
    extreme: bool = False,
) -> Optional[bytes]:
    """Text → playable audio bytes (WAV or MP3), or None. Never raises.

    ``character`` ("natsuki" / "yuri" / "monika" / "sayori") switches to that
    character's voice; any explicit ``voice`` / ``speed`` / ``pitch`` still wins.
    """
    spoken = sanitize(text)
    if not spoken:
        return None

    flt = TTS_FILTER
    espeak_voice: Optional[str] = None
    spec = character_spec(character, extreme) if character else {}
    if spec:
        voice = voice or spec.get("voice")
        speed = speed or spec.get("rate")
        pitch = pitch or spec.get("pitch")
        espeak_voice = spec.get("espeak")
        if "filter" in spec:
            flt = spec["filter"]

    # Preferred path: sentence-by-sentence with pauses + tone shaping.
    if HUMAN and _edge():
        chunks = split_sentences(spoken)
        if len(chunks) > 1:
            paced = _speak_chunks(chunks, voice, speed, pitch=pitch, flt=flt)
            if paced and is_audio(paced):
                return paced

    for engine in _chain():
        try:
            if engine == "edge":
                data = _edge_speak(spoken, voice, speed, pitch)
            else:
                data = _subprocess_speak(engine, spoken, voice, speed, espeak_voice)
        except Exception:  # noqa: BLE001 - fall through to the next engine
            log.debug("tts %s failed", engine, exc_info=True)
            data = None
        if data and is_audio(data):
            return data
        log.info("tts: %s gave no audio, trying next engine", engine)
    log.warning("tts: no engine could speak (%s)", engine_name())
    return None
