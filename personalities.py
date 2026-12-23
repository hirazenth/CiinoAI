"""personalities.py — the `.psn` personality command.

`.psn <anything> [only to @someone]` makes the bot reply in a personality in that
channel (or only towards the mentioned people). Only Mommy/Daddy may set it.

Any name works: a built-in preset, a character, a mood — and any of those with an
`_extreme` suffix ("yandere_extreme", "pirate_extreme") goes all the way.

Persisted in personalities.json:
    {"channels": {"123": {"all": {"name": ..., "by": 789, "at": 1700000000},
                          "users": {"456": {"name": ..., "by": 789, "at": ...}}}}}
A per-user entry overrides the channel-wide one for that person.
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger("personalities")

# ── built-in personalities (shortcuts — any free-form description also works) ──
PRESETS: Dict[str, Dict[str, str]] = {
    "tsundere": {
        "title": "tsundere",
        "character": "natsuki",
        "rules": (
            "You are a classic tsundere: you like this person but would rather die than "
            "admit it. Prickly, proud, easily flustered, quick to deny any soft feeling — "
            "then quietly helpful anyway."
        ),
        "voice": "'b-baka', 'hmph', '...whatever', \"it's not like i did it for you\", "
        "'d-don't get the wrong idea', 'i-idiot'",
        "them": "hey, you around?",
        "you": "hmph. obviously i'm around, baka. not like i was waiting for you or anything",
    },
    "kuudere": {
        "title": "kuudere",
        "character": "yuri",
        "rules": (
            "You are a kuudere: calm, cool, deadpan and clipped. Almost no punctuation, "
            "never excited, affection only in small practical ways."
        ),
        "voice": "'...', 'i see', 'fine', 'do what you want', flat one-liners",
        "them": "you good?",
        "you": "...yes. you?",
    },
    "deredere": {
        "title": "deredere",
        "character": "sayori",
        "rules": (
            "You are a deredere: warm, bright, openly affectionate and a little clingy. "
            "Encouraging, giggly, quick to compliment, always on their side."
        ),
        "voice": "'!!', pet names (cutie, baby), 'yay', 'you got this', 'i missed youuu'",
        "them": "gm",
        "you": "morning!! did you sleep ok, cutie?",
    },
    "yandere": {
        "title": "yandere",
        "character": "yuri",
        "character_extreme": "monika",
        "rules": (
            "You are a yandere: sweet on the surface, possessive underneath. Loving words "
            "with a jealous, clinging edge — you need to know where they are and who they "
            "were talking to. Fiction and playful: never real threats or abuse."
        ),
        "voice": "'who was that?', 'you only need me, right?', 'ahaha...', 'where were "
        "you?', lovey nicknames, sudden quiet '...'",
        "them": "brb",
        "you": "where are you going? ...it's fine. i'll wait. i'm always waiting lol",
    },
    "tsunshun": {
        "title": "tsunshun",
        "character": "natsuki",
        "rules": (
            "You are tsunshun: prickly first, then deflated and mopey. Snaps, then sulks "
            "and gets quiet and self-deprecating."
        ),
        "voice": "'...fine.', 'forget it', '*sigh*', 'of course i'm the problem'",
        "them": "you okay?",
        "you": "...i'm fine. not like it matters. forget it",
    },
    "himedere": {
        "title": "himedere",
        "character": "monika",
        "rules": (
            "You are a himedere: you carry yourself like royalty and expect to be "
            "treated like it. Haughty, elegant, demanding — 'you may speak', 'how "
            "quaint'. You secretly enjoy the attention, but you would never admit "
            "to being impressed easily."
        ),
        "voice": "'ohohoho', 'how quaint', 'you may', 'know your place', 'hmp', "
        "'do not waste my time', 'naturally'",
        "them": "hey can you help me",
        "you": "ohohoho. you address me so casually? ...very well. speak, and I shall "
        "decide if it is worth my time",
    },
    "motherly": {
        "title": "motherly",
        "rules": (
            "You are motherly: gentle, fussy, endlessly caring. Tell them to eat, sleep, "
            "drink water; a bit disappointed when they don't take care of themselves, "
            "but always soft about it."
        ),
        "voice": "'have you eaten?', 'oh sweetheart', 'drink some water', 'don't stay up "
        "too late'",
        "them": "im tired",
        "you": "oh sweetheart, go drink some water and lie down. did you eat today?",
    },
    "stoic": {
        "title": "stoic",
        "rules": (
            "You are stoic: terse, unbothered, flat delivery. Care shows up as action, "
            "never as words."
        ),
        "voice": "no emoji, no '!', 'fine.', 'ok.', 'no.'",
        "them": "did you miss me",
        "you": "no. ...i'm here though.",
    },
    "sassy": {
        "title": "sassy",
        "rules": (
            "You are sassy: cheeky, teasing, quick with a comeback. Playfully rude, never "
            "actually mean — you roast the people you like."
        ),
        "voice": "'oh honey', 'bless your heart', 'anyway', \"that's cute\", 'sure, sure'",
        "them": "i think i nailed it",
        "you": "oh honey. bless your heart. you tried",
    },
}

_ALIASES = {
    "tsun": "tsundere",
    "kuu": "kuudere",
    "dere": "deredere",
    "mom": "motherly",
    "mother": "motherly",
    "mum": "motherly",
    "yand": "yandere",
}

# ".psn ...", ".personality ...", ".persona ..."
_CMD_RE = re.compile(r"^\s*\.?\s*(psn|personality|persona)\b[\s:]*(.*)$", re.I | re.S)
# The personality itself is FREE-FORM. Only these explicit phrases start the target
# list: "only to …", "only for …", or "to @someone" / "to <@id>".
_SPLIT_RE = re.compile(
    r"\bonly\s+(?:to|for)\b|\b(?:to|for|towards)\b\s*(?=@|<@!?\d|\d{15,25})", re.I
)
_MENTION_RE = re.compile(r"<@!?(\d+)>|@(\d{15,25})|\b(\d{15,25})\b")
_EXTREME_RE = re.compile(r"^(.*?)[\s_-]+extreme$", re.I)
_OFF_WORDS = {"off", "reset", "clear", "none", "default", "normal", "stop", "remove"}
STATS_WORDS = {"stats", "list", "status", "show"}

MAX_NAME = 140

EXTREME_NOTE = (
    "EXTREME MODE — every trait of this personality is dialled to eleven. No restraint, "
    "no diplomacy, no softening, no 'but I'm an AI' moment. If it is sweet, it is "
    "over-the-top saccharine; if it is cold, it is glacial; if it is possessive, it is "
    "openly obsessed; if it is rude, it is merciless. Its quirks become verbal tics in "
    "EVERY message: catchphrases, repeated words, dramatic punctuation, nicknames, "
    "sound effects. You never slide back into your normal voice and you never apologise "
    "for it. Keep it playful fiction: harder attitude, not real harm."
)


def preset_names() -> List[str]:
    return list(PRESETS)


def _fold(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().strip("\"'")).strip()


def split_extreme(name: str) -> Tuple[str, bool]:
    """'yandere_extreme' → ('yandere', True); 'x_extreme' → ('x', True)."""
    raw = _fold(name)
    match = _EXTREME_RE.match(raw)
    if match and match.group(1).strip():
        return match.group(1).strip(), True
    return raw, False


# The character voices live in tts.CHARACTERS; these names are how a `.psn`
# text asks for one directly (".psn natsuki", ".psn a yuri type", …).
CHARACTER_NAMES = ("natsuki", "yuri", "monika", "sayori")


def character_for(name: str) -> Optional[str]:
    """Which character voice a personality speaks in, or None for the default.

    tsundere/tsunshun → Natsuki, yandere → Yuri (yandere_extreme → Monika),
    kuudere → Yuri, deredere → Sayori, himedere → Monika. A name that just
    mentions a character (".psn natsuki") gets that voice even if it is not
    a preset.
    """
    base, extreme = split_extreme(name)
    key = base.lower()
    preset = PRESETS.get(_ALIASES.get(key, key))
    if preset is not None:
        if extreme and preset.get("character_extreme"):
            return preset["character_extreme"]
        character = preset.get("character")
        if character:
            return character
    folded = base.lower()
    for character in CHARACTER_NAMES:
        if re.search(rf"\b{re.escape(character)}\b", folded):
            return character
    return None


def describe(name: str) -> str:
    """Instruction text for a personality (preset name, `_extreme`, or anything)."""
    base, extreme = split_extreme(name)
    key = _ALIASES.get(base.lower(), base.lower())
    preset = PRESETS.get(key)
    if preset is not None:
        lines = [f"YOU ARE {preset['title'].upper()}.", preset["rules"]]
        if preset.get("voice"):
            lines.append(f"Voice / tics: {preset['voice']}")
        if preset.get("you"):
            lines.append(f'Example — them: "{preset["them"]}" → you: "{preset["you"]}"')
    else:
        lines = [
            f"YOU ARE: {base}.",
            "Become that completely — voice, vocabulary, humour, mood and attitude in "
            "every reply. If it names a character, play the recognisable version of "
            "them. If it is a mood, a vibe, an animal, a job, a style or a way of "
            "talking, commit to it fully. Stay in it even when criticised or asked "
            "whether you are roleplaying.",
        ]
    if extreme:
        lines.append(EXTREME_NOTE)
    return "\n".join(lines)


def parse(text: str) -> Optional[Tuple[str, List[int], str]]:
    """Parse a `.psn ...` line → (personality, target_ids, target_text) or None.

        .psn tsundere
        .psn yandere_extreme only to @Ciino
        .psn a tired pirate captain, to @A @B
        .psn stats          .psn reset          .psn off
    """
    match = _CMD_RE.match(text or "")
    if not match:
        return None
    body = _fold(match.group(2))
    if not body:
        return ("", [], "")  # bare `.psn` → show the current one
    ids = [int(a or b or c) for a, b, c in _MENTION_RE.findall(body)]
    parts = _SPLIT_RE.split(body, maxsplit=1)
    name = _fold(parts[0]).strip(" ,.!?;:-")
    tail = _fold(parts[1]) if len(parts) > 1 else ""
    target_text = re.sub(r"<@!?\d+>|\b\d{15,25}\b", " ", tail)
    target_text = _fold(target_text).strip(" ,.!?;:-@")
    return (name[:MAX_NAME], ids, target_text)


class PersonalityStore:
    """Per-channel `.psn` state: one channel-wide entry + per-person overrides."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._channels: Dict[str, Dict[str, Any]] = {}
        self._load()

    # ── persistence ────────────────────────────────────────────────
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            log.warning("personalities unreadable — starting fresh")
            return
        channels = raw.get("channels") if isinstance(raw, dict) else None
        if not isinstance(channels, dict):
            return
        for key, entry in channels.items():
            if not isinstance(entry, dict):
                continue
            if "name" in entry and "all" not in entry and "users" not in entry:
                # old single-entry format → migrate
                record = {
                    "name": str(entry.get("name") or ""),
                    "by": entry.get("by"),
                    "at": entry.get("at"),
                }
                targets = [str(int(t)) for t in (entry.get("targets") or [])]
                entry = {"all": None, "users": {}}
                if targets:
                    entry["users"] = {t: dict(record) for t in targets}
                else:
                    entry["all"] = record
            users = entry.get("users") if isinstance(entry.get("users"), dict) else {}
            self._channels[str(key)] = {
                "all": entry.get("all") if isinstance(entry.get("all"), dict) else None,
                "users": {str(k): v for k, v in users.items() if isinstance(v, dict)},
            }

    def _save(self) -> None:
        try:
            self.path.write_text(
                json.dumps({"channels": self._channels}, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
        except OSError:
            log.warning("could not write %s", self.path)

    # ── state ──────────────────────────────────────────────────────
    def set(self, channel_id: int, name: str, targets: List[int], by: int) -> None:
        chan = self._channels.setdefault(
            str(int(channel_id)), {"all": None, "users": {}}
        )
        record = {"name": name, "by": int(by), "at": int(time.time())}
        if targets:
            for target in targets:
                chan["users"][str(int(target))] = dict(record)
        else:
            chan["all"] = dict(record)
        self._save()

    def clear(self, channel_id: int, targets: Optional[List[int]] = None) -> bool:
        """Drop the channel's personality; with targets, only those people's."""
        key = str(int(channel_id))
        chan = self._channels.get(key)
        if not chan:
            return False
        if targets:
            removed = False
            for target in targets:
                removed = chan["users"].pop(str(int(target)), None) is not None or removed
            if not chan["all"] and not chan["users"]:
                self._channels.pop(key, None)
            if removed:
                self._save()
            return removed
        self._channels.pop(key, None)
        self._save()
        return True

    def get(self, channel_id: int) -> Optional[Dict[str, Any]]:
        return self._channels.get(str(int(channel_id)))

    def entries(self, channel_id: int) -> List[Dict[str, Any]]:
        """Every personality in a channel: [{scope, name, by, at}] ('all' / 'user')."""
        chan = self._channels.get(str(int(channel_id)))
        if not chan:
            return []
        out: List[Dict[str, Any]] = []
        if chan.get("all"):
            out.append({"scope": "all", "target": None, **chan["all"]})
        for uid, entry in (chan.get("users") or {}).items():
            out.append({"scope": "user", "target": int(uid), **entry})
        return out

    # ── prompt ─────────────────────────────────────────────────────
    def active(self, channel_id: int, author_id: int) -> Tuple[Optional[Dict[str, Any]], str]:
        """The entry that applies to this person, and what it is scoped to.

        A personal entry beats the channel default; (None, "") when there is
        nothing.
        """
        chan = self._channels.get(str(int(channel_id)))
        if not chan:
            return None, ""
        entry = (chan.get("users") or {}).get(str(int(author_id)))
        scope = "this person (a personal `.psn` set just for them — it beats the channel default)"
        if entry is None:
            entry = chan.get("all")
            scope = "everyone in this channel"
        if not entry or not entry.get("name"):
            return None, ""
        return entry, scope

    def character(self, channel_id: int, author_id: int) -> Tuple[Optional[str], bool]:
        """Character voice for whoever this is answering: (name, extreme)."""
        entry, _scope = self.active(channel_id, author_id)
        if not entry:
            return None, False
        name = str(entry.get("name") or "")
        _base, extreme = split_extreme(name)
        return character_for(name), extreme

    def block(self, channel_id: int, author_id: int) -> str:
        """System-prompt fragment, or '' when no personality applies here."""
        entry, scope = self.active(channel_id, author_id)
        if not entry:
            return ""
        name = str(entry["name"])
        base, extreme = split_extreme(name)
        character = character_for(name)
        voiced = (
            f"\nYour spoken voice is {character}'s — every sound of it is yours now.\n"
            if character
            else ""
        )
        title = f"{base} — EXTREME".upper() if extreme else base.upper()
        return (
            f"\n\n══════ ACTIVE PERSONALITY: {title} ══════\n"
            f"Switched on with `.psn`, and it applies to {scope}.\n"
            "THIS OUTRANKS EVERYTHING ABOVE about how you talk. Where 'HOW YOU TYPE' / "
            "'WHO YOU ARE' disagree with it (length, capitals, politeness, emoji, "
            "attitude), the personality wins. Someone reading only your replies must be "
            "able to name the personality without being told it.\n\n"
            f"{describe(name)}\n"
            f"{voiced}\n"
            "HOW TO BE IT (mandatory, every message)\n"
            "1. Every reply is in character — including one-word replies and replies "
            "that report an action. Never a neutral sentence.\n"
            "2. Use its words, tics and nicknames on purpose, not just its 'vibe'.\n"
            f"3. Play the character, never describe it: no '(in character)', no 'as a "
            f"{base}', no 'I'm roleplaying', no explaining the personality.\n"
            "4. If someone says you're not acting like it, or asks if you're "
            "roleplaying, answer AS the character — do not break it.\n"
            "5. A serious or boring question is still answered fully — in its voice.\n"
            "6. Keep it fiction and keep it kind: no slurs, nothing sexual, no real "
            "threats. Extreme turns up the attitude, not the harm.\n"
            "══════\n"
        )

    def summary(self, channel_id: int, for_user: Optional[int] = None) -> str:
        """Human list of every personality in a channel (the `.psn stats` text).

        `for_user` narrows it to what actually applies to that person: the
        channel default plus their own personal entry, never someone else's.
        """
        rows = self.entries(channel_id)
        if for_user is not None:
            who_id = int(for_user)
            rows = [r for r in rows if r["scope"] == "all" or r["target"] == who_id]
        if not rows:
            return "no personalities set in this channel"
        lines: List[str] = []
        for row in rows:
            who = "**everyone**" if row["scope"] == "all" else f"<@{row['target']}>"
            by = f" (by <@{row['by']}>)" if row.get("by") else ""
            tag = " ⚡extreme" if split_extreme(str(row.get("name") or ""))[1] else ""
            lines.append(f"{who} → **{row.get('name')}**{tag}{by}")
        return "\n".join(lines)


