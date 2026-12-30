"""Telegram Mini App: authenticated JSON API + static web UI.

The UI and API run on their own private listener (``MINI_APP_BIND``) so the
Mini App can be reached over LAN/Tailscale without sharing the public remote
API endpoint. UI, static assets, artwork and API require a signed session cookie
(browser login link from ``/mini``) or Telegram's signed ``initData`` payload
(HMAC-SHA256 using ``BOT_TOKEN``); ``ALLOWED_USERS`` is enforced on the user id.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import time
from dataclasses import dataclass, field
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
LOGIN_WIDGET_MAX_AGE = 24 * 60 * 60
LOGIN_WIDGET_FUTURE_SKEW = 60
SESSION_COOKIE = "mini_session"
SESSION_MAX_AGE = 30 * 24 * 60 * 60
BROWSER_TOKEN_MAX_AGE = 60 * 60
_PUBLIC_PATHS = {
    "/mini/auth",
    "/mini/api/session",
    "/mini/manifest.webmanifest",
    "/mini/sw.js",
    "/mini/favicon.svg",
    "/mini/icon-192.png",
    "/mini/icon-512.png",
}
SETTINGS_KEY = web.AppKey("settings", Settings)
BOT_KEY = web.AppKey("miniapp_bot", object)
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
    media_index: dict[str, playlists.Playlist] | None = None
    media_index_task: asyncio.Task | None = None
    media_cache: dict[str, dict[str, Any]] = field(default_factory=dict)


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


def _sign(bot_token: str, purpose: str, payload: str) -> str:
    return hmac.new(
        bot_token.encode("utf-8"),
        f"{purpose}:{payload}".encode(),
        hashlib.sha256,
    ).hexdigest()


def _make_signed_token(
    user_id: int,
    bot_token: str,
    purpose: str,
    max_age: int,
    *,
    now: float | None = None,
) -> str:
    if not bot_token or user_id <= 0:
        raise ValueError("invalid token parameters")
    expires = int((time.time() if now is None else now) + max_age)
    payload = f"{user_id}.{expires}"
    return f"{payload}.{_sign(bot_token, purpose, payload)}"


def _parse_signed_token(
    token: str,
    bot_token: str,
    purpose: str,
    *,
    now: float | None = None,
) -> int:
    if not isinstance(token, str) or not bot_token:
        raise ValueError("missing token")
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("malformed token")
    user_part, expires_part, signature = parts
    try:
        user_id = int(user_part)
        expires = int(expires_part)
    except ValueError as exc:
        raise ValueError("malformed token") from exc
    if user_id <= 0 or expires <= 0:
        raise ValueError("malformed token")
    payload = f"{user_id}.{expires}"
    expected = _sign(bot_token, purpose, payload)
    if not hmac.compare_digest(expected, signature):
        raise ValueError("invalid signature")
    current = time.time() if now is None else now
    if expires < current:
        raise ValueError("expired token")
    return user_id


def make_browser_token(
    user_id: int,
    bot_token: str,
    *,
    max_age: int = BROWSER_TOKEN_MAX_AGE,
    now: float | None = None,
) -> str:
    """Create a short-lived browser sign-in token for an allowed Telegram user."""
    return _make_signed_token(user_id, bot_token, "browser", max_age, now=now)


def validate_browser_token(
    token: str,
    bot_token: str,
    *,
    now: float | None = None,
) -> int:
    """Return the user id from a browser sign-in token, or raise ValueError."""
    return _parse_signed_token(token, bot_token, "browser", now=now)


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


def validate_login_widget(
    data: Any,
    bot_token: str,
    *,
    max_age: int = LOGIN_WIDGET_MAX_AGE,
    now: float | None = None,
) -> MiniUser:
    """Validate a Telegram Login Widget payload and return its user.

    Telegram signs the sorted ``key=value`` fields (excluding ``hash``) with
    HMAC-SHA256 using ``SHA256(BOT_TOKEN)`` as the key.
    """
    if not isinstance(data, dict) or not bot_token:
        raise ValueError("missing login data")
    fields: dict[str, str] = {}
    for key, value in data.items():
        if not isinstance(key, str) or not key or key == "hash":
            continue
        if value is None:
            continue
        if isinstance(value, (bool, dict, list)):
            raise ValueError("malformed login data")
        fields[key] = str(value)
    given_hash = data.get("hash")
    if not isinstance(given_hash, str) or not given_hash:
        raise ValueError("missing hash")
    check_string = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret_key = hashlib.sha256(bot_token.encode("utf-8")).digest()
    expected_hash = hmac.new(
        secret_key, check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_hash, given_hash):
        raise ValueError("invalid hash")

    try:
        auth_date = int(fields["auth_date"])
    except (KeyError, ValueError) as exc:
        raise ValueError("invalid auth date") from exc
    current = time.time() if now is None else now
    if auth_date <= 0 or auth_date > current + LOGIN_WIDGET_FUTURE_SKEW:
        raise ValueError("invalid auth date")
    if current - auth_date > max_age:
        raise ValueError("expired login data")

    try:
        user_id = int(fields["id"])
    except (KeyError, ValueError) as exc:
        raise ValueError("invalid user") from exc
    if user_id <= 0:
        raise ValueError("invalid user")
    return MiniUser(
        id=user_id,
        first_name=fields.get("first_name", ""),
        username=fields.get("username", ""),
    )


def _error(status: int, message: str) -> web.Response:
    return web.json_response(
        {"ok": False, "error": message},
        status=status,
        headers={"Cache-Control": "no-store"},
    )


def _init_data_from_request(request: web.Request) -> str:
    raw = request.headers.get("X-Telegram-Init-Data", "").strip()
    if raw:
        return raw
    scheme, _, value = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "tma":
        return value.strip()
    return ""


def _allowed(settings: Settings, user: MiniUser) -> bool:
    return not settings.is_restricted or user.id in settings.allowed_users


def _session_user(request: web.Request, settings: Settings) -> MiniUser | None:
    token = request.cookies.get(SESSION_COOKIE, "")
    if not token:
        return None
    try:
        user_id = _parse_signed_token(token, settings.bot_token, "session")
    except ValueError:
        return None
    return MiniUser(id=user_id)


def _request_user(request: web.Request, settings: Settings) -> MiniUser | None:
    user = _session_user(request, settings)
    if user is not None:
        return user
    raw = _init_data_from_request(request)
    if not raw:
        return None
    try:
        return validate_init_data(raw, settings.bot_token)
    except ValueError:
        return None


def _set_session_cookie(
    response: web.StreamResponse,
    request: web.Request,
    settings: Settings,
    user_id: int,
) -> None:
    token = _make_signed_token(user_id, settings.bot_token, "session", SESSION_MAX_AGE)
    secure = request.secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_MAX_AGE,
        path="/mini",
        secure=secure,
        httponly=True,
        samesite="None" if secure else "Lax",
    )


_AUTH_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <title>tg-mpv-bot</title>
  <meta name="theme-color" content="#0f1115">
  <link rel="manifest" href="/mini/manifest.webmanifest">
  <link rel="icon" href="/mini/favicon.svg" type="image/svg+xml">
  <link rel="apple-touch-icon" href="/mini/icon-192.png">
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root { color-scheme: dark; --bg: #0f1115; --surface: #171a21; --text: #eef1f6;
      --muted: #8b93a7; --accent: #3390ec; --danger: #ef5350; --border: #2b303b; }
    * { box-sizing: border-box; }
    [hidden] { display: none !important; }
    body { margin: 0; background: var(--bg); color: var(--text);
      font: 15px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
    .auth { max-width: 420px; margin: 0 auto; padding: 48px 18px; }
    .eyebrow { font-size: 11px; letter-spacing: .08em; text-transform: uppercase;
      color: var(--muted); font-weight: 650; }
    h1 { margin: 6px 0 18px; font-size: 24px; }
    p { color: var(--muted); }
    .err { color: var(--danger); }
    .loading { display: flex; flex-direction: column; align-items: center; gap: 12px;
      padding: 48px 0; color: var(--muted); }
    .spinner { width: 28px; height: 28px; border: 3px solid var(--border);
      border-top-color: var(--accent); border-radius: 50%; animation: spin .8s linear infinite; }
    @keyframes spin { to { transform: rotate(360deg); } }
    label { display: block; margin: 18px 0 6px; font-size: 13px; color: var(--muted); }
    input { width: 100%; padding: 11px 12px; border-radius: 10px; border: 1px solid var(--border);
      background: var(--surface); color: var(--text); font: inherit; }
    button { width: 100%; margin-top: 12px; min-height: 44px; border: 0; border-radius: 10px;
      background: var(--accent); color: #fff; font: inherit; font-weight: 650; cursor: pointer; }
    .telegram-login { display: flex; justify-content: center; margin-top: 18px; }
  </style>
</head>
<body>
  <main class="auth">
    <div class="eyebrow">tg-mpv-bot</div>
    <div id="loading" class="loading" aria-live="polite">
      <div class="spinner" aria-hidden="true"></div>
      <p>Opening Mini App…</p>
    </div>
    <section id="signin" hidden>
      <h1>Sign in</h1>
      <p id="hint">Opening from Telegram…</p>
      <p id="err" class="err" __ERR_HIDDEN__>__ERROR__</p>
      <div id="telegram-login" class="telegram-login" hidden></div>
      <form id="form" hidden>
        <label for="token">Browser access token</label>
        <input id="token" type="password" autocomplete="off" required>
        <button type="submit">Open Mini App</button>
      </form>
    </section>
  </main>
  <script>
  (() => {
    const tg = window.Telegram && window.Telegram.WebApp;
    const form = document.getElementById("form");
    const err = document.getElementById("err");
    const hint = document.getElementById("hint");
    const input = document.getElementById("token");
    const loading = document.getElementById("loading");
    const signin = document.getElementById("signin");
    const telegramLogin = document.getElementById("telegram-login");
    const botUsername = __BOT_USERNAME_JSON__;
    function showSignin() {
      loading.hidden = true;
      signin.hidden = false;
    }
    function mountTelegramLogin() {
      if (!botUsername || !telegramLogin) return;
      window.tgMpvTelegramLogin = (user) => login({telegram: user});
      const script = document.createElement("script");
      script.async = true;
      script.src = "https://telegram.org/js/telegram-widget.js?22";
      script.dataset.telegramLogin = botUsername;
      script.dataset.size = "large";
      script.dataset.radius = "10";
      script.dataset.userpic = "true";
      script.dataset.onauth = "tgMpvTelegramLogin(user)";
      telegramLogin.appendChild(script);
      telegramLogin.hidden = false;
    }
    async function login(body) {
      try {
        const res = await fetch("/mini/api/session", {
          method: "POST",
          credentials: "include",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify(body),
        });
        const data = await res.json().catch(() => null);
        if (res.ok && data && data.ok) {
          location.replace("/mini/");
          return;
        }
        err.textContent = (data && data.error) || "Sign-in failed";
        err.hidden = false;
        form.hidden = Boolean(botUsername);
        hint.hidden = true;
        showSignin();
      } catch (_) {
        err.textContent = "Sign-in failed";
        err.hidden = false;
        form.hidden = Boolean(botUsername);
        hint.hidden = true;
        showSignin();
      }
    }
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      login({token: input.value.trim()});
    });
    if (tg && tg.initData) {
      if (tg.ready) tg.ready();
      login({init_data: tg.initData});
    } else {
      if (botUsername) {
        mountTelegramLogin();
        hint.textContent = "Sign in with your Telegram account.";
      } else {
        hint.textContent = 'Open /mini in the bot and tap "Open in browser", or paste the token from that link.';
        form.hidden = false;
      }
      showSignin();
    }
  })();
  </script>
</body>
</html>
"""


def _auth_html(settings: Settings, error: str = "") -> web.Response:
    username = settings.bot_username.strip().lstrip("@")
    if not username or not all(ch.isalnum() or ch == "_" for ch in username):
        username = ""
    body = (
        _AUTH_HTML.replace("__ERR_HIDDEN__", "" if error else "hidden")
        .replace("__ERROR__", html.escape(error))
        .replace("__BOT_USERNAME_JSON__", json.dumps(username))
    )
    return web.Response(
        text=body, content_type="text/html", headers={"Cache-Control": "no-store"}
    )


@web.middleware
async def auth_middleware(
    request: web.Request,
    handler: Any,
) -> web.StreamResponse:
    """Gate the Mini App UI, static assets, artwork and API by session or initData."""
    path = request.path
    if (
        path in _PUBLIC_PATHS
        or path.startswith("/mini/static/")
        or not path.startswith("/mini")
    ):
        return await handler(request)
    settings = request.app[SETTINGS_KEY]
    if not enabled(settings):
        return await handler(request)
    if path.startswith("/mini/api/"):
        user = _request_user(request, settings)
        if user is None:
            logger.warning(
                "Rejected Mini App request %s %s from %s: invalid init data",
                request.method,
                request.path,
                request.remote,
            )
            return _error(401, "unauthorized")
        if not _allowed(settings, user):
            logger.warning("Rejected Mini App request from user %s: not allowed", user.id)
            return _error(403, "forbidden")
        request[MINI_USER_KEY] = user
        response = await handler(request)
        response.headers["Cache-Control"] = "no-store"
        return response
    user = _request_user(request, settings)
    if user is None:
        if path in ("/mini", "/mini/"):
            # Serve sign-in directly so Telegram's #tgWebAppData fragment survives.
            return _auth_html(settings)
        return _error(401, "unauthorized")
    if not _allowed(settings, user):
        return _error(403, "forbidden")
    request[MINI_USER_KEY] = user
    return await handler(request)


def _settings(request: web.Request) -> Settings:
    return request.app[SETTINGS_KEY]


async def _redirect_to_slash(_request: web.Request) -> web.Response:
    return web.Response(status=302, headers={"Location": "/mini/"})


async def _auth_page(request: web.Request) -> web.StreamResponse:
    settings = _settings(request)
    token = request.query.get("token", "").strip()
    if token:
        try:
            user_id = validate_browser_token(token, settings.bot_token)
        except ValueError:
            return _auth_html(settings, "Invalid or expired browser link.")
        if settings.is_restricted and user_id not in settings.allowed_users:
            return _auth_html(
                settings, "This Telegram account is not allowed to control this bot."
            )
        response = web.Response(status=302, headers={"Location": "/mini/"})
        _set_session_cookie(response, request, settings, user_id)
        return response
    user = _session_user(request, settings)
    if user is not None and _allowed(settings, user):
        return web.Response(status=302, headers={"Location": "/mini/"})
    return _auth_html(settings)


async def _api_session(request: web.Request) -> web.Response:
    settings = _settings(request)
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        return _error(400, "invalid request")
    token = body.get("token")
    telegram = body.get("telegram")
    if isinstance(telegram, dict):
        try:
            user = validate_login_widget(telegram, settings.bot_token)
        except ValueError:
            return _error(401, "unauthorized")
    elif isinstance(token, str) and token.strip():
        try:
            user_id = validate_browser_token(token.strip(), settings.bot_token)
        except ValueError:
            return _error(401, "unauthorized")
        user = MiniUser(id=user_id, first_name="Browser")
    else:
        raw = body.get("init_data")
        raw = raw.strip() if isinstance(raw, str) else ""
        raw = raw or _init_data_from_request(request)
        try:
            user = validate_init_data(raw, settings.bot_token)
        except ValueError:
            return _error(401, "unauthorized")
    if settings.is_restricted and user.id not in settings.allowed_users:
        return _error(403, "forbidden")
    response = web.json_response(
        {
            "ok": True,
            "user": {"id": user.id, "first_name": user.first_name, "username": user.username},
        }
    )
    _set_session_cookie(response, request, settings, user.id)
    return response


async def _index(_request: web.Request) -> web.StreamResponse:
    try:
        return web.FileResponse(
            STATIC_DIR / "index.html",
            headers={"Cache-Control": "no-cache"},
        )
    except OSError:
        return _error(404, "Mini App UI not found")


async def _manifest(_request: web.Request) -> web.Response:
    try:
        body = (STATIC_DIR / "manifest.webmanifest").read_bytes()
    except OSError:
        return _error(404, "Mini App manifest not found")
    return web.Response(
        body=body,
        content_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


async def _service_worker(_request: web.Request) -> web.Response:
    try:
        body = (STATIC_DIR / "sw.js").read_bytes()
    except OSError:
        return _error(404, "Mini App service worker not found")
    return web.Response(
        body=body,
        content_type="application/javascript",
        headers={
            "Cache-Control": "no-cache",
            "Service-Worker-Allowed": "/mini/",
        },
    )


async def _favicon(_request: web.Request) -> web.StreamResponse:
    path = STATIC_DIR / "favicon.svg"
    if not path.is_file():
        return _error(404, "Mini App favicon not found")
    return web.FileResponse(
        path,
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def _pwa_icon(request: web.Request) -> web.StreamResponse:
    name = request.path.rsplit("/", 1)[-1]
    if name not in ("icon-192.png", "icon-512.png"):
        return _error(404, "Mini App icon not found")
    path = STATIC_DIR / name
    if not path.is_file():
        return _error(404, "Mini App icon not found")
    return web.FileResponse(
        path,
        headers={"Cache-Control": "public, max-age=86400"},
    )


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


def _media_path_key(path: str | Path) -> str:
    return os.path.normpath(os.path.abspath(str(path)))


def _build_media_index(pls: list[playlists.Playlist]) -> dict[str, playlists.Playlist]:
    index: dict[str, playlists.Playlist] = {}
    for playlist in pls:
        try:
            entries = playlists.read_entries(playlist.path)
        except OSError:
            continue
        for entry in entries:
            candidate = metadata._local_path(entry)
            if candidate is None:
                continue
            if not candidate.is_absolute():
                candidate = playlist.path.parent / candidate
            index.setdefault(_media_path_key(candidate), playlist)
    return index


async def _build_media_index_task(app: web.Application, pls: list[playlists.Playlist]) -> None:
    try:
        index = await asyncio.to_thread(_build_media_index, pls)
    except Exception:
        logger.exception("Mini App media index build failed")
        index = {}
    state = app[STATE_KEY]
    if state.playlists is pls:
        state.media_index = index
        state.media_cache.clear()


def _ensure_media_index_task(app: web.Application, pls: list[playlists.Playlist]) -> None:
    state = app[STATE_KEY]
    if state.media_index is not None:
        return
    if state.media_index_task is not None and not state.media_index_task.done():
        return
    state.media_index_task = asyncio.create_task(_build_media_index_task(app, pls))


async def _current_media_cached(
    request: web.Request, settings: Settings, status: dict[str, Any]
) -> dict[str, Any]:
    state = request.app[STATE_KEY]
    media_path = status.get("path") if isinstance(status.get("path"), str) else ""
    cache_key = media_path or "__none__"
    cached = state.media_cache.get(cache_key)
    if cached is not None:
        return cached
    local = (
        metadata._local_path(media_path)
        if media_path and not media_path.startswith(("http://", "https://"))
        else None
    )
    if local is not None and state.media_index is None:
        pls = await _cached_playlists(request)
        _ensure_media_index_task(request.app, pls)
        return {
            "id": "",
            "title": status.get("title") or "",
            "category": "",
            "poster": "/mini/art/placeholder",
        }
    playlist = None
    if local is not None and state.media_index is not None:
        playlist = state.media_index.get(_media_path_key(local))
    media = await asyncio.to_thread(_current_media, settings, status, playlist)
    if len(state.media_cache) > 64:
        state.media_cache.clear()
    state.media_cache[cache_key] = media
    return media


def _current_media(
    settings: Settings, status: dict[str, Any], playlist: playlists.Playlist | None
) -> dict[str, Any]:
    media_path = status.get("path") if isinstance(status.get("path"), str) else None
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
    for task in (state.metadata_task, state.media_index_task):
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    state.metadata_task = None
    state.media_index_task = None


async def _cached_playlists(
    request: web.Request, *, refresh: bool = False
) -> list[playlists.Playlist]:
    state = request.app[STATE_KEY]
    if not refresh and state.playlists is not None:
        return state.playlists
    settings = _settings(request)
    pls = await asyncio.to_thread(playlists.discover, settings.playlist_dirs)
    state.playlists = pls
    return pls


async def _api_library(request: web.Request) -> web.Response:
    settings = _settings(request)
    try:
        payload, pls, missing = await asyncio.to_thread(_library_data, settings)
    except Exception:
        logger.exception("Mini App library scan failed")
        return _error(500, "library scan failed")
    state = request.app[STATE_KEY]
    state.playlists = pls
    state.media_index = None
    state.media_cache.clear()
    if state.media_index_task is not None and not state.media_index_task.done():
        state.media_index_task.cancel()
    state.media_index_task = None
    _ensure_media_index_task(request.app, pls)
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
        media = await _current_media_cached(request, settings, status)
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
    night = False
    video_night = False
    try:
        client = remote._client(settings)
        night = bool(await asyncio.to_thread(client.night_enabled))
        video_night = bool(await asyncio.to_thread(client.video_night_enabled))
    except (MpvNotRunning, MpvError, AttributeError):
        pass
    except Exception:
        logger.debug("Mini App night mode lookup failed", exc_info=True)
    from src import commands

    payload = {k: v for k, v in status.items() if k != "path"}
    payload.update(
        {
            "media": media,
            "tracks": tracks,
            "night": night,
            "video_night": video_night,
            "recording": commands._is_recording(),
            "epoch": player.playback_epoch(),
        }
    )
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
            pls = await _cached_playlists(request)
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
    user = request[MINI_USER_KEY]
    state.set_notify_chat(settings.state_file, user.id)
    bot = request.app.get(BOT_KEY)
    if bot is not None:
        from src import commands

        try:
            await commands.start_live_panel(bot, user.id, settings)
        except Exception:
            logger.exception("Mini App live panel failed")
    return web.json_response(
        {"ok": True, "title": title, "epoch": player.playback_epoch()}
    )


async def _api_ctl(request: web.Request) -> web.Response:
    from src import remote

    try:
        body = await request.json()
    except ValueError:
        return _error(400, "expected a JSON object")
    action = body.get("action") if isinstance(body, dict) else None
    if action in ("snap", "record"):
        bot = request.app.get(BOT_KEY)
        if bot is None:
            return _error(503, "bot unavailable")
        user = request[MINI_USER_KEY]
        from src import commands

        try:
            if action == "snap":
                err = await commands.send_screenshot(bot, user.id)
                recording = None
            else:
                recording, err = await commands.toggle_recording(bot, user.id)
        except Exception:
            logger.exception("Mini App %s failed", action)
            return _error(500, "capture failed")
        if err:
            return _error(503, err)
        if action == "record":
            try:
                await commands.sync_live_panel(bot, _settings(request), force=True)
            except Exception:
                logger.exception("Mini App live panel sync failed")
        return web.json_response(
            {"ok": True, "action": action, "recording": recording}
        )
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
    bot = request.app.get(BOT_KEY)
    if bot is not None:
        from src import commands

        try:
            await commands.sync_live_panel(bot, _settings(request), force=True)
        except Exception:
            logger.exception("Mini App live panel sync failed")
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


async def _api_history_delete(request: web.Request) -> web.Response:
    settings = _settings(request)
    try:
        body = await request.json()
    except ValueError:
        return _error(400, "expected a JSON object")
    if not isinstance(body, dict):
        return _error(400, "expected a JSON object")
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
    try:
        await asyncio.to_thread(
            state.delete_history_entry, settings.state_file, entry.target
        )
    except Exception:
        logger.exception("Mini App history delete failed")
        return _error(500, "history delete failed")
    logger.info("Mini App history removed from %s: %s", request.remote, entry.name)
    return web.json_response({"ok": True})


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
            pls = await _cached_playlists(request)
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
    app.router.add_get("/mini/auth", _auth_page)
    app.router.add_get("/mini/manifest.webmanifest", _manifest)
    app.router.add_get("/mini/sw.js", _service_worker)
    app.router.add_get("/mini/favicon.svg", _favicon)
    app.router.add_get("/mini/icon-192.png", _pwa_icon)
    app.router.add_get("/mini/icon-512.png", _pwa_icon)
    app.router.add_post("/mini/api/session", _api_session)
    app.router.add_static("/mini/static", STATIC_DIR, name="miniapp_static")
    app.router.add_get("/mini/api/me", _api_me)
    app.router.add_get("/mini/api/library", _api_library)
    app.router.add_get("/mini/api/metadata", _api_metadata)
    app.router.add_get("/mini/api/status", _api_status)
    app.router.add_get("/mini/api/history", _api_history)
    app.router.add_post("/mini/api/history/delete", _api_history_delete)
    app.router.add_post("/mini/api/play", _api_play)
    app.router.add_post("/mini/api/ctl", _api_ctl)
    app.router.add_get("/mini/art/{token}", _api_art)


def enabled(settings: Settings) -> bool:
    """Whether the private Mini App listener should run."""
    return is_mini_app_url(settings.mini_app_url)


def make_app(settings: Settings, bot: Any = None) -> web.Application:
    app = web.Application(middlewares=[auth_middleware])
    app[SETTINGS_KEY] = settings
    app[BOT_KEY] = bot
    if enabled(settings):
        add_routes(app)
    return app


async def start(settings: Settings, bot: Any = None) -> web.AppRunner | None:
    """Start the private Mini App listener when configured; runner or None."""
    if not enabled(settings):
        return None
    runner = web.AppRunner(make_app(settings, bot=bot))
    await runner.setup()
    host, _, port = settings.mini_app_bind.rpartition(":")
    await web.TCPSite(runner, host or "127.0.0.1", int(port)).start()
    logger.info(
        "Mini App server on %s (Telegram initData + ALLOWED_USERS)",
        settings.mini_app_bind,
    )
    return runner
