"""gifs.py — keyless GIF search through Discord's own Tenor proxy.

Tenor's public API is discontinued and Giphy's demo key is banned, but Discord
proxies GIF search for its own client. A user token can call it, so no extra API
key is needed:

    GET https://discord.com/api/v9/gifs/search
        ?provider=tenor&q=cat&media_format=gif&limit=20
    → [{"src": "https://static.klipy.com/....gif", ...}, ...]

`limit` must be >= 20 or Discord answers 400 NUMBER_TYPE_MIN.
"""
from __future__ import annotations

import logging
import random
from typing import List, Optional

import aiohttp

log = logging.getLogger("gifs")

SEARCH_URL = "https://discord.com/api/v9/gifs/search"
MIN_LIMIT = 20
MAX_LIMIT = 50
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/160.0.0.0 Safari/537.36"
)


class GifError(RuntimeError):
    """Raised when GIF search cannot return anything usable."""


class GifClient:
    """Small async client for Discord's GIF search endpoint."""

    def __init__(self, token: str) -> None:
        self.token = token
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=20),
                headers={
                    "Authorization": self.token,
                    "User-Agent": USER_AGENT,
                    "Accept": "*/*",
                },
            )
        return self._session

    async def search(self, query: str, limit: int = MIN_LIMIT) -> List[str]:
        query = (query or "").strip()
        if not query:
            raise GifError("empty search query")
        params = {
            "provider": "tenor",
            "q": query,
            "media_format": "gif",
            "limit": str(max(MIN_LIMIT, min(limit, MAX_LIMIT))),
        }
        session = await self._get_session()
        try:
            async with session.get(SEARCH_URL, params=params) as response:
                if response.status != 200:
                    body = await response.text()
                    raise GifError(f"HTTP {response.status}: {body[:120]}")
                data = await response.json()
        except aiohttp.ClientError as exc:
            raise GifError(str(exc)) from exc

        if not isinstance(data, list):
            raise GifError("unexpected response shape")

        urls: List[str] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            url = item.get("src") or item.get("preview")
            if isinstance(url, str) and url.startswith("http"):
                urls.append(url)
        if not urls:
            raise GifError(f"no GIFs found for '{query}'")
        return urls

    async def pick(self, query: str) -> str:
        """Return one random GIF URL for the query."""
        urls = await self.search(query)
        return random.choice(urls)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
