"""Image understanding for the selfbot.

The text model cannot see pictures, so images are handled by a *separate* vision agent
(NVIDIA `nemotron-3.5-super-vl-120b-a12b`). It turns a picture into a factual
description — including any text it can read — and that description is then handed to
the normal reasoning model as context.

Pipeline: Discord attachment → size guard → ffmpeg downscale/JPEG → base64 → VL model.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from typing import Any, List, Optional, Sequence

import aiohttp

log = logging.getLogger("vision")

# Vision models get unreliable and expensive above ~1.5k px on the long edge.
MAX_EDGE = 1568
# Discord CDN caps at 8-25 MB depending on tier; we never need that much.
MAX_BYTES = 8 * 1024 * 1024
# Send at most this many images per message; the rest are summarised as "ignored".
MAX_IMAGES = 4

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic", ".heif")

DESCRIBE_PROMPT = (
    "Describe this image factually and completely for someone who cannot see it.\n"
    "- If it contains text, transcribe it verbatim (preserve layout, code, or UI labels).\n"
    "- Name objects, people, colours, and the overall scene.\n"
    "- If it is a screenshot, say what app/page it is and what the visible state means.\n"
    "- If it is a chart or table, read out the values.\n"
    "Answer only with the description. Do not add commentary, apologies or preamble."
)

QUESTION_PROMPT = (
    "Look at the image and answer the question below. If the answer is only visible in "
    "text inside the image, transcribe that text exactly. Be direct and specific.\n\n"
    "QUESTION: {question}"
)


class VisionError(RuntimeError):
    """Raised when an image cannot be downloaded, converted or understood."""


class VisionAgent:
    """Wraps a vision-capable :class:`chatbot.ChatClient`."""

    def __init__(self, client: Any, max_images: int = MAX_IMAGES) -> None:
        self.client = client
        self.max_images = max_images
        self._session: Optional[aiohttp.ClientSession] = None

    @property
    def available(self) -> bool:
        return self.client is not None and bool(getattr(self.client, "model", ""))

    async def _client(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=60)
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None
        await self.client.close()

    # ── downloads ───────────────────────────────────────────────────────────
    async def fetch(self, url: str) -> bytes:
        """Download one image, refusing anything oversized or not an image."""
        session = await self._client()
        try:
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise VisionError(f"download failed (HTTP {resp.status})")
                declared = resp.headers.get("Content-Length")
                if declared and declared.isdigit() and int(declared) > MAX_BYTES:
                    raise VisionError("image too large")
                chunks: List[bytes] = []
                total = 0
                async for chunk in resp.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > MAX_BYTES:
                        raise VisionError("image too large")
                    chunks.append(chunk)
                return b"".join(chunks)
        except asyncio.TimeoutError:
            raise VisionError("download timed out")
        except aiohttp.ClientError as exc:
            raise VisionError(f"download failed: {type(exc).__name__}")

    # ── compression ─────────────────────────────────────────────────────────
    async def _compress(self, blob: bytes) -> bytes:
        """Downscale to MAX_EDGE and re-encode as JPEG (GIF/video frames flatten)."""
        if not blob:
            raise VisionError("empty image")
        src = dst = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as fh:
                fh.write(blob)
                src = fh.name
            dst = src + ".jpg"
            scale = f"scale='min({MAX_EDGE},iw)':-2"
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                src,
                "-vf",
                scale,
                "-frames:v",
                "1",
                "-q:v",
                "3",
                dst,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, err = await asyncio.wait_for(proc.communicate(), timeout=45)
            if proc.returncode != 0 or not os.path.exists(dst):
                raise VisionError(f"convert failed: {_short(err)}")
            with open(dst, "rb") as fh:
                return fh.read()
        finally:
            for path in (src, dst):
                if path:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass

    # ── understanding ───────────────────────────────────────────────────────
    async def describe(
        self,
        images: Sequence[bytes],
        question: str = "",
        context: str = "",
    ) -> str:
        """Turn images into text the reasoning model can use."""
        if not self.available:
            raise VisionError("no vision model configured")
        prepared: List[bytes] = []
        for blob in list(images)[: self.max_images]:
            prepared.append(await self._compress(blob))
        if not prepared:
            raise VisionError("no usable images")

        prompt = QUESTION_PROMPT.format(question=question) if question else DESCRIBE_PROMPT
        if context:
            prompt += f"\n\nChat context (for pronouns like 'this'): {context}"

        messages = self.client.build_messages([], prompt, images=prepared)
        text = await self.client.chat(messages, max_tokens=900, temperature=0.2)
        return text.strip()


def looks_like_image(attachment: Any) -> bool:
    """True when a Discord attachment is an image we can decode."""
    name = (getattr(attachment, "filename", "") or "").lower()
    ctype = (getattr(attachment, "content_type", "") or "").lower()
    if ctype.startswith("image/"):
        return True
    return name.endswith(IMAGE_EXTENSIONS)


def attachments_of(message: Any) -> List[Any]:
    """Image attachments on a message (ignoring stickers/embeds for now)."""
    return [a for a in (getattr(message, "attachments", None) or []) if looks_like_image(a)]


def _short(raw: Any, limit: int = 200) -> str:
    text = " ".join(str(raw or b"").split()) if not isinstance(raw, bytes) else raw[:limit].decode("utf-8", "replace")
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"
