# Discord Selfbot — your personal AI chatbot that lives in Discord

A **selfbot**: it runs on your own Discord account and behaves like a friend who happens
to be online. It answers **only you** (and the people you allow), only when addressed, and
it can actually do things in Discord — read any server or DM, search, send, react, moderate,
play chess, listen in voice channels and talk back in a natural neural voice.

There is **no prefix and no slash command**. You just @mention it, reply to it, DM it, or
say its name in a voice channel.

---

## Quick start

1. **`token.txt`** — fill in your secrets (already has comments):

```ini
DISCORD_TOKEN=...            # your auto user token (not a bot token)
TOKENROUTER_API_KEY=...      # text/reasoning provider (OpenAI-compatible)
TOKENROUTER_BASE_URL=https://api.tokenrouter.com/v1
TOKENROUTER_MODEL=...
# optional — image understanding (separate provider)
NVIDIA_API_KEY=...
NVIDIA_BASE_URL=https://integrate.api.nvidia.com/v1
NVIDIA_VISION_MODEL=...
BOT_NAME=ace,ciino           # nicknames it answers to by voice
MASTER_ID=...                # your Discord user id
```

2. **Install** (order matters — read `requirements.txt` for the voice part):

```bash
pip install -r requirements.txt
# live voice channels only (installs WITHOUT deps, or it replaces discord.py-self):
pip install --no-deps discord-ext-voice-recv davey
```

3. **Run**

```bash
python3 main.py
```

`python3 check_api.py` tests the text provider without a Discord token.
`python3 tmp/run_all.py` runs every offline test suite (17 of them) and prints a summary.

---

## What it can do

**Talk** — normal chat in DMs, when @mentioned, or when your message replies to one of
its messages. In a group DM it needs a mention/reply. It reads the last ~15 channel
messages so it knows who said what, and it keeps per-channel history + a rolling digest.

**Remember** — per-channel memory that survives restarts, per-speaker attribution (never
mixes people up), cross-channel person memory ("what was I saying in DMs?"), durable facts
you tell it (`remember`, or it just notices: "my timezone is GMT+8", "call me Ash"), and
learned writing style per person.

**Read anywhere** — `list_servers`, `list_channels`, `read_channel`, `read_dms`, `search`
(one channel, a whole server, or everywhere), `list_members`, `serverinfo`. It can read any
server your account can see, even ones it has never been mentioned in.

**Act in Discord** — send, edit, delete, pin, react, purge, slowmode, create/rename/delete
channels, invites, threads, kick/ban/unban, roles, nickname, DM someone, create a server.

**Web** — keyless `search_web`, Wikipedia lookups, `read_url` (full page text via a reader).

**Images** — send a picture and it is understood by a vision model and described into the
conversation (text model never gets raw bytes).

**Voice notes** — send a voice message (or say `vm <text>`) and it is transcribed offline
with whisper.cpp; its replies can come back as real Discord voice messages (`vm reply
on|auto|off`).

**Live voice channels** — `join vc` to hop into your voice channel. It hears each speaker
(DAVE/E2EE-aware), cuts their speech into utterances, transcribes with whisper, and
answers — in the VC's text chat, out loud with a neural voice, or both (`vc reply
text|voice|both`). It only answers when it hears its name (or when you're the only human
there). `vc say <words>` speaks a test line. `leave vc` disconnects.

**Chess** — one real board per channel with Stockfish as the engine: make a move in chat
(SAN or UCI) and it plays back; paste a PGN and it takes over the position. `pgn`/`show
moves` shows the game, `elo 2400` sets its strength.

**Reminders** — "remind me in 20 minutes to check the oven", "tomorrow at 9", "friday at
7pm" — persistent across restarts (`reminders.json`).

**Profiles** — `view_profile` reads someone's About Me/bio, pronouns, banner, badges,
mutual servers (and remembers them); `set_profile`/`set_bio`/`set_status` change its own.

**GIFs** — `gif <query>` via Discord's own Tenor proxy, no API key.

**Multi-agent** — for genuinely complex requests it switches to planner → executor →
critic → composer instead of answering in one shot.

---

## Local commands (no model call)

| You say (master) | What happens |
|---|---|
| `reset` / `clear` / `forget` / `new chat` / `start over` | wipe that channel's memory |
| `status` / `debug` / `stats` / `health` / `ping` | local health report (works when the API is down) |
| `join vc` / `leave vc` / `vc status` | voice channel control |
| `vc reply text\|voice\|both` / `vc say <words>` | spoken-reply mode / test speech |
| `.gender female` / `.gender male` | switch the TTS voice + pronouns (Mommy/Daddy only) |
| `.psn <anything> [only to @who]` / `.psn stats` / `.psn reset` | personality (Mommy/Daddy; admin & below only for themselves) |
| `.psn tsundere` / `.psn yandere` / `.psn yandere_extreme` | speak in **Natsuki's** / **Yuri's** / **Monika's** voice (also `kuudere`→Yuri, `deredere`→Sayori, `.psn natsuki` …) |
| `vm <text>` / `vm reply on\|auto\|off` | send a voice message / voice-reply mode |
| `pgn` / `show moves` / `elo 2400` | chess board inspection / strength |
| `promote <user>` / `demote <user>` / `allow <user>` | permission tiers |

Everything else goes to the model, which answers with actions it wants to run
(`{"action": "read_channel", "channel": "general", ...}`) — you never write those.

---

## Permissions

- **master** (`MASTER_ID`) — everything.
- **admin** (promoted via chat) — destructive/social actions: ban, kick, purge, delete, roles.
- **guest** (`allow <user>`) — chat, send, GIFs, reactions, reads, search; destructive
  actions are refused.

Everyone else is ignored entirely (and never even profiled). Tiers live in `allowlist.json`.

---

## Tunables (env or `token.txt`)

| Variable | Default | Meaning |
|---|---|---|
| `LOG_LEVEL` | `INFO` | `DEBUG` turns on third-party chatter too |
| `BOT_NAME` | account name | comma-separated nicknames for voice name-matching |
| `MEMORY_MESSAGES` / `MEMORY_CHARS` | 80 / 16000 | per-channel history window |
| `VC_REPLY_MODE` | `both` | `text` / `voice` / `both` |
| `VC_TTS_VOICE_FEMALE` / `VC_TTS_VOICE_MALE` | `en-US-AvaMultilingualNeural` / `en-US-AndrewMultilingualNeural` | neural voice per gender (default gender: female) |
| `VC_TTS_GENDER` | `female` | initial gender; `.gender male` switches it (saved in `tts_settings.json`) |
| `VC_TTS_VOICE` | — | force one specific voice, overriding gender |
| `VC_TTS_HUMAN` | `1` | sentence pauses, jitter, natural pacing |
| `VC_WHISPER_MODEL` | `base` | whisper model for live VC |
| `VM_REPLY_MODE` | `auto` | voice-note replies: `on` / `auto` / `off` |
| `CHESS_ELO` | `3000` | Stockfish strength |
| `VC_DEBUG_DUMPS` | `12` | how many "whisper heard no words" clips to keep in `tmp/vc_dumps/` |
| `SITE_URL` | — | public site URL (e.g. `https://name.github.io/repo`); shown as the clickable link on the Discord status |
| `BOT_STATUS_TEXT` | `my master` | the words after "listening to / streaming" |
| `BOT_STATUS_TYPE` | `listening` | `playing` / `watching` / `listening` / `streaming`; the site link is set as a custom status line, not by switching to streaming |

`BOT_STYLE` appends your own description of how it should talk.

---

## Website + status (GitHub Pages)

Two folders, on purpose:

- `site/` — the private page. Its `status.json` is written by the bot every 10 s
  (`sitestatus.py`): names, channels, reminders and DM lines. Only for `localhost`.
- `site-public/` — the **public** page, built by `python3 sitebuild.py`. Same HTML/CSS/JS,
  but `status.json` goes through `sitestatus.public_snapshot()`: counts, the faces she
  wears and the status line only — **no names, no channels, no messages, no targets**
  (`tmp/test_public_site.py` asserts this). The bot also refreshes this file every 10 s
  (`sitestatus.write_public()`), so a local copy or the next push is never stale.

Publishing (pick one):

**A. The public folder as its own repo (recommended — the bot folder holds secrets)**
1. Create an empty public repo, e.g. `<user>/ciino-site`.
2. `python3 sitebuild.py` then push the contents of `site-public/` to it
   (`site-public/` already carries `.nojekyll`, a `README.md` and its Pages workflow).
3. **Settings → Pages → Source: GitHub Actions** (or *Deploy from a branch* → `main` / root).
4. In this project: `git remote add origin https://github.com/<user>/ciino-site.git`
   — the Pages URL is then derived automatically, or set `SITE_URL=https://<user>.github.io/ciino-site`
   in `token.txt`.

**B. This repo itself** — `.github/workflows/pages.yml` runs `sitebuild.py --offline` and
publishes **only** `site-public/`, so the private `site/status.json` never ships. `token.txt`
is gitignored, but review `git status` before the first push.

Then restart the bot: the activity stays `listening to my master`, and the site link goes into
the **custom status** as `Information at <url>` (Discord shows both: the activity under the name
and the status line above it). With no site at all there is no custom status, just the activity.

Notes:
- `SITE_URL` / the derived URL must be public: `localhost`, LAN IPs and non-http(s) values are refused.
- On Pages the status is a **snapshot of the last push**, never a live feed. The page says
  "public snapshot · taken …" and trusts `status.json`'s own `updated_at`, so an old snapshot
  cannot pretend the bot is live.
- The page polls every 10 s (same as the bot's write); on `localhost` that is a real live
  feed. Re-run `python3 sitebuild.py` (and push) to refresh the hosted snapshot.

---

## Files

| File | Purpose |
|---|---|
| `main.py` | client, trigger gating, prompt assembly, tool loop, local commands |
| `config.py` | settings loader (`token.txt`/env), persona prompt |
| `chatbot.py` | OpenAI-compatible client: retries, backoff, budget handling |
| `actions.py` | every action it can run, with permission levels |
| `allowlist.py` | who may be answered, at which tier (`allowlist.json`) |
| `memory.py` | per-channel history + digest + person notes (`memory.json`) |
| `facts.py` | durable per-person facts, auto-detected (`facts.json`) |
| `people.py` | learned writing style per person (`people.json`) |
| `profiles.py` | profile snapshots (`profiles.json`) |
| `reminders.py` | natural-language reminders (`reminders.json`) |
| `voicenote.py` | real Discord voice messages; `asr.py` whisper.cpp transcription |
| `voicechat.py` | live VC: listen, cut utterances, transcribe, speak |
| `tts.py` | neural/humanised text-to-speech (edge-tts → piper → espeak-ng) |
| `games.py` / `chess_engine.py` | chess board state + Stockfish |
| `agents.py` | planner/executor/critic for complex asks |
| `vision.py` | image → text notes |
| `websearch.py`, `gifs.py` | keyless web + Tenor GIFs |
| `sitestatus.py` | builds the website payload (`site/status.json`) + `public_snapshot()` for the public page |
| `sitebuild.py` | builds `site-public/` — the only folder meant to be published |
| `site/` | the private page (bot writes its live status.json here) · `site-public/` is the public copy |
| `utils/` | text helpers, vague-name resolution |
| `tmp/test_*.py` | offline test suites (`python3 tmp/run_all.py`) |
| `AGENTS.md` | engineering notes — architecture, pitfalls, how to verify changes |

Data files (`memory.json`, `facts.json`, `people.json`, `allowlist.json`,
`reminders.json`, `games.json`, `profiles.json`, `vc_settings.json`, `vm_settings.json`)
are written atomically and survive restarts.

---

## ⚠️ Warnings

- Selfbots violate Discord's Terms of Service; accounts have been banned for it. Use an
  account you can afford to lose, and don't spam.
- The token in `token.txt` is a full account credential — never commit or share it.
- The token account and the master must be **different** accounts, or it replies to itself.
