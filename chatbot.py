"""OpenAI-compatible chat client used for every model call.

One client serves both providers:

* **text/reasoning** — TokenRouter (`deepseek-v4.1-flash-1017-free`)
* **vision** — NVIDIA (`nemotron-3.5-super-vl-120b-a12b`)

Two rules the rest of the bot depends on:

1. ``chat()`` returns human-facing text only. Reasoning tokens are *never* handed back
   as the answer — that is what used to leak "thinking out loud" into Discord.
2. Thinking is disabled at the request level (each provider has its own flag), so the
   whole budget goes into the answer instead of private deliberation.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

import aiohttp

log = logging.getLogger("chatbot")

Message = Dict[str, Any]

# A reply cut off at the token limit is re-requested once with this much more room.
_MAX_BUDGET = 4096


class ApiError(RuntimeError):
    """A non-retryable provider error (bad key, unknown model, malformed body)."""


# Kept for backwards compatibility with older imports/tests.
TokenRouterError = ApiError


class _Retryable(RuntimeError):
    """A transient failure the caller may retry (5xx, 429, timeout, empty body)."""

    def __init__(self, message: str, retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class _FlagRejected(RuntimeError):
    """The endpoint refused our thinking-control parameter."""


@dataclass
class Reply:
    """One provider response, already separated from its private reasoning."""

    text: str
    finish: str = ""
    reasoning_chars: int = 0

    @property
    def truncated(self) -> bool:
        return self.finish == "length"


class ChatClient:
    """Thin async wrapper over an OpenAI-compatible `/chat/completions` endpoint."""

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        system_prompt: str = "",
        temperature: float = 0.8,
        max_tokens: int = 700,
        timeout: int = 90,
        retries: int = 3,
        vision: bool = False,
    ) -> None:
        self.api_key = api_key
        self.base_url = (base_url or "").rstrip("/")
        self.model = model
        self.system_prompt = system_prompt
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.retries = retries
        self.vision = vision
        # Whether this endpoint accepts our "don't think out loud" flag. Turned off
        # permanently if a provider rejects the parameter.
        self._thinking_flag = True
        self._session: Optional[aiohttp.ClientSession] = None

    # ── plumbing ────────────────────────────────────────────────────────────
    @property
    def endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    @property
    def is_nvidia(self) -> bool:
        return "nvidia" in self.base_url.lower()

    async def _client(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout)
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    # ── message building ────────────────────────────────────────────────────
    def build_messages(
        self,
        history: Sequence[Message],
        user_text: str,
        extra_system: str = "",
        images: Optional[Sequence[bytes]] = None,
    ) -> List[Message]:
        """Assemble the request. Images become a multimodal content list."""
        system = "\n\n".join(p for p in (self.system_prompt, extra_system) if p).strip()
        messages: List[Message] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.extend(dict(m) for m in history)

        if images:
            content: List[Message] = [{"type": "text", "text": user_text}]
            for blob in images:
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": _data_url(blob)},
                    }
                )
            messages.append({"role": "user", "content": content})
        else:
            messages.append({"role": "user", "content": user_text})
        return messages

    # ── public API ──────────────────────────────────────────────────────────
    async def chat(
        self,
        messages: List[Message],
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
    ) -> str:
        """Return the human-facing answer, retrying a cut-off reply once."""
        budget = max_tokens or self.max_tokens
        reply = await self._request(messages, budget, temperature)
        if reply.truncated and budget < _MAX_BUDGET:
            bigger = min(max(budget * 2, budget + 256), _MAX_BUDGET)
            log.debug("reply hit the token limit, retrying with budget %s", bigger)
            reply = await self._request(messages, bigger, temperature)
        return reply.text

    async def reply(
        self,
        messages: List[Message],
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
    ) -> Reply:
        """Like :meth:`chat` but returns the whole :class:`Reply` (finish reason)."""
        budget = max_tokens or self.max_tokens
        result = await self._request(messages, budget, temperature)
        if result.truncated and budget < _MAX_BUDGET:
            bigger = min(max(budget * 2, budget + 256), _MAX_BUDGET)
            result = await self._request(messages, bigger, temperature)
        return result

    # ── request internals ───────────────────────────────────────────────────
    def _payload(
        self,
        messages: List[Message],
        max_tokens: int,
        temperature: Optional[float],
    ) -> Message:
        payload: Message = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature if temperature is None else temperature,
            "max_tokens": max_tokens,
        }
        if self._thinking_flag:
            # Each provider spells "do not emit reasoning" differently. Both were
            # verified against the live endpoints.
            if self.is_nvidia:
                payload["chat_template_kwargs"] = {"enable_thinking": False}
            else:
                payload["thinking"] = {"type": "disabled"}
        return payload

    async def _request(
        self,
        messages: List[Message],
        max_tokens: int,
        temperature: Optional[float],
    ) -> Reply:
        attempts = max(1, self.retries)
        last: Optional[_Retryable] = None
        for attempt in range(attempts):
            try:
                return await self._post(messages, max_tokens, temperature)
            except _FlagRejected:
                # Provider does not know our flag — drop it and go again at once.
                self._thinking_flag = False
                log.info("%s rejected the thinking flag, continuing without it", self.model)
                try:
                    return await self._post(messages, max_tokens, temperature)
                except _Retryable as exc:
                    last = exc
            except _Retryable as exc:
                last = exc
                if attempt < attempts - 1:
                    delay = exc.retry_after
                    if delay is None:
                        delay = min(2 ** attempt, 8)
                    log.warning(
                        "model call failed (%s), retry %s/%s in %.1fs",
                        exc,
                        attempt + 1,
                        attempts - 1,
                        delay,
                    )
                    await asyncio.sleep(delay)
        raise ApiError(f"model call failed after {attempts} attempts: {last}")

    async def _post(
        self,
        messages: List[Message],
        max_tokens: int,
        temperature: Optional[float],
    ) -> Reply:
        payload = self._payload(messages, max_tokens, temperature)
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        session = await self._client()
        try:
            async with session.post(
                self.endpoint, json=payload, headers=headers
            ) as resp:
                body = await resp.text()
                if resp.status == 429:
                    raise _Retryable("rate limited", _retry_after(resp))
                if resp.status in (500, 502, 503, 504):
                    raise _Retryable(f"server error {resp.status}")
                if resp.status == 400 and _mentions_flag(body):
                    raise _FlagRejected(body[:120])
                if resp.status != 200:
                    raise ApiError(f"HTTP {resp.status}: {_short(body)}")
                data = _loads(body)
        except asyncio.TimeoutError:
            raise _Retryable("timeout")
        except aiohttp.ClientError as exc:
            raise _Retryable(f"connection: {type(exc).__name__}")

        return self._parse(data, max_tokens)

    def _parse(self, data: Any, budget: int) -> Reply:
        try:
            choice = data["choices"][0]
        except (KeyError, IndexError, TypeError):
            raise ApiError(f"malformed response: {_short(json.dumps(data))}")

        message = choice.get("message") or {}
        text = (message.get("content") or "").strip()
        finish = choice.get("finish_reason") or ""
        reasoning = message.get("reasoning_content") or message.get("reasoning") or ""

        usage = data.get("usage") or {}
        log.info(
            "tokens: %s in / %s out (budget %s, finish %s, reasoning %s)",
            usage.get("prompt_tokens", "?"),
            usage.get("completion_tokens", "?"),
            budget,
            finish or "?",
            len(reasoning) or 0,
        )

        if text:
            return Reply(text=text, finish=finish, reasoning_chars=len(reasoning))

        # No answer at all. If the model spent everything deliberating, ask again with
        # thinking hard-disabled rather than posting its inner monologue.
        if reasoning or finish == "length":
            self._thinking_flag = False
            log.warning(
                "empty answer (finish %s, %s chars of reasoning) — retrying without thinking",
                finish or "?",
                len(reasoning),
            )
            raise _Retryable("empty answer, reasoning ate the budget")
        raise _Retryable("empty answer")


# ── helpers ─────────────────────────────────────────────────────────────────
def _data_url(blob: bytes) -> str:
    """Smallest correct data URL for an image we already compressed."""
    if blob[:8] == b"\x89PNG\r\n\x1a\n":
        mime = "image/png"
    elif blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        mime = "image/webp"
    elif blob[:6] in (b"GIF87a", b"GIF89a"):
        mime = "image/gif"
    else:
        mime = "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(blob).decode()}"


def _mentions_flag(body: str) -> bool:
    low = (body or "").lower()
    return any(
        token in low
        for token in (
            "chat_template_kwargs",
            "enable_thinking",
            "thinking",
            "unknown parameter",
            "unrecognized",
            "extra fields not permitted",
        )
    )


def _retry_after(resp: Any) -> Optional[float]:
    raw = resp.headers.get("Retry-After") if getattr(resp, "headers", None) else None
    if not raw:
        return None
    try:
        return max(0.0, min(float(raw), 30.0))
    except (TypeError, ValueError):
        return None


def _loads(body: str) -> Any:
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        raise _Retryable("invalid JSON from provider")


def _short(raw: str, limit: int = 300) -> str:
    text = " ".join(str(raw or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


# Old name, still used by callers.
TokenRouterClient = ChatClient
