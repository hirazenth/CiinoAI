"""utils/helpers.py — small text helpers shared by the bot."""
from __future__ import annotations

import json
import re
from typing import Iterable, List, Optional

DISCORD_LIMIT = 2000
_MENTION_RE = re.compile(r"<@!?(\d+)>")
_ROLE_MENTION_RE = re.compile(r"<@&(\d+)>")

# Sentences that are the model talking to itself rather than to the person.
_DELIBERATION_RE = re.compile(
    r"^("
    r"wait\b|wait[,!—-]|hold on\b|hmm+[,—-]?\s*(wait|let me|ok|so\b)|"
    r"let me (think|see|check|recount|re-?evaluate)\b|"
    r"let's (see|check|think)\b|"
    r"i (should|need to|have to|must) (check|look|verify|count|recount)\b|"
    r"ok(ay)?[,—-]?\s*(so|let me)\b|"
    r"actually[,—-]?\s*(wait|let me)\b|"
    r"looking at (the|this) (board|position)\b|"
    r"the position is\b|"
    r"so (if|the|that means)\b"
    r")",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

# Board-reading talk: the model describing the position to itself instead of
# just making the move ("yes, e7 is on the e-file", "his king is on g1").
_BOARD_TALK_RE = re.compile(
    r"\b(is|it'?s|that'?s|sits?) on the [a-h][- ]?file\b|"
    r"\b[a-h][1-8] is (on|attacking|covered|defended|pinned|empty)\b|"
    r"\b(the|his|her|your|my) (king|queen|rook|knight|bishop|pawn) (is|was|can|could)\b|"
    r"\bso (re|qe|rd|qd|nf|bf|bg|bc|bb|ra|qa|rh|kh)\w*\+? is\b|"
    r"\b(that|it) means (i|he|she|they) (can|could|have to|must)\b",
    re.IGNORECASE,
)


def split_message(text: str, limit: int = DISCORD_LIMIT) -> List[str]:
    """Split text into Discord-sized chunks, preferring newline/space breaks."""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: List[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n")
        if cut < limit * 0.5:
            cut = window.rfind(" ")
        if cut < limit * 0.5:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def clean_content(message, self_user) -> str:
    """Message text with the bot's own mention and reply ping removed."""
    content = message.content or ""
    if self_user is not None:
        content = content.replace(f"<@{self_user.id}>", " ")
        content = content.replace(f"<@!{self_user.id}>", " ")
    content = re.sub(r"\s+", " ", content).strip()
    return content


def strip_markdown(text: str) -> str:
    """Very light markdown strip, used for logging only."""
    text = re.sub(r"[*_`~>|]", "", text or "")
    return re.sub(r"\s+", " ", text).strip()


def shorten(text: str, length: int = 120) -> str:
    text = strip_markdown(text)
    return text if len(text) <= length else text[: length - 1] + "…"


def mentioned_user_ids(content: str) -> Iterable[int]:
    return (int(match) for match in _MENTION_RE.findall(content or ""))


def mentioned_role_ids(content: str) -> Iterable[int]:
    return (int(match) for match in _ROLE_MENTION_RE.findall(content or ""))


_ACTION_RE = re.compile(r"```action\s*(\{.*?\})\s*```", re.S)

# The model sometimes "calls a tool" in Anthropic/XML style instead of the JSON
# action block. None of it is executable, and it must never reach the chat.
_TOOL_NAMES = r"(?:antml:)?(?:tool_calls?|function_calls?|invoke|tool_use|｜DSML｜|parameters?)"
_TOOL_BLOCK_RE = re.compile(rf"<\s*{_TOOL_NAMES}\b.*?(?:</\s*{_TOOL_NAMES}\s*>|$)", re.S | re.I)
_TOOL_TAG_RE = re.compile(rf"</?\s*{_TOOL_NAMES}\b[^>]*>", re.I)
_TOOL_FENCE_RE = re.compile(r"```(?:tool|xml|bash|sh|shell)\b.*?```", re.S | re.I)


def strip_tool_markup(text: str) -> str:
    """Remove fake tool-call markup (XML invoke blocks, bash fences) from a reply."""
    text = text or ""
    if not text:
        return ""
    text = _TOOL_BLOCK_RE.sub(" ", text)
    text = _TOOL_FENCE_RE.sub(" ", text)
    text = _TOOL_TAG_RE.sub(" ", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def parse_action(text: str) -> Optional[dict]:
    """Extract the ```action {...}``` block the model emitted, if any."""
    match = _ACTION_RE.search(text or "")
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def strip_action_blocks(text: str) -> str:
    """Remove action blocks and fake tool markup so only human-facing text remains."""
    text = _ACTION_RE.sub("", text or "")
    return strip_tool_markup(text)


# ── human voice ──────────────────────────────────────────────────────
# The model still slips into "Certainly!" / "Hope this helps!" now and then.
# These are stripped from the edges of a reply; the prompt bans them too, so
# this is only a safety net, never the main mechanism.
_OPENER_RE = re.compile(
    r"^\s*(?:certainly|of course|absolutely|sure thing|great question|good question|"
    r"i'?d be happy to help|i'?d be happy to|happy to help|i can help with that|"
    r"gladly)\s*[!.,?…:—–]+\s*",
    re.I,
)
_CLOSER_RE = re.compile(
    r"\s*(?:let me know if you need anything else|"
    r"let me know if you have any (?:other )?questions|"
    r"is there anything else(?: i can help(?: you)? with)?|"
    r"anything else i can help with|hope (?:this|that) helps|"
    r"feel free to ask(?: me)?(?: anything)?)\s*[!.?…]*\s*$",
    re.I,
)


def _meaningful(text: str) -> bool:
    """True if something real is left (not empty and not just punctuation)."""
    return bool(re.search(r"[a-z0-9]", text or "", re.I))


def strip_deliberation(text: str) -> str:
    """Remove thinking-out-loud and dangling half-sentences from a reply.

    Keeps the committed answer, drops "wait, ...", "let me see ..." clauses and
    an unterminated trailing fragment like "so re1+ is…".
    """
    body = (text or "").strip()
    if not body:
        return ""

    sentences = _SENTENCE_SPLIT_RE.split(body)
    kept = []
    for s in sentences:
        clean = s.strip().lstrip(". …")
        if not clean:
            continue
        # A question is aimed at the other person, never at itself.
        if clean.endswith("?") and not re.search(r"\blet me|\bi should\b", clean, re.I):
            kept.append(s)
            continue
        if _DELIBERATION_RE.match(clean) or _BOARD_TALK_RE.search(clean):
            continue
        kept.append(s)
    if kept and len(kept) < len(sentences):
        body = " ".join(kept).strip()

    # A trailing thought that literally ends mid-air ("so re1+ is…") goes,
    # but ordinary last lines without a full stop ("your move") stay.
    parts = _SENTENCE_SPLIT_RE.split(body)
    if len(parts) > 1:
        last = parts[-1].strip()
        if last.endswith(("...", "…")) or re.search(
            r"\b(is|are|was|were|means|gives|looks)\s*[…]?\.{3}$", last
        ):
            trimmed = " ".join(parts[:-1]).strip()
            if _meaningful(trimmed):
                body = trimmed
    elif re.search(r"\b(is|are|was|were|means|gives|looks|so)\b[\w +#=O0-9/-]*[…]?\.{3}$", body):
        body = ""

    # Dangling punctuation from a half-sentence goes — but never Discord's own
    # syntax at the start of a line ("-# " subtext, "> " quote, "# " heading,
    # "- " bullet). The old blanket .strip(" ,;:-—-") turned a requested
    # "-# oops" into "# oops", so a verbatim ask was never sent verbatim.
    body = re.sub(r"\s{2,}", " ", body).strip()
    body = body.rstrip(" ,;:—-")
    while True:
        trimmed = re.sub(r"^[,;:]+", "", body).lstrip()
        if trimmed == body:
            break
        body = trimmed
    return body if _meaningful(body) else ""


def humanise(text: str) -> str:
    """Drop the assistant-style opener and closing offer from a reply."""
    body = (text or "").strip()
    if not body:
        return ""

    stripped = _OPENER_RE.sub("", body).strip()
    # "Certainly!" on its own is left alone; only strip when an answer follows.
    if _meaningful(stripped):
        body = stripped

    for _ in range(3):  # "hope this helps! let me know if..."
        trimmed = _CLOSER_RE.sub("", body).strip()
        if not _meaningful(trimmed) or trimmed == body:
            break
        body = trimmed
    return body.strip()


def human_chunks(text: str, limit: int = DISCORD_LIMIT, max_messages: int = 3) -> List[str]:
    """Split a long reply into a few messages the way a person would send them."""
    text = (text or "").strip()
    if not text:
        return []

    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(paras) <= 1:
        return split_message(text, limit)

    chunks: List[str] = []
    for para in paras:
        # Glue very short paragraphs together so it does not become a burst of
        # one-line messages.
        if chunks and len(chunks[-1]) + len(para) + 2 <= 260:
            chunks[-1] = f"{chunks[-1]}\n\n{para}"
        else:
            chunks.append(para)

    if len(chunks) > max_messages:
        head = chunks[: max_messages - 1]
        tail = "\n\n".join(chunks[max_messages - 1 :])
        chunks = head + [tail]

    out: List[str] = []
    for chunk in chunks:
        out.extend(split_message(chunk, limit))
    return out


# ── old bot lines that break the persona ─────────────────────────────
# The bot used to say things like "i'm a bot" / "i'm not sentient". Those lines
# live on in chat memory, in the digest and in the cross-channel notes, and the
# model copies its own past voice — so the admission kept coming back no matter
# what the prompt said. They are dropped from everything replayed to the model.
_AI_TELL_RE = re.compile(
    r"(?:"
    r"\bi(?:'m|’m| am)?\s+(?:just\s+|only\s+|literally\s+|still\s+)?"
    r"(?:an?\s+)?(?:ai|a\.i\.|bot|robot|program|software|chatbot|language\s+model|"
    r"llm|model|machine|algorithm)\b"
    r"|\bas an ai\b|\bas a language model\b"
    r"|\bstill an? (?:ai|bot|model|program|chatbot)\b"
    r"|\btalk(?:ing|ed)? to an? (?:discord )?(?:bot|ai|program)\b"
    r"|\bnot sentient\b|\bnot a real person\b|\bnot a person\b"
    r"|\bi(?:'m|’m| am) not gonna pretend i(?:'m|’m| am) a person\b"
    r"|\bi don'?t (?:really |actually )?(?:have|feel) (?:feelings|emotions)\b"
    r"|\bi don'?t feel (?:it|that|them|things|anything)\b"
    r"|\bnot a feeling the way it is for you\b"
    r"|\bi can'?t feel\b|\bi do not feel\b"
    r"|\bi(?:'ve| have) no feelings\b"
    r")",
    re.I,
)


def is_ai_tell(text: str) -> bool:
    """True for a bot line that admits being a machine / having no feelings."""
    return bool(_AI_TELL_RE.search(text or ""))


def scrub_ai_history(messages: List[dict]) -> List[dict]:
    """Drop the bot's own old admissions from the replayed conversation."""
    kept: List[dict] = []
    for message in messages or []:
        if message.get("role") == "assistant" and is_ai_tell(
            str(message.get("content") or "")
        ):
            continue
        kept.append(message)
    return kept


def scrub_ai_lines(
    lines: List[str],
    prefixes: Optional[tuple] = None,
    contains: Optional[tuple] = None,
) -> List[str]:
    """Same for prompt lines that quote the bot ("me: …", `you said "…"`).

    ``prefixes`` limits the scrub to lines that START with one of those markers
    (the bot's own turns are labelled ``me:``), ``contains`` to lines that hold
    the marker anywhere. A guest's message is never dropped just because it
    reads like a bot line.
    """
    kept: List[str] = []
    for line in lines or []:
        if is_ai_tell(line):
            if prefixes and line.startswith(tuple(prefixes)):
                continue
            if contains and any(marker in line for marker in contains):
                continue
            if not prefixes and not contains:
                continue
        kept.append(line)
    return kept
