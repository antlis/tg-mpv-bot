"""Online subtitles for local media via the OpenSubtitles REST API v1.

Optional: enabled only when ``OPENSUBTITLES_API_KEY``,
``OPENSUBTITLES_USERNAME`` and ``OPENSUBTITLES_PASSWORD`` are set. Searches
are matched from the playing file's name (plus TMDB metadata when available),
downloads are cached under the bot's state directory, and the commands layer
attaches them to the running mpv. Streams keep using yt-dlp's subtitle fetch
(``YTDL_SUB_LANGS``).
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import ipaddress
import logging
import os
import re
import socket
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import aiohttp
from aiohttp.abc import ResolveResult
from aiohttp.resolver import ThreadedResolver

from .config import Settings
from .metadata import MediaMeta, parse_playlist_name
from .playlists import prettify

logger = logging.getLogger(__name__)

API_BASE = "https://api.opensubtitles.com/api/v1"
USER_AGENT = "tg-mpv-bot/1.2"
TIMEOUT = 10.0
MAX_SUBTITLE_BYTES = 5 * 1024 * 1024
MAX_DELAY = 60.0
MAX_REDIRECTS = 3
SUBTITLE_EXTS = (".srt", ".ass", ".ssa", ".vtt", ".sub")
ALLOWED_DOWNLOAD_HOSTS = ("opensubtitles.com", "opensubtitles.org")

_LANG_RE = re.compile(r"^[a-z]{2,3}(?:-[a-z]{2,4})?$")
_EP_PATTERNS = (
    re.compile(r"\bS(\d{1,2})\s*E(\d{1,3})\b", re.I),
    re.compile(r"\bSeason\s*(\d{1,2})\s*Episode\s*(\d{1,3})\b", re.I),
    re.compile(r"\b(\d{1,2})x(\d{1,3})\b", re.I),
)
_EP_ONLY_RE = re.compile(r"\bE(\d{1,3})\b", re.I)

# OpenSubtitles JWTs expire; keep them per (api key, username) for the process
# and re-login once on 401 instead of storing credentials/tokens on disk.
_TOKEN_CACHE: dict[tuple[str, str], str] = {}


class SubtitleError(Exception):
    """User-facing subtitle lookup/download failure."""


@dataclass(frozen=True)
class SubtitleQuery:
    title: str
    year: int | None = None
    season: int | None = None
    episode: int | None = None

    @property
    def is_episode(self) -> bool:
        return self.season is not None or self.episode is not None


@dataclass(frozen=True)
class SubtitleResult:
    file_id: int
    language: str
    release: str
    download_count: int
    machine_translated: bool


@dataclass(frozen=True)
class LoadedSubtitle:
    path: Path
    language: str
    release: str
    cached: bool


def normalize_language(raw: str) -> str | None:
    """Return a lower-case OpenSubtitles language code, or ``None`` if invalid."""
    lang = raw.strip().lower().replace("_", "-")
    return lang if _LANG_RE.fullmatch(lang) else None


def local_media_path(raw: str | None) -> Path | None:
    """Local filesystem path for mpv's ``path``; ``None`` for URLs/schemes."""
    if not raw:
        return None
    if raw.startswith("file://"):
        parsed = urlparse(raw)
        if parsed.netloc not in ("", "localhost"):
            return None
        raw = unquote(parsed.path)
    elif "://" in raw:
        return None
    return Path(raw)


def build_query(path: Path, meta: MediaMeta | None = None) -> SubtitleQuery:
    """Derive the OpenSubtitles query from a media filename + optional metadata."""
    stem = prettify(path.stem)
    season: int | None = None
    episode: int | None = None
    title_part = stem
    for pattern in _EP_PATTERNS:
        match = pattern.search(stem)
        if match:
            season, episode = int(match.group(1)), int(match.group(2))
            title_part = stem[: match.start()].strip() or stem
            break

    title, year, marker_season = parse_playlist_name(title_part)
    if season is None:
        season = marker_season
    if episode is None and (meta is None or meta.kind != "movie"):
        match = _EP_ONLY_RE.search(stem)
        if match:
            episode = int(match.group(1))
            title_part = stem[: match.start()].strip() or title_part
            title, year, marker_season = parse_playlist_name(title_part)
            if season is None:
                season = marker_season

    if meta is not None:
        title = meta.title or title
        if meta.year is not None:
            year = meta.year
        if meta.season is not None and season is None:
            season = meta.season
        if meta.kind == "movie":
            season = episode = None
    return SubtitleQuery(title=title or stem, year=year, season=season, episode=episode)


def search_params(query: SubtitleQuery, lang: str) -> dict[str, str]:
    params = {"query": query.title, "languages": lang}
    if query.is_episode:
        params["type"] = "episode"
        if query.season is not None:
            params["season_number"] = str(query.season)
        if query.episode is not None:
            params["episode_number"] = str(query.episode)
    else:
        params["type"] = "movie"
        if query.year is not None:
            params["year"] = str(query.year)
    return params


def parse_results(data: object) -> list[SubtitleResult]:
    """Map an OpenSubtitles ``/subtitles`` payload to results (pure)."""
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        return []
    out: list[SubtitleResult] = []
    for item in data["data"]:
        if not isinstance(item, dict):
            continue
        attrs = item.get("attributes")
        if not isinstance(attrs, dict):
            continue
        files = attrs.get("files")
        file_id: int | None = None
        if isinstance(files, list) and files and isinstance(files[0], dict):
            raw_id = files[0].get("file_id")
            if isinstance(raw_id, int) and not isinstance(raw_id, bool):
                file_id = raw_id
            elif isinstance(raw_id, str) and raw_id.isdigit():
                file_id = int(raw_id)
        if file_id is None:
            continue
        language = attrs.get("language")
        if not isinstance(language, str) or not language.strip():
            continue
        release = attrs.get("release")
        if not isinstance(release, str) or not release.strip():
            movie = attrs.get("movie_name")
            release = movie if isinstance(movie, str) and movie.strip() else f"file {file_id}"
        count = attrs.get("download_count")
        if not isinstance(count, int) or isinstance(count, bool):
            count = 0
        machine = bool(attrs.get("machine_translated") or attrs.get("ai_translated"))
        out.append(
            SubtitleResult(
                file_id=file_id,
                language=language.strip().lower(),
                release=release.strip(),
                download_count=max(0, count),
                machine_translated=machine,
            )
        )
    return out


def pick_best(results: list[SubtitleResult], lang: str) -> SubtitleResult | None:
    """Best result for ``lang``: human translation first, then most downloads."""
    lang = lang.lower()
    matching = [r for r in results if r.language.lower() == lang]
    if not matching:
        return None
    return min(matching, key=lambda r: (r.machine_translated, -r.download_count, r.file_id))


def _api_headers(settings: Settings, token: str | None = None) -> dict[str, str]:
    headers = {
        "Api-Key": settings.opensubtitles_api_key,
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


async def _api_json(
    method: str,
    path: str,
    settings: Settings,
    *,
    params: dict[str, str] | None = None,
    payload: dict | None = None,
    token: str | None = None,
) -> tuple[int, object | None]:
    """One OpenSubtitles API call; returns ``(status, parsed JSON or None)``."""
    try:
        timeout = aiohttp.ClientTimeout(total=TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(
                method,
                f"{API_BASE}{path}",
                params=params,
                json=payload,
                headers=_api_headers(settings, token),
            ) as resp:
                try:
                    body = await resp.json(content_type=None)
                except (ValueError, aiohttp.ContentTypeError):
                    body = None
                return resp.status, body
    except Exception as exc:  # noqa: BLE001 — network errors become a user-facing error
        logger.warning("OpenSubtitles request failed: %s", type(exc).__name__)
        raise SubtitleError("OpenSubtitles is unreachable — try again later") from exc


def _is_public_ip(raw: str) -> bool:
    try:
        addr = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


def _validate_download_url(url: str) -> str:
    """Only allow HTTPS download links on OpenSubtitles-owned hosts."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").rstrip(".").lower()
    if parsed.scheme != "https" or not host:
        raise SubtitleError("OpenSubtitles returned an invalid download link")
    if parsed.username or parsed.password:
        raise SubtitleError("OpenSubtitles returned an untrusted download host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise SubtitleError("OpenSubtitles returned an invalid download link") from exc
    if port not in (None, 443):
        raise SubtitleError("OpenSubtitles returned an untrusted download host")
    if not any(
        host == domain or host.endswith(f".{domain}") for domain in ALLOWED_DOWNLOAD_HOSTS
    ):
        raise SubtitleError("OpenSubtitles returned an untrusted download host")
    return url


async def _check_public_host(host: str, port: int) -> None:
    """Reject download hosts resolving to private/link-local/reserved addresses."""
    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo, host, port, type=socket.SOCK_STREAM
        )
    except OSError as exc:
        logger.warning("Subtitle host lookup failed: %s", host)
        raise SubtitleError("Subtitle download failed — host lookup failed") from exc
    if not infos:
        raise SubtitleError("Subtitle download failed — host lookup failed")
    if not all(_is_public_ip(str(info[4][0])) for info in infos):
        logger.warning("Blocked subtitle download host %s (non-public address)", host)
        raise SubtitleError("OpenSubtitles returned a blocked download host")


class _PublicResolver(ThreadedResolver):
    """Connect-time DNS guard: never connect to a private/link-local address.

    Validating the URL upfront is not enough on its own (DNS can rebind between
    the check and the connect); aiohttp connects to the addresses this resolver
    returns, so rejecting them here closes that window.
    """

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        results = await super().resolve(host, port, family)
        if not results:
            raise OSError(f"Could not resolve {host}")
        if not all(_is_public_ip(str(result["host"])) for result in results):
            logger.warning("Blocked subtitle download host %s (non-public address)", host)
            raise OSError(f"Blocked non-public address for {host}")
        return results


async def _get_bytes(url: str) -> bytes:
    current = _validate_download_url(url)
    try:
        timeout = aiohttp.ClientTimeout(total=TIMEOUT * 2)
        connector = aiohttp.TCPConnector(resolver=_PublicResolver())
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            for _ in range(MAX_REDIRECTS + 1):
                parsed = urlparse(current)
                await _check_public_host(parsed.hostname or "", parsed.port or 443)
                async with session.get(
                    current, headers={"User-Agent": USER_AGENT}, allow_redirects=False
                ) as resp:
                    if resp.status in (301, 302, 303, 307, 308):
                        location = resp.headers.get("Location")
                        if not location:
                            raise SubtitleError("Subtitle download failed — invalid redirect")
                        current = _validate_download_url(urljoin(current, location))
                        continue
                    if resp.status != 200:
                        raise SubtitleError(f"Subtitle download failed (HTTP {resp.status})")
                    if resp.content_length and resp.content_length > MAX_SUBTITLE_BYTES:
                        raise SubtitleError("Subtitle file is too large")
                    data = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        data.extend(chunk)
                        if len(data) > MAX_SUBTITLE_BYTES:
                            raise SubtitleError("Subtitle file is too large")
                    return bytes(data)
        raise SubtitleError("Subtitle download failed — too many redirects")
    except SubtitleError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("OpenSubtitles download failed: %s", type(exc).__name__)
        raise SubtitleError("Subtitle download failed — try again later") from exc


async def _login(settings: Settings) -> str:
    key = (settings.opensubtitles_api_key, settings.opensubtitles_username)
    token = _TOKEN_CACHE.get(key)
    if token:
        return token
    status, data = await _api_json(
        "POST",
        "/login",
        settings,
        payload={
            "username": settings.opensubtitles_username,
            "password": settings.opensubtitles_password,
        },
    )
    token = data.get("token") if isinstance(data, dict) else None
    if status == 200 and isinstance(token, str) and token:
        _TOKEN_CACHE[key] = token
        return token
    logger.warning("OpenSubtitles login failed (HTTP %s)", status)
    if status in (401, 403):
        raise SubtitleError(
            "OpenSubtitles login failed — check OPENSUBTITLES_USERNAME and OPENSUBTITLES_PASSWORD"
        )
    if status == 429:
        raise SubtitleError("OpenSubtitles rate limit reached — try again later")
    raise SubtitleError(f"OpenSubtitles login failed (HTTP {status})")


async def search_subtitles(
    settings: Settings, query: SubtitleQuery, lang: str
) -> list[SubtitleResult]:
    status, data = await _api_json(
        "GET", "/subtitles", settings, params=search_params(query, lang)
    )
    if status in (401, 403):
        raise SubtitleError("OpenSubtitles rejected the API key")
    if status == 429:
        raise SubtitleError("OpenSubtitles rate limit reached — try again later")
    if status != 200:
        raise SubtitleError(f"OpenSubtitles search failed (HTTP {status})")
    return parse_results(data)


async def _download_remote(settings: Settings, file_id: int) -> tuple[bytes, str]:
    key = (settings.opensubtitles_api_key, settings.opensubtitles_username)
    for attempt in (0, 1):
        token = await _login(settings)
        status, data = await _api_json(
            "POST", "/download", settings, payload={"file_id": file_id}, token=token
        )
        if status == 401 and attempt == 0:
            _TOKEN_CACHE.pop(key, None)
            continue
        if status in (401, 403):
            raise SubtitleError(
                "OpenSubtitles login failed — check OPENSUBTITLES_USERNAME and OPENSUBTITLES_PASSWORD"
            )
        if status == 406:
            raise SubtitleError("OpenSubtitles download quota reached — try again tomorrow")
        if status == 429:
            raise SubtitleError("OpenSubtitles rate limit reached — try again later")
        if status != 200:
            raise SubtitleError(f"OpenSubtitles download failed (HTTP {status})")
        link = data.get("link") if isinstance(data, dict) else None
        file_name = data.get("file_name") if isinstance(data, dict) else None
        if not isinstance(link, str):
            raise SubtitleError("OpenSubtitles returned an invalid download link")
        _validate_download_url(link)
        if not isinstance(file_name, str) or not file_name:
            file_name = f"subtitle-{file_id}.srt"
        return await _get_bytes(link), file_name
    raise AssertionError("unreachable")  # pragma: no cover


def prepare_subtitle(data: bytes, file_name: str) -> tuple[bytes, str]:
    """Decode a downloaded subtitle (optional gzip) and choose a safe extension."""
    if not data:
        raise SubtitleError("OpenSubtitles returned an empty subtitle")
    name = Path(file_name.strip()).name
    if data[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
                data = gz.read(MAX_SUBTITLE_BYTES + 1)
        except (OSError, EOFError, zlib.error) as exc:
            raise SubtitleError("OpenSubtitles returned a corrupt subtitle archive") from exc
        if name.lower().endswith(".gz"):
            name = name[:-3]
    if not data:
        raise SubtitleError("OpenSubtitles returned an empty subtitle")
    if len(data) > MAX_SUBTITLE_BYTES:
        raise SubtitleError("Subtitle file is too large")
    ext = Path(name).suffix.lower()
    if ext not in SUBTITLE_EXTS:
        ext = ".srt"
    return data, ext


def _cache_dir(settings: Settings) -> Path:
    return settings.state_file.parent / "subtitles"


def _media_key(media_path: Path) -> str:
    """Cache key includes size + mtime so a replaced file gets a fresh subtitle."""
    try:
        st = media_path.stat()
    except OSError:
        return str(media_path)
    return f"{media_path}|{st.st_size}|{st.st_mtime_ns}"


def _cache_stem(media_path: Path, lang: str, media_key: str | None = None) -> str:
    key = media_key if media_key is not None else _media_key(media_path)
    digest = hashlib.sha1(key.encode()).hexdigest()[:16]
    return f"{digest}.{lang}"


def _cached_file(
    settings: Settings, media_path: Path, lang: str, media_key: str | None = None
) -> Path | None:
    stem = _cache_stem(media_path, lang, media_key)
    for ext in SUBTITLE_EXTS:
        path = _cache_dir(settings) / f"{stem}{ext}"
        try:
            if path.is_file() and path.stat().st_size > 0:
                return path
        except OSError:
            continue
    return None


def _write_atomic(dest: Path, data: bytes) -> None:
    tmp: Path | None = None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "wb", dir=dest.parent, suffix=".tmp", delete=False
        ) as fh:
            tmp = Path(fh.name)
            fh.write(data)
        os.replace(tmp, dest)
    except OSError as exc:
        logger.warning("Could not cache subtitle %s: %s", dest, exc)
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        raise SubtitleError("Could not save the subtitle — check disk space and permissions") from exc


async def fetch_subtitle(
    settings: Settings, media_path: Path, query: SubtitleQuery, lang: str
) -> LoadedSubtitle:
    """Fetch (or reuse) a subtitle for ``media_path`` in ``lang``."""
    if not settings.subtitles_enabled:
        raise SubtitleError("Online subtitles are not configured")
    lang = normalize_language(lang) or lang
    media_key = await asyncio.to_thread(_media_key, media_path)
    cached_path = await asyncio.to_thread(_cached_file, settings, media_path, lang, media_key)
    if cached_path is not None:
        return LoadedSubtitle(cached_path, lang, "", True)
    results = await search_subtitles(settings, query, lang)
    best = pick_best(results, lang)
    if best is None:
        raise SubtitleError(f"No {lang} subtitles found for {query.title}")
    raw, file_name = await _download_remote(settings, best.file_id)
    data, ext = prepare_subtitle(raw, file_name)
    dest = _cache_dir(settings) / f"{_cache_stem(media_path, lang, media_key)}{ext}"
    await asyncio.to_thread(_write_atomic, dest, data)
    return LoadedSubtitle(dest, lang, best.release, False)
