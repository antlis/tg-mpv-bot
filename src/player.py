"""Launching mpv — the one part that genuinely needs the shell/subprocess.

Everything else (pause/seek/volume/info) goes straight to the IPC socket via
:mod:`src.mpv_ipc`. Here we kill any running mpv, run the user's pre-play
hook (window-manager glue like ``i3-msg workspace 10`` lives there, not in
the bot), start a detached mpv on the chosen playlist, then run the
post-play hook.

Binaries are resolved to absolute paths and a sane PATH is handed to the child
process: under a systemd user service the inherited PATH can be minimal (it
may not contain ``/usr/bin`` at all), so relying on it would break ``pkill`` /
``mpv`` / ``i3-msg`` lookups.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

from . import browser, plugins, state, watch_state
from .config import Settings
from .mpv_ipc import MpvClient, MpvError, MpvNotRunning

logger = logging.getLogger(__name__)

_SEARCH_DIRS = ["/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"]


def _which(name: str) -> str | None:
    """Locate a binary, falling back to standard dirs when PATH is minimal."""
    found = shutil.which(name)
    if found:
        return found
    for d in _SEARCH_DIRS:
        cand = os.path.join(d, name)
        if os.path.exists(cand):
            return cand
    return None


def _augmented_path() -> str:
    """Current PATH plus the standard bin dirs (so the runner can find mpv)."""
    parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    for d in _SEARCH_DIRS:
        if d not in parts and os.path.isdir(d):
            parts.append(d)
    return os.pathsep.join(parts)


def _mpv_base(settings: Settings) -> str:
    """The mpv binary (or wrapper) to launch.

    Uses ``MPV_RUNNER`` if it exists (the original ``/tmp/mpv-runner.sh``
    wrapper), otherwise falls back to ``mpv`` (resolved absolutely) so the bot
    works even when the wrapper hasn't been recreated after a reboot.
    """
    runner = settings.mpv_runner
    return (
        runner
        if runner and Path(runner).is_file() and os.access(runner, os.X_OK)
        else (_which("mpv") or "mpv")
    )


# Prefer English audio and subtitles whenever a file/stream offers them.
LANG_ARGS = ["--alang=en,eng", "--slang=en,eng"]


def build_launch_command(
    settings: Settings, playlist: Path, *, playlist_start: int | None = None
) -> list[str]:
    """Construct the argv for launching mpv on ``playlist``.

    No ``setsid`` prefix is needed — ``Popen(start_new_session=True)`` detaches.
    ``playlist_start`` selects the initial entry (0-based); position resume is
    done over IPC after launch because mpv's ``--start`` applies to every
    playlist entry, not just the first.
    """
    cmd = [
        _mpv_base(settings),
        f"--playlist={playlist}",
        f"--input-ipc-server={settings.mpv_socket}",
        "--force-window",
        *LANG_ARGS,
        "--save-position-on-quit",  # resume each file where you left off
    ]
    if playlist_start:
        cmd.append(f"--playlist-start={playlist_start}")
    return cmd


# Hosts that require a logged-in session for most content. Browser cookies
# are applied ONLY here: with YouTube, account cookies make yt-dlp stall on
# bot checks (observed as mpv hanging at "? / ?" then dying), so a global
# cookies option would break the common case to serve the rare one.
GATED_HOSTS = ("instagram.com", "facebook.com", "fb.watch")


def _is_gated_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in GATED_HOSTS)


_YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "music.youtube.com")


def _is_youtube_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in _YOUTUBE_HOSTS)


def _ytdl_cli_args(settings: Settings, url: str) -> list[str]:
    """Translate the YTDL_* settings into yt-dlp CLI flags.

    Network-pinning options (force-ipv4 etc.) apply to **YouTube only**:
    they exist to keep the pipe's fetches on the proven proxy path. For
    everything else the probe must use the same default network stack mpv
    will fetch with — some CDNs embed the requesting IP in the minted URL
    and reject a fetch whose egress differs from the minting request.
    """
    args: list[str] = []
    youtube = _is_youtube_url(url)
    for opt in filter(None, settings.ytdl_options.split(",")):
        key, _, value = opt.partition("=")
        if not youtube and key in _NETWORK_KEYS:
            continue
        args.append(f"--{key}")
        if value:
            args.append(value)
    if not youtube and settings.media_proxy and _proxy_reachable(settings.media_proxy):
        # mint stream URLs from the same egress mpv will fetch them over
        args += ["--proxy", settings.media_proxy]
    elif not youtube and settings.media_proxy:
        logger.warning("Proxy %s unreachable — probing without proxy", settings.media_proxy)
    if settings.ytdl_cookies_browser and _is_gated_host(url):
        args += ["--cookies-from-browser", settings.ytdl_cookies_browser]
    return args


# YTDL_OPTIONS keys that describe how to *reach* the network rather than how
# to extract — these must survive into escalation retries (falling back to a
# dead address family would just trade one failure for another).
_NETWORK_KEYS = {"force-ipv4", "force-ipv6", "proxy", "source-address", "socket-timeout"}


_proxy_cache: dict[str, bool] = {}


def _proxy_reachable(proxy: str) -> bool:
    """Check if a proxy is reachable (cached — one check per process lifetime)."""
    if not proxy:
        return True
    if proxy in _proxy_cache:
        return _proxy_cache[proxy]
    try:
        import socket
        from urllib.parse import urlparse

        parsed = urlparse(proxy)
        host = parsed.hostname or ""
        port = parsed.port or 8080
        sock = socket.create_connection((host, port), timeout=3)
        sock.close()
        reachable = True
    except Exception:
        reachable = False
    _proxy_cache[proxy] = reachable
    if not reachable:
        logger.warning("Proxy %s unreachable — probing without proxy", proxy)
    return reachable


def _network_cli_args(settings: Settings) -> list[str]:
    args: list[str] = []
    for opt in filter(None, settings.ytdl_options.split(",")):
        key, _, value = opt.partition("=")
        if key in _NETWORK_KEYS:
            args.append(f"--{key}")
            if value:
                args.append(value)
    return args


def _ytdlp_bin() -> str | None:
    """Prefer the venv's yt-dlp: YouTube breaks faster than distro releases,
    so a nightly is pip-installed next to the bot's interpreter."""
    venv_ytdlp = Path(sys.executable).parent / "yt-dlp"
    return str(venv_ytdlp) if venv_ytdlp.exists() else _which("yt-dlp")


class UrlPlaybackError(Exception):
    """Raised when a URL cannot be prepared for playback (user-facing msg)."""


# probe_url raises this reason when the URL is a playlist/channel/listing —
# callers can then offer probe_listing()'s entries instead of an error.
PLAYLIST_URL = "__playlist_url__"


# YouTube breaks extraction every few months; stable releases lag the fix.
NIGHTLY_URL = (
    "https://github.com/yt-dlp/yt-dlp-nightly-builds/releases/latest/download/yt-dlp.tar.gz"
)


def ytdlp_version() -> str | None:
    """Installed yt-dlp version (venv copy preferred), or ``None``."""
    binary = _ytdlp_bin()
    if binary is None:
        return None
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30)
        return out.stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _installer_command() -> list[str] | None:
    """How to install into the bot's venv: ``uv pip`` (uv venvs ship no pip)
    or the venv's own pip as a fallback."""
    uv = _which("uv") or (str(p) if (p := Path.home() / ".local/bin/uv").exists() else None)
    if uv:
        return [uv, "pip", "install", "--python", sys.executable]
    pip = Path(sys.executable).parent / "pip"
    if pip.exists():
        return [str(pip), "install"]
    return None


def update_ytdlp(timeout: float = 300) -> str:
    """Update the venv's yt-dlp to the latest nightly; returns a status line.

    Behind ``/update_ytdlp`` so the fix for the next YouTube breakage is
    one Telegram tap instead of a shell session. Installs into the bot's own
    venv (which :func:`_ytdlp_bin` prefers) — never touches the system one.
    Note: a later ``uv sync``/``uv run`` reverts to the locked stable
    release; just run this again after.
    """
    installer = _installer_command()
    if installer is None:
        return "❌ Neither uv nor a venv pip found — can't install"

    def version() -> str:
        return ytdlp_version() or "none"

    old = version()
    try:
        result = subprocess.run(
            [*installer, "--quiet", "--upgrade", NIGHTLY_URL],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return f"❌ pip timed out after {timeout:.0f}s"
    if result.returncode != 0:
        return f"❌ pip failed: {result.stderr.strip()[-300:]}"
    new = version()
    if new == old:
        return f"✅ yt-dlp already up to date ({new})"
    return f"✅ yt-dlp updated: {old} → {new}"


_INFO_JSON = "tg-mpv-bot-info.json"  # one play at a time → fixed, self-cleaning

# Transient network errors (Qrator anti-bot etc.) get a short-delay retry.
_PROBE_RETRIES = 2  # additional attempts after the initial one
_PROBE_RETRY_DELAY = 2  # seconds between retries


# Errors that no retry can fix — fail fast, don't waste a slow second probe.
_TERMINAL_ERRORS = (
    "Video unavailable",
    "Private video",
    "This live event will begin",
    "has been removed",
    "is not a valid URL",
    "Unsupported URL",
    PLAYLIST_URL,  # sentinel: the URL is a listing, not a single video
)


def _should_escalate(error: str) -> bool:
    """Retry with stock client + cookies? Anything that smells like client
    degradation (bot checks, missing formats) qualifies — YouTube cycles
    failure modes on flagged IPs, so matching one exact message is a trap."""
    return not any(t in error for t in _TERMINAL_ERRORS)


# Errors caused by transient network issues (flaky CDNs, anti-bot layers
# dropping TLS connections).  Worth a retry with a short delay.
_TRANSIENT_ERRORS = (
    "SSL:",
    "UNEXPECTED_EOF",
    "Connection reset",
    "Connection refused",
    "timed out",
    "RemoteDisconnected",
)


def _is_transient(error: str) -> bool:
    """Retryable network/SSL error?  Anti-bot layers (e.g. Qrator on Rutube)
    randomly drop TLS connections, causing intermittent probe failures."""
    return any(t in error for t in _TRANSIENT_ERRORS)


def _run_probe(
    settings: Settings, url: str, extra_args: list[str], timeout: float
) -> tuple[dict | None, str]:
    """One yt-dlp -j attempt; returns ``(info, "")`` or ``(None, reason)``."""
    cmd = [
        _ytdlp_bin() or "yt-dlp",
        "--no-warnings",
        "--no-playlist",
        "-j",
        "-f",
        settings.ytdl_format,
        *extra_args,
        "--",
        url,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env={**os.environ, "PATH": _augmented_path()},
        )
    except subprocess.TimeoutExpired:
        return None, f"site did not respond within {timeout:.0f}s (rate-limited?)"
    except OSError as exc:
        return None, str(exc)
    lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
    if len(lines) > 1:
        # -j prints one JSON object per entry: this URL is a whole listing
        return None, PLAYLIST_URL
    try:
        return json.loads(result.stdout), ""
    except ValueError:
        reason = result.stderr.strip().splitlines()[-1:] or ["unknown error"]
        return None, reason[0][:200]


def probe_url(
    settings: Settings,
    url: str,
    timeout: float = 120,
    progress: Callable[[str], None] | None = None,
) -> tuple[dict, Path]:
    """One yt-dlp extraction: returns the info dict + its JSON on disk.

    The saved JSON feeds ``--load-info-json`` downloads, so the actual
    streaming spawns do zero network extraction — they reuse the minted URLs
    immediately. Raises :class:`UrlPlaybackError` with a user-facing message
    on failure.

    Escalation (same shape as tg-media-bot's geo-retry): the first attempt
    runs cookie-less with the fast YTDL_OPTIONS — logged-in YouTube cookies
    stall *normal* extraction, so they must not be the default. When that
    fails with anything non-terminal (bot-check demand, missing formats —
    YouTube cycles failure modes on flagged IPs), retry once with stock
    client args plus browser cookies if configured.

    Transient network errors (SSL EOF, connection reset — common with
    anti-bot layers like Qrator on Rutube) trigger a short-delay retry
    before giving up.
    """
    if _ytdlp_bin() is None:
        raise UrlPlaybackError("yt-dlp is not installed on the host")
    fast_args = _ytdl_cli_args(settings, url)
    last_reason = ""
    for attempt in range(1 + _PROBE_RETRIES):
        if attempt > 0:
            logger.info(
                "Probe retry %d/%d (%s) for %s", attempt, _PROBE_RETRIES, last_reason[:60], url
            )
            if progress:
                progress("retrying")
            time.sleep(_PROBE_RETRY_DELAY)

        info, reason = _run_probe(settings, url, fast_args, timeout)

        if info is None and _should_escalate(reason) and _is_youtube_url(url):
            # Escalation (stock args + cookies) only helps YouTube where
            # failure modes cycle on flagged IPs.  For other sites it just
            # adds extra requests that worsen rate-limiting (Qrator, etc).
            stock_args = _network_cli_args(settings)
            if settings.ytdl_cookies_browser:
                stock_args += ["--cookies-from-browser", settings.ytdl_cookies_browser]
            if stock_args != fast_args:
                logger.info(
                    "Probe failed (%s) — escalating with stock args for %s", reason[:80], url
                )
                if progress:
                    progress("escalating")
                info, reason = _run_probe(settings, url, stock_args, timeout)

        if info is not None:
            break
        last_reason = reason
        if not _is_transient(reason):
            break

    if info is None:
        raise UrlPlaybackError(last_reason)
    info_path = Path(tempfile.gettempdir()) / _INFO_JSON
    info_path.write_text(json.dumps(info))
    return info, info_path


def build_file_command(
    settings: Settings, path: Path, title: str, *, start: float | None = None
) -> list[str]:
    """argv for playing a single local file (not a playlist)."""
    cmd = [
        _mpv_base(settings),
        str(path),
        f"--input-ipc-server={settings.mpv_socket}",
        "--force-window",
        *LANG_ARGS,
        "--save-position-on-quit",
        f"--force-media-title={title}",
    ]
    if start and start > 0:
        cmd.append(f"--start={int(start)}")
    return cmd


def _launch_file(settings: Settings, path: Path, title: str, resume: float) -> None:
    env = _hook_env(settings, str(path), title)
    cmd = build_file_command(settings, path, title, start=resume or None)
    _kill_and_launch(settings, cmd, env)
    state.record_last_played(settings.state_file, path, name=title)


def play_file(settings: Settings, path: Path, title: str) -> None:
    """Play one local file (sync — call from a worker thread/CLI)."""
    db_file = watch_state.db_path(settings.state_file)
    resume = watch_state.resume_for_media(db_file, path)
    _launch_file(settings, path, title, resume)


async def play_file_async(settings: Settings, path: Path, title: str) -> None:
    """Async file launch: offloads watch lookup and blocking launch work."""
    db_file = watch_state.db_path(settings.state_file)
    resume = await asyncio.to_thread(watch_state.resume_for_media, db_file, path)
    await asyncio.to_thread(_launch_file, settings, path, title, resume)


def search_youtube(settings: Settings, query: str, n: int = 5) -> list[dict]:
    """Top-``n`` YouTube results as ``{id, title, duration, channel}`` dicts.

    ``--flat-playlist`` keeps it to one cheap search request (no per-video
    extraction). Raises :class:`UrlPlaybackError` with a user-facing reason.
    """
    ytdlp = _ytdlp_bin()
    if ytdlp is None:
        raise UrlPlaybackError("yt-dlp is not installed on the host")
    cmd = [
        ytdlp,
        "--no-warnings",
        "-j",
        "--flat-playlist",
        *_network_cli_args(settings),
        f"ytsearch{n}:{query}",
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env={**os.environ, "PATH": _augmented_path()},
        )
    except subprocess.TimeoutExpired:
        raise UrlPlaybackError("YouTube search timed out") from None
    except OSError as exc:
        raise UrlPlaybackError(str(exc)) from exc
    results = []
    for line in result.stdout.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("id"):
            thumbs = e.get("thumbnails") or []
            results.append(
                {
                    "id": e["id"],
                    "title": e.get("title") or e["id"],
                    "duration": e.get("duration"),
                    "channel": e.get("channel") or e.get("uploader") or "",
                    "thumb": thumbs[-1]["url"] if thumbs else None,  # largest last
                }
            )
    if not results:
        reason = result.stderr.strip().splitlines()[-1:] or ["no results"]
        raise UrlPlaybackError(reason[0][:200])
    return results


def build_fetch_command(
    settings: Settings, info_path: Path, format_id: str | None = None
) -> list[str]:
    """argv for one yt-dlp stream-to-stdout download from saved info JSON.

    yt-dlp must do ALL the network fetching (exactly like a plain download):
    every quirk of modern CDNs — IP-locked URLs, client-bound User-Agents,
    PO-token formats — is handled by the one tool that keeps up with them.
    Handing mpv (or ffmpeg) stream URLs breaks whenever the CDN treats their
    fetch differently from yt-dlp's, which googlevideo on this host does.
    """
    cmd = [
        _ytdlp_bin() or "yt-dlp",
        "--no-warnings",
        "--load-info-json",
        str(info_path),
        "-o",
        "-",
        # The probe minted the URLs over this network path; fetching over a
        # different one (e.g. v6 when the URLs are bound to the v4 proxy IP)
        # gets tarpitted by IP-locked CDNs.
        *_network_cli_args(settings),
    ]
    if format_id:
        cmd += ["-f", format_id]
    return cmd


_SUB_PREFIX = "tg-mpv-sub"  # subtitle files in tmp: tg-mpv-sub.<lang>.vtt


def build_subs_command(settings: Settings, info_path: Path) -> list[str]:
    """argv to fetch subtitles for the probed video (no re-extraction)."""
    return [
        _ytdlp_bin() or "yt-dlp",
        "--no-warnings",
        "--load-info-json",
        str(info_path),
        "--skip-download",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs",
        settings.ytdl_sub_langs,
        *_network_cli_args(settings),
        *(
            ["--proxy", settings.media_proxy]
            if settings.media_proxy and _proxy_reachable(settings.media_proxy)
            else []
        ),
        "-o",
        str(Path(tempfile.gettempdir()) / _SUB_PREFIX),
    ]


def fetch_subtitles(settings: Settings, info: dict, info_path: Path) -> list[Path]:
    """Download subtitle files for the probed stream; best-effort.

    Skipped entirely when the info dict advertises no subtitles (saves a
    spawn) or YTDL_SUB_LANGS is empty. mpv reads the resulting .vtt
    natively — no conversion step, no ffmpeg dependency.
    """
    if not settings.ytdl_sub_langs:
        return []
    if not (info.get("subtitles") or info.get("automatic_captions")):
        return []
    tmp = Path(tempfile.gettempdir())
    for old in tmp.glob(f"{_SUB_PREFIX}*"):
        old.unlink(missing_ok=True)
    try:
        subprocess.run(
            build_subs_command(settings, info_path),
            capture_output=True,
            timeout=45,
            check=False,
            env={**os.environ, "PATH": _augmented_path()},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Subtitle fetch failed: %s", exc)
        return []
    return sorted(tmp.glob(f"{_SUB_PREFIX}*"))[:3]  # a few tracks is plenty


# Artwork for audio-only playback: a black TV is a wasted TV.
_ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"
_RADIO_PLACEHOLDER = _ASSETS_DIR / "radio-placeholder.png"
_COVER_PATH = Path(tempfile.gettempdir()) / "tg-mpv-cover.img"


def _station_art_url(stream_url: str) -> str | None:
    """Derive official channel art where the pattern is known (SomaFM)."""
    m = re.match(r"https?://somafm\.com/([a-z0-9]+)\.pls", stream_url)
    if m:
        # matches 44/46 channels; the rest 404 → placeholder fallback
        return f"https://api.somafm.com/logos/512/{m.group(1)}512.jpg"
    return None


def _fetch_cover(settings: Settings, art_url: str | None) -> Path | None:
    """Download station/track art (best-effort); fall back to the bundled
    placeholder so audio playback always has *something* on screen."""
    if art_url:
        from urllib.request import ProxyHandler, Request, build_opener

        handlers = (
            [ProxyHandler({"http": settings.media_proxy, "https": settings.media_proxy})]
            if settings.media_proxy and _proxy_reachable(settings.media_proxy)
            else []
        )
        try:
            req = Request(art_url, headers={"User-Agent": "tg-mpv-bot/1.2"})
            with build_opener(*handlers).open(req, timeout=6) as resp:
                _COVER_PATH.write_bytes(resp.read())
            return _COVER_PATH
        except (OSError, ValueError) as exc:
            logger.warning("Cover fetch failed (%s) — using placeholder", exc)
    return _RADIO_PLACEHOLDER if _RADIO_PLACEHOLDER.is_file() else None


# Community radio database (radio-browser.info) — free, no auth, mirrored.
_RADIO_BROWSER_MIRRORS = (
    "https://de1.api.radio-browser.info",
    "https://fi1.api.radio-browser.info",
    "https://nl1.api.radio-browser.info",
)


def _parse_radio_results(raw: list[dict], n: int) -> list[dict]:
    """Normalize radio-browser station entries; drop ones without a URL."""
    out = []
    for s in raw:
        url = s.get("url_resolved") or s.get("url")
        if not url:
            continue
        out.append(
            {
                "name": s.get("name") or url,
                "url": url,
                "codec": s.get("codec") or "",
                "bitrate": s.get("bitrate") or 0,
                "country": s.get("countrycode") or "",
                "favicon": s.get("favicon") or "",
            }
        )
        if len(out) >= n:
            break
    return out


def search_radio(settings: Settings, query: str, n: int = 8) -> list[dict]:
    """Search ~50k stations on radio-browser.info, best-voted first.

    Raises :class:`UrlPlaybackError` with a user-facing reason when all
    mirrors fail.
    """
    from urllib.error import URLError
    from urllib.parse import quote
    from urllib.request import Request, urlopen

    last_error: Exception | None = None
    for mirror in _RADIO_BROWSER_MIRRORS:
        api = (
            f"{mirror}/json/stations/byname/{quote(query)}"
            f"?limit={n * 2}&order=votes&reverse=true&hidebroken=true"
        )
        try:
            req = Request(api, headers={"User-Agent": "tg-mpv-bot/1.2"})
            with urlopen(req, timeout=10) as resp:
                results = _parse_radio_results(json.loads(resp.read()), n)
            if results:
                return results
            last_error = UrlPlaybackError(f"no stations matching '{query}'")
        except (URLError, OSError, ValueError) as exc:
            last_error = exc
    raise UrlPlaybackError(str(last_error or "radio search failed"))


def build_radio_command(
    settings: Settings, url: str, name: str, cover: Path | None = None
) -> list[str]:
    """argv for an internet-radio stream — straight to mpv, no probe.

    mpv parses ``.pls``/icecast natively, so stations start in ~a second.
    No resume/position flags: live streams have no meaningful position.
    ``cover`` becomes the video track via ``--cover-art-files`` — station
    art instead of a black screen.
    """
    cmd = [
        _mpv_base(settings),
        url,
        f"--input-ipc-server={settings.mpv_socket}",
        "--force-window",  # something on the TV + icecast title via OSD/panel
        f"--force-media-title={name}",
    ]
    if cover is not None:
        cmd.append(f"--cover-art-files={cover}")
    if settings.media_proxy and _proxy_reachable(settings.media_proxy):
        cmd.append(f"--http-proxy={settings.media_proxy}")
    return cmd


def play_radio(settings: Settings, url: str, name: str, art_url: str | None = None) -> None:
    """Tune the TV to an internet-radio stream (same kill→hooks→spawn path)."""
    cover = _fetch_cover(settings, art_url or _station_art_url(url))
    env = _hook_env(settings, url, name)
    _kill_and_launch(settings, build_radio_command(settings, url, name, cover), env)
    state.record_last_played(settings.state_file, url, name=name)


def build_iptv_command(settings: Settings, url: str, name: str) -> list[str]:
    """argv for an IPTV live-TV stream — video, not audio-only radio.

    Unlike :func:`build_radio_command`, this does NOT use ``--cover-art-files``
    so mpv renders the stream's own video track.  ``--force-window`` keeps the
    TV awake; the media title shows in the OSD / now-playing panel.
    """
    cmd = [
        _mpv_base(settings),
        url,
        f"--input-ipc-server={settings.mpv_socket}",
        "--force-window",
        f"--force-media-title={name}",
    ]
    if settings.media_proxy and _proxy_reachable(settings.media_proxy):
        cmd.append(f"--http-proxy={settings.media_proxy}")
    return cmd


def play_iptv(settings: Settings, url: str, name: str) -> None:
    """Tune the TV to an IPTV live-TV channel (video stream)."""
    env = _hook_env(settings, url, name)
    _kill_and_launch(settings, build_iptv_command(settings, url, name), env)
    state.record_last_played(settings.state_file, url, name=name)


def build_listing_command(settings: Settings, url: str, limit: int = 12) -> list[str]:
    """argv for a cheap flat probe of a playlist/channel/listing page."""
    return [
        _ytdlp_bin() or "yt-dlp",
        "--no-warnings",
        "-J",
        "--flat-playlist",
        "--playlist-items",
        f"1:{limit}",
        *_network_cli_args(settings),
        "--",
        url,
    ]


def probe_listing(settings: Settings, url: str, limit: int = 12) -> list[dict]:
    """First ``limit`` entries of a listing URL: ``{title, url, duration}``.

    Returns ``[]`` when the page isn't a listing yt-dlp understands (e.g. a
    profile page with no extractor).
    """
    try:
        result = subprocess.run(
            build_listing_command(settings, url, limit),
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
            env={**os.environ, "PATH": _augmented_path()},
        )
        data = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []
    entries = data.get("entries") or []
    out = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        target = e.get("url") or e.get("webpage_url")
        if target:
            out.append(
                {
                    "title": e.get("title") or target,
                    "url": target,
                    "duration": e.get("duration"),
                }
            )
    return out


def needs_pipe(info: dict) -> bool:
    """Must yt-dlp do the fetching itself (pipe), or can mpv take the URL?

    googlevideo URLs are IP-locked and client-bound — an external player's
    fetch gets refused/tarpitted, so YouTube goes through the pipe. Everything
    else plays better from the direct URL: mpv can issue range requests,
    which full seeking needs — and which *progressive MP4s with a trailing
    moov atom require to start at all* (858 MB through a pipe and mpv still
    can't begin; that exact failure prompted this split).
    """
    if "youtube" in str(info.get("extractor") or "").lower():
        return True
    formats = info.get("requested_formats") or [info]
    return any("googlevideo" in str(f.get("url") or "") for f in formats)


def _is_audio_only(info: dict) -> bool:
    formats = info.get("requested_formats") or [info]

    def _no_video(f: dict) -> bool:
        vc = f.get("vcodec")
        if vc == "none":  # extractor explicitly says no video track
            return True
        if vc:  # real codec string — definitely has video
            return False
        # vc is None/absent: HLS manifests and some CDN URLs land here.
        # Treat as audio-only only when acodec IS known (SoundCloud etc.);
        # both unknown means the stream likely carries video (HLS mux).
        ac = f.get("acodec")
        return bool(ac and ac != "none")

    return all(_no_video(f) for f in formats)


def build_direct_command(
    settings: Settings,
    info: dict,
    title: str,
    sub_files: list[Path] | None = None,
    start: float | None = None,
    cover: Path | None = None,
) -> list[str]:
    """argv for mpv playing pre-resolved stream URL(s) directly.

    yt-dlp's ``http_headers`` ride along (CDNs often check User-Agent /
    Referer). No ``--save-position-on-quit`` — resolved URLs expire, so the
    resume point would be keyed to a dead URL; the listener's checkpoints
    plus ``--start`` handle resume instead.
    """
    formats = info.get("requested_formats") or [info]
    urls = [f["url"] for f in formats if f.get("url")]
    headers = formats[0].get("http_headers") or {}
    cmd = [
        _mpv_base(settings),
        urls[0],
        f"--input-ipc-server={settings.mpv_socket}",
        "--force-window",
        *LANG_ARGS,
        f"--force-media-title={title}",
    ]
    if len(urls) > 1:
        cmd.append(f"--audio-file={urls[1]}")
    if headers.get("User-Agent"):
        cmd.append(f"--user-agent={headers['User-Agent']}")
    if headers.get("Referer"):
        cmd.append(f"--referrer={headers['Referer']}")
    if settings.media_proxy and _proxy_reachable(settings.media_proxy):
        # fetch from the same egress the probe minted the URL over
        cmd.append(f"--http-proxy={settings.media_proxy}")
    if cover is not None:
        cmd.append(f"--cover-art-files={cover}")
    for sub in sub_files or []:
        cmd.append(f"--sub-file={sub}")
    if start and start > 0:
        cmd.append(f"--start={int(start)}")
    return cmd


def build_pipe_player_command(
    settings: Settings,
    title: str,
    video_fd: int | None = None,
    audio_fd: int | None = None,
    sub_files: list[Path] | None = None,
) -> list[str]:
    """argv for mpv reading 1–2 piped streams.

    A single stream arrives on stdin. Split video+audio cannot share one
    pipe (yt-dlp can't merge to stdout — interleaved bytes are garbage), so
    each stream gets its own pipe fd (``fd://N`` + ``--audio-file=fd://M``)
    and mpv muxes them itself. Pipes aren't seekable beyond mpv's cache, so
    generous demuxer buffers keep seeking useful.

    No ``--start``: a pipe is non-seekable, so mpv drops it outright
    ("Cannot seek in this stream") — resume on this path is
    :func:`seek_when_buffered`'s job instead.
    """
    cmd = [
        _mpv_base(settings),
        f"fd://{video_fd}" if video_fd is not None else "-",
        f"--input-ipc-server={settings.mpv_socket}",
        "--force-window",
        *LANG_ARGS,
        f"--force-media-title={title}",
        "--cache=yes",
        "--demuxer-max-bytes=600MiB",
        "--demuxer-max-back-bytes=600MiB",
    ]
    if audio_fd is not None:
        cmd.append(f"--audio-file=fd://{audio_fd}")
    for sub in sub_files or []:
        cmd.append(f"--sub-file={sub}")
    return cmd


SEEK_RETRY_TIMEOUT = 30  # seconds — cache catches up far faster than this
SEEK_RETRY_POLL = 0.5


def seek_when_buffered(
    proc: subprocess.Popen,
    socket_path: str,
    target: float,
    *,
    timeout: float = SEEK_RETRY_TIMEOUT,
    poll: float = SEEK_RETRY_POLL,
) -> bool:
    """Get mpv to ``target`` seconds when its own ``--start`` can't: retry.

    A pipe can't seek at load (mpv ignores ``--start``), and mpv answers a
    ``seek`` request with ``success`` even when the move never happens — so
    the position is re-read after each attempt and only a landed one counts.
    The demuxer cache fills faster than playback, so a far-in resume lands a
    few seconds in rather than at 0. Gives up at ``timeout`` (playback just
    continues from wherever it is) and stops the instant *our* mpv exits, so
    a stale retry can never seek a later launch. Returns whether we landed.
    """
    client = MpvClient(socket_path)
    deadline = time.monotonic() + timeout
    attempts = 0
    pos: float | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            logger.info("Giving up on the %ss resume: that mpv is gone", target)
            return False
        attempts += 1
        try:
            client.seek_absolute(target)
            time.sleep(poll)
            pos = client.get_property("time-pos")
        except (MpvNotRunning, MpvError):
            time.sleep(poll)  # not loaded yet / property missing — keep trying
            continue
        if isinstance(pos, (int, float)) and pos >= target - 0.5:
            logger.info("Resumed at %ss (attempt %d)", target, attempts)
            return True
    logger.warning(
        "Could not reach %ss within %ss (at %s) — leaving playback where it is",
        target,
        timeout,
        pos if isinstance(pos, (int, float)) else "?",
    )
    return False


def _spawn_seek_retry(proc: subprocess.Popen, socket_path: str, start: float | None) -> None:
    """Kick :func:`seek_when_buffered` off on a daemon thread, if resuming."""
    if not start or start <= 0 or proc.poll() is not None:
        return
    threading.Thread(
        target=seek_when_buffered,
        args=(proc, socket_path, float(start)),
        name="mpv-resume",
        daemon=True,
    ).start()


HOOK_TIMEOUT = 15  # seconds — a hung hook must not block playback for long


def _hook_env(settings: Settings, target: str, name: str) -> dict[str, str]:
    """Environment for hooks and mpv: X11 display, sane PATH, playlist info."""
    return {
        **os.environ,
        "DISPLAY": settings.display,
        "PATH": _augmented_path(),
        "PLAYLIST": target,
        "PLAYLIST_NAME": name,
        "MPV_SOCKET": settings.mpv_socket,
    }


def _run_hook(label: str, command: str, env: dict[str, str]) -> None:
    """Run a user hook (shell command). Failures are logged, never fatal."""
    if not command:
        return
    try:
        result = subprocess.run(
            command,
            shell=True,
            env=env,
            timeout=HOOK_TIMEOUT,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            logger.warning(
                "%s hook exited %d: %s",
                label,
                result.returncode,
                (result.stderr or result.stdout).strip()[:200],
            )
    except subprocess.TimeoutExpired:
        logger.warning("%s hook timed out after %ds: %s", label, HOOK_TIMEOUT, command)
    except OSError as exc:
        logger.warning("%s hook failed: %s", label, exc)


_epoch = 0


def playback_epoch() -> int:
    """Counts launches: it changes when anything starts playing (what a queue watches for)."""
    return _epoch


def _wait_for_socket_gone(settings: Settings, timeout: float = 1.0) -> None:
    socket_path = Path(settings.mpv_socket)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not socket_path.exists():
            return
        time.sleep(0.05)


def _info_thumbnail(info: dict) -> str:
    thumb = info.get("thumbnail")
    if isinstance(thumb, str) and thumb.startswith(("http://", "https://")):
        return thumb
    thumbs = info.get("thumbnails") or []
    for item in reversed(thumbs):
        if isinstance(item, dict):
            url = item.get("url")
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                return url
    return ""


def _probe_thumbnail(settings: Settings, url: str) -> str:
    ytdlp = _ytdlp_bin()
    if ytdlp is None:
        return ""
    cmd = [
        ytdlp,
        "--no-warnings",
        "--skip-download",
        "--print",
        "%(thumbnail)s",
        *_network_cli_args(settings),
        url,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env={**os.environ, "PATH": _augmented_path()},
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.startswith(("http://", "https://")):
            return line
    return ""


def _cache_url_thumbnail(settings: Settings, url: str) -> None:
    try:
        thumb = _probe_thumbnail(settings, url)
        if thumb:
            state.update_history_thumb(settings.state_file, url, thumb)
    except Exception:  # noqa: BLE001 — artwork is best-effort
        logger.debug("URL thumbnail lookup failed for %s", url, exc_info=True)


def _stop_current(settings: Settings) -> None:
    """Stop whatever is playing before launching the next thing.

    The bot's own instance is asked to quit over IPC first — a graceful exit,
    so ``--save-position-on-quit`` records the resume point reliably. Stray
    instances (started by hand, no IPC socket of ours) are then pkill'ed,
    unless ``KILL_STRAY_MPV=0`` opts out of that.
    """
    global _epoch
    _epoch += 1
    try:
        MpvClient(settings.mpv_socket, timeout=1.0).quit()
        _wait_for_socket_gone(settings)
        time.sleep(0.3)  # let it release the window/audio device
    except Exception:  # noqa: BLE001 — dead socket / no mpv: nothing to quit
        pass

    if not settings.kill_stray_mpv:
        return
    # Exact-match kill so we don't take down unrelated processes (mpv-runner etc).
    pkill = _which("pkill")
    if pkill:
        try:
            result = subprocess.run([pkill, "-x", "mpv"], check=False)
            if result.returncode == 0:  # only wait if something was killed
                time.sleep(0.3)
        except OSError as exc:  # don't let a kill failure abort playback
            logger.warning("pkill failed: %s", exc)


def _kill_and_launch(
    settings: Settings, cmd: list[str], env: dict[str, str]
) -> subprocess.Popen:
    """Shared launch path: stop mpv, pre-hook, detached spawn, post-hook."""
    _stop_current(settings)

    _run_hook("pre-play", settings.pre_play_hook, env)

    logger.info("Launching: %s", " ".join(cmd))
    # mpv's output goes to a per-launch log, not /dev/null — when a stream
    # fails to open, this file is the only place the reason exists.
    log_file = _log_file("tg-mpv-bot-mpv.log")
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log_file,
        stderr=log_file,
        start_new_session=True,
    )
    if log_file is not subprocess.DEVNULL:
        log_file.close()  # the child holds its own duplicate

    _run_hook("post-play", settings.post_play_hook, env)
    return proc


def _launch_playlist(
    settings: Settings, playlist: Path, target: watch_state.ResumeTarget | None
) -> None:
    start_index = target.index if target is not None else None
    start_pos = target.position if target is not None else 0.0
    env = _hook_env(settings, str(playlist), playlist.stem)
    cmd = build_launch_command(settings, playlist, playlist_start=start_index)
    proc = _kill_and_launch(settings, cmd, env)
    if start_pos > 0:
        # local files load quickly; reuse the pipe resume retry to land the seek
        _spawn_seek_retry(proc, settings.mpv_socket, start_pos)
    state.record_last_played(settings.state_file, playlist)  # for /last


def play(settings: Settings, playlist: Path) -> None:
    """Stop any current mpv, run hooks around a detached launch of ``playlist``.

    Synchronous API for callers already running in a worker thread; async
    handlers should await :func:`play_async` instead.
    """
    target = watch_state.resume_target(
        watch_state.db_path(settings.state_file), playlist
    )
    _launch_playlist(settings, playlist, target)


async def play_async(settings: Settings, playlist: Path) -> None:
    """Async playlist launch: offloads watch lookup and blocking launch work."""
    target = await asyncio.to_thread(
        watch_state.resume_target,
        watch_state.db_path(settings.state_file),
        playlist,
    )
    await asyncio.to_thread(_launch_playlist, settings, playlist, target)


def _log_file(name: str):
    """Truncate-and-open a per-launch log in tmp (DEVNULL if that fails)."""
    try:
        return open(Path(tempfile.gettempdir()) / name, "wb")  # noqa: SIM115
    except OSError:
        return subprocess.DEVNULL


def _build_mpv_ytdl_command(
    settings: Settings, url: str, start: float | None = None
) -> list[str]:
    """argv for mpv with its built-in ytdl hook — fallback when our probe fails."""
    cmd = [
        _mpv_base(settings),
        url,
        f"--input-ipc-server={settings.mpv_socket}",
        "--force-window",
        *LANG_ARGS,
        "--network-timeout=120",
    ]
    if start and start > 0:
        # mpv fetches these URLs itself (range requests), so the offset is
        # applied at load; seek_when_buffered() backstops sources that can't.
        cmd.append(f"--start={int(start)}")
    ytdlp = _ytdlp_bin()
    if ytdlp:
        # Use the impersonate wrapper so mpv's ytdl_hook sends a browser TLS
        # fingerprint — bypasses Qrator/CDN bot detection.  The wrapper
        # prepends --impersonate chrome to the venv yt-dlp.
        wrapper = Path(__file__).resolve().parent.parent / "scripts" / "yt-dlp-impersonate.sh"
        if wrapper.exists():
            cmd.append(f"--script-opts=ytdl_hook-ytdl_path={wrapper}")
        else:
            cmd.append(f"--script-opts=ytdl_hook-ytdl_path={ytdlp}")
    return cmd


def _launch_mpv_ytdl(
    settings: Settings, url: str, start: float | None = None
) -> subprocess.Popen:
    """Launch mpv with its built-in ytdl hook for a URL."""
    env = _hook_env(settings, url, url)
    _stop_current(settings)
    _run_hook("pre-play", settings.pre_play_hook, env)
    mpv_log = _log_file("tg-mpv-bot-mpv.log")
    mpv_cmd = _build_mpv_ytdl_command(settings, url, start=start)
    logger.info("Launching ytdl-hook: %s", " ".join(mpv_cmd))
    proc = subprocess.Popen(
        mpv_cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=mpv_log,
        stderr=mpv_log,
        start_new_session=True,
    )
    if mpv_log is not subprocess.DEVNULL:
        mpv_log.close()
    _run_hook("post-play", settings.post_play_hook, env)
    state.record_last_played(settings.state_file, url, name=url)
    _spawn_seek_retry(proc, settings.mpv_socket, start)
    return proc


def build_resolved_command(
    settings: Settings,
    media_url: str,
    referer: str | None,
    title: str,
    headers: dict | None = None,
    start: float | None = None,
) -> list[str]:
    """argv for mpv playing a URL a plugin / the browser fallback resolved.

    The referer (and any extra headers) ride along — CDNs behind these
    resolvers usually reject the stream without them. ``file://`` results
    (plugins that synthesise a local media playlist) need ffmpeg's protocol
    whitelist widened so the playlist may reference remote segments.
    """
    cmd = [
        _mpv_base(settings),
        media_url,
        f"--input-ipc-server={settings.mpv_socket}",
        "--force-window",
        *LANG_ARGS,
        f"--force-media-title={title}",
    ]
    headers = dict(headers or {})
    ua = headers.pop("User-Agent", None)
    if ua:
        cmd.append(f"--user-agent={ua}")
    if referer:
        cmd.append(f"--referrer={referer}")
    if headers:
        cmd.append("--http-header-fields=" + ",".join(f"{k}: {v}" for k, v in headers.items()))
    if media_url.startswith("file://"):
        cmd.append(
            "--demuxer-lavf-o=protocol_whitelist=[file,http,https,tcp,tls,crypto,data]"
        )
    if settings.media_proxy and _proxy_reachable(settings.media_proxy):
        cmd.append(f"--http-proxy={settings.media_proxy}")
    if start and start > 0:
        cmd.append(f"--start={int(start)}")
    return cmd


def _launch_resolved(
    settings: Settings,
    page_url: str,
    media_url: str,
    referer: str | None,
    headers: dict | None = None,
    start: float | None = None,
) -> subprocess.Popen:
    env = _hook_env(settings, page_url, page_url)
    _stop_current(settings)
    _run_hook("pre-play", settings.pre_play_hook, env)
    mpv_log = _log_file("tg-mpv-bot-mpv.log")
    cmd = build_resolved_command(settings, media_url, referer, page_url, headers, start=start)
    logger.info("Launching resolved: %s", " ".join(cmd))
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=mpv_log,
        stderr=mpv_log,
        start_new_session=True,
    )
    if mpv_log is not subprocess.DEVNULL:
        mpv_log.close()
    _run_hook("post-play", settings.post_play_hook, env)
    state.record_last_played(settings.state_file, page_url, name=page_url)
    _spawn_seek_retry(proc, settings.mpv_socket, start)
    return proc


# How long to watch a freshly launched mpv for an early load failure before
# assuming it is playing. It delays the "Streaming" reply by up to this long
# for slow-but-working sites, so keep it short; load failures surface well
# inside it. Resolved direct URLs fail fast (HTTP errors), so they need less
# than the ytdl hook, which has to run a whole extraction first.
_HOOK_WATCH_SECS = 12
_RESOLVED_WATCH_SECS = 6


def _mpv_log_hint(name: str = "tg-mpv-bot-mpv.log") -> str:
    """Last meaningful line of mpv's log (``''`` if unreadable) — the reason
    mpv gave for not playing, worth showing instead of a bare exit code."""
    try:
        lines = (Path(tempfile.gettempdir()) / name).read_text(errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        line = line.strip()
        if line and not line.startswith(("AV:", "(Paused)", "Exiting")):
            return line[:160]
    return ""


def _early_exit(proc: subprocess.Popen, secs: float) -> int | None:
    """mpv's exit code if it exited non-zero within ``secs`` (a load failure),
    else ``None`` — still running, or it already played to the end (rc 0)."""
    try:
        rc = proc.wait(timeout=secs)
    except subprocess.TimeoutExpired:
        return None
    return rc or None


def _load_failure(url: str, rc: int, how: str) -> UrlPlaybackError:
    hint = _mpv_log_hint()
    logger.warning("%s failed for %s (rc=%s): %s", how, url, rc, hint)
    return UrlPlaybackError(
        f"{how} didn't start playing (mpv exit code {rc})" + (f": {hint}" if hint else "")
    )


def _launch_non_youtube(
    settings: Settings,
    url: str,
    progress: Callable[[str], None] | None,
    start: float | None = None,
) -> None:
    """Plugins → yt-dlp (via mpv's hook) → headless-browser fallback.

    Every launch is watched for an early mpv failure so a stream that can't
    load is reported as an error instead of a cheerful "Streaming".
    """
    if settings.enable_plugins and settings.plugin_dir:
        found = plugins.resolve_with_plugins(url, plugins.load_plugins(settings.plugin_dir))
        if found:
            if progress:
                progress("starting")
            proc = _launch_resolved(
                settings, url, found.media_url, found.referer, found.headers, start=start
            )
            rc = _early_exit(proc, _RESOLVED_WATCH_SECS)
            if rc is not None:
                raise _load_failure(url, rc, "The plugin's stream")
            return

    if progress:
        progress("starting")
    proc = _launch_mpv_ytdl(settings, url, start=start)
    rc = _early_exit(proc, _HOOK_WATCH_SECS)
    if rc is None:
        return  # still running (loaded fine) or played to the end
    if not settings.enable_browser_fallback:
        raise _load_failure(url, rc, "The link")
    logger.info("mpv/yt-dlp could not load %s (rc=%s) — trying headless browser", url, rc)
    if progress:
        progress("browser")
    sniffed = browser.resolve_media_url(url, settings.browser_fallback_timeout)
    if not sniffed:
        raise UrlPlaybackError(
            "no extractor could play that page (headless-browser fallback found no stream)"
        )
    media_url, referer = sniffed
    proc = _launch_resolved(settings, url, media_url, referer, start=start)
    rc = _early_exit(proc, _RESOLVED_WATCH_SECS)
    if rc is not None:
        raise _load_failure(url, rc, "The sniffed stream")


def play_url(
    settings: Settings,
    url: str,
    progress: Callable[[str], None] | None = None,
    start: float | None = None,
) -> str:
    """Stream a URL: one yt-dlp extraction, then yt-dlp pipes into mpv.

    Single-stream media flows over stdin; split video+audio runs as two
    ``--load-info-json`` downloads (no re-extraction) into two pipe fds that
    mpv muxes itself. Returns the title; raises :class:`UrlPlaybackError`
    with a user-facing reason when the URL can't be prepared. ``progress``
    (called from this worker thread) receives stage names — "escalating"
    when the cookie retry kicks in, "starting" once the probe succeeded.
    ``start`` resumes playback: mpv applies it itself wherever the source is
    seekable, while piped YouTube waits for :func:`seek_when_buffered`.
    """
    # Non-YouTube: skip probe entirely — one clean request from mpv's ytdl
    # hook (same as ``mpv <url>`` from CLI) avoids CDN rate-limiting that our
    # probe triggers (Qrator, Cloudflare, etc.).
    if not _is_youtube_url(url) and _ytdlp_bin() is not None:
        logger.info("Skipping probe for non-YouTube URL: %s", url)
        _launch_non_youtube(settings, url, progress, start=start)
        threading.Thread(
            target=_cache_url_thumbnail, args=(settings, url), daemon=True
        ).start()
        return url  # title unknown — mpv will figure it out

    try:
        info, info_path = probe_url(settings, url, progress=progress)
    except UrlPlaybackError:
        raise
    if progress:
        progress("subs")
    sub_files = fetch_subtitles(settings, info, info_path)
    if progress:
        progress("starting")
    title = info.get("title") or url
    formats = info.get("requested_formats") or [info]

    env = _hook_env(settings, url, title)
    _stop_current(settings)
    _run_hook("pre-play", settings.pre_play_hook, env)

    ytdl_log = _log_file("tg-mpv-bot-ytdl.log")
    mpv_log = _log_file("tg-mpv-bot-mpv.log")
    common = dict(env=env, stdin=subprocess.DEVNULL, start_new_session=True)
    if not needs_pipe(info):
        # Direct URL: mpv fetches with range requests — full seeking, and
        # the only way moov-at-end progressive MP4s start at all.
        cover = (
            _fetch_cover(settings, info.get("thumbnail"))
            if _is_audio_only(info)  # track art (SoundCloud etc.) over black
            else None
        )
        mpv_cmd = build_direct_command(settings, info, title, sub_files, start, cover)
        logger.info("Launching direct: %s", " ".join(mpv_cmd))
        proc = subprocess.Popen(mpv_cmd, stdout=mpv_log, stderr=mpv_log, **common)
        _spawn_seek_retry(proc, settings.mpv_socket, start)
    elif len(formats) >= 2:
        video_r, video_w = os.pipe()
        audio_r, audio_w = os.pipe()
        for fmt, write_end in ((formats[0], video_w), (formats[1], audio_w)):
            cmd = build_fetch_command(settings, info_path, fmt.get("format_id"))
            logger.info("Launching fetcher: %s", " ".join(cmd))
            subprocess.Popen(cmd, stdout=write_end, stderr=ytdl_log, **common)
            os.close(write_end)  # fetchers must own the only write ends
        mpv_cmd = build_pipe_player_command(settings, title, video_r, audio_r, sub_files)
        logger.info("Launching player: %s", " ".join(mpv_cmd))
        proc = subprocess.Popen(
            mpv_cmd,
            pass_fds=(video_r, audio_r),
            stdout=mpv_log,
            stderr=mpv_log,
            **common,
        )
        os.close(video_r)
        os.close(audio_r)
        _spawn_seek_retry(proc, settings.mpv_socket, start)
    else:
        cmd = build_fetch_command(settings, info_path)
        logger.info("Launching pipe: %s | mpv -", " ".join(cmd))
        fetcher = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=ytdl_log, **common)
        mpv_cmd = build_pipe_player_command(settings, title, sub_files=sub_files)
        proc = subprocess.Popen(
            mpv_cmd,
            env=env,
            stdin=fetcher.stdout,
            stdout=mpv_log,
            stderr=mpv_log,
            start_new_session=True,
        )
        fetcher.stdout.close()  # mpv's exit must SIGPIPE yt-dlp, not us
        _spawn_seek_retry(proc, settings.mpv_socket, start)
    for f in (ytdl_log, mpv_log):
        if f is not subprocess.DEVNULL:
            f.close()  # children hold their own duplicates

    _run_hook("post-play", settings.post_play_hook, env)
    state.record_last_played(
        settings.state_file, url, name=title, thumb=_info_thumbnail(info)
    )  # /last|history
    return title
