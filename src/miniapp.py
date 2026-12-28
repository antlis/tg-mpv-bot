"""Telegram Mini App: authenticated JSON API + static web UI.

The UI is served at ``/mini/`` from the existing aiohttp server in
:mod:`src.remote`. API requests authenticate with Telegram's signed
``initData`` payload (HMAC-SHA256 using ``BOT_TOKEN``), so they are safe to
expose through an HTTPS reverse proxy without sharing ``REMOTE_PLAY_TOKEN``.
``ALLOWED_USERS`` is enforced on the authenticated user id.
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

from src import metadata, player, playlists, remote_queue
from src.config import Settings
from src.mpv_ipc import MpvError, MpvNotRunning

logger = logging.getLogger("tg-mpv-bot.miniapp")

STATIC_DIR = Path(__file__).resolve().parent / "static" / "mini"
INIT_DATA_MAX_AGE = 24 * 60 * 60
INIT_DATA_FUTURE_SKEW = 60
SETTINGS_KEY = web.AppKey("settings", Settings)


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
    from src import remote

    settings = request.app[remote.SETTINGS_KEY]
    if not is_mini_app_url(settings.mini_app_url):
        return _error(404, "not found")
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
    from src import remote

    return request.app[remote.SETTINGS_KEY]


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

    try:
        status = await remote.current_status(_settings(request))
    except MpvNotRunning:
        return _error(503, "mpv is not running")
    except Exception:
        logger.exception("Mini App status failed")
        return _error(500, "status failed")
    return web.json_response({"ok": True, **status})


async def _api_play(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except ValueError:
        return _error(400, "expected a JSON object")
    if not isinstance(body, dict):
        return _error(400, "expected a JSON object")
    playlist_id = body.get("id")
    if not isinstance(playlist_id, str) or not playlist_id:
        return _error(400, "id must be a non-empty string")

    settings = _settings(request)
    try:
        pls = await asyncio.to_thread(playlists.discover, settings.playlist_dirs)
    except Exception:
        logger.exception("Mini App library scan failed")
        return _error(500, "library scan failed")
    playlist = next((pl for pl in pls if _playlist_id(pl.path) == playlist_id), None)
    if playlist is None:
        return _error(400, "unknown playlist id")
    logger.info("Mini App play from %s: %s", request.remote, playlist.name)
    remote_queue.cancel()
    async with remote_queue.play_lock:
        try:
            await asyncio.to_thread(player.play, settings, playlist.path)
        except Exception:
            logger.exception("Mini App play failed")
            return _error(500, "playback failed")
    return web.json_response({"ok": True, "title": playlist.display})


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
    app.router.add_post("/mini/api/play", _api_play)
    app.router.add_post("/mini/api/ctl", _api_ctl)


def is_miniapp_path(path: str) -> bool:
    """True for every path owned by the Mini App (bearer auth is handled separately)."""
    return path == "/mini" or path.startswith("/mini/")
