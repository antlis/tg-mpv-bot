# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A standalone Telegram bot that remote-controls a local `mpv` instance (play/pause/seek/volume/playlist
selection) over Telegram. No LLM/AI tokens are involved. The bot talks to mpv's JSON IPC socket
directly from Python; only *launching* a playlist spawns a process. Extracted from a larger "Hermes"
bot to run independently.

## Run / develop

```bash
# uv manages everything (pyproject.toml + uv.lock → ./.venv, which the
# systemd unit runs directly). NOTE: uv sync/uv run revert yt-dlp to the
# locked stable — re-bump via /update_ytdlp (the bot prefers the venv
# copy; nightly needed because YouTube outpaces stable releases).
uv sync
uv run bot.py                              # standard Telegram API
API_SERVER_URL=http://localhost:8082 uv run bot.py   # local Bot API server (2GB files)

# Tests + lint
uv run pytest                              # config (pytest.ini): testpaths=tests, asyncio_mode=auto
uv run ruff check .                        # config in ruff.toml

# Docker (host networking + X11 bind mounts)
docker compose up -d --build

# systemd user service
systemctl --user start tg-mpv-bot          # reads ~/.config/environment.d/99-tg-mpv-bot.conf
```

Required env: `BOT_TOKEN` (missing → `SystemExit` with a friendly message, not a traceback). Optional:
`ALLOWED_USERS` (comma-separated Telegram user IDs — **empty means open to everyone**, logged as a
warning), `API_SERVER_URL` + `API_LOCAL_FILES_DIR` (local Bot API server for 2GB Telegram-file
downloads; on this host it's tg-media-bot's server at :8082 with `TELEGRAM_LOCAL=true`, files read
from the `~/telegram-bot-api-data` bind mount — switching a token to/from a local server needs a
one-time cloud `logOut`), host paths `MPV_SOCKET` / `PLAYLIST_DIRS` / `VIDEOS_DIR` / `MPV_RUNNER` /
`DISPLAY`, and launch hooks `PRE_PLAY_HOOK` / `POST_PLAY_HOOK` (shell commands run around the mpv
spawn — WM glue like `i3-msg workspace 10` lives there, not in the bot), `YTDL_OPTIONS`
(comma-separated `key=value` passed to mpv as `--ytdl-raw-options` for every URL), and
`YTDL_COOKIES_BROWSER` (browser cookies applied **only** to gated hosts — Instagram/Facebook;
logged-in YouTube cookies make yt-dlp extraction hang, so never make cookies global). See
`.env.example`.

## Architecture

```
                            ┌─ src/ipc  ─▶ mpv JSON IPC (/tmp/mpv-socket)  pause/seek/vol/info
Telegram ─▶ bot.py ─▶ src/commands ─┤
            (polling)  (+ auth mw)  ├─ src/playlists ─▶ scan ~/Videos/*/playlists/*.m3u
                                    └─ src/player  ─▶ pkill -x mpv · pre-hook · spawn mpv · post-hook ─▶ X11
```

- `bot.py` — entry point. Acquires a single-instance `flock` (`src/lock.py`) before anything else (a
  2nd `python bot.py` exits with "already running" instead of fighting over the token). Builds the
  `Bot` (default `parse_mode=None`), registers the command menu (`_build_menu`), a `@dp.errors()`
  handler (logs + clears the callback spinner), and auth `outer_middleware` on **both** `message` and
  `callback_query` **only when `settings.is_restricted`**. Optionally starts `_scan_loop` when
  `SCAN_INTERVAL_MIN>0`. Switches to a local Bot API server when `API_SERVER_URL` is set.
- `src/config.py` — frozen `Settings` dataclass loaded once via `@lru_cache get_settings()`. **Single
  source of truth for all host paths.** Tests that exercise env must call `get_settings.cache_clear()`.
- `src/mpv_ipc.py` — `MpvClient(socket_path)`: opens a short-lived Unix-socket connection per command,
  writes one JSON line, and reads newline-delimited replies **skipping async `event` lines** until the
  one matching `request_id`. Raises `MpvNotRunning` (socket dead) / `MpvError` (mpv said not-success).
  `adjust_volume` clamps to 0–130. Pure I/O with an injectable path → testable against a fake server.
  Also holds `read_status()` (now-playing as JSON-friendly fields, the remote API's `GET /status`) and
  `CTL_ACTIONS`, the name→client-call table shared by the panel's `ctl:` callbacks and `POST /ctl`.
- `src/metadata.py` — optional TMDB v3 metadata (`TMDB_API_KEY`): classifies local playlists as
  single-entry movies vs multi-entry shows/cartoons, strips season/year markers from names, matches
  TMDB movie/TV search results, enriches matches with detail fields (runtime, genres, cast, rating,
  director/creator) via `append_to_response=credits`, caches versioned metadata/negative results plus
  posters under the state directory (`metadata_cache.json`, `posters/`), and maps mpv's current media
  path back to its playlist. Empty key = no network and the old text UI; failures degrade to text.
- `src/subtitles.py` — optional OpenSubtitles REST v1 subtitles for local media
  (`OPENSUBTITLES_API_KEY` + `OPENSUBTITLES_USERNAME` + `OPENSUBTITLES_PASSWORD`): derives the query
  from the playing filename plus optional TMDB metadata, caches downloads under
  `<state dir>/subtitles/`, and never blocks playback on failures. `mpv_ipc.MpvClient.add_subtitle`
  attaches the file with `sub-add`; `/subdelay` and the panel's `subdelay±` controls (shared
  `CTL_ACTIONS`) adjust `sub-delay`.
- `src/watch_state.py` — SQLite watch state (`watch_state.db` next to `state.json`) keyed by resolved
  local media path: progress checkpoints, watched flag, threshold rules (`RESUME_MIN` 30s, near-end
  >=90%), watched toggle, and Continue Watching / Next up selection from playlist order. `notify.py`
  records progress and marks natural EOF watched; `player.py` resumes playlists via
  `--playlist-start=<index>` + buffered seek (never global `--start` on a playlist) and direct files
  via `--start`; `commands.py` exposes Continue rows in `/library` (`cw:<token>`) and the panel
  `ctl:watched` toggle. URLs keep using `state.json` history/resume.
- `src/playlists.py` — `discover()` (case-insensitive **stable** sort so global indices stay valid
  between a `/library` render and a later `/play <n>`; scans `*.m3u` directly in a playlists dir
  **and one level of nested folders**, whose name becomes the playlist's `subcategory`), `find()`
  (numeric index OR case-insensitive substring), `validate()`/`missing_entries()` (the on-disk
  checker behind `/doctor`; resolves relative entries against the playlist's own dir, treats URLs
  as always-present), and `prettify()` (strips release/quality/source junk for **display only** —
  `Playlist.display` / button text; the raw `name` is what matching, callbacks and files use).
- `src/player.py` — the only part that spawns a process. `build_launch_command()` /
  `build_pipe_commands()` are pure helpers (use `MPV_RUNNER` if it exists, else plain `mpv`);
  `play_url()` streams a URL as `yt-dlp -o - | mpv -` (bare-URL messages and `/url` route here,
  gated by the anchored `_URL_RE`). **yt-dlp must do the fetching itself** — handing mpv resolved
  stream URLs or using mpv's ytdl hook breaks on IP-locked/client-bound CDN URLs (googlevideo) and
  on split-brain proxy egress; the pipe is the one shape that matches a plain download. The venv's
  yt-dlp (pip-installed nightly) is preferred over the system one; title arrives via
  `--print-to-file` during the same invocation; yt-dlp/mpv output → `/tmp/tg-mpv-bot-{ytdl,mpv}.log`.
  A `start` offset is never passed as `--start` to the pipe (a pipe isn't seekable, so mpv drops it
  silently) — `seek_when_buffered()` retries an absolute IPC seek until the demuxer cache has read
  past the target, giving up at 30 s or as soon as *our* mpv exits; the direct/ytdl-hook/resolved
  launches do get `--start` in their argv (non-YouTube got no offset at all before) and the same
  retry as a backstop.
  `play()` does `pkill -x mpv`,
  runs the optional `PRE_PLAY_HOOK` shell command, then a detached
  `Popen(..., start_new_session=True)` — the Python-native equivalent of the old `setsid` detachment
  for non-TTY contexts (asyncio/systemd) — then `POST_PLAY_HOOK`. Hooks get `PLAYLIST` /
  `PLAYLIST_NAME` / `MPV_SOCKET` / `DISPLAY` in their env; failures are logged, never fatal (15s
  timeout). **Never hardcode `I3SOCK`** — the i3 socket path embeds i3's PID and goes stale on every
  reboot (the old built-in switch broke exactly this way); `i3-msg` in a hook finds the socket via X11.
- `src/plugins.py` / `src/browser.py` — ported from tg-media-bot. For non-YouTube URLs `player._launch_non_youtube`
  runs **plugins** (`PLUGIN_DIR`, `.py` with `match()`/`resolve()`; private ones are git-ignored under
  `./plugins`, mounted at `/plugins` in Docker) first → mpv plays the resolved URL with referer/headers
  (`build_resolved_command`). Otherwise the mpv ytdl-hook launches and is watched ~12s (resolved launches ~6s); a non-zero exit is a load
  failure → `UrlPlaybackError` with mpv's log tail, or, when enabled, the **headless-Chromium fallback** (`browser.resolve_media_url`, Playwright) sniffs the media request and
  mpv plays that. Chromium is opt-in in the image (`INSTALL_BROWSER=true` build arg; `PLAYWRIGHT_BROWSERS_PATH`
  is fixed at `/ms-playwright` because compose overrides `HOME`). If both fail → `UrlPlaybackError`.
- `src/download.py` — backs the panel's 📥 button (`ctl:upload` → `commands._upload_current`). `resolve_source`
  picks a library file (mpv `path`) or the URL the user sent (history[0]); URLs are fetched with yt-dlp
  (`--progress-template` → throttled `PROG|` lines → `█░` bar) then sent via `send_video`/`send_document`
  (non-mp4 containers go as documents). Bot API has no upload-progress callback → heartbeat only. Limit: 50 MB
  cloud, 2000 MB with `API_SERVER_URL`. One transfer at a time (`_upload_lock`). `ENABLE_UPLOAD=false` hides the button. `ffmpeg` is opt-in in the image (`INSTALL_FFMPEG=true`); without it
  `build_download_command` asks yt-dlp for a pre-merged single-file format instead.
- `src/keyboards.py` — inline-keyboard builders for `/library`: **category → (subcategory) →
  paginated playlist buttons** (`PER_PAGE=8`). Flat categories (no subcategories) jump straight to the
  playlist list; categories with subcategories (tutorials → provider) show a subcategory menu first.
  Pure helpers (`categories`/`subcategories`/`indices_for`/`page_*`) are unit-tested. **Index-based**
  callback grammar (stable for a fixed library): `cats`, `c:<ci>[:<page>]`, `s:<ci>:<si>[:<page>]`,
  `pl:<global_index>`, `mplay:<global_index>`, `mback`, `noop`.
- `src/commands.py` — handlers push blocking IPC/subprocess work to `asyncio.to_thread`. `_ipc()`
  centralizes error→message translation. Play buttons carry the **global** playlist index. `/info`
  posts the **now-playing panel** (`now_playing_keyboard` + `_status_text`), as a photo panel with
  the TMDB poster above the controls when metadata resolves; `pl:` taps open a photo media card
  (`mplay:` starts it, `mback` closes it), while the `ctl:<action>` callbacks (`cb_ctl`, dispatched
  via `CTL_ACTIONS`) run an IPC op then edit the panel/caption in place.
  `/fix` calls `generate.repair_playlists`. The playlist scan is cached (`_all_playlists`,
  `refresh_cache`).
- `src/generate.py` — idempotent playlist creation (`generate_missing` → `generate_flat`/
  `generate_nested`, never overwrites, skips items already covered) behind `/scan`; plus
  `repair_playlists` (re-point missing entries by unique basename, prune the rest, `.m3u.bak` backup)
  behind `/fix`.
- `src/lock.py` — `acquire(path)` exclusive `flock`; raises `AlreadyRunning` if a second instance starts.
- `src/miniapp.py` + `src/static/mini/` — optional **Telegram Mini App** UI at `/mini/` and JSON API
  (`/mini/api/me|library|status|play|ctl|history`, `/mini/art/*`) served by its own aiohttp listener
  (`MINI_APP_BIND`, default `127.0.0.1:8086`). Authenticated with Telegram WebApp `initData` HMAC
  using `BOT_TOKEN` plus `ALLOWED_USERS`; UI/static/art/API are gated by a signed session cookie
  (browser link from `/mini`) or `initData`; `MINI_APP_URL` enables the listener, `/mini` command, and
  persistent chat menu button. `MINI_APP_URL` does not use `REMOTE_PLAY_TOKEN`. Keep the listener on
  localhost/LAN/Tailscale and put a private HTTPS reverse proxy in front for Telegram.
- `src/remote.py` — the **remote play API** (`POST /play`, `GET /status`, `POST /ctl`, `/queue`; aiohttp),
  started from `bot.py:main()` for `REMOTE_PLAY_TOKEN`. One bearer-token middleware guards every remote
  route (`hmac.compare_digest`), default bind `127.0.0.1:8085` (`REMOTE_PLAY_BIND`), `http(s)` URLs only
  (mpv also opens files, `ytdl://`, `edl://`), one launch at a time (`_play_lock`), unexpected errors
  never echoed. `/play` calls `player.play_url` (so hooks, history and resume match a Telegram link)
  and answers when playback has started. `/status` answers with `MpvClient.read_status()` (`503` while
  mpv is down); `/ctl` takes `{"action": …}` from `mpv_ipc.CTL_ACTIONS` — the panel's own table — plus
  `seek`, `audio_track` and `sub_track`, and answers `400`/`503`/`422`.
- `src/remote_queue.py` — the queue behind `POST /play` with `urls`. The bot streams one link per mpv (a
  yt-dlp pipe), so there is no mpv playlist: a task per queue polls `MpvClient.read_status` and starts the next
  link when mpv vanishes within `NEAR_END` seconds of the end of a video. `player._stop_current` bumps
  `playback_epoch()`, so any other launch ends the queue; `stop` and a single `/play` cancel it. `next`/`prev`
  go through `mpv_ipc.queue_skip` (set here) before falling back to mpv's playlist. `play_lock` is shared
  with `/play`. `POST /queue` appends links to the running queue (`PlayQueue.append`, `MAX_TOTAL`).

## Running it (operational)

- **Exactly one instance may poll.** Telegram allows a single long-poll per token; a second
  `python bot.py` makes both fight with `TelegramConflictError: terminated by other getUpdates request`,
  and taps land on whichever instance wins — often presenting as a "hang". Run via
  `systemctl --user {restart,status} tg-mpv-bot` **only**; never also launch it by hand. To check for
  strays: `pgrep -af bot.py`.
- **Reading logs:** `journalctl --user -u tg-mpv-bot` shows nothing on this host; use
  `journalctl --user-unit tg-mpv-bot` (or `journalctl _PID=$(systemctl --user show tg-mpv-bot -p MainPID --value)`).
- The media library is on a spinning external disk (`/mnt/EHDDSG-4`); `commands._all_playlists()` caches
  `discover()` and only re-scans on `/library` `/play` `/doctor` (not per button tap).

## Things to know before editing

- Adding a command touches **four** in-sync places: a handler in `src/commands.py`, the menu in
  `bot.py:_build_menu()`, the help text in `cmd_help`, and the README command table.
- The now-playing panel's `ctl:<action>` callbacks are one more callback grammar alongside
  `cats`/`c:`/`s:`/`pl:`/`noop` and the episode picker's `ep:<n>`/`eps:<page>`; `CTL_ACTIONS`
  (in `src/mpv_ipc.py`) maps each action to an `MpvClient` call and is shared with the remote API's
  `POST /ctl`, so a control is added in exactly one place. (`ep:` indexes mpv's *live* playlist, not
  the library.)
- All host assumptions now flow from `src/config.py` env vars. The deploy files (`docker-compose.yml`,
  `tg-mpv-bot.service`) still set concrete values (`PRE_PLAY_HOOK=i3-msg workspace 10`, `DISPLAY=:0`,
  `%h`/`${HOME}`-relative paths)
  and must agree with them.
- The bot does not start mpv itself except via `src/player.play()`. IPC commands surface
  "mpv is not running" when the socket is dead.

## Issues

Use the software-factory format so an agent can pick up an issue without asking for missing details.
Bodies use `##` sections in this order (GitHub forms: `.github/ISSUE_TEMPLATE/bug.yml`, `feature.yml`):

- `## Problem` — what is wrong or missing, current behavior and scope. Bugs add
  `## Reproduction`, `## Expected behavior` and `## Actual behavior`.
- `## Acceptance criteria` — observable results that make the issue done.
- `## Affected surface` — modules, handlers, keyboards, config, docs or packaging touched.
- `## Constraints` — safety and scope limits (fixture-only tests with mocked mpv/IPC and Telegram,
  no real tokens or account data, no network in unit tests, nothing blocking the asyncio event loop).
- `## Verification` — unit tests, fixtures, manual Telegram checks or measurements expected.
- `## Notes` / `## References` — optional background, design detail, related issues and docs.

Keep titles imperative and specific. Describe the desired behavior directly; do not name or compare
against other apps or competitors. Write `Not specified — needs triage.` for unknown fields instead
of inventing requirements; an issue is ready for factory work only when every required section is
filled.

## Software factory

When the user says **launch software-factory** (or asks to run an issue through the factory), execute
the complete loop below; the full playbook is in
`~/Documents/vault/ai/playbooks/software-factory.md` (read it when available).

1. **Pick/triage:** prefer an open `factory:ready` issue on the
   [tg-mpv-bot roadmap board](https://github.com/users/antlis/projects/4); every required issue section
   must be filled. If none are ready, propose the next triaged tickets (roadmap/reliability) or fill
   missing issue sections before implementing.
2. **Implement:** use a dedicated git worktree and branch off `master` named
   `factory/<issue>-<slug>`; never edit the user's active worktree or share one between agents.
   Follow the architecture and testing rules in this file, update `CHANGELOG.md` and docs for
   user-visible changes, and run targeted checks (`uv run ruff check .`,
   `uv run pytest <targeted tests>`). Unit tests must mock mpv IPC and Telegram; never use real
   tokens or live network calls.
3. **PR:** commit the work, push the branch, open a PR whose body includes `Closes #<issue>`, mark
   it ready for review (`gh pr ready <PR>`) so the OpenCode workflow runs, and set the issue's
   project status to **In review**.
4. **Review loop:** run `python3 scripts/factory_review.py <PR> --wait --json` and wait for a verdict
   for the current head SHA. Only exit `0` (clean) for the current head counts. On findings, fix
   every finding, rerun targeted checks, commit and push; the push starts a new review for the new
   head, then repeat. Never stop with unresolved review findings; keep fixing until the current head
   is clean. Only stop for a human when review is unavailable or a finding requires a product
   decision, and surface the exact finding. Draft/unavailable/error/pending timeouts are blockers:
   comment them and stop.
5. **QA:** once review is clean for the current head, the `review-gate` check is green, and required
   CI (`test (3.11)`, `test (3.12)`, `test (3.13)`, `nix`) is green, run
   `python3 scripts/factory_qa.py <PR>`. It posts/updates one
   sticky PR comment (`<!-- factory-qa -->`) with the head-bound review verdict, CI checks,
   mergeability, linked issue acceptance criteria and blockers. Exit `0` passed, `1` failed,
   `2` pending, `3` error; re-running replaces the report for the current head. Set the issue to
   **Ready for QA** only on exit `0`; failed/pending QA goes back to the implementer or waits.
6. **Approval gate:** when presenting **Ready for QA**, show the issue's **Acceptance criteria**
   checklist verbatim, the QA verdict, required CI results, and any manual Telegram/runtime
   verification performed on the homelab production bot and actual TV (for example a
   playback/panel check or screenshot path); say which checks demonstrate the feature and each
   criterion. Ask **"OK to merge?"** Never merge or move the issue to **Done** without explicit
   human approval; silence or a passing report is not approval.
7. **Merge:** on explicit approval, verify every acceptance criterion against the QA evidence,
   tests and manual checks; tick the verified criteria on the issue and in the sticky PR QA report
   comment; merge with a merge commit (`gh pr merge <PR> --merge`); move the issue to **Done** and
   pull `master`. Suggest the next tickets to work on (prefer `factory:ready`) so delivery continues
   as a non-stop loop.
8. **Release:** never release or tag automatically. Releases are a separate task the human commands
   after deciding enough features are ready.

### Manual QA on homelab (actual TV)

Manual and playback QA uses the **production bot on the homelab**, never a separate test bot or a
second poller.

- Rebuild/deploy the branch on `homelab-ts` (the homelab host running `tg-mpv-bot` as a user
  service), restart the production service, and run targeted host checks there when host-specific
  behavior matters.
- Verify display access before judging TV output:
  ```bash
  ssh homelab-ts 'export DISPLAY=:0 XAUTHORITY=/run/user/$(id -u)/gdm/Xauthority; import -window root /tmp/tg-mpv-qa.png; file /tmp/tg-mpv-qa.png; rm -f /tmp/tg-mpv-qa.png'
  ```
  On 2026-12-27 this returned `PNG image data, 1360 x 768` from the TV display. Capture a screenshot
  at the moment under test when playback/panel evidence is needed, then remove the temp file.
- Do the Telegram interaction in the production bot chat and record the command/result or
  screenshot path in the PR/QA report.
- Never run `bot.py` by hand alongside the systemd service (`systemctl --user status tg-mpv-bot`),
  and never start a separate test bot.

## Automated review loop

The OpenCode review workflow (`.github/workflows/opencode-review.yml`) posts a sticky PR comment
(`No findings.` or `## High/Medium/Low`) and a `review-gate` check. The gate fails on findings,
a missing/failed review, drafts/fork PRs without a review, or an unrecognized verdict; require
`review-gate` in branch protection on the default branch so findings cannot be merged. It only
reviews non-draft PRs. It needs the repository secret `OPENCODE_API_KEY`; set repository variable
`OPENCODE_MODEL` to override the model. After pushing, wait for the verdict for the current head
SHA with:

```bash
python3 scripts/factory_review.py <PR> --wait --json
```

Exit codes: `0` clean, `1` findings (the review body is printed), `2` pending/timeout, `3`
draft/failed/unavailable/unknown. Treat only exit 0 for the current head as clean, and mark a
draft PR ready (`gh pr ready <PR>`) once local checks pass so review can run. On findings, fix
every finding, rerun the targeted checks, commit and push; the push triggers a new review. Never
stop with unresolved review findings; keep fixing until the current head is clean. Only stop for a
human when review is unavailable or a finding requires a product decision. Move the issue to
**Ready for QA** only when the review is clean for the current head and required CI is green;
never merge automatically.

After review is clean, run `python3 scripts/factory_qa.py <PR>`. It updates one sticky PR comment
(`<!-- factory-qa -->`) with the head-bound review/CI gates, mergeability, linked issue acceptance
criteria and blockers. Exit `0` passed, `1` failed, `2` pending, `3` error; re-running replaces the
comment for the current head. Move the issue to **Ready for QA** only on exit `0`; failed/pending QA
goes back to the implementer or waits. Once QA passes and the issue is Ready for QA, stop and ask
the human `OK to merge?`, showing the issue's **Acceptance criteria** checklist verbatim alongside
the QA verdict and any manual-only checks performed on the homelab production bot/TV, so they can
double-check before approving. Never merge or move the issue to Done until the human explicitly
confirms; silence or a passing report is not approval.

When the human approves merging, verify every **Acceptance criteria** point against the QA evidence,
tests and manual checks, tick the verified criteria on the issue **and in the sticky PR QA report
comment** (`<!-- factory-qa -->`) so both show checked boxes, merge the PR with a merge commit
(`gh pr merge <PR> --merge`), move the issue to **Done** and pull `master`. Do not release or tag
unless separately commanded: releases are a separate task once the human decides enough features
are ready. After the merge, suggest the next tickets to work on (prefer `factory:ready`, then
roadmap/triage) so ticket delivery stays non-stop.

## Conventions

- Minimal, surgical changes; match the surrounding style and comment density.
- Don't commit or push unless asked.
</content>
</invoke>
