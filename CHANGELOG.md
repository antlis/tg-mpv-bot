# Changelog

Notable changes to **tg-mpv-bot**. Format based on
[Keep a Changelog](https://keepachangelog.com/).

## [1.20.0] — 2026-12-31
### Added
- **Mini App & PWA**: `/mini` (`/app`) now opens a full library browser and remote, with an
  "Open in browser" link for desktop/mobile browser use and PWA installation. The settings gear
  opens a separate page with persisted light/dark theme, grid columns and items per page.
- **Mini App controls and capture**: accurate now-playing/progress and mute state, transport, seek,
  volume, audio/subtitle tracks, screenshot and recording controls posted to the bot chat, video
  night mode, searchable history, URL playback above the tabs, category filter reset, list/grid
  views, pagination, sorting, genre filtering, TMDB thumbnails and refreshed styling.
- **Video night mode**: `mpv` warm/dim video filter, toggled from the Mini App Day/Night control and
  the new `/video_night` Telegram command; `/night` remains audio loudness normalization.
- **Live now-playing panel sync**: starting playback from the Mini App or remote API posts a
  now-playing panel to Telegram, and playback/control changes from Telegram, Mini App, PWA and
  remote API keep it updated.
- **Private Mini App listener**: `MINI_APP_BIND` (default `127.0.0.1:8086`) serves the Mini App
  separately from the remote play API; authentication supports Telegram `initData`, browser tokens
  and the Login Widget, with `ALLOWED_USERS` enforced.

### Fixed
- Mini App static assets are served publicly so the service worker can install, while app shell,
  artwork and API remain session-gated.
- Service worker cache busting and network-first static assets prevent stale Mini App UIs.
- Transport controls are disabled while mpv is idle instead of reporting "mpv is not running".
- Mini App status resyncs after external playback changes and no longer blocks on playlist/media
  disk scans during polling.
- README, landing-page docs and `.env.example` describe Mini App/PWA access, settings, capture,
  night modes and live panel sync.

## [1.19.0] — 2026-12-28
### Added
- **Telegram Mini App** (optional `MINI_APP_URL`): `/mini` opens a mobile web UI served at `/mini/`
  by the existing aiohttp server. Browse/search the library, play playlists, see now playing and use
  transport/volume/seek/stop controls. API requests authenticate with Telegram `initData`
  (HMAC-SHA256 with `BOT_TOKEN`) and enforce `ALLOWED_USERS`; an HTTPS reverse proxy is required.
  Without `MINI_APP_URL`, `/mini` explains how to configure it and no menu button is registered.
- **Watch state with Continue Watching / Next up.** Local media progress is stored in a SQLite
  database next to `state.json` (keyed by resolved file path). `/library` shows up to 3
  Continue Watching / Next up rows; playlist and single-file launches resume at the saved position or
  next unwatched episode; natural EOF marks an item watched; the now-playing panel gets a
  `✅ Watched` / `↩ Unwatched` toggle. URLs keep their existing history/checkpoint resume.

## [1.18.0] — 2026-12-28
### Added
- **Richer TMDB media details**: matched movie/show cards and now-playing panels also show
  rating, runtime, genres, top-billed cast and director/creator when `TMDB_API_KEY` is set.
- **Subtitles for local media** (optional `OPENSUBTITLES_API_KEY`, `OPENSUBTITLES_USERNAME`,
  `OPENSUBTITLES_PASSWORD`): `/sub <lang>` searches OpenSubtitles for the playing movie/episode,
  caches the subtitle under the state directory and attaches it to mpv; repeat requests reuse the
  cache. Subtitle sync is adjustable with `/subdelay [±sec]` and two new panel buttons
  (`💬 −0.5s` / `💬 +0.5s`). Without credentials, `/sub` keeps cycling existing tracks unchanged.

## [1.17.0] — 2026-12-28
### Added
- **Movie/show/cartoon posters and descriptions** (optional `TMDB_API_KEY`): `/library` cards show a
  poster, title/year and overview; playing a matched item puts the poster above the transport controls
  in the photo now-playing panel, with `/info` and panel refreshes editing it in place. Metadata and
  posters are cached in the state directory; without a key or on lookup failure the old text flow is
  unchanged.

## [1.16.0] — 2026-12-04
### Added
- **GTA radio.** 165 in-game stations from [gtamusic.fun](https://gtamusic.fun), grouped per game
  (GTA 1 → GTA 6) with station artwork. `/radio` now opens a **GTA** / **All radios** menu; the flat
  list mixes the configured presets with every GTA station, and `/radio <search>` still searches
  radio-browser.info.
- **🔍 Search button in `/library`.** Tap it, reply with a title (optionally prefixed with a category,
  like `tutorials docker`) and get every match as a play button — the same search as `/search`.
- **📻 Radio in `/library`.** Library menu shows a Radio button (opens GTA / All radios) and still opens when no playlists are configured.

### Fixed
- **Bot no longer hangs at startup when a local Bot API server stalls on `setMyCommands`.** The command-menu registration is now best-effort with a 15s timeout.

## [1.15.0] — 2026-10-07
### Added
- **Add to a running queue.** `POST /queue` with `{"urls": [...]}` appends links to the end of the
  queue `POST /play` started (200 per request, 2000 in all; `409` without a queue), so a client with
  a long playlist can send it in chunks as the queue runs down.

## [1.14.0] — 2026-10-07
### Added
- **A queue over HTTP.** `POST /play` with `{"urls": [...], "index": n, "start": s}` plays up to 200
  links one after another (from `index`); the bot starts the next one itself when a video ends, so
  a sender that casts a playlist can close. `next`/`prev` (API and Telegram panel) move through
  it, `GET /status` reports `queue: {position, count, error}`, a link that can't play is passed
  over, and a new `/play`, a chat link or mpv quitting early ends it. History and resume work per
  item like a link sent in chat.

## [1.13.0] — 2026-10-06
### Added
- **Exact seek over HTTP.** `POST /ctl` accepts `{"action": "seek", "position": seconds}` and jumps to that second, for apps with a progress bar; the fixed `back`/`fwd`/percent steps stay.
- **Remote play API.** `POST /play` with `{"url": …, "start": seconds}` and a bearer token starts a link on the bot's mpv without going through Telegram — for scripts, phone shortcuts, home automation or any app that can send an HTTP request. Same playback path as a link sent in a chat (hooks, history, resume); `http(s)` links only. Off unless `REMOTE_PLAY_TOKEN` is set; `REMOTE_PLAY_BIND` (default `127.0.0.1:8085`) says where it listens. It is the bot's only listening socket, so keep it on localhost, a LAN or Tailscale address. One video per request, no playlists yet.
- **Remote control of the player too.** The same token also gates `GET /status` (what's playing now, as one JSON object: title, position, duration, paused, volume, playlist position — `503` while mpv is down) and `POST /ctl` with `{"action": …}` — `pause`/`resume`/`toggle`, `back`/`fwd` (±10/+30 s), `prev`/`next`, `volup`/`voldown`, `mute`, subtitle and audio-track cycling, percent seeks, `shuffle`, `loop`, `stop`. `400` lists the valid actions, `422` carries mpv's own reason. The action table is the Telegram panel's own (`mpv_ipc.CTL_ACTIONS`), so a control added there is available over HTTP in the same change.

### Fixed
- **`start` offsets now actually land on streamed links.** A resume (the remote API's `{"start": …}`, `/last`, a history replay) was silently ignored on YouTube — mpv drops `--start` on the unseekable `yt-dlp | mpv` pipe — and was never passed at all to non-YouTube links. Piped playback now reaches the offset over mpv's IPC socket, retrying until the demuxer cache has read that far (a far-in resume arrives a second or two after the reply instead of at 0), and every other launch path carries `--start`.

## [1.12.0] — 2026-10-01
### Added
- **Nix flake.** `nix run github:antlis/tg-mpv-bot` runs the bot with `mpv`, `yt-dlp` and `ffmpeg` on its `PATH`; `.#with-browser` adds the headless-Chromium fallback; `nix develop` gives a dev shell. A home-manager module (`homeManagerModules.default`, `services.tg-mpv-bot`) runs it as a user service, with `LOCK_FILE` under `$XDG_RUNTIME_DIR`. yt-dlp comes from nixpkgs, so `/update_ytdlp` doesn't apply — bump the flake input. Nix and Docker are alternatives: run only one per token. CI now runs `nix flake check`.

## [1.11.1] — 2026-10-01
### Fixed
- **A link that couldn't load still replied "▶ Streaming".** Every non-YouTube launch (plugin-resolved, mpv's yt-dlp hook, and the headless-browser fallback's stream) is now watched for an early mpv exit; a failure is reported as an error with mpv's own reason (e.g. `HTTP error 403`) instead. Previously only the hook path was watched, and only when the browser fallback was enabled.

## [1.11.0] — 2026-09-30
### Added
- **📥 Upload button on the now-playing panel.** Sends what's playing to the chat: a library file as-is, or a stream downloaded with yt-dlp first with a live `█░` progress bar (then a heartbeat while Telegram receives it — the Bot API has no upload-progress callback). If mpv already exited (movie watched to the end) it falls back to the last-played link or a one-file playlist. Friendly errors when the file was removed/moved, the media disk isn't mounted, the link is gone at the source (404/410/private), the disk is full, or the file disappears mid-upload. One transfer at a time. Limit: 50 MB on the cloud Bot API, 2 GB with `API_SERVER_URL` (a local Bot API server; shared with tg-media-bot on this host).
- `ENABLE_UPLOAD=false` hides the 📥 button. Docker: `INSTALL_FFMPEG` build arg (default false) bakes in the `ffmpeg` binary — needed to merge separate video+audio for 📥 (without it a single-file format is used) and by the ⏺ record/clip button, which had no ffmpeg in the container before. AUR: `ffmpeg` added to `optdepends`.
- docker-compose mounts `~/telegram-bot-api-data` read-only so files sent to the bot are readable when using a local Bot API server.
- **Extractor plugins** (`PLUGIN_DIR`, `ENABLE_PLUGINS`): drop `.py` files exposing `match()` + `resolve()` into a directory and they resolve pages yt-dlp can't handle, before yt-dlp runs. mpv plays the resolved URL with the plugin's referer/headers. Same contract as tg-media-bot's plugins; see `examples/plugin_example.py`. Docker mounts `./plugins` at `/plugins`.
- **Headless-Chromium fallback** (`ENABLE_BROWSER_FALLBACK`, `BROWSER_FALLBACK_TIMEOUT`): when mpv's yt-dlp hook can't load a non-YouTube page, the page is opened in headless Chromium (Playwright), the player's media request is captured, and mpv plays that. Opt-in in the Docker image via the `INSTALL_BROWSER=true` build arg (~450 MB).
- New dependencies: `playwright` (Chromium itself stays opt-in) and `pycryptodomex` (plugins that decrypt player payloads).

### Fixed
- **Non-YouTube links silently did nothing in Docker.** The `yt-dlp-impersonate.sh` wrapper hard-coded the host's venv path, so inside the container mpv got `yt-dlp: not found`, treated the URL as a file and failed while the bot still said "Streaming". The wrapper now resolves the venv relative to itself. When neither yt-dlp nor the browser fallback can play a URL the bot now reports an error instead.

### Docs
- Landing page: hero without top border, left-aligned diagram, navbar matching tg-media-bot, plugins/browser-fallback card.

## [1.9.0] — 2026-09-30
### Changed
- **Commands lost the `mpv_` prefix** (breaking — old names are gone): `/mpv_list` → **`/library`**, `/mpv_play` → `/play`, `/mpv_info` → `/info`, `/mpv_doctor` → `/doctor`, and so on for every command. `/list` specifically became `/library`. Secondary aliases kept their short forms (`/goto`+`/seek`, `/rec`, `/ep`, `/recent`, …) and the bare `/mpv <query>` still works as a `/play` alias. Telegram menu, `/help`, README, docs and CLAUDE.md were updated in the same pass.

### Fixed
- **Commands periodically did nothing — you had to run them twice** (the `/library` symptom). A transient `TelegramNetworkError: Cannot connect to host api.telegram.org:443` killed the outgoing reply while the handler itself succeeded, and the global error handler only logged it. The bot now uses `ResilientSession`, which retries connect-phase failures 3× with backoff — safe to retry because those fail before a single byte reaches Telegram, so no message can be duplicated. Timeouts and mid-request disconnects are still re-raised untouched.

## [1.8.0] — 2026-09-30
### Added
- **The transport panel now rides on every "playback started" message**, not just `/mpv_info` — playlist plays, random pick, history replay, URL/stream start, radio tuning, uploaded Telegram media, the IPTV "Now streaming" card and the "⏭ Now playing" notification all carry the buttons, so playback is one tap away from wherever you started it (same behaviour as WarMusicBot's `control_panel`).
- **📸 button on the panel** — screenshot the current frame into the chat (the `/mpv_shot` command still works as before).
- **🗑 button on the panel** — delete the now-playing message, for chats where the buttons pile up.
- **🔈 unmute button** — mute is now 🔇 mute / 🔈 unmute instead of a single blind toggle, so the two states are always separately reachable. `MpvClient.set_mute()` backs it.

### Changed
- **Panel layout** — volume moved to its own row (🔉 🔇 🔈 🔊), track/shuffle/loop/refresh share another (💬 🎧 🔀 🔁 🔄), and 📸 ⏺ ⏹ 🗑 form the last row. All previous buttons are still there.

## [1.7.0] — 2026-06-25
### Added
- **`/mpv_record START END`** — clip a specific time range from what's playing. Accepts `HH:MM:SS`, `MM:SS`, `Nh`/`Nm`/`Ns`, or plain seconds for both arguments (e.g. `/mpv_record 01:30:00 02:00:00` records 30 minutes starting at 1 h 30 m). Works for local files; for live HTTP streams (radio, IPTV) the start offset is ignored and only the duration (`END − START`) is used, with a note in the status message.
- **Duration shorthand** for `/mpv_record` — e.g. `/mpv_record 30m` or `/mpv_record 1h` alongside the existing plain-seconds form.
- **Ahead-of-playback warning** — when the requested start time is ahead of the current mpv position (meaning the file may not be downloaded that far yet), the recording starts but the status message warns that the clip may be shorter than expected.

## [1.6.0] — 2026-06-21
### Added
- **IPTV (`/mpv_iptv <name>`)** — search 50 000+ live TV channels from the [iptv-org](https://github.com/iptv-org/iptv) public catalogue and stream them live via mpv. Results shown as inline buttons; channel logo sent as a photo card when streaming starts. `/mpv_iptv` with no args shows links to browse channels by country/category.

## [1.5.0] — 2026-06-21
### Added
- **Watch history** (`/history`) — paginated list of recently played items
  (newest first, up to 20 entries, 8 per page). Each row shows a type icon
  (🔗 URL / 📁 local file), the title, and a 🗑 delete button. Tapping the
  icon sends the raw URL or file path so you can copy it; tapping the title
  replays the item; tapping 🗑 removes it from history and refreshes in place.
  History persists across restarts.
- **`/history` alias** — shorter alternative to `/mpv_history` / `/mpv_recent`.
- **`state.delete_history_entry`** — removes one entry from the JSON state file
  by target URL/path.

### Fixed
- **Stale history indices after replay** — tapping a history entry moved it to
  position 0 (newest), making subsequent taps hit the wrong item. The keyboard
  is now refreshed immediately after each replay so indices stay current.
- **HLS streams shown as static thumbnail** — `_is_audio_only` used
  `vcodec or "none"` which treated Python `None` (HLS manifests don't expose
  per-format codec info) the same as the explicit string `"none"`. Streams where
  both `vcodec` and `acodec` are `None`/absent are now correctly treated as
  video-bearing (HLS mux); audio-only detection fires only when `vcodec=="none"`
  or when `vcodec` is absent but `acodec` is present (SoundCloud pattern).

## [1.3.1] — 2026-06-09
### Fixed
- **Recording A/V sync** — recorded video clips had audio roughly 80 ms ahead of
  the picture. The re-encode now drops B-frames (`-bf 0`, so the first frame
  starts at PTS 0), forces constant frame rate, and resamples the audio to lock
  it to the video clock.

## [1.3.0] — 2026-06-09
### Added
- **`/mpv_record`** — record what's playing and send it to the chat: the current
  video as an H.264 mp4 (re-encoded only when the source isn't already H.264,
  e.g. HEVC), or radio/audio as an Opus voice message. Toggle it from the
  now-playing panel (**⏺ Rec** / **⏺ Stop**) or the command; an optional
  `[secs]` sets a fixed length, and it auto-stops at 1 hour. Local files seek to
  the live position and capture in realtime; live streams capture going forward.

## [1.1.0] and earlier
Library browsing, link/YouTube streaming, internet radio, file forwarding, the
now-playing transport panel (seek-to-%, volume, speed, tracks), watch history /
continue, screenshots, sleep timer, loudness normalization, and the
health/doctor/scan tooling.

[1.9.0]: https://github.com/antlis/tg-mpv-bot/releases/tag/v1.9.0
[1.3.1]: https://github.com/antlis/tg-mpv-bot/releases/tag/v1.3.1
[1.3.0]: https://github.com/antlis/tg-mpv-bot/releases/tag/v1.3.0
