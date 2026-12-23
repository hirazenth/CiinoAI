# ciino — the website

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
