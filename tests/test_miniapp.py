"""Telegram Mini App: initData auth, HTTP API, static UI, and bot command."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src import commands, metadata, miniapp, player, playlists, remote, state
from src.config import Settings
from src.mpv_ipc import MpvError, MpvNotRunning

TOKEN = "123456:test-token"


def make_init_data(
    *,
    user_id: int = 42,
    token: str = TOKEN,
    auth_date: int | None = None,
    first_name: str = "Test",
) -> str:
    fields = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "query_id": "AAH-test",
        "user": json.dumps(
            {"id": user_id, "first_name": first_name, "username": "tester"},
            separators=(",", ":"),
        ),
    }
    check_string = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def auth_headers(user_id: int = 42, *, token: str = TOKEN) -> dict[str, str]:
    return {"X-Telegram-Init-Data": make_init_data(user_id=user_id, token=token)}


def make_login_payload(
    *,
    user_id: int = 42,
    token: str = TOKEN,
    auth_date: int | None = None,
    first_name: str = "Test",
    username: str = "tester",
) -> dict[str, str]:
    fields = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "first_name": first_name,
        "id": str(user_id),
        "username": username,
    }
    check_string = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret = hashlib.sha256(token.encode()).digest()
    fields["hash"] = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    return fields


# ── initData validation ──────────────────────────────────────────────


def test_valid_init_data_returns_user():
    user = miniapp.validate_init_data(make_init_data(user_id=42), TOKEN)
    assert user == miniapp.MiniUser(id=42, first_name="Test", username="tester")


def test_init_data_rejects_wrong_token_and_tampering():
    raw = make_init_data()
    with pytest.raises(ValueError):
        miniapp.validate_init_data(raw, "wrong-token")
    with pytest.raises(ValueError):
        miniapp.validate_init_data(raw.replace("Test", "Evil"), TOKEN)


def test_init_data_rejects_expired_and_future_dates():
    now = 1_700_000_000
    with pytest.raises(ValueError):
        miniapp.validate_init_data(
            make_init_data(auth_date=now - miniapp.INIT_DATA_MAX_AGE - 1), TOKEN, now=now
        )
    with pytest.raises(ValueError):
        miniapp.validate_init_data(
            make_init_data(auth_date=now + miniapp.INIT_DATA_FUTURE_SKEW + 1), TOKEN, now=now
        )
    # A small clock skew in the future is accepted.
    user = miniapp.validate_init_data(
        make_init_data(auth_date=now + 20), TOKEN, now=now
    )
    assert user.id == 42


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not-a-query",
        "a=1&a=2",
        "auth_date=1",
        urlencode({"auth_date": "1", "user": json.dumps({"id": 42})}),
        urlencode({"auth_date": "1", "user": "not-json", "hash": "x"}),
    ],
)
def test_init_data_rejects_malformed_payloads(raw):
    with pytest.raises(ValueError):
        miniapp.validate_init_data(raw, TOKEN)


def test_init_data_rejects_bad_user_payloads():
    for user in ({"id": True}, {"id": 0}, {"id": "42"}, {"first_name": "x"}, []):
        fields = {"auth_date": str(int(time.time())), "user": json.dumps(user)}
        check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
        secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        with pytest.raises(ValueError):
            miniapp.validate_init_data(urlencode(fields), TOKEN)


def test_login_widget_validates_payload_and_rejects_tampering():
    payload = make_login_payload(user_id=42)
    user = miniapp.validate_login_widget(payload, TOKEN)
    assert user == miniapp.MiniUser(id=42, first_name="Test", username="tester")

    with pytest.raises(ValueError):
        miniapp.validate_login_widget(payload, "wrong-token")
    tampered = dict(payload, first_name="Evil")
    with pytest.raises(ValueError):
        miniapp.validate_login_widget(tampered, TOKEN)


def test_login_widget_rejects_expired_and_malformed_payloads():
    now = 1_700_000_000
    with pytest.raises(ValueError):
        miniapp.validate_login_widget(
            make_login_payload(auth_date=now - miniapp.LOGIN_WIDGET_MAX_AGE - 1),
            TOKEN,
            now=now,
        )
    with pytest.raises(ValueError):
        miniapp.validate_login_widget(
            make_login_payload(auth_date=now + miniapp.LOGIN_WIDGET_FUTURE_SKEW + 1),
            TOKEN,
            now=now,
        )
    for payload in (None, [], {}, {"hash": "x"}, dict(make_login_payload(), id=True)):
        with pytest.raises(ValueError):
            miniapp.validate_login_widget(payload, TOKEN)


def test_mini_app_url_helper():
    assert miniapp.is_mini_app_url("https://bot.example/mini/") is True
    assert miniapp.is_mini_app_url("https://bot.example/mini") is True
    assert miniapp.is_mini_app_url("http://bot.example/mini/") is False
    assert miniapp.is_mini_app_url("ftp://bot.example/mini/") is False
    assert miniapp.is_mini_app_url("https://bot.example/other") is False
    assert miniapp.is_mini_app_url("https://bot.example/mini/?x=1") is False
    assert miniapp.is_mini_app_url("https://bot.example/mini/#frag") is False
    assert miniapp.is_mini_app_url("https://user:pass@bot.example/mini/") is False
    assert miniapp.is_mini_app_url("") is False


# ── HTTP API ─────────────────────────────────────────────────────────


class FakeMpvClient:
    status: dict = {
        "playing": True,
        "title": "Heat",
        "position": 12.5,
        "duration": 100.0,
        "paused": False,
        "volume": 80.0,
    }
    error: Exception | None = None
    calls: list = []

    def __init__(self, socket_path: str) -> None:
        self.socket_path = socket_path

    def read_status(self):
        if self.error is not None:
            raise self.error
        return dict(self.status)

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*args):
            if self.error is not None:
                raise self.error
            self.calls.append((name, args))

        return call


@pytest.fixture
def fake_mpv(monkeypatch):
    monkeypatch.setattr(remote, "MpvClient", FakeMpvClient)
    monkeypatch.setattr(FakeMpvClient, "calls", [])
    monkeypatch.setattr(FakeMpvClient, "error", None)
    monkeypatch.setattr(FakeMpvClient, "status", dict(FakeMpvClient.status))
    return FakeMpvClient


@pytest.fixture
def app_settings(tmp_path: Path) -> Settings:
    playlists = tmp_path / "movie" / "playlists"
    playlists.mkdir(parents=True)
    (playlists / "Heat (1995).m3u").write_text("x\n")
    return Settings(
        bot_token=TOKEN,
        allowed_users=[42],
        mini_app_url="https://bot.example/mini/",
        playlist_dirs=[playlists],
        state_file=tmp_path / "state.json",
    )


@pytest.fixture
async def client(app_settings: Settings):
    async with TestClient(TestServer(miniapp.make_app(app_settings))) as c:
        yield c


async def test_app_shell_and_art_require_auth(client):
    page = await client.get("/mini/", allow_redirects=False)
    assert page.status == 200
    assert "telegram-web-app.js" in await page.text()
    assert "Sign in" in await page.text()

    js = await client.get("/mini/static/app.js")
    assert js.status == 200

    css = await client.get("/mini/static/style.css")
    assert css.status == 200

    art = await client.get("/mini/art/placeholder")
    assert art.status == 401

    root = await client.get("/mini", allow_redirects=False)
    assert root.status == 200
    assert "Sign in" in await root.text()

    auth = await client.get("/mini/auth")
    assert auth.status == 200
    assert "telegram-web-app.js" in await auth.text()


async def test_login_widget_session_and_auth_page(tmp_path):
    settings = Settings(
        bot_token=TOKEN,
        bot_username="@test_bot",
        allowed_users=[42],
        mini_app_url="https://bot.example/mini/",
        playlist_dirs=[],
    )
    async with TestClient(TestServer(miniapp.make_app(settings))) as client:
        page = await client.get("/mini/")
        text = await page.text()
        assert "telegram-widget.js?22" in text
        assert '"test_bot"' in text

        resp = await client.post(
            "/mini/api/session", json={"telegram": make_login_payload(user_id=42)}
        )
        assert resp.status == 200
        assert (await resp.json())["user"]["id"] == 42
        me = await client.get("/mini/api/me")
        assert me.status == 200

        denied = await client.post(
            "/mini/api/session", json={"telegram": make_login_payload(user_id=99)}
        )
        assert denied.status == 403


async def test_pwa_assets_are_served_and_linked(client):
    manifest = await client.get("/mini/manifest.webmanifest")
    assert manifest.status == 200
    data = await manifest.json()
    assert data["start_url"] == "/mini/"
    assert data["display"] == "standalone"
    assert {"192x192", "512x512"} <= {icon["sizes"] for icon in data["icons"]}

    sw = await client.get("/mini/sw.js")
    assert sw.status == 200
    assert sw.headers.get("Service-Worker-Allowed") == "/mini/"
    sw_text = await sw.text()
    assert 'addEventListener("fetch"' in sw_text
    assert "/mini/api/" in sw_text

    for icon in ("/mini/icon-192.png", "/mini/icon-512.png"):
        resp = await client.get(icon)
        assert resp.status == 200
        assert resp.content_type == "image/png"

    favicon = await client.get("/mini/favicon.svg")
    assert favicon.status == 200
    assert favicon.content_type == "image/svg+xml"

    page = await client.get("/mini/")
    assert page.status == 200
    assert 'rel="manifest"' in await page.text()

    # Static assets are public so the service worker can cache the shell.
    assert (await client.get("/mini/static/app.js")).status == 200
    session = await client.post("/mini/api/session", json={"init_data": make_init_data()})
    assert session.status == 200
    page = await client.get("/mini/")
    assert 'rel="manifest"' in await page.text()
    js = await client.get("/mini/static/app.js")
    assert js.status == 200
    assert "updateViaCache" in await js.text()


async def test_session_cookie_from_init_data_unlocks_ui_and_art(client):
    resp = await client.post("/mini/api/session", json={"init_data": make_init_data()})
    assert resp.status == 200
    assert (await resp.json())["user"]["id"] == 42

    page = await client.get("/mini/")
    assert page.status == 200
    assert "telegram-web-app.js" in await page.text()

    js = await client.get("/mini/static/app.js")
    assert js.status == 200
    assert "api/status" in await js.text()

    art = await client.get("/mini/art/placeholder")
    assert art.status == 200

    me = await client.get("/mini/api/me")
    assert me.status == 200


async def test_browser_token_login_sets_session_cookie(client):
    token = miniapp.make_browser_token(42, TOKEN)
    resp = await client.get(f"/mini/auth?token={token}", allow_redirects=False)
    assert resp.status == 302
    assert resp.headers["Location"] == "/mini/"

    page = await client.get("/mini/")
    assert page.status == 200
    me = await client.get("/mini/api/me")
    assert me.status == 200


def test_browser_token_rejects_tampering_and_expiry():
    token = miniapp.make_browser_token(42, TOKEN, now=1_700_000_000)
    assert miniapp.validate_browser_token(token, TOKEN, now=1_700_000_001) == 42
    with pytest.raises(ValueError):
        miniapp.validate_browser_token(token + "x", TOKEN, now=1_700_000_001)
    with pytest.raises(ValueError):
        miniapp.validate_browser_token(
            token, TOKEN, now=1_700_000_000 + miniapp.BROWSER_TOKEN_MAX_AGE + 1
        )


async def test_api_requires_valid_init_data(client):
    resp = await client.get("/mini/api/me")
    assert resp.status == 401
    assert (await resp.json()) == {"ok": False, "error": "unauthorized"}

    resp = await client.get("/mini/api/me", headers=auth_headers(token="wrong"))
    assert resp.status == 401

    # Authorization: tma is also accepted.
    header = {"Authorization": f"tma {make_init_data()}"}
    resp = await client.get("/mini/api/me", headers=header)
    assert resp.status == 200


async def test_api_enforces_allowed_users(client):
    resp = await client.get("/mini/api/me", headers=auth_headers(user_id=42))
    assert resp.status == 200
    body = await resp.json()
    assert body["user"] == {"id": 42, "first_name": "Test", "username": "tester"}

    denied = await client.get("/mini/api/me", headers=auth_headers(user_id=99))
    assert denied.status == 403
    assert (await denied.json()) == {"ok": False, "error": "forbidden"}


async def test_api_without_allowlist_accepts_any_valid_user(tmp_path):
    settings = Settings(
        bot_token=TOKEN,
        mini_app_url="https://bot.example/mini/",
        playlist_dirs=[],
    )
    async with TestClient(TestServer(miniapp.make_app(settings))) as client:
        resp = await client.get("/mini/api/me", headers=auth_headers(user_id=99))
        assert resp.status == 200


async def test_library_lists_playlists_without_paths(client):
    resp = await client.get("/mini/api/library", headers=auth_headers())
    assert resp.status == 200
    body = await resp.json()
    assert body["categories"] == ["movie"]
    playlist = body["playlists"][0]
    assert playlist["id"]
    assert "/" not in playlist["id"]
    assert playlist["name"] == "Heat (1995)"
    assert playlist["display"] == "Heat (1995)"
    assert playlist["category"] == "movie"
    assert playlist["subcategory"] is None
    assert "/" not in playlist["name"]
    assert playlist["title"] == "Heat (1995)"
    assert playlist["year"] is None
    assert playlist["overview"] == ""
    assert playlist["genres"] == []
    assert playlist["rating"] is None
    assert playlist["poster"] == ""
    assert body["metadata_warming"] is False


async def test_library_includes_cached_metadata_and_genres(tmp_path):
    playlists_dir = tmp_path / "movie" / "playlists"
    playlists_dir.mkdir(parents=True)
    playlist_path = playlists_dir / "Heat (1995).m3u"
    playlist_path.write_text("x\n")
    settings = Settings(
        bot_token=TOKEN,
        allowed_users=[42],
        mini_app_url="https://bot.example/mini/",
        playlist_dirs=[playlists_dir],
        state_file=tmp_path / "state.json",
        tmdb_api_key="test-key",
    )
    meta = metadata.MediaMeta(
        kind="movie",
        title="Heat",
        year=1995,
        overview="A crew of thieves.",
        poster_url="https://image.tmdb.org/t/p/w500/heat.jpg",
        genres=("Crime", "Thriller"),
        rating=8.3,
    )
    cache_file = tmp_path / "metadata_cache.json"
    metadata._store_cache_entry(
        cache_file,
        str(playlist_path),
        {
            "version": metadata.META_VERSION,
            "fingerprint": metadata._playlist_fingerprint(playlist_path),
            "meta": metadata._meta_to_dict(meta),
        },
    )
    async with TestClient(TestServer(miniapp.make_app(settings))) as client:
        body = await (await client.get("/mini/api/library", headers=auth_headers())).json()
        playlist = body["playlists"][0]
        assert playlist["title"] == "Heat"
        assert playlist["year"] == 1995
        assert playlist["overview"] == "A crew of thieves."
        assert playlist["genres"] == ["Crime", "Thriller"]
        assert playlist["rating"] == 8.3
        assert playlist["poster"] == "https://image.tmdb.org/t/p/w500/heat.jpg"
        assert body["metadata_warming"] is False

        updates = await (await client.get("/mini/api/metadata", headers=auth_headers())).json()
        assert updates["metadata"][playlist["id"]]["genres"] == ["Crime", "Thriller"]
        assert updates["metadata_warming"] is False


async def test_metadata_requires_library_load(client):
    resp = await client.get("/mini/api/metadata", headers=auth_headers())
    assert resp.status == 409


async def test_library_starts_background_metadata_warmup(tmp_path, monkeypatch):
    playlists_dir = tmp_path / "movie" / "playlists"
    playlists_dir.mkdir(parents=True)
    (playlists_dir / "Heat (1995).m3u").write_text("x\n")
    settings = Settings(
        bot_token=TOKEN,
        allowed_users=[42],
        mini_app_url="https://bot.example/mini/",
        playlist_dirs=[playlists_dir],
        state_file=tmp_path / "state.json",
        tmdb_api_key="test-key",
    )
    calls = []
    gate = asyncio.Event()

    async def fake_resolve(settings, playlist):
        calls.append(playlist.name)
        await gate.wait()

    monkeypatch.setattr(metadata, "resolve", fake_resolve)
    async with TestClient(TestServer(miniapp.make_app(settings))) as client:
        body = await (await client.get("/mini/api/library", headers=auth_headers())).json()
        assert body["metadata_warming"] is True
        for _ in range(100):
            if calls:
                break
            await asyncio.sleep(0.01)
        assert calls == ["Heat (1995)"]

        gate.set()
        meta = {}
        for _ in range(100):
            meta = await (
                await client.get("/mini/api/metadata", headers=auth_headers())
            ).json()
            if not meta["metadata_warming"]:
                break
            await asyncio.sleep(0.01)
        assert meta["metadata_warming"] is False


async def test_status_returns_status_and_handles_mpv_down(client, fake_mpv, monkeypatch):
    monkeypatch.setattr(
        FakeMpvClient, "video_night_enabled", lambda self: True, raising=False
    )
    resp = await client.get("/mini/api/status", headers=auth_headers())
    assert resp.status == 200
    assert resp.headers["Cache-Control"] == "no-store"
    body = await resp.json()
    assert body["ok"] is True
    assert body["playing"] is True
    assert body["title"] == "Heat"
    assert body["queue"] is None
    assert body["video_night"] is True

    fake_mpv.error = MpvNotRunning("mpv is not running")
    down = await client.get("/mini/api/status", headers=auth_headers())
    assert down.status == 503
    assert down.headers["Cache-Control"] == "no-store"
    assert (await down.json())["error"] == "mpv is not running"


async def test_status_uses_cached_playlist_scan(client, fake_mpv, monkeypatch):
    calls = 0
    original = playlists.discover

    def spy(dirs):
        nonlocal calls
        calls += 1
        return original(dirs)

    monkeypatch.setattr(playlists, "discover", spy)

    library = await client.get("/mini/api/library", headers=auth_headers())
    assert library.status == 200
    assert calls == 1

    for _ in range(3):
        resp = await client.get("/mini/api/status", headers=auth_headers())
        assert resp.status == 200
    assert calls == 1


async def test_status_enriches_current_media_with_local_art(tmp_path, fake_mpv, monkeypatch):
    playlists_dir = tmp_path / "movie" / "playlists"
    playlists_dir.mkdir(parents=True)
    media = tmp_path / "movie" / "Heat.mkv"
    media.write_bytes(b"x")
    image = tmp_path / "movie" / "Heat.jpg"
    image.write_bytes(b"jpeg-bytes")
    playlist_path = playlists_dir / "Heat.m3u"
    playlist_path.write_text(f"{media}\n")
    settings = Settings(
        bot_token=TOKEN,
        allowed_users=[42],
        mini_app_url="https://bot.example/mini/",
        playlist_dirs=[playlists_dir],
        state_file=tmp_path / "state.json",
    )
    monkeypatch.setattr(FakeMpvClient, "status", {"playing": True, "title": "Heat", "path": str(media)})
    async with TestClient(TestServer(miniapp.make_app(settings))) as client:
        await client.get("/mini/api/library", headers=auth_headers())
        body = {}
        for _ in range(100):
            body = await (await client.get("/mini/api/status", headers=auth_headers())).json()
            if body["media"]["category"] == "movie":
                break
            await asyncio.sleep(0.01)
        media_info = body["media"]
        assert media_info["title"] == "Heat"
        assert media_info["category"] == "movie"
        assert media_info["poster"].startswith("/mini/art/")
        assert body["tracks"] == {"audio": [], "sub": []}
        assert "path" not in body
        art = await client.get(media_info["poster"], headers=auth_headers())
        assert art.status == 200
        assert await art.read() == b"jpeg-bytes"
        placeholder = await client.get("/mini/art/placeholder", headers=auth_headers())
        assert placeholder.status == 200


async def test_status_returns_immediately_while_media_index_builds(tmp_path, fake_mpv, monkeypatch):
    playlists_dir = tmp_path / "movie" / "playlists"
    playlists_dir.mkdir(parents=True)
    media = tmp_path / "movie" / "Heat.mkv"
    media.write_bytes(b"x")
    (playlists_dir / "Heat.m3u").write_text(f"{media}\n")
    settings = Settings(
        bot_token=TOKEN,
        allowed_users=[42],
        mini_app_url="https://bot.example/mini/",
        playlist_dirs=[playlists_dir],
        state_file=tmp_path / "state.json",
    )
    original = miniapp._build_media_index

    def slow_index(pls):
        time.sleep(0.3)
        return original(pls)

    monkeypatch.setattr(miniapp, "_build_media_index", slow_index)
    monkeypatch.setattr(FakeMpvClient, "status", {"playing": True, "title": "Heat", "path": str(media)})
    async with TestClient(TestServer(miniapp.make_app(settings))) as client:
        await client.get("/mini/api/library", headers=auth_headers())
        started = time.monotonic()
        first = await client.get("/mini/api/status", headers=auth_headers())
        assert time.monotonic() - started < 0.25
        assert first.status == 200
        first_body = await first.json()
        assert first_body["playing"] is True
        assert first_body["media"]["title"] == "Heat"
        for _ in range(100):
            task = client.server.app[miniapp.STATE_KEY].media_index_task
            if task is not None and task.done():
                break
            await asyncio.sleep(0.01)
        later = await (await client.get("/mini/api/status", headers=auth_headers())).json()
        assert later["media"]["title"] == "Heat"
        assert later["media"]["category"] == "movie"


async def test_status_uses_url_thumbnail_from_history(client, fake_mpv, monkeypatch):
    settings = client.server.app[miniapp.SETTINGS_KEY]
    url = "https://example.com/video"
    state.record_last_played(settings.state_file, url, name="Clip", thumb="https://img.example/thumb.jpg")
    monkeypatch.setattr(FakeMpvClient, "status", {"playing": True, "title": "Clip", "path": url})
    body = await (await client.get("/mini/api/status", headers=auth_headers())).json()
    assert body["media"]["poster"] == "https://img.example/thumb.jpg"
    assert body["media"]["category"] == "url"


async def test_status_exposes_tracks_and_track_controls(client, fake_mpv, monkeypatch):
    tracks = {
        "audio": [{"id": 1, "label": "English", "selected": True}, {"id": 2, "label": "Spanish", "selected": False}],
        "sub": [{"id": 3, "label": "English", "selected": False}],
    }
    monkeypatch.setattr(FakeMpvClient, "read_tracks", lambda self: tracks, raising=False)
    body = await (await client.get("/mini/api/status", headers=auth_headers())).json()
    assert body["tracks"] == tracks

    resp = await client.post(
        "/mini/api/ctl", json={"action": "audio_track", "id": 2}, headers=auth_headers()
    )
    assert resp.status == 200
    assert fake_mpv.calls[-1] == ("set_track", ("audio", 2))

    resp = await client.post(
        "/mini/api/ctl", json={"action": "sub_track", "id": "no"}, headers=auth_headers()
    )
    assert resp.status == 200
    assert fake_mpv.calls[-1] == ("set_track", ("sub", "no"))


async def test_history_lists_safe_entries_and_replays(client, tmp_path, monkeypatch):
    settings = client.server.app[miniapp.SETTINGS_KEY]
    media = tmp_path / "movie" / "Heat.mkv"
    media.parent.mkdir(parents=True, exist_ok=True)
    media.write_bytes(b"x")
    state.record_last_played(settings.state_file, media, name="Heat")
    url = "https://example.com/video"
    state.record_last_played(settings.state_file, url, name="Clip", thumb="https://img.example/t.jpg")
    state.update_position(settings.state_file, 42)

    body = await (await client.get("/mini/api/history", headers=auth_headers())).json()
    assert [item["name"] for item in body["history"]] == ["Clip", "Heat"]
    url_item, local_item = body["history"]
    assert url_item["kind"] == "url"
    assert url_item["url"] == url
    assert url_item["pos"] == 42
    assert url_item["thumb"] == "https://img.example/t.jpg"
    assert local_item["kind"] == "file"
    assert "target" not in local_item
    assert "path" not in local_item

    url_calls = []
    monkeypatch.setattr(player, "play_url", lambda settings, u, progress, start: url_calls.append((u, start)) or "Clip")
    resp = await client.post("/mini/api/play", json={"history_id": url_item["id"]}, headers=auth_headers())
    assert resp.status == 200
    assert url_calls == [(url, 42)]

    file_calls = []
    monkeypatch.setattr(player, "play_file", lambda settings, path, title: file_calls.append((path, title)))
    resp = await client.post("/mini/api/play", json={"history_id": local_item["id"]}, headers=auth_headers())
    assert resp.status == 200
    assert file_calls == [(media, "Heat")]


async def test_history_delete_persists(client):
    settings = client.server.app[miniapp.SETTINGS_KEY]
    state.record_last_played(settings.state_file, "https://example.com/keep", name="Keep")
    state.record_last_played(settings.state_file, "https://example.com/remove", name="Remove")

    body = await (await client.get("/mini/api/history", headers=auth_headers())).json()
    target = next(item for item in body["history"] if item["name"] == "Remove")
    resp = await client.post(
        "/mini/api/history/delete",
        json={"history_id": target["id"]},
        headers=auth_headers(),
    )
    assert resp.status == 200
    assert (await resp.json()) == {"ok": True}

    body = await (await client.get("/mini/api/history", headers=auth_headers())).json()
    assert [item["name"] for item in body["history"]] == ["Keep"]

    resp = await client.post(
        "/mini/api/history/delete",
        json={"history_id": "missing"},
        headers=auth_headers(),
    )
    assert resp.status == 400


async def test_play_starts_live_panel_in_user_chat(app_settings, monkeypatch):
    fake_bot = object()
    calls = []

    async def fake_start(bot, chat_id, settings=None):
        calls.append((bot, chat_id, settings))

    monkeypatch.setattr(commands, "start_live_panel", fake_start)
    monkeypatch.setattr(
        player, "play_url", lambda settings, url, progress, start: "Title"
    )
    async with TestClient(
        TestServer(miniapp.make_app(app_settings, bot=fake_bot))
    ) as client:
        resp = await client.post(
            "/mini/api/play",
            json={"url": "https://example.com/v"},
            headers=auth_headers(),
        )
        assert resp.status == 200
    assert calls == [(fake_bot, 42, app_settings)]
    assert state.notify_chat(app_settings.state_file) == 42


async def test_ctl_syncs_live_panel_with_bot(app_settings, fake_mpv, monkeypatch):
    fake_bot = object()
    calls = []

    async def fake_sync(bot, settings, *, force=False):
        calls.append((bot, settings, force))

    monkeypatch.setattr(commands, "sync_live_panel", fake_sync)
    async with TestClient(
        TestServer(miniapp.make_app(app_settings, bot=fake_bot))
    ) as client:
        resp = await client.post(
            "/mini/api/ctl",
            json={"action": "toggle"},
            headers=auth_headers(),
        )
        assert resp.status == 200
    assert calls == [(fake_bot, app_settings, True)]


async def test_play_url_validates_and_launches(client, monkeypatch):
    calls = []
    monkeypatch.setattr(player, "play_url", lambda settings, url, progress, start: calls.append((url, start)) or "Title")
    resp = await client.post(
        "/mini/api/play", json={"url": "https://example.com/v", "start": 5}, headers=auth_headers()
    )
    assert resp.status == 200
    assert (await resp.json())["title"] == "Title"
    assert calls == [("https://example.com/v", 5.0)]

    bad = await client.post(
        "/mini/api/play", json={"url": "file:///etc/passwd"}, headers=auth_headers()
    )
    assert bad.status == 400
    assert calls == [("https://example.com/v", 5.0)]


async def test_mini_app_private_listener_start_and_cleanup():
    settings = Settings(
        bot_token=TOKEN,
        mini_app_url="https://bot.example/mini/",
        mini_app_bind="127.0.0.1:0",
        playlist_dirs=[],
    )
    runner = await miniapp.start(settings)
    assert runner is not None
    await runner.cleanup()
    assert await miniapp.start(Settings(bot_token=TOKEN, playlist_dirs=[])) is None


async def test_play_validates_id_and_launches(client, monkeypatch):
    calls = []
    monkeypatch.setattr(player, "play", lambda settings, path: calls.append(path))
    library = await (await client.get("/mini/api/library", headers=auth_headers())).json()
    playlist_id = library["playlists"][0]["id"]

    resp = await client.post("/mini/api/play", json={"id": playlist_id}, headers=auth_headers())
    assert resp.status == 200
    assert (await resp.json())["title"] == "Heat (1995)"
    assert calls and calls[0].name == "Heat (1995).m3u"

    for body in ({}, {"id": ""}, {"id": 0}, {"id": "missing"}, {"id": True}):
        bad = await client.post("/mini/api/play", json=body, headers=auth_headers())
        assert bad.status == 400, body
    not_json = await client.post(
        "/mini/api/play", data="nope", headers=auth_headers()
    )
    assert not_json.status == 400
    assert len(calls) == 1


async def test_play_resolves_playlist_id_after_library_reorder(tmp_path, monkeypatch):
    playlists_dir = tmp_path / "movie" / "playlists"
    playlists_dir.mkdir(parents=True)
    (playlists_dir / "A.m3u").write_text("x\n")
    (playlists_dir / "B.m3u").write_text("x\n")
    settings = Settings(
        bot_token=TOKEN,
        mini_app_url="https://bot.example/mini/",
        playlist_dirs=[playlists_dir],
    )
    calls = []
    monkeypatch.setattr(player, "play", lambda settings, path: calls.append(path))
    original_discover = playlists.discover

    async with TestClient(TestServer(miniapp.make_app(settings))) as client:
        body = await (await client.get("/mini/api/library", headers=auth_headers())).json()
        first = body["playlists"][0]
        monkeypatch.setattr(
            playlists,
            "discover",
            lambda dirs: list(reversed(original_discover(dirs))),
        )
        resp = await client.post("/mini/api/play", json={"id": first["id"]}, headers=auth_headers())
        assert resp.status == 200
        assert calls and calls[0].name == f"{first['name']}.m3u"


async def test_ctl_runs_shared_actions(client, fake_mpv):
    resp = await client.post(
        "/mini/api/ctl", json={"action": "toggle"}, headers=auth_headers()
    )
    assert resp.status == 200
    assert await resp.json() == {"ok": True, "action": "toggle"}
    assert fake_mpv.calls == [("toggle_pause", ())]

    fake_mpv.calls.clear()
    resp = await client.post(
        "/mini/api/ctl",
        json={"action": "seek", "position": 42.5},
        headers=auth_headers(),
    )
    assert resp.status == 200
    assert fake_mpv.calls == [("seek_absolute", (42.5,))]

    fake_mpv.calls.clear()
    resp = await client.post(
        "/mini/api/ctl", json={"action": "night"}, headers=auth_headers()
    )
    assert resp.status == 200
    assert fake_mpv.calls == [("toggle_night", ())]

    fake_mpv.calls.clear()
    resp = await client.post(
        "/mini/api/ctl", json={"action": "video_night"}, headers=auth_headers()
    )
    assert resp.status == 200
    assert fake_mpv.calls == [("toggle_video_night", ())]

    before = list(fake_mpv.calls)
    bad = await client.post(
        "/mini/api/ctl", json={"action": "explode"}, headers=auth_headers()
    )
    assert bad.status == 400
    assert "toggle" in (await bad.json())["error"]
    assert fake_mpv.calls == before


async def test_ctl_capture_and_record_use_bot(tmp_path, monkeypatch):
    settings = Settings(
        bot_token=TOKEN,
        allowed_users=[42],
        mini_app_url="https://bot.example/mini/",
        playlist_dirs=[],
        state_file=tmp_path / "state.json",
    )
    fake_bot = object()
    calls = []

    async def fake_shot(bot, chat_id):
        calls.append(("snap", bot, chat_id))
        return None

    async def fake_record(bot, chat_id):
        calls.append(("record", bot, chat_id))
        return True, None

    monkeypatch.setattr(commands, "send_screenshot", fake_shot)
    monkeypatch.setattr(commands, "toggle_recording", fake_record)
    async with TestClient(TestServer(miniapp.make_app(settings, bot=fake_bot))) as client:
        snap = await client.post(
            "/mini/api/ctl", json={"action": "snap"}, headers=auth_headers()
        )
        assert snap.status == 200
        assert (await snap.json())["action"] == "snap"

        record = await client.post(
            "/mini/api/ctl", json={"action": "record"}, headers=auth_headers()
        )
        assert record.status == 200
        assert (await record.json())["recording"] is True

    assert calls == [("snap", fake_bot, 42), ("record", fake_bot, 42)]


async def test_ctl_capture_requires_bot(client):
    resp = await client.post(
        "/mini/api/ctl", json={"action": "snap"}, headers=auth_headers()
    )
    assert resp.status == 503


async def test_ctl_maps_mpv_errors(client, fake_mpv):
    fake_mpv.error = MpvNotRunning("mpv is not running")
    resp = await client.post(
        "/mini/api/ctl", json={"action": "toggle"}, headers=auth_headers()
    )
    assert resp.status == 503

    fake_mpv.error = MpvError("property unavailable")
    resp = await client.post(
        "/mini/api/ctl", json={"action": "toggle"}, headers=auth_headers()
    )
    assert resp.status == 422
    assert (await resp.json())["error"] == "property unavailable"


async def test_mini_app_routes_disabled_with_only_remote_token():
    settings = Settings(bot_token=TOKEN, remote_play_token="remote-secret", playlist_dirs=[])
    async with TestClient(TestServer(miniapp.make_app(settings))) as client:
        assert (await client.get("/mini/")).status == 404
        assert (await client.get("/mini/static/app.js")).status == 404
        assert (await client.get("/mini/api/me", headers=auth_headers())).status == 404
        assert (await client.post("/mini/api/ctl", json={"action": "toggle"}, headers=auth_headers())).status == 404


async def test_remote_routes_remain_bearer_gated_with_mini_app(app_settings):
    app = remote.make_app(app_settings)
    async with TestClient(TestServer(app)) as client:
        assert (await client.get("/status")).status == 401
        empty_bearer = {"Authorization": "Bearer "}
        assert (await client.get("/status", headers=empty_bearer)).status == 401
        assert (await client.post("/play", json={})).status == 401
        assert (await client.post("/ctl", json={"action": "toggle"})).status == 401


def test_enabled_when_remote_token_or_mini_app_url_is_set():
    assert remote.enabled(Settings(bot_token="x")) is False
    assert remote.enabled(Settings(bot_token="x", remote_play_token="t")) is True
    assert miniapp.enabled(Settings(bot_token="x")) is False
    assert miniapp.enabled(Settings(bot_token="x", mini_app_url="https://x/mini/")) is True
    assert miniapp.enabled(Settings(bot_token="x", mini_app_url="http://x/mini/")) is False
    assert miniapp.enabled(Settings(bot_token="x", mini_app_url="https://x/other")) is False


# ── bot command ──────────────────────────────────────────────────────


class FakeMessage:
    def __init__(self) -> None:
        self.replies: list[tuple[str, dict]] = []

    async def reply(self, text: str, **kwargs) -> None:
        self.replies.append((text, kwargs))


async def test_cmd_mini_sends_web_app_button(monkeypatch):
    monkeypatch.setattr(
        commands,
        "get_settings",
        lambda: SimpleNamespace(mini_app_url="https://bot.example/mini/"),
    )
    message = FakeMessage()
    await commands.cmd_mini(message)
    text, kwargs = message.replies[0]
    assert "Mini App" in text
    button = kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.web_app.url == "https://bot.example/mini/"


async def test_cmd_mini_adds_browser_login_button(monkeypatch):
    monkeypatch.setattr(
        commands,
        "get_settings",
        lambda: SimpleNamespace(
            mini_app_url="https://bot.example/mini/",
            bot_token=TOKEN,
        ),
    )
    message = FakeMessage()
    message.from_user = SimpleNamespace(id=42)
    await commands.cmd_mini(message)
    rows = message.replies[0][1]["reply_markup"].inline_keyboard
    assert rows[0][0].web_app.url == "https://bot.example/mini/"
    assert rows[1][0].url.startswith("https://bot.example/mini/auth?token=")
    token = rows[1][0].url.split("token=", 1)[1]
    assert miniapp.validate_browser_token(token, TOKEN) == 42


async def test_menu_button_sync_sets_and_resets_stale_web_app(tmp_path):
    from aiogram.types import MenuButtonDefault, MenuButtonWebApp, WebAppInfo

    import bot

    class FakeBot:
        def __init__(self, current=None):
            self.current = current
            self.calls = []

        async def get_chat_menu_button(self):
            return self.current

        async def set_chat_menu_button(self, menu_button=None):
            self.calls.append(menu_button)

    state_file = tmp_path / "state.json"
    set_bot = FakeBot()
    await bot._sync_menu_button(set_bot, "https://bot.example/mini/", state_file)
    assert len(set_bot.calls) == 1
    assert set_bot.calls[0].web_app.url == "https://bot.example/mini/"

    shop = MenuButtonWebApp(text="Shop", web_app=WebAppInfo(url="https://bot.example/shop/"))
    shop_bot = FakeBot(current=shop)
    await bot._sync_menu_button(shop_bot, "", state_file)
    assert shop_bot.calls == []

    stale = MenuButtonWebApp(text="Library", web_app=WebAppInfo(url="https://bot.example/mini/"))
    reset_bot = FakeBot(current=stale)
    await bot._sync_menu_button(reset_bot, "", state_file)
    assert len(reset_bot.calls) == 1
    assert isinstance(reset_bot.calls[0], MenuButtonDefault)

    default_bot = FakeBot(current=MenuButtonDefault())
    await bot._sync_menu_button(default_bot, "http://invalid/mini/", state_file)
    assert default_bot.calls == []

    other_library = MenuButtonWebApp(
        text="Library", web_app=WebAppInfo(url="https://other.example/mini/")
    )
    other_bot = FakeBot(current=other_library)
    await bot._sync_menu_button(other_bot, "", state_file)
    assert other_bot.calls == []


async def test_cmd_mini_explains_missing_or_non_https_url(monkeypatch):
    for url, expected in [
        ("", "MINI_APP_URL"),
        ("http://bot.example/mini/", "HTTPS"),
        ("https://bot.example/other", "/mini/"),
    ]:
        monkeypatch.setattr(
            commands,
            "get_settings",
            lambda url=url: SimpleNamespace(mini_app_url=url),
        )
        message = FakeMessage()
        await commands.cmd_mini(message)
        assert expected in message.replies[0][0]
        assert "reply_markup" not in message.replies[0][1]
