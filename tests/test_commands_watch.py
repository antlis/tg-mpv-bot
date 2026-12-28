"""Continue Watching callbacks, library rows, and watched panel handlers."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src import commands, watch_state
from src.watch_state import ContinueEntry


class FakeMessage:
    def __init__(self):
        self.chat = SimpleNamespace(id=123)
        self.reply = AsyncMock()


class FakeQuery:
    def __init__(self, data, message=None):
        self.data = data
        self.message = message or FakeMessage()
        self.answer = AsyncMock()


def _entry(tmp_path: Path) -> ContinueEntry:
    target = tmp_path / "Show.m3u"
    target.write_text("x\n")
    media = tmp_path / "Show S01E01.mkv"
    media.write_bytes(b"x")
    return ContinueEntry(
        target=str(target),
        media_path=str(media),
        title="Show",
        episode="Show S01E01",
        position=120.0,
        duration=3000.0,
        kind="continue",
        updated_at=1,
        token=watch_state.token_for(str(target)),
    )


async def test_cmd_list_shows_continue_rows(monkeypatch, tmp_path):
    entry = _entry(tmp_path)
    monkeypatch.setattr(commands, "_all_playlists", lambda **kwargs: [])
    monkeypatch.setattr(
        commands, "_continue_watching_entries", AsyncMock(return_value=[entry])
    )
    msg = FakeMessage()
    await commands.cmd_list(msg)
    markup = msg.reply.await_args.kwargs["reply_markup"]
    first = markup.inline_keyboard[0][0]
    assert first.text == "▶ Continue: Show — Show S01E01"
    assert first.callback_data == f"cw:{entry.token}"


async def test_cb_continue_replays_matching_entry(monkeypatch, tmp_path):
    entry = _entry(tmp_path)
    monkeypatch.setattr(
        commands, "_continue_watching_entries", AsyncMock(return_value=[entry])
    )
    replay = AsyncMock()
    monkeypatch.setattr(commands, "_replay", replay)
    query = FakeQuery(f"cw:{entry.token}")
    await commands.cb_continue(query)
    replay.assert_awaited_once_with(query.message, entry.target)
    query.answer.assert_awaited_with(entry.display[:60])


async def test_cb_continue_reports_stale_token(monkeypatch, tmp_path):
    entry = _entry(tmp_path)
    monkeypatch.setattr(
        commands, "_continue_watching_entries", AsyncMock(return_value=[])
    )
    replay = AsyncMock()
    monkeypatch.setattr(commands, "_replay", replay)
    query = FakeQuery(f"cw:{entry.token}")
    await commands.cb_continue(query)
    replay.assert_not_awaited()
    assert query.answer.await_args.kwargs["show_alert"] is True
    assert "Continue list changed" in query.answer.await_args.args[0]


async def test_cb_ctl_watched_toggles_local_state(monkeypatch, tmp_path):
    db = tmp_path / "watch_state.db"
    monkeypatch.setattr(commands, "_watch_db", lambda: db)
    monkeypatch.setattr(
        commands,
        "get_settings",
        lambda: SimpleNamespace(state_file=tmp_path / "state.json"),
    )
    monkeypatch.setattr(commands, "state", SimpleNamespace(active_local_target=lambda *a: None))
    monkeypatch.setattr(
        commands, "_ipc", AsyncMock(return_value=("/videos/Show S01E01.mkv", None))
    )
    panel = AsyncMock()
    monkeypatch.setattr(commands, "_send_panel", panel)
    query = FakeQuery("ctl:watched")
    await commands.cb_ctl(query)
    assert query.answer.await_args.args[0] == "✅ Marked watched"
    assert watch_state.watched_status(db, "/videos/Show S01E01.mkv") is True
    panel.assert_awaited_once_with(query.message, edit=True)

    query2 = FakeQuery("ctl:watched")
    await commands.cb_ctl(query2)
    assert query2.answer.await_args.args[0] == "↩ Marked unwatched"
    assert watch_state.watched_status(db, "/videos/Show S01E01.mkv") is False


async def test_cb_ctl_watched_rejects_non_local(monkeypatch, tmp_path):
    monkeypatch.setattr(commands, "_watch_db", lambda: Path("/tmp/watch.db"))
    monkeypatch.setattr(
        commands,
        "get_settings",
        lambda: SimpleNamespace(state_file=tmp_path / "state.json"),
    )
    monkeypatch.setattr(commands, "state", SimpleNamespace(active_local_target=lambda *a: None))
    monkeypatch.setattr(
        commands, "_ipc", AsyncMock(return_value=("https://example.com/v", None))
    )
    panel = AsyncMock()
    monkeypatch.setattr(commands, "_send_panel", panel)
    query = FakeQuery("ctl:watched")
    await commands.cb_ctl(query)
    assert query.answer.await_args.kwargs["show_alert"] is True
    assert "local media" in query.answer.await_args.args[0]
    panel.assert_not_awaited()


async def test_panel_markup_includes_watched_state(monkeypatch):
    monkeypatch.setattr(
        commands, "_ipc", AsyncMock(return_value=((False, "/v/a.mkv"), None))
    )
    monkeypatch.setattr(commands, "_watched_for_path", AsyncMock(return_value=True))
    monkeypatch.setattr(commands, "_is_recording", lambda: False)
    monkeypatch.setattr(
        commands, "get_settings", lambda: SimpleNamespace(enable_upload=True)
    )
    kb = await commands.panel_markup()
    labels = {
        button.callback_data: button.text
        for row in kb.inline_keyboard
        for button in row
    }
    assert labels["ctl:watched"] == "↩ Unwatched"
