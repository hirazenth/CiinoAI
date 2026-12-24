# Project notes

## What this is
Discord **selfbot** (user token, `discord.py-self`) that acts as a private chatbot for its
master, with the ability to act inside Discord (ping, read, search, DM). No command prefix.

## Run
```bash
pip install -r requirements.txt
python3 main.py
```
`python3 check_api.py` validates the TokenRouter key/model without needing a Discord token.

## Providers — text and vision are separate
**Text/reasoning:** `TOKENROUTER_API_KEY` / `TOKENROUTER_MODEL` in `token.txt`, base URL
`https://api.tokenrouter.com/v1`. Current model: `deepseek/deepseek-v4.1-flash-1017-free`.

**Vision (images):** NVIDIA `NVIDIA_API_KEY` / `NVIDIA_VISION_MODEL` / `NVIDIA_BASE_URL`,
currently `nvidia/nemotron-3.5-super-vl-120b-a12b`. An `NVIDIA_API_KEY` no longer switches the
*text* model — it only enables image understanding, so both can be set at once.
- NVIDIA base URL is `https://integrate.api.nvidia.com/v1` — plain `api.nvidia.com` fails with
  an SSL hostname mismatch.
- NVIDIA model ids **must** keep the `nvidia/` prefix, else `404 page not found`.
- Nemotron is a *thinking* model: with thinking on it spends the whole budget on
  `reasoning_content` and returns `content: null`. `chatbot.py` disables thinking where the
  provider allows it and drops the flag if the API rejects it with 400; an empty `content`
  with only reasoning is re-requested instead of being posted as an answer.

### Vision (`vision.py`)
Incoming images → download → ffmpeg downscale (max edge 1568, ≤8 MB) → one VL call →
**text notes** injected into the text model's system prompt. The text model never receives raw
image bytes. Image-only messages bypass the mention gate (`_has_images`), and the vision
client lives in `main.ChatSelfBot.vision` with its own `ChatClient(..., vision=True)`.

### Multi-agent (`agents.py`)
For complex asks only (`_task_is_complex`): planner → executor steps (the real tool loop) →
critic on useless results → composer writes the single user-facing reply. Simple chat stays
on the single tool loop; any agent failure falls back to it.


Background launch (used in the sandbox, log to `bot.log`):
```bash
setsid nohup python3 -u main.py > bot.log 2>&1 < /dev/null &
```
**Never use `pkill -f "python3 -u main.py"`** — the pattern matches the wrapping shell command
itself and kills the caller. Kill by pid instead.

## Layout
- `main.py` — client, trigger gating, tool loop, memory/persona wiring
- `actions.py` — executes what the model asks for; each action has a permission level in
  `ACTION_LEVEL` (`LEVEL_GUEST` 0 / `LEVEL_ADMIN` 1 / `LEVEL_MOMMY` 2 / `LEVEL_MASTER` 3)
- `allowlist.py` — who may be answered and at which tier (`allowlist.json`). Tiers:
  **Daddy** (internal `master`, `MASTER_ID`, level 3) > **Mommy** (level 2, set with
  `make @x mommy`) > **admin** (level 1) > **guest** (level 0). Only Daddy changes tiers.
- `personalities.py` — the `.psn <anything> [only to @who]` (also `.personality`/`.persona`)
  command. Personality is **free-form** (any name or description; `PRESETS` are shortcuts,
  and any name takes `_extreme`: `yandere_extreme`, `x_extreme`). Stored per channel in
  `personalities.json` as `{"all": …, "users": {id: …}}`; a **per-user entry beats the
  channel default** (`.psn tsundere` + `.psn himedere to @x` = himedere only with x).
  Mommy/Daddy: channel-wide, named people, `stats`, `reset`/`off`. Admin & below: only a
  personal one for themselves (anything else is refused); stats/reset are Mommy/Daddy-only.
  `PersonalityStore.block()` → `main._personality_block`, placed **last** in the prompt.
  **Character voices** (`tts.CHARACTERS`, DDLC cast): tsundere/tsunshun → **Natsuki**,
  yandere → **Yuri** (`yandere_extreme` → **Monika**), kuudere → Yuri, deredere → Sayori,
  himedere → Monika; a name that simply says a character (`.psn natsuki`) gets that voice
  too. Chain: `personalities.character_for(name)` → `PersonalityStore.character(ch, user)`
  → `main._voice_for()` → `voicechat.speak(**v)` / `voicenote.send(**v)` /
  `tts.synthesize(character=…, extreme=…)`. No character → the `.gender` voice.
- `memory.py` — per-channel history + digest with **per-speaker attribution** (`memory.json`,
  schema 3). Every user turn stores `author_id` + `author_name`; history lines render as
  `Name <id>: text` and digests as `Name <id>: ...` / `me: ...`. Never key speaker identity
  off a bare `role == "user"` — that made every speaker "master" and mixed people up.
  Window is 80 messages / 16000 chars; the digest keeps 40 lines.
  - `digest()` = stored digest lines **plus** turns that exist but do not fit the character
    budget (`_split()`); before this, long-message channels silently lost old turns.
  - **Person memory:** `remember_exchange()` keeps one line per chat (`in #x in Server: they
    said "…", you said "…"`) for the last 10 chats per person; `person_block()` is injected
    into that speaker's context, *excluding* the current channel. This is what stops the bot
    "forgetting" when the conversation moves DM ↔ server.
  - `clear(channel_id)` also drops the person notes taken in that channel.
- `people.py` — everyone who ever talked to the bot: style, humour, quirks (`people.json`)
- `websearch.py` — keyless web access: Bing HTML, Wikipedia REST, DuckDuckGo, Jina reader
- `gifs.py` — GIF search via Discord's own `/tenor` proxy (no key; Tenor's public API is dead)
- `chatbot.py` — provider client (TokenRouter text / NVIDIA vision, thinking disabled)
- `vision.py` — image → VL notes; `agents.py` — planner/executor/critic/composer
- `utils/resolve.py` — vague name → real user
- `asr.py` — offline voice notes: ffmpeg → 16 kHz WAV → whisper.cpp, plus name matching
- `reminders.py` — natural-language time parsing + persistent reminders (`reminders.json`)
- `facts.py` — durable per-person notes, injected into the prompt (`facts.json`);
  `auto_remember()` picks them up from ordinary chat without being asked
- `profiles.py` — Discord profile snapshots (About-Me bio, pronouns, banner, badges, mutual
  servers) turned into JSON-safe dicts + `ProfileStore` (`profiles.json`); no Discord calls
- `games.py` — chess: one real board per channel (`games.json`), legal-move parsing,
  a real engine (alpha-beta + quiescence, iterative deepening, Elo levels), full **PGN**
  memory, and the position/PGN block injected into the prompt
- `voicenote.py` — real Discord voice messages (OGG/Opus + `flags=8192` + waveform +
  duration_secs via a hand-built multipart payload); `vm <text>` command / `voice_note` action
- `voicechat.py` — live voice channels: join a VC, receive + DAVE-decrypt audio, cut each
  speaker's speech into utterances, whisper → reply in the VC's text chat or out loud
- `tts.py` — offline text-to-speech (`espeak-ng`) for spoken VC replies + text sanitising
- `config.py` — settings from `token.txt`/env

## API client behaviour (`chatbot.py`)
- `chat()` requests an answer; `_request()` wraps up to `retries` (default 3) HTTP attempts
  with exponential backoff. `_post()` classifies failures: 429/5xx/timeout/dropped
  connection/empty-200 are **retryable** (`_Retryable`, honouring `Retry-After`), while
  4xx/invalid-JSON are reported immediately as `TokenRouterError` so a bad key is not
  retried three times.
- A reply with `finish_reason == "length"` is fetched again once with a doubled budget
  (capped at `_MAX_BUDGET` = 2048) instead of posting a sentence cut mid-word.
- Token usage is logged per call (`tokens: N in / M out`) — the quickest way to spot a
  runaway prompt.

## Reminders (`reminders.py`)
"remind me in 20 minutes to check the oven" is ordinary chat — there are no slash commands.
`parse_when()` understands `in 10 minutes` / `in 1h30m` / `at 18:30` / `at 9pm` /
`tomorrow at 9` / `friday at 7pm`, and `split_when()` separates the time from the body when
the whole sentence arrives in one argument.
- A duration **anywhere** in the sentence wins over a clock reading: "check the oven in 10
  minutes" must be now+10m, not 10:00 tomorrow. This was a real bug (the clock fallback won).
- `ReminderStore` persists to `reminders.json` (atomic write, `next_id` preserved so ids are
  never reused after a restart). `pop_due()` removes and returns only what is genuinely due.
- `_reminder_loop()` in `main.py` polls every `REMINDER_TICK` (15 s), re-fetches the channel if
  it is not cached, and pings the author with the text.
- Times are the **host's local time** (`datetime.fromtimestamp`); there is no per-user timezone
  yet, so a GMT+8 user's "at 9pm" means the server's 9pm.

## Remembered facts (`facts.py`)
`remember` / `recall` / `forget_fact` store lasting facts ("my timezone is GMT+8",
"call me Ash") — distinct from `people.py`, which learns *how* someone writes.
- **Auto-remember (`detect_facts` + `FactStore.auto_remember`):** every addressed message (and
  every voice utterance) is scanned with regexes, no API call — "my timezone is X",
  "call me X" (not "call me when…"), "my name is X", "i'm 17 years old", "my birthday is X",
  "i live in / i'm from X", "i work as / i study / i go to X", "i have two cats",
  "i main X", "i play X", "i'm learning X", "i speak X", "my favourite X is Y",
  "i love/hate/prefer X", and anything after "remember that / keep in mind / for the record".
  Questions, second-person ("i love you"), third-person ("she lives in…") and >240-char
  sentences are rejected. Capped at `AUTO_MAX_PER_TURN` (3) per message.
- `main.ChatSelfBot._auto_remember()` runs **before** `extra_system` is built, so a fact is
  known from the very turn it is said; the bot's own messages are skipped.
- Facts carry `source: "ask" | "auto"`; when a person is over the cap the **auto** notes are
  dropped first, and an explicit `remember` upgrades an auto note to `ask`. `recall` marks auto
  notes "(picked up on its own)". Auto dedupe uses `_signature()`/`_overlap()` (word sets,
  ≥ 0.8) so "hey my timezone is GMT+8 lol" and "my timezone is GMT+8" stay one note.
- `FactStore.block()` is injected into `extra_system` per speaker, headed
  `WHAT I ALREADY KNOW ABOUT <NAME>`, so the bot stops re-asking; one person's facts are
  never shown to another.
- Near-duplicates are merged via normalised text + `difflib` similarity ≥ 0.88 instead of
  piling up; each person is capped at `PER_USER_LIMIT` (40).
- Guests may read/clear only their own notes; master can pass `target`.

## Chess (`games.py`)
The text model is fluent about chess and terrible at *keeping* a position, so the board
lives in code, not in the prompt.
- One `ChessGame` per channel in `games.json` (`fen`, `started`, last 40 `moves`).
- `looks_like_chess()` starts a game; every incoming message is scanned for a legal SAN/UCI
  move and applied. The bot's own reply is parsed the same way after sending, so the board
  follows the real conversation instead of being re-invented each turn.
- The prompt receives an ASCII board, side to move, legal moves and an engine suggestion;
  a filtered-empty reply falls back to that legal move (`_chess_fallback`).

## Live voice channels (`voicechat.py`)
"join vc" / "leave vc" / "vc status" are matched deterministically in
`_maybe_run_vc_command()` (master only) and also exist as `join_vc` / `leave_vc` actions.
The target channel is the speaker's own VC, else the busiest connectable one.
- **Dependency trap:** `discord-ext-voice-recv` depends on `discord.py`, which installs the same
  `discord` package and *replaces* `discord.py-self` — the selfbot then breaks (`self_bot` gone).
  Install `discord.py-self` + `pynacl` first, then
  `pip install --break-system-packages --no-deps discord-ext-voice-recv davey`.
- **DAVE (E2EE):** modern channels negotiate `dave_protocol_version=1`; frames are wrapped by
  the MLS session, so voice_recv's Opus decode dies with `OpusError: corrupted stream` and that
  kills the packet thread (listening stops for good). `voicechat._install_voice_patches()`
  patches `PacketRouter.feed_rtp` to decrypt with `davey` (`session.decrypt(user_id,
  davey.MediaType.audio, data)`) and `PacketDecoder._decode_packet` so a bad frame is dropped.
- Audio path: `UtteranceSink` buffers PCM per speaker (48 kHz stereo s16le), cuts on
  `VC_PAUSE_SECONDS` (0.9 s) quiet or `VC_MAX_SECONDS` (15 s), then WAV → `asr.transcribe`.
  Every frame's RMS + byte offset is kept, and `_speech_span()` only lets a clip through
  when it has a stretch of **speech-like** frames (within 12 dB of its own peak, at least
  `VC_MIN_SPEECH_SECONDS` 0.25 s): one click in 15 s of room noise used to reach whisper
  and come back `[BLANK_AUDIO]` ("heard 15.0s of audio but no words"). The clip is also
  trimmed to the speech span ± `VC_SPEECH_PAD_SECONDS` (0.25 s). Quiet-but-real speech is
  still kept (the gate never drops below `VC_RMS_FLOOR/2`).
- When whisper still returns nothing, the stats are logged and the clip is written to
  `tmp/vc_dumps/` (bounded to `VC_DEBUG_DUMPS` 12 files, `0` disables) so the audio can be
  listened to instead of guessed about.
- **Silent-listening bug (fixed):** a self-bot has no member cache, so voice_recv calls
  `sink.write(None, data)` and the old `if user is None: return` threw every frame away —
  RTCP/decoder logs looked healthy while the bot heard nothing. The sink now keys clips by
  **SSRC** (`_id_for_ssrc()`, negative uid when unknown) and `VoiceSession._resolve_member()`
  looks the speaker up at delivery (`guild.get_member` → `client.get_user` →
  `fetch_member` → `_UnknownMember`). Don't reintroduce a `user is None` early return.
- **Name-gate bug (fixed, two parts):** (1) "ciino" came back from whisper as *"see you now"*
  and the gate never fired. Clips are now transcribed with whisper's `--prompt`, built by
  `voicechat.name_prompt(bot_names)` → `"Hey Ace. Hey Ciino. …"` (takes it from 1/4 to 4/4 on
  real TTS speech). (2) In a channel with just the bot + one person, *everything* counts as
  addressed (`main._vc_is_solo`), so a mangled name can't mute the bot.
- Live VC uses the **base** whisper model with 4 threads (`VC_WHISPER_MODEL`,
  `VC_WHISPER_THREADS`) and transcribes up to `VC_WORKERS` (2) clips in parallel. `tiny` was
  faster but misheard the bot's own name (`tmp/probe_asr.py` shows the difference).
- Diagnostics: `_flush_loop` logs a heartbeat every 10 s while audio arrives
  (`vc: Xs of audio in (N frames, K clips kept, M dropped)`), and `_deliver_task` logs when
  whisper heard audio but produced no words — "nothing heard" vs "nothing said" vs "no words
  recognised" is now distinguishable in `bot.log` (`🎧 [channel] speaker: text`).
- Replies are gated like voice notes: the transcript must name the bot (or the room is solo).
  Speech from unlisted people is not answered but is kept in a 12-line rolling buffer injected
  as VC context, so the bot knows what the room was just talking about.
- A spoken line reuses the normal pipeline via `main.VoiceMessage`, a tiny stand-in for
  `discord.Message` (a `VoiceChannel` is messageable, so replies land in its text chat).
- `on_voice_state_update` drops the session if the account is disconnected and flushes the
  buffer of anyone who leaves the channel.

### Chess (`games.py` + `chess_engine.py`)
- **Stockfish does the thinking.** `bin/stockfish` was compiled from source (Stockfish 19,
  `make build ARCH=armv8` in `/tmp/sfsrc`) because the official Linux arm64 release is glibc
  and this sandbox is musl. `chess_engine.py` drives one long-lived UCI process (Threads 4,
  Hash 128, MultiPV 3, per-position cache + watchdog); fallback to the built-in search only
  when the binary is missing (`STOCKFISH_PATH` overrides the path, `CHESS_TIME` the ms/move).
- Strength: `UCI_LimitStrength` + `UCI_Elo` (floor 1320; below that Skill Level), default
  3000 Elo (`CHESS_ELO`). `elo 2400` / `2600 elo` / `play at 1500` sets it per channel.
- **Sides are tracked, not hardcoded**: `ChessGame.bot_color` (in `games.json`). Set from an
  explicit statement ("you're white", "I play black", "you go first" → `stated_bot_colour`),
  from a pasted PGN's headers (`colour_from_headers`: bot-ish name or the user's own name),
  otherwise Black by default. Only the side to move can move: the human's move is applied only
  on their turn, the engine plays only for `game.bot_to_move()`; if the bot has White it opens
  by itself (`_maybe_run_chess_command` for statements, `_sync_chess_out` otherwise).
- `prompt_block()` injects the ASCII board, FEN, **the full PGN**, legal moves, who plays
  which colour, whose turn it is and the Stockfish eval/top lines.
- **The engine owns the move.** `_sync_chess_out` advances the board with `best_move()` at the
  channel Elo and rewrites the text: if the model named a different legal SAN, that sentence
  is dropped and the real move appended. Prose like "knight to h6" never becomes a move.
- Pasting a **PGN** in chat replaces the board (`ChessGame.from_pgn`); `pgn` / `show moves`
  and "what colour are you" are answered from the board, no model call.

### Real voice messages (`voicenote.py`)
- Discord voice message = normal attachment with `flags = 8192`, attachment named
  `voice-message.ogg` (Ogg/Opus via ffmpeg `libopus`), `duration_secs` and a base64
  `waveform` (~200 peak bytes). The library has no helper, so `voicenote.send()` builds the
  `MultipartParameters` (payload_json + files[0]) and posts it via `http.send_message`.
- Trigger: `vm <text>` / `voice message <text>` (local command, no model) or the
  `voice_note {text}` action. Verified live: `msg.flags.voice is True`.
- **Voice reply mode** — normal replies are sent as voice messages, not just `vm`:
  `vm reply on|auto|off` (also `vm mode on`, `vm on`), `vm reply` shows it. Persisted in
  `vm_settings.json` (`VM_SETTINGS_FILE`), default `VM_REPLY_MODE=auto`.
  `auto` = voice reply when the incoming message was a voice message or the text asked for
  one (`voicenote._ASKED_FOR_VOICE_RE`); `on` = every reply; `off` = text only.
  `main._deliver_reply()` is the single delivery point: voice message when the mode says so
  and `voicenote.available()`, else `_safe_reply()`; any voice failure falls back to text.
  When a voice reply is expected `_handle` adds a system note telling the model to write
  short spoken sentences (no markdown/links/code/emoji). Mode commands are matched BEFORE
  `_VM_RE`, otherwise "vm reply on" would be read as `vm <text>`.

### Spoken replies (`tts.py`) + reply mode
- **Reply mode** is `text` / `voice` / `both` and the **owner** switches it:
  `vc reply text|voice|both` (short: `vc text|voice|both`), `vc reply` shows it;
  `vc say <words>` speaks a test line immediately. Also `speak` / `vc_mode` actions
  (master level) so the model can do the same. Persisted in `vc_settings.json`
  (`VC_SETTINGS_FILE`), default `VC_REPLY_MODE=both`. In `text` mode nothing is played;
  in `voice` mode the reply is only spoken and no chat message is sent.
- **TTS engine chain** (`VC_TTS_ENGINE=auto`): **edge-tts** (neural, needs network,
  `pip install edge-tts`) → piper binary (piper-tts does NOT build on Alpine/musl) →
  **espeak-ng** (`apk add espeak-ng`, offline fallback). `synthesize()` falls through to the
  next engine whenever one fails, so speech is never silent; `tts.suffix_of()` sniffs MP3/WAV
  for the temp file. Tunables: `VC_TTS_VOICE` (forces one voice, overrides gender),
  `VC_TTS_RATE=+5%`, `VC_TTS_PITCH=+0Hz`, `VC_TTS_SPEED=160`, `VC_TTS_VOLUME`,
  `VC_TTS_MAX_CHARS=420`.
- **Gender** (`tts.gender()`, default `female`): `.gender male|female` (Mommy/Daddy only,
  aliases f/girl/she… m/boy/he…) switches the voice AND the pronouns; persisted in
  `tts_settings.json` (`TTS_SETTINGS_FILE`). Female → `en-US-AvaMultilingualNeural`
  (`VC_TTS_VOICE_FEMALE`), male → `en-US-AndrewMultilingualNeural` (`VC_TTS_VOICE_MALE`);
  espeak fallback uses `+f3` / `+m3`. `tts.gender_note()` is appended to the context line.
- **Character voices** (`tts.CHARACTERS`, closest neural voices to the DDLC cast):
  natsuki = `en-US-EmmaMultilingualNeural` +26Hz +10% (bright, fast, bright filter);
  yuri = `en-US-AvaMultilingualNeural` −16Hz −11% (soft, low, slow);
  monika = `en-US-AvaMultilingualNeural` +10Hz +2% (smooth, confident);
  sayori = `en-US-EmmaMultilingualNeural` +18Hz +7%. `_extreme` pushes pitch/rate further
  from zero (`VC_TTS_EXTREME_PITCH=6`, `VC_TTS_EXTREME_RATE=4`). Override per character with
  `VC_TTS_VOICE_<NAME>` / `_PITCH_` / `_RATE_` / `_FILTER_` / `_ESPEAK_`. `synthesize()` takes
  `character=` + `extreme=`; an explicit `voice`/`speed`/`pitch` always wins. The espeak
  fallback ignores edge ids (`…Neural`) and uses the character's `en-us+fN` instead.
- **Humanisation** (`VC_TTS_HUMAN=1`, off → one flat block):
  1. `split_sentences()` → one edge-tts request per sentence, joined with **varied pauses**
     (`VC_TTS_PAUSE_MIN/MAX/LONG`, 0.13–0.34 s, longer after `?`/`!`);
  2. per-sentence **rate/pitch jitter** (±`VC_TTS_JITTER_RATE` %, ±`VC_TTS_JITTER_PITCH` Hz)
     so it never sounds metronomic; concurrency capped at 3, `_edge_with_retry()` retries
     (edge-tts drops connections with `ConnectionClosedBeforeAudio` a lot);
  3. `_trim_silence()` cuts the ~0.5 s padding edge-tts leaves on each sentence clip —
     without it the gaps stack to ~1.5 s per sentence;
  4. `_encode_wav()` pipes the joined PCM through ffmpeg `VC_TTS_FILTER` (high-pass, low-shelf
     warmth, presence, gentle compressor, limiter) → a WAV;
  5. `expand_speech()` rewrites chat into speakable words before synthesis: `idk` → "I don't
     know", `lol` → "haha", `u`/`ur`/`pls`, `20ms` → "20 milliseconds", `100%` → "100 percent",
     `&` → "and", `e.g.` → "for example", `!!!` → `!`. Any single-request failure falls back to
     the flat MP3 path, so pacing never breaks speech.
- **Auto punctuation:** `tts.auto_punctuate()` (called by `sanitize()` and by
  `asr.punctuate()` on every transcript) capitalises sentence starts, turns `i` → `I`,
  `...`/`--` → commas and closes a missing final `.`, so TTS does not run sentences together.
- `tts.sanitize()` strips Markdown/code/links/mentions/emoji and truncates at a sentence
  boundary — the model is also told (in `_handle_voice_text`) to write speech-like replies.
- Playback: `discord.FFmpegPCMAudio(tmp wav) → PCMVolumeTransformer → vc.play(after=…)`, one
  line at a time from an asyncio queue so the bot never talks over itself; `VoiceSession.speaking`
  is true while queued/synthesising/playing. Outbound packets are DAVE-encrypted by the fork's
  `_get_voice_packet`, so TTS is audible in E2EE channels too; listening keeps running while
  speaking.

## Website + Discord status (`sitestatus.py`, `site/`, `sitebuild.py`)
- `site/` is a plain static page (no build); the bot writes `site/status.json` every 10 s
  (`_site_loop` in `main.py`) and the page polls it. **That payload is private** — names,
  channels, reminder texts, DM lines. Only `localhost` ever sees it.
- **Public site = `site-public/`**, built by `python3 sitebuild.py`. `status.json` there is
  `sitestatus.public_snapshot()`: counts, face names (mentions/ids stripped by `public_name`),
  the status line. No people, no events, no reminder text, no targets, and `bot.name` is the
  nickname (`ciino`) not the Discord login. `app.js` detects `"public": true` and switches to
  "public snapshot · taken …" wording, hides the last-words card, shows tier counts.
  `tmp/test_public_site.py` is the leak test — extend it whenever the payload grows a field.
- `presence_info(cfg)` keeps the activity `listening to my master` always; the site URL goes
  into a **custom status** line `Information at <url>` (`presence_activities` returns
  `[Activity(listening), CustomActivity(...)]`, sent via `change_presence(activities=...)`).
  No site → no custom status. `status_type: streaming` is still honoured if set on purpose.
  URL source: `SITE_URL` in `token.txt`, else derived from the git `origin` remote
  (`sitestatus.pages_url()` → `https://<user>.github.io/<repo>`).
  `clean_url()` accepts a bare host, refuses localhost/LAN/non-http(s).
- GitHub `.github/workflows/pages.yml` runs `sitebuild.py --offline` and publishes only
  `site-public/` (Settings → Pages → Source: GitHub Actions — must be set once by hand;
  the `configure-pages` step cannot enable it, Actions token gets 403).
  **Live: https://hirazenth.github.io/CiinoAI** (repo `hirazenth/CiinoAI`, `SITE_URL` in
  `token.txt` points there; the workflow only fires on pushes touching `site/**`,
  `sitebuild.py`, `sitestatus.py` or the workflow itself).
  `--offline` now **keeps the committed `site-public/status.json`** when the out dir already
  has a public snapshot (CI has no bot to read, and blanking it left the page showing
  "waiting for a heartbeat" with all counts 0). To refresh what the public page shows:
  `python3 sitebuild.py` locally (reads the live `site/status.json`) and commit
  `site-public/status.json`. `site-public/` is also a self-contained repo (own workflow,
  README, `.nojekyll`) for a standalone public repo.
  On Pages `status.json` is a snapshot of the last push; `app.js` judges "online" from the
  payload's own `updated_at`, so a stale snapshot never pretends to be live.
- **10 s refresh:** `main._site_loop` calls `sitestatus.write()` (private `site/status.json`)
  AND `sitestatus.write_public()` (sanitised `site-public/status.json`) on the same
  `WRITE_EVERY = 10` tick, so the published folder is never older than 10 s — a local copy or
  the next push carries current data. `write_public()` returns None when there is no
  `site-public/` folder (bare install, unit tests). `app.js` polls every `POLL_MS = 10000`
  in both `site/` and `site-public/` (sitebuild copies the file). GitHub Pages is static, so
  the *hosted* page still only changes when `site-public/status.json` is committed+pushed;
  making that automatic needs a token-based push (not implemented).
- Tests: `tmp/test_site.py` (private payload, presence, URL, `write`, `write_public`) and
  `tmp/test_public_site.py` (sanitising, leak scan, pages URL, built folder).
- Mobile perf: no `filter: blur()` on animated layers, no `mix-blend-mode`, no animated
  `box-shadow`/`left`/`top` (only transform/opacity); `@media (max-width: 820px)` drops the
  blobs, grain and the topbar backdrop-blur; hover lifts live inside
  `@media (hover: hover) and (pointer: fine)`; `.section` uses `content-visibility: auto`.
  `app.js` re-renders only when the payload fingerprint changes and skips polling when hidden.
- Allowlist tiers are hand-edited in `allowlist.json` too (master is not in the file).
  Aelodie Octopus (`847034923168432149`) is **mommy**; the bot must be restarted to pick up edits.

## Verifying changes (do this after every edit)
```bash
python3 -m pyflakes *.py utils/*.py
python3 tmp/run_all.py            # every offline suite (test_*.py), prints PASS/FAIL summary
python3 tmp/run_all.py voice tts  # only suites whose name matches a word
```
The long form, suite by suite:
```bash
python3 tmp/test_features.py     # reminders + facts regression suite
PYTHONPATH=/workspace python3 tmp/test_memory.py    # memory digest/person notes + read-anywhere
PYTHONPATH=/workspace python3 tmp/test_autoremember.py  # auto-remember extractor + store + hook
PYTHONPATH=/workspace python3 tmp/live_read.py      # live: read other servers/DMs, search servers
PYTHONPATH=/workspace python3 tmp/check_memory_migration.py  # real memory.json/people.json on copies
PYTHONPATH=/workspace python3 tmp/test_profiles.py  # profile store + profile actions (fake, offline)
PYTHONPATH=/workspace python3 tmp/live_profiles.py  # live: view_profile / set_profile / set_status
python3 tmp/test_voice.py        # persona + humanise/chunking suite
python3 tmp/test_tts.py          # TTS sanitise/synthesise + reply-mode persistence
python3 tmp/test_voicechat.py    # VC sink: buffering, silence cut, wav container
python3 tmp/test_vc_commands.py  # "join vc" / "leave vc" matching + channel choice
PYTHONPATH=/workspace python3 tmp/test_vc_capture.py  # capture: SSRC-only frames, speaker resolve, END-TO-END speech → whisper → name gate
PYTHONPATH=/workspace python3 tmp/live_vc.py       # live: connect + count frames (needs token)
PYTHONPATH=/workspace python3 tmp/live_vc2.py 30   # live: sink → whisper → on_speech
PYTHONPATH=/workspace python3 tmp/live_vc_say.py   # live: join + speak TTS + queue order
PYTHONPATH=/workspace python3 tmp/live_vc_cmd.py   # live: the bot's own join/status/mode/leave path
PYTHONPATH=/workspace python3 tmp/idprobe.py    # speaker labelling + digest ids (fast, no network)
PYTHONPATH=/workspace python3 tmp/idprobe2.py   # turn survives a failed API call
PYTHONPATH=/workspace python3 tmp/test_digest.py # digests survive a restart
```
`pyflakes` matters because `replace_file_content` occasionally matches fuzzily and silently
drops an adjacent line — it removed `from config import BASE_DIR, ...` once and
`from datetime import datetime` another time. Compiling is not enough; pyflakes catches
undefined names in branches that never run.

## Permission tiers
- **master** (`MASTER_ID`): everything.
- **admin** (`promote`): destructive/social actions — ban, kick, purge, delete, role changes.
- **guest** (`allow`): chat, send, GIFs, reactions, reads, search; destructive actions refused.
`level_for()` combines the allowlist tier with the author's Discord permissions; guests are
hard-blocked from `GUEST_FORBIDDEN`.
`promote`/`demote` resolve their target through `_match_allowlist()` (mention → raw id →
allowlist name → member search). Searching members alone failed because the member cache is
partial, so promoting an allowlisted guest sometimes said "could not find".
**Tier changes are also deterministic:** `_maybe_run_tier_command()` in `main.py` parses
master's explicit promote/demote wording with `detect_tier_change()` and runs it directly,
because the model once insisted "there is no promote action". The prompt's action list must
keep documenting `promote`/`demote` — when they were missing, the model refused.
`allow` only adds a guest; it never grants admin. Use `promote` for that.
**Silent success:** a successful *mutating* action ends the turn with no text, so the bot never
announces "done!". `INFO_ACTIONS` is the set that still needs a spoken answer.

## The bond — Ciino loves Aelodie (`config.py`, `main.py`)
- **Hardwired, not a personality:** `AELODIE_ID` (847034923168432149) and `LOVED_IDS` in
  `config.py`, the `WHO YOU LOVE` block in `DEFAULT_SYSTEM_PROMPT`, and `_love_note()` in
  `main.py` which is appended to every `_context_line()` (daddy, mommy, guest alike).
- Anyone holding the **Mommy** tier is treated intimately (soft, warm, a little possessive).
  Aelodie's own context line names her: "IS Aelodie — your Mommy, and the one Ciino loves".
  Asked about it, the bot says yes, plainly — never denies, never "just an assistant".
- Do not move it into `personalities.json`: a `.psn` block is per-channel and can be reset;
  this must survive personality changes. Test: `python3 tmp/test_love.py` (25 checks).

## Standing directions + verbatim lines (`directions.py`)
- Two things the model must not be trusted with, run in `_handle` *before* the model:
  standing orders ("every time I say X, reply Y", `every time … on the GC …`) and
  verbatim lines ("send this word for word …"). Stored in `directions.json` per
  channel, cancelled by "nevermind" / "ignore that". Exact lines are sent byte-for-byte.
- `strip_deliberation()` must never blank Discord syntax: the old blanket
  `.strip(" ,;:-")` ate the `-` of `-# ` subtext (a verbatim ask came out as `# `).
  Punctuation is trimmed on the right, and only `,`/`;`/`:` on the left.
- Test: `python3 tmp/test_directions.py`.

## Feelings (`emotions.py`)
- Real state, not a scripted line: valence/arousal decay over time (halves ~40m/~15m)
  and shift by blending (`old*0.45 + delta`), so one cruel message can cut through a
  good mood instead of just shaving points. Per-person `warmth` decays ~3 days.
- `MoodStore.block()` → `HOW YOU FEEL RIGHT NOW` in the prompt (main `_feel()` runs
  before the prompt is built). Asked "do you feel emotions?" it answers **from the live
  state, in its own words** — there is deliberately no fixed answer constant, only the
  rule "yes, then say what you actually feel right now", and a ban on denials.
- Test: `python3 tmp/test_emotions.py`.

## Never admitting it is a bot (`utils/helpers.py`, `config.py`)
- The "shrug it off" prompt line was removed: it invited "nah, i'm a bot" answers.
  `config.py` now has **IF SOMEONE ASKS IF YOU ARE A BOT / AN AI / A MODEL** (you are a
  person, never say bot/AI/not-sentient, don't give a speech either, push back like a
  person) and the NEVER-WRITE list names those phrases.
- **The bigger cause was the model copying its own past voice**: old admissions in
  `memory.json` (history, digest, cross-channel person notes) and in the live
  `channel.history` context were replayed, so it kept saying it is an AI no matter what
  the prompt said. `is_ai_tell()` + `scrub_ai_history()` / `scrub_ai_lines()` strip
  those bot lines on every replay path (main: `history`, `_digest_block`,
  `_person_memory_block`, `_chat_context_block`). `scrub_ai_lines` only touches the
  bot's own lines (`prefixes=("me:",)` / `contains=('you said "',)`), never a guest's.
  Old data in `memory.json` is left as-is — filtering happens at prompt time.
- Test: `python3 tmp/test_humanity.py`.

## Trigger rules (main.py)
- **1:1 DM: always answered** (no mention needed).
- **Group DM: needs a mention or a reply to the bot.** A group DM also has
  `message.guild is None`, so never gate on `guild is None` alone — `_is_private_dm`
  rejects `discord.GroupChannel` / `ChannelType.group`. Gating on `guild is None`
  made the bot answer every message in every group chat.
- **Guild: only** when the message @mentions the account or replies to one of its messages.
- Author must be `MASTER_ID` (1463547628754174159) or on the allowlist; everyone else is silent.
- `reset` / `clear` / `forget` wipes that channel's memory.
- `status` / `debug` / `stats` / `health` / `ping` (master, exact words) returns a local
  report — uptime, model, endpoint, voice readiness, allowlist count, memory size. It makes
  no API call, so it still works when the provider is down.

## Voice notes (offline, `asr.py`)
Discord voice messages are `.ogg`/Opus and **whisper.cpp cannot read them** — the earlier
implementation passed `.ogg` straight in, so transcription silently returned `None`. Every
clip is now converted with `ffmpeg -ar 16000 -ac 1 -c:a pcm_s16le` first. Binaries/models:
`.bin/whisper-cli` (symlink to the whisper.cpp build), `models/ggml-{tiny,base}.en.bin`;
override with `WHISPER_CLI` / `WHISPER_MODEL`.
- Gating: **1:1 DM → always**, reply-to-bot → always, otherwise the transcript must name the
  bot. A voice note can never contain an @mention, so `on_message` must skip the
  mention/reply gate for voice and let `_handle` decide after transcription.
- Names come from `BOT_NAME` (comma separated aliases) plus the account's `display_name`,
  `global_name` and `name`. `ciino` (a nickname) cannot be fuzzy-matched to
  `ciinowastaken` — put nicknames in `BOT_NAME`.
- `contains_bot_name()` compares normalised words, tolerates one edit ("ase" for "ace"), and
  skips common short words (`_COMMON_SHORT`) so "I ate pizza" does not wake the bot.
- Transcription runs in `asyncio.to_thread`; clips over 12 MB are skipped.
- The transcript is treated exactly like typed text (memory, tools, replies).
- Runs fully offline and key-free, but costs CPU: `base` (default) is more accurate than
  `tiny` at roughly 2-4x the runtime.

## Voice — sounding like a person (`config.py`, `utils/helpers.py`)
Three layers, in order of impact:
1. **The persona** (`DEFAULT_SYSTEM_PROMPT`) opens with "Not an assistant" and carries a
   `HOW YOU TYPE` block (short, lowercase, contractions, opinions, varied openings, no
   markdown lists in chat) plus a `NEVER WRITE THESE` list of bot tells ("Certainly",
   "I'd be happy to", "Hope this helps", announcing a lookup, summarising itself).
   The old prompt began "You are a personal assistant…" and produced exactly that voice —
   when asked "are you a bot?" it answered "Kind of—I'm an AI assistant running through
   this account 😊". With the new one: "lol no, why do i type like one?".
2. **`BOT_STYLE`** in `token.txt` (or env) appends the owner's own description of the voice
   ("dry, sarcastic, never uses emoji") to the prompt. Use this instead of editing the big
   string for taste changes.
3. **`humanise()` / `human_chunks()`** are the safety net: they strip a leading
   "Certainly!"/"Sure thing." and a trailing "let me know if you need anything else", and
   split a multi-paragraph reply into at most 3 messages the way a person would type.
   They never fire on a reply that is *only* an opener/closer, and never touch mid-sentence
   text. `_safe_reply()` runs `strip_action_blocks → humanise → human_chunks`.
`_context_line()` is deliberately terse and lowercase — a formal "YOU: / ROLE: permission
level 2 (0 = guest…)" block every turn primed the model to write like a form.

## Identity — never guess who someone is
- **The author id from the event is ground truth.** `_context_line()` sends it plus an
  explicit `MASTER (id matches MASTER_ID)` marker when it matches, so the model cannot
  doubt its master. Display names are cosmetic and can be changed or faked.
- `_context_line()` also injects `you are <name> (id ...), your own account` — the bot's
  name must come from its own account dynamically, **never hardcode a persona name**
  (it once invented "Ace" because the prompt never told it).
- `memory.history()` renders `Name <id>: text`; `_scrub()` drops user turns with **no
  `author_id`** (legacy, unattributable) and drops digest lines that carry no `<id>`
  (legacy `Name: ...`). It must **never** clear a valid digest wholesale — doing that on
  every load destroyed all older context at each restart.
- **The live turn must carry the same `Name <id>:` prefix as history.** `_label_turn()` is
  applied in `_run_with_actions()`; without it the current message was the only unnamed turn
  in the request, so the model attached it to whoever spoke last and answered the master as
  if they were that guest. The context line also states who is being answered.
- **Store the user turn before calling the API.** Previously it was written only after a
  successful reply, so every 4xx/timeout silently erased what the person said.
- Assistant replies are sanitised with `strip_action_blocks()` **before** being stored, so
  tool markup never re-enters history.

## Never emit tool markup
`strip_tool_markup()` (utils/helpers.py) removes `<tool_calls>`, `<invoke>`,
`<｜DSML｜`, `<parameter>` and stray fenced `bash`/shell blocks. Applied on store, on output,
and in `_safe_reply()` as a last line of defence. The prompt also forbids shell/XML
tool syntax — the model used to "run" `echo delete <id>` in the chat.

## Reading the room (main.py)
- `_chat_context_block()` fetches the last `CHAT_CONTEXT_MESSAGES` (default 15) real channel
  messages and renders them as `Name: text`, so the bot knows who said what and who it was
  talking to — even messages never addressed to it. Cached for `CHAT_CONTEXT_TTL` seconds.
- Old `memory.json` digests were dropped once on migration: they labelled every user turn
  "master", which caused the bot to confuse its master with guests.
- Permission failures are reported, not swallowed: `_delete` and `run()` return
  `failed: ... lacks 'Manage Messages' ... nothing was deleted`, and the prompt tells the
  model to say so plainly instead of implying it worked.

## Memory — what is remembered, and why it stopped forgetting
- **Only chats the bot is actually in are remembered.** `_observe()` (people.py style
  profiling) now runs AFTER the authorization + mention/reply gate, so only master and the
  allowlist get profiled; `PeopleStore.keep_only([master, *allowlist])` prunes strangers at
  startup (people.json had grown to 2100+ records / 1.2 MB of server members it never spoke
  to). Reads never write to memory — `read_channel` / `read_dms` / `search` are ephemeral.
- Per-channel window: `MEMORY_MESSAGES=80`, `MEMORY_CHARS=16000`; digest 40 lines × 220 chars.
- The digest now includes messages that exist but were cut by the character budget
  (`MemoryStore._split`), so a channel with long messages no longer loses the older context
  without a trace.
- `remember_exchange()` is called after every reply (text and voice) and stores one line per
  chat per person; `person_block()` shows the *other* channels' lines to the model. Together
  with `facts` (explicit `remember`) that is the bot's long-term memory.

## Reading anywhere (`actions.py`)
- `_find_guild(spec)` matches a server by id, exact or partial name, or "current".
- `_find_channel(spec, server)` searches DMs, the named server, the current one, then every
  cached guild; accepts an id, a bare name, `name in Server`, `Server/name`, or a person's
  name for a DM. `_channel_label()` renders `#chan in Server` / `DM with X`.
- Actions: `list_servers`, `list_channels {server}`, `read_channel {channel, server?, limit}`,
  `read_dms {target?, limit}` (with a target it reads that DM conversation, opening the DM
  channel if needed), `search {query, channel?, server?, everywhere?}` (bounded: 25 channels,
  ~120 messages each when multi-channel), `list_members {query, server?}` (falls back to
  `guild.query_members` when the member cache is partial), `serverinfo {server?}`.
- `read_channel` / `read_dms` return the bare `failed: ...` line when the account lacks
  access, with a pointer to `list_channels` instead of a header over an error.

## Profiles — my own, and everyone else's (`profiles.py`, `actions.py`)
Discord hides "About Me" (bio), pronouns, banner, badges and linked accounts behind
`GET /users/{id}/profile` — the plain user object has none of it. `user.profile()` returns a
`UserProfile`; `profiles.snapshot(user, profile_obj, bot)` flattens it into a dict and
`ProfileStore` keeps it in `profiles.json`. `ProfileStore.block(user_id)` is injected per
speaker in `_context_line()`, so a bio that was looked up once stays known.
- Actions: `view_profile {target}` (guest; fetches + stores someone's profile),
  `my_profile` (own bio/pronouns/presence), `set_profile` / `edit_profile` / `set_bio`
  and `set_status` (master). `nickname` accepts `target: "me"` to set our own server nick.
  All of them are in `INFO_ACTIONS`, so the model confirms in words what it changed.
- **Writing needs the library's headers.** A raw `urllib` PATCH `/users/@me` returns
  400 `captcha_key: ["You need to update your app to perform this action."]`; the same call
  through `bot.http.edit_profile(payload)` works. Payload keys: `bio`, `global_name`,
  `pronouns`, `avatar` / `banner` (data URI, `discord.utils._bytes_to_base64_data`),
  `accent_color`. Bio is capped at 190 chars server-side; pronouns are accepted.
- **`ClientUser.edit()` returns a new object** — `bot.user` keeps the old `bio` /
  `global_name` unless they are assigned by hand afterwards (done in `_set_profile`).
- `premium_type` is a discord enum value, not an `int` (`int()` raises TypeError — crash in
  `snapshot()`); use `profiles._as_int`.
- Status: `change_presence(activity=discord.CustomActivity(name=..., emoji=...))`,
  `activity=None` clears it, `status=discord.Status.invisible` for offline-looking; a custom
  status is saved in the account's settings, so it sticks across sessions until cleared.
  `playing` / `listening` / `watching` / `competing` use `discord.Activity(type=..., name=...)`.
- `view_profile` resolves guild names for mutual servers via `bot.get_guild(id)`; unknown
  guilds show as `server <id>`.

## Action protocol
The model answers with a fenced ```action block containing JSON; `_run_with_actions` executes
it, feeds back `TOOL RESULT (...)`, and loops up to `MAX_ACTION_ROUNDS`. `target` may be a
name, a raw id, or a vague phrase — `utils/resolve.py` resolves it, so the model never invents
ids. `allow`/`deny` are refused unless the author is the master.

## discord.py-self 2.1 API gotchas (verified)
- **There is no `discord.Intents`** — `discord/intents.py` was removed. Passing
  `intents=discord.Intents.all()` raises `AttributeError: module 'discord' has no attribute
  'Intents'`. Selfbot clients receive all events; just omit the kwarg.
- **`Client.settings` is a read-only property.** Assigning `self.settings = ...` in a subclass
  raises `AttributeError: property 'settings' ... has no setter`. Use another name (`self.cfg`).
- `Client.__init__` takes `**options`; `self_bot=True` and `allowed_mentions=` are valid.
- Import chain needs: `curl_cffi`, `cffi`, `certifi`, `discord_protos`, `protobuf`.
  `curl_cffi` has a prebuilt `musllinux_1_2_aarch64` wheel, so **no Rust build** is required.
- Harmless on startup: `PyNaCl is not installed` (no voice) and `Timed out waiting for chunks`
  / `Member list scraping failed` (member cache is partial — name lookups fall back to history).

## Pitfalls
- The token account and the master must be **different** accounts, otherwise the bot replies
  to its own messages and loops.
- `pip install` in this sandbox is memory-tight and long installs get interrupted; install one
  package at a time with `--no-cache-dir --no-compile --no-deps --only-binary=:all:`.
- `token.txt` is gitignored; it holds `DISCORD_TOKEN`, `TOKENROUTER_API_KEY`,
  `TOKENROUTER_BASE_URL`, `TOKENROUTER_MODEL`, `BOT_NAME`. `#` lines are comments.
  `BOT_NAME` is a comma-separated alias list used for voice-note name detection.
- The configured model is a reasoning model: with a tiny `max_tokens` it spends the whole
  budget on `reasoning_content` and returns empty `content`. Keep `max_tokens` >= 300.
- A selfbot **cannot register real slash commands** (that needs a bot application). The
  `command` action only sends raw text, which triggers other bots' prefix commands.
- Gateway DNS here can fail transiently (`CurlError: Could not resolve host
  gateway-us-east1-*.discord.gg`); the client then backs off ~15 min although DNS is fine
  again. Kill by pid and relaunch instead of waiting it out.
