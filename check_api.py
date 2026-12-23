"""check_api.py — quick TokenRouter diagnostic.

Usage:  python check_api.py

Prints (never the key itself):
  • whether the base URL is reachable
  • which models the key can see
  • a real 1-message chat completion with the configured model
"""
from __future__ import annotations

import asyncio
import json
import sys

import aiohttp

from config import load_settings

OK, BAD, INFO = "✔", "✖", "•"


async def main() -> int:
    try:
        settings = load_settings(require_discord=False)
    except SystemExit as exc:
        print(exc)
        return 1

    base = settings.base_url.rstrip("/")
    headers = {"Authorization": f"Bearer {settings.api_key}", "Content-Type": "application/json"}
    print(f"{INFO} base_url = {base}")
    print(f"{INFO} model    = {settings.model}")

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
        # 1. model list
        try:
            async with session.get(f"{base}/models", headers=headers) as response:
                raw = await response.text()
                print(f"{INFO} GET /models → HTTP {response.status}")
                if response.status < 400:
                    try:
                        data = json.loads(raw)
                        ids = [m.get("id") for m in data.get("data", []) if isinstance(m, dict)]
                        print(f"{OK} {len(ids)} model(s) visible")
                        for model_id in ids[:25]:
                            print(f"    - {model_id}")
                        if settings.model not in ids:
                            print(f"{BAD} configured model '{settings.model}' is NOT in that list")
                    except json.JSONDecodeError:
                        print(f"{BAD} /models returned non-JSON: {raw[:200]}")
                else:
                    print(f"{BAD} {raw[:300]}")
        except aiohttp.ClientError as exc:
            print(f"{BAD} cannot reach {base} ({exc})")
            return 1

        # 2. real completion
        payload = {
            "model": settings.model,
            "messages": [
                {"role": "system", "content": "Reply with exactly: pong"},
                {"role": "user", "content": "ping"},
            ],
            "max_tokens": 300,
            "stream": False,
        }
        try:
            async with session.post(f"{base}/chat/completions", headers=headers, json=payload) as response:
                raw = await response.text()
                print(f"{INFO} POST /chat/completions → HTTP {response.status}")
                if response.status >= 400:
                    print(f"{BAD} {raw[:400]}")
                    return 1
                data = json.loads(raw)
                reply = (data.get("choices") or [{}])[0].get("message", {}).get("content")
                print(f"{OK} reply = {reply!r}")
                usage = data.get("usage") or {}
                if usage:
                    print(f"{INFO} tokens: {usage.get('prompt_tokens')} in / {usage.get('completion_tokens')} out")
        except aiohttp.ClientError as exc:
            print(f"{BAD} request failed ({exc})")
            return 1

    print(f"\n{OK} TokenRouter is working — the bot can chat once DISCORD_TOKEN is set.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
