"""Tests for /sub <lang> and /subdelay command handlers (mocked IPC/Telegram)."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import commands, subtitles
from src.config import get_settings


class FakeMessage:
    def __init__(self):
        self.reply = AsyncMock()


class FakeMpv:
    def __init__(self, path=None):
        self.path = path
        self.added = None
        self.delay = 0.0

    def _safe_get(self, name):
        return self.path if name == "path" else None

    def add_subtitle(self, path, title="", lang=""):
        self.added = (path, title, lang)

    def get_sub_delay(self):
        return self.delay

    def set_sub_delay(self, delay):
        self.delay = max(-subtitles.MAX_DELAY, min(subtitles.MAX_DELAY, delay))
        return self.delay


def _set_env(monkeypatch, tmp_path, **extra):
    for key in (
        "OPENSUBTITLES_API_KEY",
        "OPENSUBTITLES_USERNAME",
        "OPENSUBTITLES_PASSWORD",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BOT_TOKEN", "t")
    monkeypatch.setenv("STATE_FILE", str(tmp_path / "state" / "state.json"))
    for key, value in extra.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _clear_settings():
    yield
    get_settings.cache_clear()


def _online_env(monkeypatch, tmp_path):
    _set_env(
        monkeypatch,
        tmp_path,
        OPENSUBTITLES_API_KEY="key",
        OPENSUBTITLES_USERNAME="user",
        OPENSUBTITLES_PASSWORD="pass",
    )


def _fake_ipc_for(client):
    async def fake_ipc(fn):
        return fn(client), None

    return fake_ipc


def test_parse_sub_delay():
    assert commands._parse_sub_delay("+0.5") == 0.5
    assert commands._parse_sub_delay("-0.25") == -0.25
    assert commands._parse_sub_delay("1.5s") == 1.5
    assert commands._parse_sub_delay("0") == 0.0
    for bad in ("", "abc", "nan", "inf", "100", "-61", "s"):
        assert commands._parse_sub_delay(bad) is None


async def test_sub_without_args_still_cycles_tracks(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    monkeypatch.setattr(commands, "_ipc", AsyncMock(return_value=("💬 Subtitles: English", None)))
    msg = FakeMessage()
    await commands.cmd_sub(msg, SimpleNamespace(args=None))
    assert msg.reply.await_args.args[0] == "💬 Subtitles: English"


async def test_sub_bad_language_shows_usage(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    msg = FakeMessage()
    await commands.cmd_sub(msg, SimpleNamespace(args="english"))
    assert "Usage: /sub [lang]" in msg.reply.await_args.args[0]


async def test_sub_without_credentials_hints_settings(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    msg = FakeMessage()
    await commands.cmd_sub(msg, SimpleNamespace(args="en"))
    reply = msg.reply.await_args.args[0]
    assert "OPENSUBTITLES_API_KEY" in reply
    assert "OPENSUBTITLES_PASSWORD" in reply


async def test_sub_rejects_streams(monkeypatch, tmp_path):
    _online_env(monkeypatch, tmp_path)
    client = FakeMpv("https://www.youtube.com/watch?v=x")
    monkeypatch.setattr(commands, "_ipc", _fake_ipc_for(client))
    fetch = AsyncMock()
    monkeypatch.setattr(subtitles, "fetch_subtitle", fetch)
    msg = FakeMessage()
    await commands.cmd_sub(msg, SimpleNamespace(args="en"))
    assert "local media" in msg.reply.await_args.args[0]
    fetch.assert_not_awaited()


async def test_sub_reports_nothing_playing(monkeypatch, tmp_path):
    _online_env(monkeypatch, tmp_path)
    client = FakeMpv(None)
    monkeypatch.setattr(commands, "_ipc", _fake_ipc_for(client))
    msg = FakeMessage()
    await commands.cmd_sub(msg, SimpleNamespace(args="en"))
    assert "Nothing is playing" in msg.reply.await_args.args[0]


async def test_sub_lang_loads_and_attaches_subtitle(monkeypatch, tmp_path):
    _online_env(monkeypatch, tmp_path)
    client = FakeMpv("/media/Inception.2010.1080p.mkv")
    monkeypatch.setattr(commands, "_ipc", _fake_ipc_for(client))
    monkeypatch.setattr(commands, "_current_playlist", AsyncMock(return_value=None))

    async def fake_fetch(settings, media, query, lang):
        assert media == Path("/media/Inception.2010.1080p.mkv")
        assert query == subtitles.SubtitleQuery("Inception", 2010, None, None)
        assert lang == "en"
        return subtitles.LoadedSubtitle(
            Path("/state/subtitles/x.en.srt"), "en", "Inception 2010", False
        )

    monkeypatch.setattr(subtitles, "fetch_subtitle", fake_fetch)
    msg = FakeMessage()
    await commands.cmd_sub(msg, SimpleNamespace(args="EN"))
    assert client.added == ("/state/subtitles/x.en.srt", "OpenSubtitles EN", "en")
    reply = msg.reply.await_args.args[0]
    assert "Subtitles: en" in reply and "Inception 2010" in reply


async def test_sub_lang_reports_cached_subtitle(monkeypatch, tmp_path):
    _online_env(monkeypatch, tmp_path)
    client = FakeMpv("/media/Inception.2010.mkv")
    monkeypatch.setattr(commands, "_ipc", _fake_ipc_for(client))
    monkeypatch.setattr(commands, "_current_playlist", AsyncMock(return_value=None))

    async def fake_fetch(settings, media, query, lang):
        return subtitles.LoadedSubtitle(Path("/state/subtitles/x.en.srt"), "en", "", True)

    monkeypatch.setattr(subtitles, "fetch_subtitle", fake_fetch)
    msg = FakeMessage()
    await commands.cmd_sub(msg, SimpleNamespace(args="en"))
    assert msg.reply.await_args.args[0] == "💬 Subtitles: en (cached)"


async def test_sub_lang_surfaces_subtitle_error(monkeypatch, tmp_path):
    _online_env(monkeypatch, tmp_path)
    client = FakeMpv("/media/Nope.2010.mkv")
    monkeypatch.setattr(commands, "_ipc", _fake_ipc_for(client))
    monkeypatch.setattr(commands, "_current_playlist", AsyncMock(return_value=None))

    async def fake_fetch(settings, media, query, lang):
        raise subtitles.SubtitleError("No en subtitles found for Nope")

    monkeypatch.setattr(subtitles, "fetch_subtitle", fake_fetch)
    msg = FakeMessage()
    await commands.cmd_sub(msg, SimpleNamespace(args="en"))
    assert msg.reply.await_args.args[0] == "❌ No en subtitles found for Nope"


async def test_subdelay_shows_and_sets_delay(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    client = FakeMpv()
    client.delay = 0.5
    monkeypatch.setattr(commands, "_ipc", _fake_ipc_for(client))

    msg = FakeMessage()
    await commands.cmd_subdelay(msg, SimpleNamespace(args=None))
    assert msg.reply.await_args.args[0] == "💬 Subtitle delay: +0.5s"

    msg = FakeMessage()
    await commands.cmd_subdelay(msg, SimpleNamespace(args="+1.5"))
    assert client.delay == 1.5
    assert msg.reply.await_args.args[0] == "💬 Subtitle delay: +1.5s"

    msg = FakeMessage()
    await commands.cmd_subdelay(msg, SimpleNamespace(args="0"))
    assert client.delay == 0.0
    assert msg.reply.await_args.args[0] == "💬 Subtitle delay: 0.0s"


async def test_subdelay_rejects_invalid_value(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    client = FakeMpv()
    monkeypatch.setattr(commands, "_ipc", _fake_ipc_for(client))
    msg = FakeMessage()
    await commands.cmd_subdelay(msg, SimpleNamespace(args="99"))
    assert "Usage: /subdelay" in msg.reply.await_args.args[0]
    assert client.delay == 0.0
