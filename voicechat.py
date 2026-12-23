"""Live voice channels: join a VC, hear each speaker, transcribe, answer in chat.

Audio path
    Discord UDP → voice_recv (decrypt + Opus→PCM, 48 kHz stereo)
        → UtteranceSink (one buffer per speaker, cut on a pause)
        → WAV → whisper.cpp via asr.transcribe → on_speech(member, text, channel)

One session at a time: a Discord account can only sit in one voice channel.
Requires PyNaCl, ``discord-ext-voice-recv`` and a working whisper (asr.py).
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import discord

try:  # optional: voice receive needs the extra package
    from discord.ext import voice_recv
except Exception:  # pragma: no cover - optional dependency
    voice_recv = None

try:
    import audioop
except Exception:  # Python 3.13 removed audioop
    audioop = None

from asr import available as asr_available, transcribe
from config import BASE_DIR
import tts
from tts import available as tts_available

log = logging.getLogger(__name__)

# Discord voice is always 48 kHz stereo signed 16-bit PCM.
SAMPLE_RATE = 48000
CHANNELS = 2
WIDTH = 2
BYTES_PER_SECOND = SAMPLE_RATE * CHANNELS * WIDTH

# Tunables (env override) — a pause closes an utterance.
PAUSE_SECONDS = float(os.getenv("VC_PAUSE_SECONDS", "0.9"))
MIN_SECONDS = float(os.getenv("VC_MIN_SECONDS", "0.4"))
MAX_SECONDS = float(os.getenv("VC_MAX_SECONDS", "15"))
RMS_FLOOR = int(os.getenv("VC_RMS_FLOOR", "180"))
FLUSH_TICK = 0.25
# Live speech is cut into short clips, so the fast model keeps up with the room;
# the bigger model stays for voice notes (asr.transcribe default).
# "base" (not "tiny") for listening: tiny turned "ciino" into "see you now".
VC_MODEL = os.getenv("VC_WHISPER_MODEL", "base")
VC_THREADS = int(os.getenv("VC_WHISPER_THREADS", "4"))
VC_WORKERS = int(os.getenv("VC_WORKERS", "2"))  # clips in parallel
HEARTBEAT_SECONDS = 10.0  # how often "still hearing audio" is logged


def name_prompt(names: List[str]) -> str:
    """Whisper initial prompt that biases the decoder towards the bot's names.

    Verified against the real setup: without it "hey ciino are you there" is
    transcribed as "hey, see you now, are you there?" and the name gate misses.
    """
    clean = [str(n).strip() for n in names if str(n).strip()]
    if not clean:
        return ""
    return " ".join(f"Hey {n[:1].upper()}{n[1:]}." for n in clean)


class _UnknownMember:
    """Stand-in speaker when the member cache has no entry for the SSRC."""

    __slots__ = ("id", "display_name", "name", "global_name", "bot")

    def __init__(self, uid: int, guild: Any = None) -> None:
        self.id = int(uid)
        self.bot = False
        self.global_name = None
        self.name = f"user-{uid}"
        self.display_name = self.name
        if guild is not None:
            getter = getattr(guild, "get_member", None)
            member = getter(self.id) if callable(getter) else None
            name = getattr(member, "display_name", None)
            if name:
                self.display_name = str(name)
                self.name = str(getattr(member, "name", name))

    def __str__(self) -> str:  # pragma: no cover - debug only
        return self.display_name

# Spoken replies (TTS) — how loud, and where the owner's reply-mode lives.
VC_TTS_VOLUME = float(os.getenv("VC_TTS_VOLUME", "1.0"))
VC_SETTINGS_FILE = Path(os.getenv("VC_SETTINGS_FILE", str(BASE_DIR / "vc_settings.json")))
# Reply modes: text only, voice only, or both.
VC_MODES = ("text", "voice", "both")
DEFAULT_VC_MODE = os.getenv("VC_REPLY_MODE", "both")

SinkBase = voice_recv.AudioSink if voice_recv is not None else object  # type: ignore[misc]


def voice_available() -> bool:
    """True when joining + listening can work at all."""
    return voice_recv is not None and asr_available()


# ── voice_recv patches: DAVE (E2EE) + tolerant Opus decoding ─────────
_patched = False


def _install_voice_patches() -> None:
    """Make voice_recv understand E2EE channels and survive bad frames.

    discord.py negotiates DAVE (E2EE) in most modern voice channels; every
    frame is then wrapped by the MLS session, so a plain Opus decode dies with
    ``OpusError: corrupted stream`` — which also kills voice_recv's packet
    thread and stops listening entirely. Two small patches:

    1. ``PacketRouter.feed_rtp`` — decrypt DAVE with ``davey`` first.
    2. ``PacketDecoder._decode_packet`` — a bad frame is dropped instead of
       taking the receiver down.
    """
    global _patched
    if _patched or voice_recv is None:
        return
    _patched = True

    try:
        import davey
        from discord.ext.voice_recv.router import PacketRouter

        original_feed = PacketRouter.feed_rtp

        def feed_rtp(self, packet):  # type: ignore[no-untyped-def]
            data = getattr(packet, "decrypted_data", None)
            if data:
                vc = getattr(getattr(self, "reader", None), "voice_client", None)
                conn = getattr(vc, "_connection", None)
                session = getattr(conn, "dave_session", None)
                if session is not None:
                    try:
                        user_id = vc._get_id_from_ssrc(packet.ssrc)
                        if user_id is not None:
                            packet.decrypted_data = session.decrypt(
                                user_id, davey.MediaType.audio, data
                            )
                    except Exception:
                        log.debug(
                            "dave decrypt failed (ssrc %s) — using raw frame",
                            getattr(packet, "ssrc", "?"),
                            exc_info=True,
                        )
            return original_feed(self, packet)

        PacketRouter.feed_rtp = feed_rtp  # type: ignore[method-assign]
    except Exception:
        log.debug("could not patch voice_recv for DAVE", exc_info=True)

    try:
        from discord.ext.voice_recv.opus import PacketDecoder

        original_decode = PacketDecoder._decode_packet

        def _decode_packet(self, packet):  # type: ignore[no-untyped-def]
            try:
                return original_decode(self, packet)
            except Exception:
                log.debug(
                    "opus decode failed (ssrc %s) — dropping frame",
                    getattr(packet, "ssrc", "?"),
                    exc_info=True,
                )
                return packet, b""

        PacketDecoder._decode_packet = _decode_packet  # type: ignore[method-assign]
    except Exception:
        log.debug("could not patch voice_recv decoder", exc_info=True)


def _rms(pcm: bytes) -> int:
    """Loudness of one PCM frame; 0 when it cannot be measured."""
    if audioop is not None:
        try:
            return audioop.rms(pcm, WIDTH)
        except Exception:
            return 0
    # Fallback: sample the middle third, cheap but good enough for a gate.
    step = 2
    if not pcm:
        return 0
    total = 0
    count = 0
    for index in range(0, len(pcm) - 1, step):
        value = int.from_bytes(pcm[index:index + 2], "little", signed=True)
        total += value * value
        count += 1
    return int((total / count) ** 0.5) if count else 0


MIN_SPEECH_SECONDS = float(os.getenv("VC_MIN_SPEECH_SECONDS", "0.25"))
SPEECH_PAD_SECONDS = float(os.getenv("VC_SPEECH_PAD_SECONDS", "0.25"))


def _speech_span(
    levels: List[int], offsets: List[int], total: int, peak: int
) -> Optional[Tuple[int, int]]:
    """Byte range that actually looks like speech, or None when there is none.

    Speech stays within ~12 dB of the clip's own peak, so a frame counts as
    active when it reaches a quarter of that peak (never below half the noise
    floor, so a quiet speaker still counts). One click in fifteen seconds of
    room noise leaves a single active frame — that is not speech, and sending
    it to whisper only produces ``[BLANK_AUDIO]``.
    """
    if not levels or len(levels) != len(offsets) or peak <= 0 or total <= 0:
        return None
    gate = max(RMS_FLOOR // 2, peak // 4)
    first: Optional[int] = None
    last: Optional[int] = None
    for index, level in enumerate(levels):
        if level >= gate:
            if first is None:
                first = index
            last = index
    if first is None or last is None:
        return None
    start = offsets[first]
    end = offsets[last + 1] if last + 1 < len(offsets) else total
    return start, max(start, min(end, total))


class _Clip:
    """One speaker's speech until the next pause."""

    __slots__ = (
        "user", "pcm", "started", "last", "frames", "loud", "peak", "uid", "ssrc",
        "levels", "offsets", "speech_seconds",
    )

    def __init__(
        self,
        user: Any,
        now: float,
        uid: Optional[int] = None,
        ssrc: Optional[int] = None,
    ) -> None:
        self.user = user
        self.pcm = bytearray()
        self.started = now
        self.last = now
        self.frames = 0
        self.loud = 0
        self.peak = 0
        self.uid = uid if uid is not None else getattr(user, "id", None)
        self.ssrc = ssrc
        # Per-frame loudness + byte offset, so silence can be trimmed away
        # before whisper sees the clip (a click in 15 s of room noise used to
        # reach the model and come back as "[BLANK_AUDIO]").
        self.levels: List[int] = []
        self.offsets: List[int] = []
        self.speech_seconds = 0.0

    @property
    def seconds(self) -> float:
        return len(self.pcm) / BYTES_PER_SECOND


class UtteranceSink(SinkBase):  # type: ignore[misc]
    """Buffers each speaker's PCM and hands back finished utterances."""

    def __init__(self) -> None:
        try:
            super().__init__()
        except TypeError:  # pragma: no cover - older AudioSink takes no args
            pass
        self._lock = threading.Lock()
        self._clips: Dict[int, _Clip] = {}
        # Counters: "no audio at all" and "audio that never became a clip" look
        # identical from the outside, so the session logs these numbers.
        self.frames = 0
        self.samples = 0
        self.clips_out = 0
        self.skipped = 0

    def wants_opus(self) -> bool:
        return False  # we want decoded PCM so we can slice it on silence

    def _id_for_ssrc(self, ssrc: Optional[int]) -> Optional[int]:
        """Ask the voice client which member an SSRC belongs to (if known)."""
        if ssrc is None:
            return None
        try:
            vc = self.voice_client
        except Exception:  # noqa: BLE001 - sink may be detached
            return None
        lookup = getattr(vc, "_get_id_from_ssrc", None)
        if lookup is None:
            return None
        try:
            return lookup(ssrc)
        except Exception:  # noqa: BLE001
            return None

    # Called from voice_recv's packet thread.
    def write(self, user: Any, data: Any) -> None:
        pcm = getattr(data, "pcm", b"") or b""
        if not pcm:
            return
        packet = getattr(data, "packet", None)
        ssrc = getattr(packet, "ssrc", None)
        uid = getattr(user, "id", None)
        if uid is None:
            # A self-bot has no member cache for people it never texted with, so
            # voice_recv hands over ``source=None`` ever if it knows the SSRC.
            # Key the clip on the SSRC (negative id) instead of dropping the
            # audio; the member is resolved again when the clip is delivered.
            uid = self._id_for_ssrc(ssrc)
        if uid is None:
            if ssrc is None:
                return  # nothing to attribute the audio to
            uid = -int(ssrc)
        now = time.monotonic()
        with self._lock:
            self.frames += 1
            self.samples += len(pcm)
            clip = self._clips.get(uid)
            if clip is None:
                clip = _Clip(user, now, uid=uid, ssrc=ssrc)
                self._clips[uid] = clip
            level = _rms(pcm)
            clip.offsets.append(len(clip.pcm))
            clip.levels.append(level)
            clip.pcm.extend(pcm)
            clip.last = now
            if user is not None:
                clip.user = user
            if ssrc is not None:
                clip.ssrc = ssrc
            clip.frames += 1
            if level > clip.peak:
                clip.peak = level
            if level >= RMS_FLOOR:
                clip.loud += 1

    def collect(self, user_id: Optional[int] = None) -> List[_Clip]:
        """Return clips that have gone quiet long enough (or hit the max length).

        ``user_id`` flushes just that speaker (used when someone leaves).
        """
        now = time.monotonic()
        done: List[_Clip] = []
        with self._lock:
            for uid, clip in list(self._clips.items()):
                if user_id is not None and uid != user_id:
                    continue
                quiet = now - clip.last
                finished = quiet >= PAUSE_SECONDS or clip.seconds >= MAX_SECONDS
                if not finished and user_id is not None:
                    finished = True  # forced flush
                if not finished:
                    continue
                del self._clips[uid]
                # Only real speech goes to whisper: a clip needs a stretch of
                # frames at a speech-like level, not just one loud click.
                span = _speech_span(clip.levels, clip.offsets, len(clip.pcm), clip.peak)
                if clip.seconds < MIN_SECONDS or span is None:
                    self.skipped += 1
                    continue
                start, end = span
                clip.speech_seconds = (end - start) / BYTES_PER_SECOND
                if clip.speech_seconds < MIN_SPEECH_SECONDS:
                    self.skipped += 1
                    continue
                # Trim the silence around the words (keeps whisper fast and
                # stops it hallucinating on leading silence).
                pad = int(SPEECH_PAD_SECONDS * BYTES_PER_SECOND) // 4 * 4
                clip.pcm = clip.pcm[max(0, start - pad):min(len(clip.pcm), end + pad)]
                self.clips_out += 1
                done.append(clip)
        return done

    def cleanup(self) -> None:
        with self._lock:
            self._clips.clear()


def _wav_bytes(pcm: bytes) -> bytes:
    """Wrap raw 48 kHz stereo PCM in a WAV container (ffmpeg reads it fine)."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(CHANNELS)
        handle.setsampwidth(WIDTH)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes(pcm)
    return buffer.getvalue()


DUMP_DIR = Path(os.getenv("VC_DEBUG_DUMP_DIR", str(BASE_DIR / "tmp" / "vc_dumps")))
MAX_DUMPS = int(os.getenv("VC_DEBUG_DUMPS", "12"))


def _dump_clip(clip: _Clip) -> None:
    """Keep the audio whisper could not read, bounded to MAX_DUMPS files."""
    if MAX_DUMPS <= 0 or len(clip.pcm) < 8:
        return
    try:
        DUMP_DIR.mkdir(parents=True, exist_ok=True)
        old = sorted(DUMP_DIR.glob("clip-*.wav"))
        for stale in old[: max(0, len(old) - MAX_DUMPS + 1)]:
            stale.unlink(missing_ok=True)
        name = f"clip-{time.strftime('%Y%m%d-%H%M%S')}-{clip.uid}.wav"
        (DUMP_DIR / name).write_bytes(_wav_bytes(bytes(clip.pcm)))
    except OSError:
        log.debug("vc: could not dump clip", exc_info=True)


async def _transcribe_pcm(pcm: bytes, prompt: str = "") -> str:
    """PCM → WAV file → whisper, off the event loop. Never raises."""
    if not pcm or not asr_available():
        return ""
    path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
            path = handle.name
            handle.write(_wav_bytes(pcm))
        text = await asyncio.to_thread(
            transcribe, path, model=VC_MODEL, threads=VC_THREADS, prompt=prompt
        )
        return (text or "").strip()
    except Exception as exc:  # noqa: BLE001 - audio must never crash the bot
        log.warning("vc transcription failed: %s", exc)
        return ""
    finally:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


class VoiceSession:
    """One joined voice channel: connection, listener and the flush loop."""

    def __init__(
        self, channel: Any, on_speech: Callable[..., Any], prompt: str = ""
    ) -> None:
        self.channel = channel
        self.guild = getattr(channel, "guild", None)
        self.on_speech = on_speech
        self.prompt = prompt
        self.vc: Any = None
        self.sink: Optional[UtteranceSink] = None
        self._task: Optional[asyncio.Task] = None
        self._closing = False
        self._slots = asyncio.Semaphore(VC_WORKERS)
        self._pending: set[asyncio.Task] = set()
        # Spoken replies: texts queue up so we never talk over ourselves.
        self._speak_queue: asyncio.Queue[Any] = asyncio.Queue()
        self._speaker: Optional[asyncio.Task] = None
        self._saying = False
        self._busy = False

    async def start(self) -> None:
        if voice_recv is None:
            raise RuntimeError("discord-ext-voice-recv is not installed")
        _install_voice_patches()
        self.vc = await self.channel.connect(
            cls=voice_recv.VoiceRecvClient,
            self_deaf=False,
            self_mute=False,
        )
        self.sink = UtteranceSink()
        self.vc.listen(self.sink)
        self._task = asyncio.create_task(self._flush_loop(), name="vc-flush")
        if tts_available():
            self._speaker = asyncio.create_task(self._speak_loop(), name="vc-speak")

    # ── spoken output (TTS) ──────────────────────────────────────────
    @property
    def speaking(self) -> bool:
        """True while a line is queued, being synthesised or being played."""
        return self._saying or self._busy or not self._speak_queue.empty()

    def say(self, text: str, **voice: Any) -> bool:
        """Queue ``text`` to be read aloud in the channel. False if not ready.

        ``voice`` are `tts.synthesize` kwargs (character / extreme / voice /
        pitch / speed) so a personality can speak in its own character voice.
        """
        if not text or self._speaker is None or self._closing:
            return False
        item: Any = (text, voice) if voice else text
        self._speak_queue.put_nowait(item)
        return True

    async def _speak_loop(self) -> None:
        """One utterance at a time: synthesise off-loop, then play in the VC."""
        while not self._closing:
            try:
                item = await self._speak_queue.get()
            except asyncio.CancelledError:
                break
            text, voice = (item, {}) if isinstance(item, str) else item
            try:
                self._busy = True
                wav = await asyncio.to_thread(tts.synthesize, text, **voice)
                if wav:
                    await self._play_wav(wav)
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001 - speech must never kill the session
                log.exception("vc: speaking failed")
            finally:
                self._busy = False
                self._saying = False
                self._speak_queue.task_done()

    async def _play_wav(self, wav: bytes) -> None:
        """Play WAV bytes into the channel and wait until they finish."""
        vc = self.vc
        if vc is None or not vc.is_connected():
            return
        path = ""
        finished = asyncio.Event()
        loop = asyncio.get_running_loop()

        def _after(_error: Optional[Exception] = None) -> None:
            loop.call_soon_threadsafe(finished.set)

        try:
            with tempfile.NamedTemporaryFile(
                suffix=tts.suffix_of(wav), delete=False
            ) as handle:
                path = handle.name
                handle.write(wav)
            source: Any = discord.FFmpegPCMAudio(
                path, options="-vn", before_options="-nostdin"
            )
            source = discord.PCMVolumeTransformer(source, volume=VC_TTS_VOLUME)
            self._saying = True
            try:
                vc.play(source, after=_after)
            except Exception as exc:  # noqa: BLE001
                log.debug("vc: play rejected (%s)", exc)
                self._saying = False
                return
            # Guard: a wedged encoder must not block the queue forever.
            try:
                await asyncio.wait_for(finished.wait(), timeout=120)
            except asyncio.TimeoutError:
                log.warning("vc: playback timed out — stopping")
                try:
                    vc.stop()
                except Exception:
                    pass
        finally:
            self._saying = False
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    def _deliver(self, clip: _Clip) -> None:
        """Transcribe + hand over one clip without blocking the flush loop."""
        task = asyncio.create_task(self._deliver_task(clip), name="vc-clip")
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _resolve_member(self, clip: _Clip) -> Optional[Any]:
        """Who spoke? voice_recv only knows when the member is cached.

        For a self-bot the member cache of a server is often empty, so a clip
        arrives with no user — look the speaker up here instead of dropping it.
        """
        if clip.user is not None:
            return clip.user
        uid = clip.uid
        if uid is None or int(uid) < 0:
            return None
        guild = self.guild
        client = getattr(self.vc, "client", None)
        member = guild.get_member(uid) if guild is not None else None
        if member is None and client is not None:
            member = client.get_user(uid)
        if member is None and guild is not None:
            try:
                member = await guild.fetch_member(uid)
            except Exception:  # noqa: BLE001 - unknown member is not fatal
                member = None
        if member is None:
            member = _UnknownMember(uid, guild)
        return member

    async def _deliver_task(self, clip: _Clip) -> None:
        try:
            async with self._slots:
                text = await _transcribe_pcm(bytes(clip.pcm), self.prompt)
        except Exception:
            log.exception("vc: transcription failed")
            return
        if not text:
            log.info(
                "vc: %.1fs of speech-like audio (peak %d, uid %s) but whisper "
                "heard no words — saved to %s (VC_DEBUG_DUMPS=0 turns this off)",
                clip.speech_seconds or clip.seconds,
                clip.peak,
                clip.uid,
                DUMP_DIR,
            )
            _dump_clip(clip)
            return
        try:
            member = await self._resolve_member(clip)
        except Exception:
            log.debug("vc: could not resolve speaker", exc_info=True)
            member = clip.user
        log.debug(
            "vc: %s (%.1fs, ssrc %s) said %r",
            getattr(member, "id", "?"), clip.seconds, clip.ssrc, text[:80],
        )
        try:
            await self.on_speech(member, text, self.channel)
        except Exception:
            log.exception("vc: speech handler failed")

    async def _flush_loop(self) -> None:
        last_beat = time.monotonic()
        seen_frames = 0
        while not self._closing:
            await asyncio.sleep(FLUSH_TICK)
            sink = self.sink
            if sink is None:
                continue
            try:
                clips = sink.collect()
            except Exception:
                log.exception("vc: could not collect audio")
                continue
            for clip in clips:
                self._deliver(clip)
            # Heartbeat: proves whether packets are reaching the sink at all.
            now = time.monotonic()
            if now - last_beat >= HEARTBEAT_SECONDS:
                if sink.frames != seen_frames:
                    log.info(
                        "vc: %.1fs of audio in (%d frames, %d clip(s) kept, %d dropped)",
                        sink.samples / BYTES_PER_SECOND,
                        sink.frames,
                        sink.clips_out,
                        sink.skipped,
                    )
                    seen_frames = sink.frames
                elif sink.frames:
                    log.debug("vc: listening — still no new audio")
                last_beat = now

    async def flush_user(self, user_id: int) -> None:
        """Transcribe whatever a speaker left buffered (they left the channel)."""
        sink = self.sink
        if sink is None:
            return
        for clip in sink.collect(user_id=user_id):
            self._deliver(clip)

    async def stop(self) -> None:
        self._closing = True
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._speaker is not None:
            self._speaker.cancel()
            self._speaker = None
        for task in list(self._pending):
            task.cancel()
        self._pending.clear()
        vc = self.vc
        self.vc = None
        self.sink = None
        if vc is None:
            return
        try:
            if vc.is_playing():
                vc.stop()
        except Exception:
            log.debug("vc: stop playback failed", exc_info=True)
        try:
            vc.stop_listening()
        except Exception:
            log.debug("vc: stop_listening failed", exc_info=True)
        try:
            await vc.disconnect(force=True)
        except Exception:
            log.debug("vc: disconnect failed", exc_info=True)


class VoiceManager:
    """Owns the single live voice session."""

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self.session: Optional[VoiceSession] = None
        self._mode = DEFAULT_VC_MODE if DEFAULT_VC_MODE in VC_MODES else "both"
        self._load_mode()

    # ── reply mode (text / voice / both) — the owner switches this ───
    def _load_mode(self) -> None:
        try:
            if VC_SETTINGS_FILE.exists():
                data = json.loads(VC_SETTINGS_FILE.read_text("utf-8"))
                mode = str(data.get("mode", "")).lower()
                if mode in VC_MODES:
                    self._mode = mode
        except Exception:  # noqa: BLE001 - a broken file must not stop the bot
            log.warning("could not read %s — using default mode '%s'",
                        VC_SETTINGS_FILE.name, self._mode)

    def _save_mode(self) -> None:
        try:
            VC_SETTINGS_FILE.write_text(
                json.dumps({"mode": self._mode}, indent=2), "utf-8"
            )
        except Exception:  # noqa: BLE001
            log.warning("could not save %s", VC_SETTINGS_FILE.name)

    @property
    def mode(self) -> str:
        """'text' → chat only, 'voice' → TTS only, 'both' → chat + TTS."""
        return self._mode

    def say_text(self) -> bool:
        return self._mode in ("text", "both")

    def say_voice(self) -> bool:
        return tts_available() and self._mode in ("voice", "both")

    def set_mode(self, mode: str) -> str:
        mode = (mode or "").strip().lower()
        if mode not in VC_MODES:
            return f"unknown mode '{mode}' — use text, voice or both"
        self._mode = mode
        self._save_mode()
        log.info("🔈 vc reply mode → %s", mode)
        return f"reply mode is now **{mode}** ({self.mode_hint()})"

    def mode_hint(self) -> str:
        if self._mode == "text":
            return "answers in this channel's chat"
        if self._mode == "voice":
            return "answers out loud in voice"
        return "answers in chat and out loud"

    # ── state ────────────────────────────────────────────────────────
    @property
    def channel(self) -> Any:
        return self.session.channel if self.session is not None else None

    @property
    def connected(self) -> bool:
        session = self.session
        return bool(session and session.vc and session.vc.is_connected())

    def status(self) -> str:
        reply = f"reply: {self._mode}"
        if self.session is None:
            return f"not in a voice channel (reply: {self._mode})"
        name = getattr(self.session.channel, "name", "voice")
        guild = getattr(self.session.channel, "guild", None)
        where = f"{name}" + (f" in {guild.name}" if guild is not None else "")
        if self.connected:
            return f"listening in {where} ({reply})"
        return f"connecting to {where}…"

    async def speak(self, text: str, **voice: Any) -> bool:
        """Read ``text`` aloud in the joined channel (if connected)."""
        session = self.session
        if session is None or not self.connected:
            return False
        return session.say(text, **voice)

    # ── join / leave ─────────────────────────────────────────────────
    async def join(
        self, channel: Any, on_speech: Callable[..., Any], prompt: str = ""
    ) -> str:
        """Connect to ``channel`` and start listening. Returns a human line."""
        if not voice_available():
            missing = []
            if voice_recv is None:
                missing.append("discord-ext-voice-recv")
            if not asr_available():
                missing.append("whisper")
            return "failed: voice listening unavailable (" + ", ".join(missing) + ")"

        if self.session is not None:
            if self.session.channel.id == channel.id and self.connected:
                return f"already listening in {channel.name}"
            await self.leave()

        me = getattr(channel.guild, "me", None) if channel.guild else None
        if me is not None:
            perms = channel.permissions_for(me)
            if not perms.connect:
                return f"failed: this account lacks permission to join {channel.name}"

        session = VoiceSession(channel, on_speech, prompt=prompt)
        try:
            await asyncio.wait_for(session.start(), timeout=45)
        except asyncio.TimeoutError:
            await session.stop()
            return "failed: voice connection timed out"
        except Exception as exc:  # noqa: BLE001 - report, never crash the bot
            await session.stop()
            log.exception("vc join failed")
            return f"failed: {exc}"
        self.session = session
        log.info("🔊 joined voice: %s", channel.name)
        hearing = "listening" if asr_available() else "joined"
        voice = f" · voice reply: {self._mode}" if tts_available() else ""
        return f"joined {channel.name} — {hearing}{voice}"

    async def leave(self) -> str:
        session = self.session
        if session is None:
            return "not in a voice channel"
        name = getattr(session.channel, "name", "voice")
        self.session = None
        await session.stop()
        log.info("🔇 left voice: %s", name)
        return f"left {name}"

    async def close(self) -> None:
        if self.session is not None:
            await self.leave()
