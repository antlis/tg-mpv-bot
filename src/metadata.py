"""Movie and TV metadata from TMDB with an on-disk cache.

Movies are single-entry local playlists, matched with TMDB's movie search;
shows/cartoons are multi-entry playlists, matched with TMDB's TV search after
stripping season markers from the playlist name. Without ``TMDB_API_KEY`` no
metadata network requests happen and callers keep their existing text UI.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

import aiohttp

from .playlists import VIDEO_SUFFIXES, Playlist, prettify, read_entries

logger = logging.getLogger(__name__)

TMDB_API_BASE = "https://api.themoviedb.org/3"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w500"
TMDB_TIMEOUT = 5.0
MAX_POSTER_BYTES = 5 * 1024 * 1024
POSTER_RETRY_AFTER = 300.0
MAX_CAST = 5
MAX_CREATORS = 3
META_VERSION = 2
_POSTER_FAILED: dict[str, float] = {}
_CACHE_LOCK = threading.Lock()

_SEASON_RE = re.compile(
    r"\b(?:season\s*0*(\d{1,2})|s0*(\d{1,2})(?:e0*\d{1,3})?)\b", re.I
)
_YEAR_PAREN_RE = re.compile(r"[\(\[]\s*((?:19|20)\d{2})\s*[\)\]]")
_YEAR_TAIL_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*$")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_MISSING = object()


@dataclass(frozen=True)
class MediaDetails:
    genres: tuple[str, ...] = ()
    cast: tuple[str, ...] = ()
    creators: tuple[str, ...] = ()
    runtime: int | None = None
    rating: float | None = None


@dataclass(frozen=True)
class MediaMeta:
    kind: str  # "movie" or "tv"
    title: str
    year: int | None
    overview: str
    poster_url: str
    season: int | None = None
    tmdb_id: int | None = None
    genres: tuple[str, ...] = ()
    cast: tuple[str, ...] = ()
    creators: tuple[str, ...] = ()
    runtime: int | None = None
    rating: float | None = None

    @property
    def heading(self) -> str:
        return f"{self.title} ({self.year})" if self.year else self.title


def normalize_title(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return _NON_ALNUM_RE.sub(" ", folded.lower()).strip()


def _match_key(text: str) -> str:
    key = normalize_title(text)
    return key[4:] if key.startswith("the ") else key


def parse_playlist_name(name: str) -> tuple[str, int | None, int | None]:
    """Return ``(title, year, season)`` parsed from a playlist filename."""
    # prettify() strips release/quality tokens, leaving a trailing year matchable.
    original = prettify(name)
    text = original
    season: int | None = None
    match = _SEASON_RE.search(text)
    if match:
        season = int(match.group(1) or match.group(2))
        text = _SEASON_RE.sub(" ", text)

    text = re.sub(r"\s+", " ", text).strip(" -–—:.,")
    year: int | None = None
    max_year = datetime.now().year + 1
    for regex in (_YEAR_PAREN_RE, _YEAR_TAIL_RE):
        match = regex.search(text)
        if not match:
            continue
        candidate = int(match.group(1))
        if 1900 <= candidate <= max_year:
            year = candidate
            text = (text[:match.start()] + " " + text[match.end():]).strip(" -–—:.,")
            text = re.sub(r"\s+", " ", text).strip()
            break
    title = text.strip(" -–—:.,") or original
    return title, year, season


def playlist_token(path: Path) -> str:
    """Stable callback token for a playlist path (survives rescans/restarts)."""
    return hashlib.sha1(str(path).encode()).hexdigest()[:16]


def _local_path(entry: str) -> Path | None:
    """Convert a local path or file:// URI (decode spaces, accept localhost)."""
    if entry.startswith(("http://", "https://")):
        return None
    if entry.startswith("file://"):
        parsed = urlparse(entry)
        if parsed.netloc not in ("", "localhost"):
            return None
        entry = unquote(parsed.path)
    return Path(entry)


def playlist_kind(playlist_path: Path) -> str | None:
    """Classify a local playlist by its local video entry count."""
    try:
        entries = read_entries(playlist_path)
    except OSError:
        return None
    local = []
    for entry in entries:
        path = _local_path(entry)
        if path is not None and path.suffix.lower() in VIDEO_SUFFIXES:
            local.append(path)
    if not local:
        return None
    return "movie" if len(local) == 1 else "tv"


def parse_search_results(kind: str, data: object) -> list[MediaMeta]:
    """Map a TMDB search payload to ``MediaMeta`` items (pure)."""
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return []
    out: list[MediaMeta] = []
    for item in data["results"]:
        if not isinstance(item, dict):
            continue
        title = item.get("title") if kind == "movie" else item.get("name")
        if not isinstance(title, str) or not title.strip():
            continue
        date = item.get("release_date") if kind == "movie" else item.get("first_air_date")
        year = int(date[:4]) if isinstance(date, str) and date[:4].isdigit() else None
        overview = item.get("overview") or ""
        poster_path = item.get("poster_path") or ""
        poster_url = (
            f"{TMDB_IMAGE_BASE}{poster_path}"
            if isinstance(poster_path, str) and poster_path.startswith("/")
            else ""
        )
        tmdb_id = item.get("id")
        if not isinstance(tmdb_id, int) or isinstance(tmdb_id, bool) or tmdb_id <= 0:
            tmdb_id = None
        out.append(
            MediaMeta(
                kind=kind,
                title=title.strip(),
                year=year,
                overview=str(overview).strip(),
                poster_url=poster_url,
                tmdb_id=tmdb_id,
            )
        )
    return out


def _names(value: object, limit: int | None = None) -> tuple[str, ...]:
    """Extract unique non-empty ``name`` strings from a TMDB list field."""
    if not isinstance(value, list):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str):
            continue
        name = name.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(name)
        if limit is not None and len(out) >= limit:
            break
    return tuple(out)


def _directors(credits: object) -> tuple[str, ...]:
    if not isinstance(credits, dict) or not isinstance(credits.get("crew"), list):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for member in credits["crew"]:
        if not isinstance(member, dict) or member.get("job") != "Director":
            continue
        name = member.get("name")
        if not isinstance(name, str):
            continue
        name = name.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(name)
        if len(out) >= MAX_CREATORS:
            break
    return tuple(out)


def _positive_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def parse_details(kind: str, data: object) -> MediaDetails:
    """Map a TMDB movie/TV detail payload to ``MediaDetails`` (pure)."""
    if not isinstance(data, dict):
        return MediaDetails()
    credits = data.get("credits")
    cast = _names(credits.get("cast"), MAX_CAST) if isinstance(credits, dict) else ()
    if kind == "movie":
        creators = _directors(credits)
    else:
        creators = _names(data.get("created_by"), MAX_CREATORS)

    runtime: int | None = None
    if kind == "movie":
        runtime = _positive_int(data.get("runtime"))
    else:
        episode_runtimes = data.get("episode_run_time")
        if isinstance(episode_runtimes, list):
            for item in episode_runtimes:
                runtime = _positive_int(item)
                if runtime is not None:
                    break

    raw_rating = data.get("vote_average")
    rating: float | None = None
    if (
        isinstance(raw_rating, (int, float))
        and not isinstance(raw_rating, bool)
        and raw_rating > 0
    ):
        rating = round(float(raw_rating), 1)
    return MediaDetails(
        genres=_names(data.get("genres")),
        cast=cast,
        creators=creators,
        runtime=runtime,
        rating=rating,
    )


def pick_best(candidates: list[MediaMeta], title: str, year: int | None) -> MediaMeta | None:
    """Choose the TMDB result matching the parsed title (and year when known)."""
    key = _match_key(title)
    if not key:
        return None
    matches = [meta for meta in candidates if _match_key(meta.title) == key]
    if not matches:
        return None
    if year is not None:
        exact = [meta for meta in matches if meta.year == year]
        if exact:
            return exact[0]
        if len(matches) == 1:
            return matches[0]
        return None  # several remakes and the year did not disambiguate
    return matches[0]


def _cache_path(state_file: Path) -> Path:
    return state_file.parent / "metadata_cache.json"


def _poster_cache_dir(state_file: Path) -> Path:
    return state_file.parent / "posters"


def _load_cache(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_cache(path: Path, cache: dict) -> None:
    tmp: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", dir=path.parent, suffix=".tmp", delete=False
        ) as fh:
            tmp = Path(fh.name)
            json.dump(cache, fh)
        os.replace(tmp, path)
    except OSError as exc:  # a broken cache must never break playback
        logger.warning("Could not write metadata cache %s: %s", path, exc)
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _store_cache_entry(path: Path, key: str, entry: dict) -> None:
    """Merge one entry under a lock so concurrent resolutions don't clobber each other."""
    with _CACHE_LOCK:
        cache = _load_cache(path)
        cache[key] = entry
        _save_cache(path, cache)


def _meta_to_dict(meta: MediaMeta) -> dict:
    return {
        "kind": meta.kind,
        "title": meta.title,
        "year": meta.year,
        "overview": meta.overview,
        "poster_url": meta.poster_url,
        "season": meta.season,
        "tmdb_id": meta.tmdb_id,
        "genres": list(meta.genres),
        "cast": list(meta.cast),
        "creators": list(meta.creators),
        "runtime": meta.runtime,
        "rating": meta.rating,
    }


def _tuple_from_raw(value: object) -> tuple[str, ...] | None:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    return tuple(item.strip() for item in value if item.strip())


def _meta_from_dict(raw: object) -> MediaMeta | None:
    if not isinstance(raw, dict):
        return None
    kind, title = raw.get("kind"), raw.get("title")
    if kind not in ("movie", "tv") or not isinstance(title, str) or not title.strip():
        return None
    year, season = raw.get("year"), raw.get("season")
    if year is not None and not isinstance(year, int):
        return None
    if season is not None and not isinstance(season, int):
        return None
    overview = raw.get("overview") or ""
    poster_url = raw.get("poster_url") or ""
    if not isinstance(overview, str) or not isinstance(poster_url, str):
        return None
    tmdb_id = raw.get("tmdb_id")
    if tmdb_id is not None and _positive_int(tmdb_id) is None:
        return None
    genres = _tuple_from_raw(raw.get("genres"))
    cast = _tuple_from_raw(raw.get("cast"))
    creators = _tuple_from_raw(raw.get("creators"))
    if genres is None or cast is None or creators is None:
        return None
    runtime = raw.get("runtime")
    if runtime is not None:
        runtime = _positive_int(runtime)
        if runtime is None:
            return None
    rating = raw.get("rating")
    if rating is not None:
        if (
            not isinstance(rating, (int, float))
            or isinstance(rating, bool)
            or rating <= 0
        ):
            return None
        rating = round(float(rating), 1)
    return MediaMeta(
        kind=kind,
        title=title.strip(),
        year=year,
        overview=overview.strip(),
        poster_url=poster_url,
        season=season,
        tmdb_id=tmdb_id,
        genres=genres,
        cast=cast,
        creators=creators,
        runtime=runtime,
        rating=rating,
    )


def _playlist_fingerprint(path: Path) -> str | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return f"{st.st_mtime_ns}:{st.st_size}"


def _cache_lookup(cache: dict, key: str, fingerprint: str) -> object:
    entry = cache.get(key)
    if not isinstance(entry, dict) or entry.get("fingerprint") != fingerprint:
        return _MISSING
    if entry.get("version") != META_VERSION:
        return _MISSING
    if "meta" not in entry:
        return _MISSING
    raw = entry["meta"]
    if raw is None:
        return None  # cached negative result
    meta = _meta_from_dict(raw)
    return meta if meta is not None else _MISSING


async def _get_json(
    url: str, params: dict, headers: dict | None = None
) -> object | None:
    try:
        timeout = aiohttp.ClientTimeout(total=TMDB_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, params=params, headers=headers) as resp:
                if resp.status != 200:
                    logger.warning("TMDB request failed (HTTP %s)", resp.status)
                    return None
                return await resp.json(content_type=None)
    except Exception as exc:  # noqa: BLE001 — metadata is decorative, never fatal
        logger.warning("TMDB request failed: %s", type(exc).__name__)
        return None


async def _get_bytes(url: str) -> bytes | None:
    try:
        timeout = aiohttp.ClientTimeout(total=TMDB_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    logger.warning("Poster download failed (HTTP %s)", resp.status)
                    return None
                if resp.content_length and resp.content_length > MAX_POSTER_BYTES:
                    logger.warning("Poster too large (%s bytes)", resp.content_length)
                    return None
                data = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    if len(data) + len(chunk) > MAX_POSTER_BYTES:
                        logger.warning("Poster too large (over %s bytes)", MAX_POSTER_BYTES)
                        return None
                    data.extend(chunk)
                return bytes(data) or None
    except Exception as exc:  # noqa: BLE001 — metadata is decorative, never fatal
        logger.warning("Poster download failed: %s", type(exc).__name__)
        return None


async def _tmdb_search(
    kind: str, title: str, year: int | None, api_key: str
) -> list[MediaMeta] | None:
    endpoint = "movie" if kind == "movie" else "tv"
    params = {"query": title, "include_adult": "false"}
    auth_params, headers = _tmdb_auth(api_key)
    params.update(auth_params)
    if year is not None:
        params["year" if kind == "movie" else "first_air_date_year"] = str(year)
    data = await _get_json(f"{TMDB_API_BASE}/search/{endpoint}", params, headers)
    if data is None:
        return None
    return parse_search_results(kind, data)


def _tmdb_auth(api_key: str) -> tuple[dict[str, str], dict[str, str] | None]:
    # TMDB v3 keys only work as api_key query params; v4 JWT tokens use Bearer auth.
    if "." in api_key:
        return {}, {"Authorization": f"Bearer {api_key}"}
    return {"api_key": api_key}, None


async def _tmdb_details(
    kind: str, tmdb_id: int, api_key: str
) -> MediaDetails | None:
    if _positive_int(tmdb_id) is None:
        return None
    endpoint = "movie" if kind == "movie" else "tv"
    params = {"append_to_response": "credits"}
    auth_params, headers = _tmdb_auth(api_key)
    params.update(auth_params)
    data = await _get_json(
        f"{TMDB_API_BASE}/{endpoint}/{tmdb_id}", params, headers
    )
    if data is None:
        return None
    return parse_details(kind, data)


def cached_metadata(
    state_file: Path, playlists: list[Playlist]
) -> tuple[list[MediaMeta | None], list[Playlist]]:
    """Return cached metadata aligned with ``playlists`` plus unresolved ones.

    This never touches the network: callers can render immediately and resolve
    the returned missing playlists in the background.
    """
    cache = _load_cache(_cache_path(state_file))
    metas: list[MediaMeta | None] = []
    missing: list[Playlist] = []
    for playlist in playlists:
        if playlist.category.lower() == "tutorials":
            metas.append(None)
            continue
        fingerprint = _playlist_fingerprint(playlist.path)
        if fingerprint is None:
            metas.append(None)
            continue
        cached = _cache_lookup(cache, str(playlist.path), fingerprint)
        if cached is _MISSING:
            metas.append(None)
            missing.append(playlist)
        elif isinstance(cached, MediaMeta):
            metas.append(cached)
        else:
            metas.append(None)
    return metas, missing


async def resolve(settings, playlist: Playlist) -> MediaMeta | None:
    """Resolve (and cache) metadata for one local playlist, best-effort."""
    if not settings.tmdb_api_key or playlist.category.lower() == "tutorials":
        return None
    fingerprint = await asyncio.to_thread(_playlist_fingerprint, playlist.path)
    if fingerprint is None:
        return None
    cache_file = _cache_path(settings.state_file)
    cache = await asyncio.to_thread(_load_cache, cache_file)
    key = str(playlist.path)
    cached = _cache_lookup(cache, key, fingerprint)
    if cached is not _MISSING:
        return cached  # MediaMeta or cached None (negative result)

    kind = await asyncio.to_thread(playlist_kind, playlist.path)
    if kind is None:
        entry = {"version": META_VERSION, "fingerprint": fingerprint, "meta": None}
        await asyncio.to_thread(_store_cache_entry, cache_file, key, entry)
        return None
    title, year, season = parse_playlist_name(playlist.name)
    if not title:
        return None

    for candidate_kind in (kind, "tv" if kind == "movie" else "movie"):
        results = await _tmdb_search(candidate_kind, title, year, settings.tmdb_api_key)
        if results is None:
            return None  # transient/API error: don't poison the cache
        meta = pick_best(results, title, year)
        if meta is None:
            continue
        if candidate_kind == "tv" and season is not None:
            meta = replace(meta, season=season)
        if meta.tmdb_id is not None:
            details = await _tmdb_details(
                meta.kind, meta.tmdb_id, settings.tmdb_api_key
            )
            if details is None:
                return meta  # transient detail failure: retry instead of caching incomplete data
            meta = replace(
                meta,
                genres=details.genres,
                cast=details.cast,
                creators=details.creators,
                runtime=details.runtime,
                rating=details.rating,
            )
        entry = {
            "version": META_VERSION,
            "fingerprint": fingerprint,
            "meta": _meta_to_dict(meta),
        }
        await asyncio.to_thread(_store_cache_entry, cache_file, key, entry)
        return meta

    entry = {"version": META_VERSION, "fingerprint": fingerprint, "meta": None}
    await asyncio.to_thread(_store_cache_entry, cache_file, key, entry)
    return None


async def poster_file(settings, playlist: Playlist, meta: MediaMeta) -> Path | None:
    """Return the cached poster path, downloading it once if needed."""
    if not meta.poster_url:
        return None
    digest = hashlib.sha1(meta.poster_url.encode()).hexdigest()
    dest = _poster_cache_dir(settings.state_file) / f"{digest}.jpg"

    def cached() -> bool:
        try:
            return dest.is_file() and dest.stat().st_size > 0
        except OSError:
            return False

    if await asyncio.to_thread(cached):
        return dest
    now = time.monotonic()
    retry_at = _POSTER_FAILED.get(meta.poster_url)
    if retry_at is not None and now < retry_at:
        return None
    data = await _get_bytes(meta.poster_url)
    if not data:
        _POSTER_FAILED[meta.poster_url] = now + POSTER_RETRY_AFTER
        return None
    _POSTER_FAILED.pop(meta.poster_url, None)

    def write_poster() -> bool:
        tmp: Path | None = None
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=dest.parent, suffix=".tmp", delete=False
            ) as fh:
                tmp = Path(fh.name)
                fh.write(data)
            os.replace(tmp, dest)
            return True
        except OSError as exc:
            logger.warning("Could not cache poster %s: %s", dest, exc)
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            return False

    if not await asyncio.to_thread(write_poster):
        return None
    return dest


def playlist_for_media(
    playlists: list[Playlist], media_path: str | None
) -> Playlist | None:
    """Find the library playlist containing ``media_path`` (mpv's current path)."""
    if not media_path:
        return None
    media_file = _local_path(media_path)
    if media_file is None:
        return None
    try:
        target = media_file.resolve()
    except OSError:
        target = media_file
    for playlist in playlists:
        try:
            entries = read_entries(playlist.path)
        except OSError:
            continue
        for entry in entries:
            candidate = _local_path(entry)
            if candidate is None:
                continue
            if not candidate.is_absolute():
                candidate = playlist.path.parent / candidate
            try:
                candidate = candidate.resolve()
            except OSError:
                pass
            if candidate == target:
                return playlist
    return None
