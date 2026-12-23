"""websearch.py — keyless web access that actually returns usable content.

Routes (all keyless, verified working):

- ``search()``   — Bing HTML, parsed from ``<li class="b_algo">`` chunks with the
  redirect wrapper decoded back to real URLs and domain-diverse results.
- ``wiki()``     — Wikipedia action API + REST summary, DuckDuckGo fallback.
- ``fetch()``    — the Jina reader proxy, which returns a page as clean text.
- ``research()`` — search *and read* the top pages, which is what actually makes
  answers good.

Every method degrades to a readable string instead of raising: the model only
ever sees the returned text.
"""
from __future__ import annotations

import asyncio
import base64
import html
import logging
import re
from typing import Dict, List, Optional
from urllib.parse import quote_plus, unquote, urlparse

import aiohttp

log = logging.getLogger("web")

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_LINE_WS_RE = re.compile(r"[ \t]+")
_BING_LINK_RE = re.compile(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.S)
_BING_P_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.S)
_BING_REDIR_RE = re.compile(r"u=a1([A-Za-z0-9_\-=]+)")
# Jina renders the DuckDuckGo HTML page as markdown:
#   ## [Title](https://duckduckgo.com/l/?uddg=<encoded url>&rut=...)
_DDG_HEAD_RE = re.compile(
    r"##\s*\[([^\]]+)\]\s*\((https://duckduckgo\.com/l/\?[^)]+)\)"
)
_UDDG_RE = re.compile(r"uddg=([^&)]+)")
_MD_LONG_TEXT_RE = re.compile(r"\[([^\]]{30,})\]", re.S)
_CITATION_RE = re.compile(r"\[\d{1,3}\]")
# jina reader header:  Title: … / URL Source: … / Published Time: … / Markdown Content:
_JINA_HEADER_RE = re.compile(r"^.*?Markdown Content:\s*", re.S)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")

_SNIPPET_JUNK = ("read more", "web results", "watch video", "see more", "learn more")

# "what is X", "who was X", "how does X work" → a Wikipedia summary is the best
# single source, so pull it before the web results.
_DEFINITIONAL_RE = re.compile(
    r"^\s*(what|who|which|when|where|how)\s+(is|are|was|were|does|do|did)\b", re.I
)
# navigational soup: pages that are mostly menus and bullet links
_BULLET_RE = re.compile(r"(?:^|\s)\*\s")
_NAV_MARKERS = (
    "skip to main content",
    "accept all cookies",
    "we use cookies",
    "sign in to continue",
    "enable javascript",
)
# Bing ranks keyword queries far better than full sentences, so strip the wrapper.
_QUESTION_RE = re.compile(
    r"^\s*(?:what|who|which|when|where|why|how)\s+"
    r"(?:is|are|was|were|does|do|did|can|could|should)\s+"
    r"(?:a|an|the|i|you|we)?\s*",
    re.I,
)
_FILLER_RE = re.compile(
    r"^\s*(?:please|can you|could you|tell me|i want to know|do you know)\s+", re.I
)


def normalize_query(query: str) -> str:
    """Turn "what is a discord selfbot" into "discord selfbot" for better ranking."""
    text = (query or "").strip()
    for _ in range(3):
        before = text
        text = _FILLER_RE.sub("", text)
        text = _QUESTION_RE.sub("", text)
        if text == before:
            break
    text = text.strip(" ?.!,")
    return text or (query or "").strip()


def _decode_bing(href: str) -> str:
    """Bing wraps results in /ck/a?u=a1<base64> — unwrap to the real url."""
    href = html.unescape(href or "")
    match = _BING_REDIR_RE.search(href)
    if not match:
        return href
    raw = match.group(1)
    raw += "=" * (-len(raw) % 4)
    try:
        decoded = base64.urlsafe_b64decode(raw).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - keep the original on any failure
        return href
    return decoded if decoded.startswith("http") else href


def _clean(raw: str) -> str:
    """Strip tags, unescape entities, drop citations and collapse whitespace."""
    text = _TAG_RE.sub(" ", raw or "")
    text = html.unescape(text)
    text = _CITATION_RE.sub("", text)
    return _WS_RE.sub(" ", text).strip()


def _snippet(raw: str) -> str:
    text = _clean(raw)
    lowered = text.lower()
    for junk in _SNIPPET_JUNK:
        if lowered.endswith(junk):
            text = text[: -len(junk)].rstrip(" .·—-")
            break
    return text


def _domain(url: str) -> str:
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


def _decode_uddg(url: str) -> str:
    """DuckDuckGo wraps results in /l/?uddg=<encoded> — unwrap to the real url."""
    match = _UDDG_RE.search(html.unescape(url or ""))
    if not match:
        return url or ""
    return unquote(match.group(1))


def _ddg_snippet(chunk: str) -> str:
    best = ""
    for match in _MD_LONG_TEXT_RE.finditer(chunk or ""):
        text = _snippet(match.group(1).replace("**", ""))
        if len(text) > len(best):
            best = text
    return best[:280]


class WebSearch:
    def __init__(self) -> None:
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=25),
                headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"},
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    # ── search ───────────────────────────────────────────────────────
    async def _bing(self, query: str, want: int) -> List[Dict[str, str]]:
        url = f"https://www.bing.com/search?q={quote_plus(query)}&count={max(want * 2, 10)}"
        try:
            session = await self._get_session()
            async with session.get(url) as response:
                if response.status != 200:
                    log.debug("bing HTTP %s", response.status)
                    return []
                page = await response.text(errors="replace")
        except Exception:  # noqa: BLE001 - report, never crash the bot
            log.debug("bing search failed", exc_info=True)
            return []

        results: List[Dict[str, str]] = []
        # Split on the block *start* instead of matching </li>: Bing nests <li>
        # inside each block, so a non-greedy ".*?</li>" cut blocks far too early.
        chunks = page.split('<li class="b_algo"')[1:]
        for chunk in chunks:
            chunk = chunk[:8000]
            link = _BING_LINK_RE.search(chunk)
            if not link:
                continue
            href = _decode_bing(link.group(1))
            title = _clean(link.group(2))
            if not title or not href.startswith("http"):
                continue
            best = ""
            for paragraph in _BING_P_RE.findall(chunk):
                candidate = _snippet(paragraph)
                if len(candidate) > len(best):
                    best = candidate
            results.append({"title": title, "url": href, "snippet": best[:280]})
        return results

    @staticmethod
    def _diversify(results: List[Dict[str, str]], limit: int) -> List[Dict[str, str]]:
        """At most two results per domain, so the list is not one site repeated."""
        picked: List[Dict[str, str]] = []
        seen_urls = set()
        per_domain: Dict[str, int] = {}
        for item in results:
            key = item["url"].split("?")[0].rstrip("/")
            if key in seen_urls:
                continue
            dom = _domain(item["url"])
            if per_domain.get(dom, 0) >= 2:
                continue
            seen_urls.add(key)
            per_domain[dom] = per_domain.get(dom, 0) + 1
            picked.append(item)
            if len(picked) >= limit:
                break
        return picked

    # ── search ───────────────────────────────────────────────────────
    async def _ddg_via_jina(self, query: str) -> List[Dict[str, str]]:
        """Primary engine: DuckDuckGo HTML, fetched through the Jina reader.

        Direct scraping of search engines from a datacenter IP gets degraded or
        captcha'd results; Jina fetches from its own IPs, so the results are real.
        """
        target = (
            "https://r.jina.ai/https://html.duckduckgo.com/html/?q="
            + quote_plus(query)
        )
        try:
            session = await self._get_session()
            async with session.get(target) as response:
                if response.status != 200:
                    log.debug("jina/ddg HTTP %s", response.status)
                    return []
                body = await response.text(errors="replace")
        except Exception:  # noqa: BLE001
            log.debug("jina/ddg search failed", exc_info=True)
            return []

        parts = _DDG_HEAD_RE.split(body)
        results: List[Dict[str, str]] = []
        for index in range(1, len(parts) - 2, 3):
            title = _clean(parts[index])
            url = _decode_uddg(parts[index + 1])
            if not title or not url.startswith("http"):
                continue
            results.append(
                {"title": title, "url": url, "snippet": _ddg_snippet(parts[index + 2])}
            )
        return results

    async def search(self, query: str, limit: int = 5) -> List[Dict[str, str]]:
        limit = max(1, min(limit, 10))
        # DuckDuckGo handles natural language fine; Bing wants keywords.
        results = await self._ddg_via_jina(query)
        if not results:
            results = await self._bing(normalize_query(query), limit)
        return self._diversify(results, limit)

    async def search_text(self, query: str, limit: int = 5) -> str:
        """Numbered, readable result list for the model."""
        results = await self.search(query, limit)
        if not results:
            return f"no web results for '{query}'"
        lines = [f"Web results for '{query}':"]
        for index, item in enumerate(results, 1):
            lines.append(f"{index}. {item['title']} — {item['url']}")
            if item["snippet"]:
                lines.append(f"   {item['snippet']}")
        return "\n".join(lines)

    # ── wikipedia ────────────────────────────────────────────────────
    async def _ddg_summary(self, query: str) -> str:
        try:
            session = await self._get_session()
            params = {"q": query, "format": "json", "no_html": "1", "skip_disambig": "1"}
            async with session.get("https://api.duckduckgo.com/", params=params) as response:
                if response.status != 200:
                    return ""
                data = await response.json(content_type=None)
        except Exception:  # noqa: BLE001
            return ""
        abstract = (data.get("AbstractText") or "").strip()
        if not abstract:
            for item in data.get("RelatedTopics") or []:
                text = item.get("Text") if isinstance(item, dict) else None
                if text:
                    abstract = text
                    break
        source = (data.get("AbstractURL") or "").strip()
        if not abstract:
            return ""
        return f"{abstract[:900]}\n{source}".strip()

    @staticmethod
    def _strip_jina(text: str) -> str:
        """Drop the Jina preamble and markdown noise; keep readable prose."""
        text = _JINA_HEADER_RE.sub("", text or "")
        text = _MD_IMAGE_RE.sub(" ", text)
        text = _MD_LINK_RE.sub(r"\1", text)
        text = text.replace("|", " ")
        return _WS_RE.sub(" ", text).strip()

    async def wiki_summary(self, query: str) -> str:
        """Wikipedia REST summary, or "" when there is none (no web fallback)."""
        try:
            session = await self._get_session()
        except Exception:  # noqa: BLE001
            return ""
        for candidate in (query.strip(), query.strip().title()):
            target = quote_plus(candidate.replace(" ", "_"))
            try:
                async with session.get(
                    f"https://en.wikipedia.org/api/rest_v1/page/summary/{target}"
                ) as response:
                    if response.status != 200:
                        continue
                    data = await response.json(content_type=None)
                    extract = (data.get("extract") or "").strip()
                    if extract:
                        page = (
                            ((data.get("content_urls") or {}).get("desktop") or {})
                            .get("page", "")
                        )
                        name = data.get("title") or candidate
                        return f"{name}\n{extract[:900]}\n{page}".strip()
            except Exception:  # noqa: BLE001
                continue
        return ""

    async def wiki(self, query: str) -> str:
        summary = await self.wiki_summary(query)
        if summary:
            return summary
        fallback = await self._ddg_summary(query)
        if fallback:
            return fallback
        return await self.search_text(query, 3)

    # ── arbitrary page ───────────────────────────────────────────────
    async def fetch(self, url: str, limit: int = 6000) -> str:
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        host = urlparse(url).netloc
        if not host or "." not in host:
            return "failed: that does not look like a url"

        reader = "https://r.jina.ai/" + url
        try:
            session = await self._get_session()
            async with session.get(reader) as response:
                if response.status != 200:
                    return f"could not read {host}: HTTP {response.status}"
                raw = await response.text(errors="replace")
        except Exception as exc:  # noqa: BLE001
            log.debug("read_url failed", exc_info=True)
            return f"could not read {host}: {type(exc).__name__}"

        text = self._strip_jina(raw)
        if not text:
            return f"{host} returned no readable text"
        clipped = text[:limit]
        suffix = " …(truncated)" if len(text) > limit else ""
        return f"{host}: {clipped}{suffix}"

    # ── search + read (the useful one) ───────────────────────────────
    @staticmethod
    def _page_quality(text: str) -> int:
        """Score a fetched page: prose good, menus bad. 0 = reject."""
        if not text or text.startswith(("could not read", "failed:")):
            return 0
        body = text.split(": ", 1)[-1] if ": " in text[:80] else text
        length = len(body)
        if length < 400:
            return 0
        lowered = body.lower()
        if any(marker in lowered for marker in _NAV_MARKERS):
            return 0
        bullets = len(_BULLET_RE.findall(body))
        # a real article has a handful of bullets; a menu has dozens of them
        if bullets > 8 and bullets > length / 220:
            return 0
        return length

    async def research(self, query: str, pages: int = 2) -> str:
        """Search, then read the best pages — this is what makes answers good."""
        pages = max(1, min(pages, 3))
        lines: List[str] = []

        if _DEFINITIONAL_RE.match(query):
            summary = await self.wiki_summary(
                re.sub(r"^\s*(what|who|which|when|where|how)\s+(is|are|was|were|does|do|did)\s+",
                       "", query, flags=re.I)
            )
            if summary:
                lines.append(f"ENCYCLOPEDIA SUMMARY:\n{summary}")

        results = await self.search(query, limit=8)
        if not results:
            return "\n".join(lines) if lines else f"no web results for '{query}'"

        lines.append(f"Web results for '{query}':")
        for index, item in enumerate(results, 1):
            lines.append(f"{index}. {item['title']} — {item['url']}")
            if item["snippet"]:
                lines.append(f"   {item['snippet']}")

        fetched = await asyncio.gather(
            *(self.fetch(item["url"], limit=2500) for item in results),
            return_exceptions=True,
        )

        added = 0
        for item, text in zip(results, fetched):
            if added >= pages:
                break
            if not isinstance(text, str) or self._page_quality(text) <= 0:
                continue  # skip nav soup / empty pages, keep looking
            lines.append(f"\n--- SOURCE: {item['url']} ---\n{text}")
            added += 1

        if added == 0:
            lines.append("\n(pages could not be read — use the snippets above)")
        return "\n".join(lines)
