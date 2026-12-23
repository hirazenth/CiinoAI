"""Local voice transcription via whisper.cpp.

Discord voice messages arrive as ``.ogg`` (Opus), which whisper.cpp cannot read,
so every clip is converted to 16 kHz mono WAV with ffmpeg first. Everything runs
offline — no API key, no upload.

Configure with env vars if the binaries live elsewhere:
    WHISPER_CLI  path to whisper-cli   (default: .bin/whisper-cli)
    WHISPER_MODEL  model name          (default: base)
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable, Optional

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent
MODELS_DIR = PROJECT_ROOT / "models"

_CLI_CANDIDATES = (
    PROJECT_ROOT / ".bin" / "whisper-cli",
    Path("/tmp/whisper.cpp/build/bin/whisper-cli"),
    Path("/usr/local/bin/whisper-cli"),
)

_FFMPEG = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"


def whisper_cli() -> Optional[Path]:
    """Locate the whisper-cli binary (env override first)."""
    override = os.getenv("WHISPER_CLI", "").strip()
    if override and Path(override).exists():
        return Path(override)
    for candidate in _CLI_CANDIDATES:
        if candidate.exists():
            return candidate
    return None


def find_model(name: str = "base") -> Optional[Path]:
    """Return the ggml model file for ``name`` if present.

    Falls back to any other installed model so a missing preferred model still
    leaves the caller with *something* usable instead of silence.
    """
    preferred = MODELS_DIR / f"ggml-{name}.en.bin"
    if preferred.exists():
        return preferred
    if MODELS_DIR.is_dir():
        installed = sorted(MODELS_DIR.glob("ggml-*.bin"))
        if installed:
            log.warning("%s missing — using %s instead", preferred.name, installed[0].name)
            return installed[0]
    return None


def available() -> bool:
    """True when both the CLI and at least one model are usable."""
    return whisper_cli() is not None and find_model() is not None


def _convert_to_wav(source: Path, target: Path, timeout: int = 60) -> bool:
    """ogg/opus/mp3/... → 16 kHz mono WAV, as whisper.cpp requires."""
    if not Path(_FFMPEG).exists():
        log.error("ffmpeg not found — cannot decode voice messages")
        return False
    try:
        result = subprocess.run(
            [
                _FFMPEG, "-nostdin", "-y",
                "-i", str(source),
                "-ar", "16000", "-ac", "1",
                "-c:a", "pcm_s16le",
                "-f", "wav", str(target),
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        log.warning("ffmpeg timed out converting %s", Path(source).name)
        return False
    except Exception as exc:  # noqa: BLE001 - never let audio break the bot
        log.warning("ffmpeg failed: %s", exc)
        return False
    if result.returncode != 0:
        log.warning("ffmpeg exit %s: %s", result.returncode, (result.stderr or "").strip()[-200:])
        return False
    return target.exists() and target.stat().st_size > 0


def _clean_transcript(text: str) -> str:
    """Strip whisper noise: bracketed cues, repeated spaces, lone punctuation."""
    cleaned = (text or "").strip()
    # [BLANK_AUDIO], (music playing), *laughs* …
    cleaned = re.sub(r"\[[^\]]{0,40}\]", " ", cleaned)
    cleaned = re.sub(r"\([^)]{0,40}\)", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if cleaned.strip(" .,!?-–") == "":
        return ""
    return cleaned


def transcribe(
    audio_path: Path | str,
    *,
    model: str = "base",
    language: str = "en",
    timeout: int = 180,
    threads: int = 2,
    prompt: str = "",
) -> Optional[str]:
    """Transcribe one audio file. Returns text, or None when nothing usable.

    ``prompt`` is whisper's initial prompt: a few words of text it assumes the
    audio is about. Without it a name like "ciino" comes back as "see you now"
    and the bot never realises it was called.

    Never raises: a broken clip must not take the bot down.
    """
    cli = whisper_cli()
    model_path = find_model(os.getenv("WHISPER_MODEL", model))
    if cli is None:
        log.error("whisper-cli not found — voice messages will be ignored")
        return None
    if model_path is None:
        log.error("no whisper model in %s", MODELS_DIR)
        return None

    source = Path(audio_path)
    if not source.exists():
        log.warning("audio file %s does not exist", source)
        return None

    with tempfile.TemporaryDirectory(prefix="asr-") as tmpdir:
        wav = Path(tmpdir) / "audio.wav"
        if not _convert_to_wav(source, wav):
            return None
        try:
            args = [
                str(cli),
                "-m", str(model_path),
                "-f", str(wav),
                "-l", language,
                "-nt",   # don't translate
                "-np",   # no special tokens
                "-t", str(max(1, int(threads))),
            ]
            if prompt:
                args += ["--prompt", prompt]
            result = subprocess.run(
                args,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            log.warning("whisper timed out after %ss", timeout)
            return None
        except Exception as exc:  # noqa: BLE001
            log.warning("whisper failed: %s", exc)
            return None

    if result.returncode != 0:
        log.warning("whisper exit %s: %s", result.returncode, (result.stderr or "")[-200:])
        return None
    return punctuate(_clean_transcript(result.stdout) or "")


def punctuate(text: str) -> str:
    """Whisper tiny drops punctuation — close sentences so TTS reads them."""
    out = (text or "").strip()
    if not out:
        return ""
    out = re.sub(r"(^|[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), out)
    out = re.sub(r"\bi\b", "I", out)
    import tts

    return tts.auto_punctuate(out)


# ── name detection ───────────────────────────────────────────────────
_WORD_SPLIT = re.compile(r"[^a-z0-9]+")

# Very common short words that sit one edit away from everyday short names
# ("ate"/"age"/"ice" vs a bot called "ace"). Without this, a misfired fuzzy
# match would make the bot answer a voice note that was not meant for it.
_COMMON_SHORT = frozenset("""
the and are was for but not you all can her his him had has one our out get got
how its let new now old see she too two who why use yes yet may say day way man
men boy cup cut bit big bed bad ask air art eat ear eye end egg far few fit fix
ate age ice ape ale aim arm bag box bus buy car cat dad die dog dry due
""".split())


def normalise_speech(text: str) -> str:
    """Lowercase and flatten to space separated words for comparison."""
    return " ".join(part for part in _WORD_SPLIT.split((text or "").lower()) if part)


def _levenshtein(a: str, b: str, limit: int = 3) -> int:
    """Small edit distance, capped at ``limit`` (early exit keeps it cheap)."""
    if a == b:
        return 0
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        best = i
        for j, cb in enumerate(b, 1):
            current.append(min(
                previous[j] + 1,        # delete
                current[j - 1] + 1,     # insert
                previous[j - 1] + (ca != cb),  # substitute
            ))
            best = min(best, current[j])
        if best > limit:
            return limit + 1
        previous = current
    return previous[-1]


def contains_bot_name(
    text: str,
    names: Iterable[str] | str,
    *,
    tolerance: int = 1,
) -> bool:
    """True when ``text`` addresses the bot by one of ``names``.

    Speech-to-text mangles names ("ciino" / "chino" for "ciinowastaken"), so a
    plain substring test is not enough: for names of 4+ characters a single edit
    per word is accepted. Short names still match exactly to avoid false hits
    ("ace" appearing inside "place").
    """
    if isinstance(names, str):
        names = [names]

    flat = normalise_speech(text)
    if not flat:
        return False
    words = flat.split()

    for name in names:
        needle = normalise_speech(name)
        if not needle:
            continue
        if len(needle.split()) > 1:  # multi-word name → plain phrase match
            if needle in flat:  # multi-word name, plain phrase match
                return True
            continue
        if needle in words:
            return True
        # Tolerate one STT slip ("ase" for "ace"), but never for common words.
        if len(needle) >= 3:
            for word in words:
                if word in _COMMON_SHORT:
                    continue
                if abs(len(word) - len(needle)) > tolerance:
                    continue
                if _levenshtein(word, needle, tolerance) <= tolerance:
                    return True
    return False
