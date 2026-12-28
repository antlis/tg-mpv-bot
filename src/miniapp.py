"""Telegram Mini App: authenticated JSON API + static web UI.

The UI and API run on their own private listener (``MINI_APP_BIND``) so the
Mini App can be reached over LAN/Tailscale without sharing the public remote
API endpoint. API requests authenticate with Telegram's signed ``initData``
payload (HMAC-SHA256 using ``BOT_TOKEN``); ``ALLOWED_USERS`` is enforced on
the authenticated user id.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from aiohttp import web

from src import metadata, player, playlists, remote_queue, state
from src.config import Settings
from src.mpv_ipc import MpvError, MpvNotRunning

logger = logging.getLogger("tg-mpv-bot.miniapp")

STATIC_DIR = Path(__file__).resolve().parent / "static" / "mini"
INIT_DATA_MAX_AGE = 24 * 60 * 60
INIT_DATA_FUTURE_SKEW = 60
SETTINGS_KEY = web.AppKey("settings", Settings)
_ART_PLACEHOLDER = Path(__file__).resolve().parent.parent / "assets" / "radio-placeholder.png"
_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".avif")


@dataclass(frozen=True)
class MiniUser:
    id: int
    first_name: str = ""
    username: str = ""


@dataclass
class _MiniAppState:
    metadata_task: asyncio.Task | None = None
    playlists: list[playlists.Playlist] | None = None


STATE_KEY = web.AppKey("miniapp_state", _MiniAppState)


MINI_USER_KEY = web.RequestKey("mini_user", MiniUser)


def is_mini_app_url(url: str) -> bool:
    """Whether ``url`` is an absolute HTTPS URL for the ``/mini`` page."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and bool(parsed.netloc)
        and not parsed.username
        and not parsed.password
        and parsed.path in ("/mini", "/mini/")
        and not parsed.query
        and not parsed.fragment
    )


def validate_init_data(
    init_data: str,
    bot_token: str,
    *,
    max_age: int = INIT_DATA_MAX_AGE,
    now: float | None = None,
) -> MiniUser:
    """Validate Telegram WebApp ``initData`` and return its user.

    Raises :class:`ValueError` for malformed, wrongly signed or expired data.
    """
    if not isinstance(init_data, str) or not init_data.strip() or not bot_token:
        raise ValueError("missing init data")
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError as exc:
        raise ValueError("malformed init data") from exc

    data: dict[str, str] = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("duplicate init data field")
        data[key] = value

    given_hash = data.pop("hash", "")
    if not given_hash:
        raise ValueError("missing hash")
    check_string = "\n".join(f"{key}={data[key]}" for key in sorted(data))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(
        secret_key, check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_hash, given_hash):
        raise ValueError("invalid hash")

    try:
        auth_date = int(data["auth_date"])
    except (KeyError, ValueError) as exc:
        raise ValueError("invalid auth date") from exc
    current = time.time() if now is None else now
    if auth_date <= 0 or auth_date > current + INIT_DATA_FUTURE_SKEW:
        raise ValueError("invalid auth date")
    if current - auth_date > max_age:
        raise ValueError("expired init data")

    try:
        user_data = json.loads(data["user"])
    except (KeyError, ValueError) as exc:
        raise ValueError("invalid user") from exc
    if not isinstance(user_data, dict):
        raise ValueError("invalid user")
    user_id = user_data.get("id")
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise ValueError("invalid user")
    first_name = user_data.get("first_name")
    username = user_data.get("username")
    return MiniUser(
        id=user_id,
        first_name=first_name if isinstance(first_name, str) else "",
        username=username if isinstance(username, str) else "",
    )


def _error(status: int, message: str) -> web.Response:
    return web.json_response({"ok": False, "error": message}, status=status)


def _init_data_from_request(request: web.Request) -> str:
    raw = request.headers.get("X-Telegram-Init-Data", "").strip()
    if raw:
        return raw
    scheme, _, value = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "tma":
        return value.strip()
    return ""


@web.middleware
async def auth_middleware(
    request: web.Request,
    handler: Any,
) -> web.StreamResponse:
    """Authenticate Mini App API calls with signed Telegram ``initData``."""
    if not request.path.startswith("/mini/api/"):
        return await handler(request)
    settings = request.app[SETTINGS_KEY]
    try:
        user = validate_init_data(_init_data_from_request(request), settings.bot_token)
    except ValueError:
        logger.warning(
            "Rejected Mini App request %s %s from %s: invalid init data",
            request.method,
            request.path,
            request.remote,
        )
        return _error(401, "unauthorized")
    if settings.is_restricted and user.id not in settings.allowed_users:
        logger.warning("Rejected Mini App request from user %s: not allowed", user.id)
        return _error(403, "forbidden")
    request[MINI_USER_KEY] = user
    return await handler(request)


def _settings(request: web.Request) -> Settings:
    return request.app[SETTINGS_KEY]


async def _redirect_to_slash(_request: web.Request) -> web.Response:
    return web.Response(status=302, headers={"Location": "/mini/"})


async def _index(_request: web.Request) -> web.StreamResponse:
    try:
        return web.FileResponse(STATIC_DIR / "index.html")
    except OSError:
        return _error(404, "Mini App UI not found")


async def _api_me(request: web.Request) -> web.Response:
    user = request[MINI_USER_KEY]
    return web.json_response(
        {
            "ok": True,
            "user": {"id": user.id, "first_name": user.first_name, "username": user.username},
        }
    )


def _playlist_id(path: Path) -> str:
    return hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16]


def _history_id(target: str) -> str:
    return hashlib.sha256(target.encode()).hexdigest()[:16]


def _find_local_image(path: Path | None) -> Path | None:
    if path is None:
        return None
    try:
        candidates = [path.with_suffix(ext) for ext in _IMAGE_SUFFIXES]
        for stem in ("cover", "poster", "folder", "thumb", "fanart"):
            candidates.extend(path.parent / f"{stem}{ext}" for ext in _IMAGE_SUFFIXES)
        for candidate in candidates:
            if candidate.is_file():
                return candidate
    except OSError:
        return None
    return None


def _playlist_image(playlist: playlists.Playlist) -> Path | None:
    try:
        entries = playlists.read_entries(playlist.path)
    except OSError:
        return None
    for entry in entries:
        local = metadata._local_path(entry)
        if local is None:
            continue
        if not local.is_absolute():
            local = playlist.path.parent / local
        image = _find_local_image(local)
        if image is not None:
            return image
    return _find_local_image(playlist.path)


def _playlist_for_current(
    pls: list[playlists.Playlist], media_path: str | None
) -> playlists.Playlist | None:
    if not media_path:
        return None
    found = metadata.playlist_for_media(pls, media_path)
    if found is not None:
        return found
    try:
        target = Path(media_path).resolve()
    except OSError:
        target = Path(media_path)
    for playlist in pls:
        try:
            if playlist.path.resolve() == target:
                return playlist
        except OSError:
            continue
    return None


def _current_media(
    settings: Settings, status: dict[str, Any], pls: list[playlists.Playlist]
) -> dict[str, Any]:
    media_path = status.get("path") if isinstance(status.get("path"), str) else None
    playlist = _playlist_for_current(pls, media_path)
    if playlist is not None:
        meta = None
        if settings.tmdb_api_key:
            metas, _ = metadata.cached_metadata(settings.state_file, [playlist])
            meta = metas[0] if metas else None
        poster = meta.poster_url if meta is not None else ""
        if not poster:
            local = _playlist_image(playlist)
            if local is None and media_path:
                local = _find_local_image(metadata._local_path(media_path))
            poster = f"/mini/art/{_playlist_id(playlist.path)}" if local else ""
        return {
            "id": _playlist_id(playlist.path),
            "title": meta.title if meta is not None else playlist.display,
            "category": playlist.category,
            "poster": poster or "/mini/art/placeholder",
        }
    entries = state.history(settings.state_file)
    if entries and entries[0].is_url and (
        not media_path or media_path.startswith(("http://", "https://"))
    ):
        entry = entries[0]
        return {
            "id": "",
            "title": entry.name or status.get("title") or "",
            "category": "url",
            "poster": entry.thumb or "/mini/art/placeholder",
        }
    if media_path and not media_path.startswith(("http://", "https://")):
        local = _find_local_image(metadata._local_path(media_path))
        if local is not None:
            return {
                "id": "",
                "title": status.get("title") or "",
                "category": "local",
                "poster": "/mini/art/current",
            }
    return {
        "id": "",
        "title": status.get("title") or "",
        "category": "",
        "poster": "/mini/art/placeholder",
    }


def _meta_fields(meta: metadata.MediaMeta | None, display: str) -> dict[str, Any]:
    if meta is None:
        return {
            "title": display,
            "year": None,
            "overview": "",
            "genres": [],
            "rating": None,
            "poster": "",
        }
    return {
        "title": meta.title,
        "year": meta.year,
        "overview": meta.overview,
        "genres": list(meta.genres),
        "rating": meta.rating,
        "poster": meta.poster_url,
    }


def _library_data(
    settings: Settings,
) -> tuple[dict[str, Any], list[playlists.Playlist], list[playlists.Playlist]]:
    pls = playlists.discover(settings.playlist_dirs)
    if settings.tmdb_api_key:
        metas, missing = metadata.cached_metadata(settings.state_file, pls)
    else:
        metas, missing = [None] * len(pls), []
    items = []
    for pl, meta in zip(pls, metas, strict=True):
        item = {
            "id": _playlist_id(pl.path),
            "name": pl.name,
            "display": pl.display,
            "category": pl.category,
            "subcategory": pl.subcategory,
        }
        item.update(_meta_fields(meta, pl.display))
        items.append(item)
    payload = {
        "ok": True,
        "categories": sorted({p.category for p in pls}, key=str.lower),
        "playlists": items,
    }
    return payload, pls, missing


def _metadata_task_running(app: web.Application) -> bool:
    task = app[STATE_KEY].metadata_task
    return task is not None and not task.done()


async def _warm_metadata(
    app: web.Application,
    settings: Settings,
    missing: list[playlists.Playlist],
) -> None:
    try:
        sem = asyncio.Semaphore(4)

        async def one(playlist: playlists.Playlist) -> None:
            async with sem:
                try:
                    await metadata.resolve(settings, playlist)
                except Exception:
                    logger.exception("Mini App metadata warm failed: %s", playlist.name)

        await asyncio.gather(*(one(pl) for pl in missing))
    finally:
        state = app[STATE_KEY]
        if state.metadata_task is asyncio.current_task():
            state.metadata_task = None


def _ensure_metadata_warm(
    app: web.Application,
    settings: Settings,
    missing: list[playlists.Playlist],
) -> None:
    if _metadata_task_running(app):
        return
    app[STATE_KEY].metadata_task = asyncio.create_task(
        _warm_metadata(app, settings, missing)
    )


async def _cleanup_metadata(app: web.Application) -> None:
    state = app[STATE_KEY]
    task = state.metadata_task
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    state.metadata_task = None


async def _api_library(request: web.Request) -> web.Response:
    settings = _settings(request)
    try:
        payload, pls, missing = await asyncio.to_thread(_library_data, settings)
    except Exception:
        logger.exception("Mini App library scan failed")
        return _error(500, "library scan failed")
    request.app[STATE_KEY].playlists = pls
    if settings.tmdb_api_key and missing:
        _ensure_metadata_warm(request.app, settings, missing)
    payload["metadata_warming"] = _metadata_task_running(request.app)
    return web.json_response(payload)


async def _api_metadata(request: web.Request) -> web.Response:
    settings = _settings(request)
    pls = request.app[STATE_KEY].playlists
    if pls is None:
        return _error(409, "library not loaded")
    try:
        if settings.tmdb_api_key:
            metas, _ = await asyncio.to_thread(
                metadata.cached_metadata, settings.state_file, pls
            )
        else:
            metas = [None] * len(pls)
    except Exception:
        logger.exception("Mini App metadata refresh failed")
        return _error(500, "metadata refresh failed")
    updates = {
        _playlist_id(pl.path): _meta_fields(meta, pl.display)
        for pl, meta in zip(pls, metas, strict=True)
        if meta is not None
    }
    return web.json_response(
        {
            "ok": True,
            "metadata": updates,
            "metadata_warming": _metadata_task_running(request.app),
        }
    )


async def _api_status(request: web.Request) -> web.Response:
    from src import remote

    settings = _settings(request)
    try:
        status = await remote.current_status(settings)
    except MpvNotRunning:
        return _error(503, "mpv is not running")
    except Exception:
        logger.exception("Mini App status failed")
        return _error(500, "status failed")
    try:
        pls = await asyncio.to_thread(playlists.discover, settings.playlist_dirs)
        media = await asyncio.to_thread(_current_media, settings, status, pls)
    except Exception:
        logger.exception("Mini App current media lookup failed")
        media = {"id": "", "title": status.get("title") or "", "category": "", "poster": "/mini/art/placeholder"}
    tracks = {"audio": [], "sub": []}
    try:
        raw_tracks = await asyncio.to_thread(remote._client(settings).read_tracks)
        if isinstance(raw_tracks, dict):
            tracks = {
                "audio": raw_tracks.get("audio") if isinstance(raw_tracks.get("audio"), list) else [],
                "sub": raw_tracks.get("sub") if isinstance(raw_tracks.get("sub"), list) else [],
            }
    except (MpvNotRunning, MpvError, AttributeError):
        pass
    except Exception:
        logger.debug("Mini App track lookup failed", exc_info=True)
    payload = {k: v for k, v in status.items() if k != "path"}
    payload.update({"media": media, "tracks": tracks, "epoch": player.playback_epoch()})
    return web.json_response({"ok": True, **payload})


async def _api_play(request: web.Request) -> web.Response:
    from src import remote

    try:
        body = await request.json()
    except ValueError:
        return _error(400, "expected a JSON object")
    if not isinstance(body, dict):
        return _error(400, "expected a JSON object")
    settings = _settings(request)
    keys = [key for key in ("id", "url", "history_id") if body.get(key) is not None]
    if len(keys) != 1:
        return _error(400, "provide exactly one of id, url or history_id")

    kind = "playlist"
    start_at: float | None = None
    target: Path | str
    title = ""
    if keys[0] == "id":
        playlist_id = body.get("id")
        if not isinstance(playlist_id, str) or not playlist_id:
            return _error(400, "id must be a non-empty string")
        try:
            pls = await asyncio.to_thread(playlists.discover, settings.playlist_dirs)
        except Exception:
            logger.exception("Mini App library scan failed")
            return _error(500, "library scan failed")
        playlist = next((pl for pl in pls if _playlist_id(pl.path) == playlist_id), None)
        if playlist is None:
            return _error(400, "unknown playlist id")
        target = playlist.path
        title = playlist.display
    elif keys[0] == "url":
        try:
            url, start_at = remote.parse_play_request(
                {"url": body.get("url"), "start": body.get("start")}
            )
        except ValueError as exc:
            return _error(400, str(exc))
        target = url
        kind = "url"
    else:
        history_id = body.get("history_id")
        if not isinstance(history_id, str) or not history_id:
            return _error(400, "history_id must be a non-empty string")
        try:
            entries = await asyncio.to_thread(state.history, settings.state_file)
        except Exception:
            logger.exception("Mini App history read failed")
            return _error(500, "history unavailable")
        entry = next((e for e in entries if _history_id(e.target) == history_id), None)
        if entry is None:
            return _error(400, "unknown history id")
        title = entry.name
        if entry.is_url:
            target = entry.target
            kind = "url"
            if body.get("resume", True) and entry.pos > 0:
                start_at = float(entry.pos)
        else:
            target = Path(entry.target)
            kind = "playlist" if target.suffix.lower() == ".m3u" else "file"

    logger.info("Mini App play from %s: %s", request.remote, title or target)
    remote_queue.cancel()
    async with remote_queue.play_lock:
        try:
            if kind == "playlist":
                await asyncio.to_thread(player.play, settings, Path(target))
            elif kind == "file":
                await asyncio.to_thread(player.play_file, settings, Path(target), title)
            else:
                title = await asyncio.to_thread(
                    player.play_url, settings, str(target), None, start_at
                )
        except player.UrlPlaybackError as exc:
            return _error(422, str(exc))
        except Exception:
            logger.exception("Mini App play failed")
            return _error(500, "playback failed")
    return web.json_response(
        {"ok": True, "title": title, "epoch": player.playback_epoch()}
    )


async def _api_ctl(request: web.Request) -> web.Response:
    from src import remote

    try:
        body = await request.json()
    except ValueError:
        return _error(400, "expected a JSON object")
    try:
        action, position = remote.parse_ctl_request(body)
    except ValueError as exc:
        return _error(400, str(exc))
    logger.info("Mini App ctl from %s: %s", request.remote, action)
    try:
        await remote.execute_ctl(_settings(request), action, position)
    except MpvNotRunning:
        return _error(503, "mpv is not running")
    except MpvError as exc:
        return _error(422, str(exc))
    except Exception:
        logger.exception("Mini App ctl failed")
        return _error(500, "control failed")
    return web.json_response({"ok": True, "action": action})


async def _api_history(request: web.Request) -> web.Response:
    settings = _settings(request)
    try:
        entries = await asyncio.to_thread(state.history, settings.state_file)
    except Exception:
        logger.exception("Mini App history read failed")
        return _error(500, "history unavailable")
    items = []
    for entry in entries[:100]:
        if entry.is_url:
            kind = "url"
        else:
            kind = "playlist" if entry.target.lower().endswith(".m3u") else "file"
        item = {
            "id": _history_id(entry.target),
            "name": entry.name,
            "kind": kind,
            "at": entry.at,
            "pos": entry.pos,
            "thumb": entry.thumb if entry.is_url else "",
        }
        if entry.is_url:
            item["url"] = entry.target
        items.append(item)
    return web.json_response({"ok": True, "history": items})


async def _api_art(request: web.Request) -> web.StreamResponse:
    settings = _settings(request)
    token = request.match_info.get("token", "")
    if token == "placeholder":
        image = _ART_PLACEHOLDER
    elif token == "current":
        entries = await asyncio.to_thread(state.history, settings.state_file)
        image = None
        if entries and not entries[0].is_url:
            target = Path(entries[0].target)
            if target.suffix.lower() == ".m3u":
                try:
                    entries_in_playlist = playlists.read_entries(target)
                except OSError:
                    entries_in_playlist = []
                image = None
                for entry in entries_in_playlist:
                    local = metadata._local_path(entry)
                    if local is not None:
                        if not local.is_absolute():
                            local = target.parent / local
                        image = _find_local_image(local)
                        if image is not None:
                            break
            else:
                image = _find_local_image(target)
    else:
        try:
            pls = await asyncio.to_thread(playlists.discover, settings.playlist_dirs)
        except Exception:
            pls = []
        playlist = next((pl for pl in pls if _playlist_id(pl.path) == token), None)
        image = _playlist_image(playlist) if playlist is not None else None
    if image is None or not image.is_file():
        return _error(404, "artwork not found")
    return web.FileResponse(image)


def add_routes(app: web.Application) -> None:
    """Register the Mini App static UI and API on the existing web app."""
    app[STATE_KEY] = _MiniAppState()
    app.on_cleanup.append(_cleanup_metadata)
    app.router.add_get("/mini", _redirect_to_slash)
    app.router.add_get("/mini/", _index)
    app.router.add_static("/mini/static", STATIC_DIR, name="miniapp_static")
    app.router.add_get("/mini/api/me", _api_me)
    app.router.add_get("/mini/api/library", _api_library)
    app.router.add_get("/mini/api/metadata", _api_metadata)
    app.router.add_get("/mini/api/status", _api_status)
    app.router.add_get("/mini/api/history", _api_history)
    app.router.add_post("/mini/api/play", _api_play)
    app.router.add_post("/mini/api/ctl", _api_ctl)
    app.router.add_get("/mini/art/{token}", _api_art)


def enabled(settings: Settings) -> bool:
    """Whether the private Mini App listener should run."""
    return is_mini_app_url(settings.mini_app_url)


def make_app(settings: Settings) -> web.Application:
    app = web.Application(middlewares=[auth_middleware])
    app[SETTINGS_KEY] = settings
    if enabled(settings):
        add_routes(app)
    return app


async def start(settings: Settings) -> web.AppRunner | None:
    """Start the private Mini App listener when configured; runner or None."""
    if not enabled(settings):
        return None
    runner = web.AppRunner(make_app(settings))
    await runner.setup()
    host, _, port = settings.mini_app_bind.rpartition(":")
    await web.TCPSite(runner, host or "127.0.0.1", int(port)).start()
    logger.info(
        "Mini App server on %s (Telegram initData + ALLOWED_USERS)",
        settings.mini_app_bind,
    )
    return runner
