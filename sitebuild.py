#!/usr/bin/env python3
"""Build the public website into site-public/ — the folder that is safe to publish.

    python3 sitebuild.py            # snapshot taken from site/status.json
    python3 sitebuild.py --offline  # no live snapshot (CI without the bot)

site/ is the private page: its status.json names people and channels and replays
DM lines. Nothing from it is copied wholesale — status.json here is built with
sitestatus.public_snapshot(), which keeps counts and faces and drops every name,
message, reminder and target.

site-public/ is a complete little GitHub Pages repo:
    index.html · styles.css · app.js · ambient.js · status.json
    .nojekyll · README.md · .github/workflows/pages.yml

Published by .github/workflows/pages.yml on every push that touches this file,
site/ or sitestatus.py (GitHub Pages → Source must be "GitHub Actions").
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import sitestatus  # noqa: E402

SITE_DIR = ROOT / "site"
PUBLIC_DIR = ROOT / "site-public"
ASSETS = ("index.html", "styles.css", "app.js", "ambient.js")

WORKFLOW = """name: Deploy site to GitHub Pages

on:
  push:
    branches: [main]
  workflow_dispatch:

permissions:
  contents: read
  pages: write
  id-token: write

concurrency:
  group: pages
  cancel-in-progress: true

jobs:
  deploy:
    runs-on: ubuntu-latest
    environment:
      name: github-pages
      url: ${{ steps.deployment.outputs.page_url }}
    steps:
      - uses: actions/checkout@v4
      - uses: actions/configure-pages@v5
      - uses: actions/upload-pages-artifact@v3
        with:
          path: .
      - id: deployment
        uses: actions/deploy-pages@v4
"""

README = """# ciino — the website

A little page about the Discord bot: what she does, how she sounds, and a
snapshot of what she has been up to.

## How it works

- `index.html` + `styles.css` + `app.js` — the page. No framework, no deps.
- `ambient.js` — the calming music, generated in the browser with WebAudio
  (no audio files to host).
- `status.json` — a **snapshot**, not a live feed. Counts, the faces she can
  wear and her current status line; no names, no messages.

## Updating the snapshot

The bot's own folder builds this: `python3 sitebuild.py` copies the page and
writes a freshly sanitised `status.json` into `site-public/`. Commit and push
that folder (or this repo, if this folder *is* the repo) and Pages redeploys.

## Publishing

Settings → Pages → Source: **GitHub Actions** (the workflow here does the rest),
or **Deploy from a branch** → `main` / `/ (root)` if you would rather skip
Actions altogether.
"""


def _live_payload(offline: bool) -> dict:
    """The bot's private status.json, if it is there — nobody but us reads it."""
    if offline:
        return {}
    try:
        text = sitestatus.STATUS_FILE.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        payload = json.loads(text)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _existing_snapshot(path: Path) -> dict:
    """A previously built snapshot, if it is one (it must mark itself public)."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) and payload.get("public") is True else {}


def build(out_dir: Path = PUBLIC_DIR, *, offline: bool = False) -> dict:
    """Copy the page into out_dir and write the sanitised status.json."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    for name in ASSETS:
        source = SITE_DIR / name
        if not source.is_file():
            raise SystemExit(f"missing site asset: {source}")
        shutil.copyfile(source, out_dir / name)

    live = _live_payload(offline)
    # CI builds with --offline and has no bot to read. Keeping the snapshot that
    # was committed next to the page beats blanking it — otherwise the published
    # site shows "waiting for a heartbeat" with every count at zero.
    snapshot = _existing_snapshot(out_dir / "status.json") if offline and not live else {}
    if not snapshot:
        snapshot = sitestatus.public_snapshot(live or sitestatus.build(None, online=False))
    (out_dir / "status.json").write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    (out_dir / "README.md").write_text(README, encoding="utf-8")
    workflow = out_dir / ".github" / "workflows" / "pages.yml"
    workflow.parent.mkdir(parents=True, exist_ok=True)
    workflow.write_text(WORKFLOW, encoding="utf-8")
    return snapshot


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the public website.")
    parser.add_argument("--offline", action="store_true", help="skip the live snapshot")
    parser.add_argument("--out", default=str(PUBLIC_DIR), help="output folder")
    args = parser.parse_args()

    snapshot = build(Path(args.out), offline=args.offline)
    stats = snapshot["stats"]
    print(
        f"built {args.out}: {len(snapshot['personalities'])} faces · "
        f"{stats['channels']} chats · {stats['facts']} facts · "
        f"{stats['reminders']} reminders · {stats['chess']} boards"
    )
    print("public snapshot only: no names, no channels, no messages, no targets")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
