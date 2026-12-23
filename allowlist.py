"""allowlist.py — who the bot answers, and what each person may do.

Tiers
  daddy (internal "master") — the owner (`MASTER_ID`). Never stored here; full control.
  mommy — above admin, below daddy. Added by daddy. Can use admin actions plus the
          `.psn` personality command.
  admin — added by daddy. May use moderation actions (purge, delete, kick, ban, pin,
          slowmode, roles, nicknames, invites, channel creation).
  guest — added by daddy. Chat plus safe actions only (send, ping, dm, react, gif,
          typing, and all read/info actions).

Only daddy can add, remove or re-tier anyone; that check lives in actions.py so the
model can never widen its own audience. Persisted in allowlist.json.

Stored shape (v2):
    {"123456789": {"name": "Ace", "tier": "admin"}}
Older files holding ``{"123456789": "Ace"}`` are read as guests.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Dict, List, Optional

log = logging.getLogger("allowlist")

TIER_MASTER = "master"  # "Daddy" — the owner
TIER_MOMMY = "mommy"
TIER_ADMIN = "admin"
TIER_GUEST = "guest"

ASSIGNABLE_TIERS = (TIER_MOMMY, TIER_ADMIN, TIER_GUEST)

# How a tier is called out loud / in the prompt.
TIER_LABELS = {
    TIER_MASTER: "Daddy",
    TIER_MOMMY: "Mommy",
    TIER_ADMIN: "Admin",
    TIER_GUEST: "Guest",
}


def tier_label(tier: Optional[str]) -> str:
    return TIER_LABELS.get(str(tier or "").lower(), "Guest")


class AllowList:
    def __init__(self, path: Path, owner_id: int) -> None:
        self.path = Path(path)
        self.owner_id = int(owner_id)
        self._entries: Dict[str, Dict[str, str]] = {}
        self.load()

    # ── persistence ──────────────────────────────────────────────────
    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            log.warning("allowlist unreadable — starting fresh")
            return
        if not isinstance(raw, dict):
            return
        entries: Dict[str, Dict[str, str]] = {}
        for key, value in raw.items():
            key = str(key)
            if not key.isdigit():
                continue
            if isinstance(value, dict):
                name = str(value.get("name") or "")
                tier = str(value.get("tier") or TIER_GUEST).lower()
            else:  # v1: {"id": "name"}
                name = str(value or "")
                tier = TIER_GUEST
            if tier not in ASSIGNABLE_TIERS:
                tier = TIER_GUEST
            entries[key] = {"name": name, "tier": tier}
        self._entries = entries

    def save(self) -> None:
        try:
            self.path.write_text(
                json.dumps(self._entries, ensure_ascii=False, indent=0),
                encoding="utf-8",
            )
        except OSError:
            log.warning("could not write allowlist %s", self.path)

    # ── queries ──────────────────────────────────────────────────────
    def contains(self, user_id: int) -> bool:
        return str(int(user_id)) in self._entries

    def ids(self) -> List[int]:
        return [int(key) for key in self._entries]

    def entries(self) -> Dict[int, Dict[str, str]]:
        return {int(k): dict(v) for k, v in self._entries.items()}

    def tier_of(self, user_id: int) -> Optional[str]:
        """master / admin / guest, or None when this person is not allowed."""
        if int(user_id) == self.owner_id:
            return TIER_MASTER
        entry = self._entries.get(str(int(user_id)))
        if entry is None:
            return None
        return entry.get("tier", TIER_GUEST)

    def name_of(self, user_id: int) -> str:
        entry = self._entries.get(str(int(user_id)))
        return entry.get("name", "") if entry else ""

    def admins(self) -> List[int]:
        return [
            int(key)
            for key, entry in self._entries.items()
            if entry.get("tier") == TIER_ADMIN
        ]

    def mommies(self) -> List[int]:
        return [
            int(key)
            for key, entry in self._entries.items()
            if entry.get("tier") == TIER_MOMMY
        ]

    # ── mutations (master only — enforced by the caller) ─────────────
    def add(self, user_id: int, name: str = "", tier: str = TIER_GUEST) -> bool:
        """Add someone, or update their tier. True when newly added."""
        if int(user_id) == self.owner_id:
            return False
        tier = tier.lower()
        if tier not in ASSIGNABLE_TIERS:
            tier = TIER_GUEST
        key = str(int(user_id))
        existed = key in self._entries
        self._entries[key] = {"name": name or self.name_of(user_id), "tier": tier}
        self.save()
        return not existed

    def set_tier(self, user_id: int, tier: str) -> bool:
        """Change an existing entry's tier. False when they are not listed."""
        tier = tier.lower()
        if tier not in ASSIGNABLE_TIERS:
            return False
        key = str(int(user_id))
        entry = self._entries.get(key)
        if entry is None:
            return False
        entry["tier"] = tier
        self.save()
        return True

    def remove(self, user_id: int) -> bool:
        removed = self._entries.pop(str(int(user_id)), None) is not None
        if removed:
            self.save()
        return removed
