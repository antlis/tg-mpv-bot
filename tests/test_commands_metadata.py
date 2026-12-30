"""Tests for metadata cards and photo vs text now-playing panels in commands."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import commands, metadata, state
from src.config import get_settings
from src.playlists import Playlist


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "t")
    monkeypatch.setenv("STATE_FILE", str(tmp_path / "state" / "state.json"))
    monkeypatch.setenv("TMDB_API_KEY", "test-key")
    monkeypatch.setenv("PLAYLIST_DIRS", str(tmp_path / "movie" / "playlists"))
    get_settings.cache_clear()
    yield get_settings()
    get_settings.cache_clear()


class FakeMessage:
    def __init__(self, *, photo=None):
        self.photo = photo
        self.chat = SimpleNamespace(id=123)
        self.answer = AsyncMock()
        self.reply = AsyncMock()
        self.reply_photo = AsyncMock()
        self.edit_text = AsyncMock()
        self.edit_media = AsyncMock()
        self.edit_caption = AsyncMock()
        self.delete = AsyncMock()


class FakeQuery:
    def __init__(self, data, message):
        self.data = data
        self.message = message
        self.answer = AsyncMock()


class FakeBot:
    def __init__(self, message_id=55):
        self.sent = SimpleNamespace(message_id=message_id)
        self.send_message = AsyncMock(return_value=self.sent)
        self.send_photo = AsyncMock(return_value=self.sent)
        self.delete_message = AsyncMock()
        self.edit_message_text = AsyncMock()
        self.edit_message_caption = AsyncMock()
        self.edit_message_media = AsyncMock()


def _meta():
    return metadata.MediaMeta(
        kind="movie",
        title="Inception",
        year=2010,
        overview="A thief enters dreams to plant an idea.",
        poster_url="https://image.tmdb.org/t/p/w500/inc.jpg",
    )


def _playlist(tmp_path):
    path = tmp_path / "movie" / "playlists" / "Inception 2010.m3u"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("/videos/inception.mkv\n")
    return Playlist(name="Inception 2010", category="movie", path=path)


def _record_play(plays):
    async def fake_play(*args, **kwargs):
        plays.append(args)

    return fake_play


def _rich_meta():
    return metadata.MediaMeta(
        kind="movie",
        title="Inception",
        year=2010,
        overview="A thief enters dreams to plant an idea.",
        poster_url="https://image.tmdb.org/t/p/w500/inc.jpg",
        tmdb_id=27205,
        genres=("Sci-Fi", "Thriller", "Action", "Extra"),
        cast=(
            "Actor One",
            "Actor Two",
            "Actor Three",
            "Actor Four",
            "Actor Five",
            "Actor Six",
        ),
        creators=("Christopher Nolan", "Second Director", "Third Director", "Fourth Director"),
        runtime=148,
        rating=8.4,
    )


def test_card_and_panel_captions_include_metadata_and_truncate():
    meta = _meta()
    card = commands._card_caption(meta)
    assert "🎬 Inception (2010)" in card
    assert meta.overview in card

    status = "🎬 Inception\n▶ playing 1:00 / 2:00"
    panel = commands._panel_caption(status, meta, replace_title=True)
    assert panel.startswith("🎬 Inception (2010)\n▶ playing 1:00 / 2:00")
    assert meta.overview in panel

    tv = metadata.MediaMeta(
        kind="tv", title="Deadwood", year=2004, overview="Western.", poster_url="u"
    )
    tv_panel = commands._panel_caption("🎬 Episode\n▶ playing", tv, replace_title=True)
    assert tv_panel.splitlines()[:3] == ["🎬 Episode", "📺 Deadwood (2004)", "▶ playing"]

    long_meta = metadata.MediaMeta(
        kind="movie", title="Long", year=None, overview="word " * 500, poster_url="u"
    )
    assert len(commands._card_caption(long_meta)) <= commands._CAPTION_MAX
    assert len(commands._panel_caption("base", long_meta)) <= commands._CAPTION_MAX


def test_card_and_panel_captions_include_rich_details():
    meta = _rich_meta()
    card = commands._card_caption(meta)
    assert card.startswith("🎬 Inception (2010)\n")
    assert "⭐ 8.4/10 · ⏱ 148 min · Sci-Fi, Thriller, Action" in card
    assert "Cast: Actor One, Actor Two, Actor Three, Actor Four, Actor Five" in card
    assert "Actor Six" not in card
    assert "Director: Christopher Nolan, Second Director, Third Director" in card
    assert "Fourth Director" not in card
    assert meta.overview in card

    panel = commands._panel_caption("▶ playing 1:00 / 2:00", meta, replace_title=True)
    assert panel.splitlines()[0] == "🎬 Inception (2010)"
    assert "Cast: Actor One, Actor Two, Actor Three, Actor Four, Actor Five" in panel

    tv = metadata.MediaMeta(
        kind="tv",
        title="Deadwood",
        year=2004,
        overview="Western.",
        poster_url="u",
        creators=("David Milch",),
        rating=8.2,
        runtime=55,
    )
    tv_panel = commands._panel_caption("🎬 Episode\n▶ playing", tv, replace_title=True)
    assert tv_panel.splitlines()[:3] == [
        "🎬 Episode",
        "📺 Deadwood (2004)",
        "⭐ 8.2/10 · ⏱ 55 min",
    ]
    assert "Creator: David Milch" in tv_panel

    long_rich = metadata.MediaMeta(
        kind="movie",
        title="Long",
        year=None,
        overview="word " * 500,
        poster_url="u",
        genres=("Genre",),
        cast=("Actor",),
        creators=("Director",),
        rating=7.0,
        runtime=200,
    )
    assert len(commands._card_caption(long_rich)) <= commands._CAPTION_MAX
    assert len(commands._panel_caption("base", long_rich)) <= commands._CAPTION_MAX


async def test_reply_playing_uses_photo_with_metadata_and_text_without(
    tmp_path, settings, monkeypatch
):
    pl = _playlist(tmp_path)
    poster = tmp_path / "poster.jpg"
    poster.write_bytes(b"jpg")
    monkeypatch.setattr(commands, "panel_markup", AsyncMock(return_value="kb"))
    monkeypatch.setattr(
        commands, "_meta_and_poster", AsyncMock(return_value=(_meta(), poster))
    )

    photo_msg = FakeMessage()
    await commands._reply_playing(photo_msg, "▶ Playing: Inception", pl=pl)
    photo_msg.reply_photo.assert_awaited_once()
    kwargs = photo_msg.reply_photo.await_args.kwargs
    assert kwargs["caption"].startswith("▶ Playing: Inception\n🎬 Inception (2010)")
    assert kwargs["reply_markup"] == "kb"
    photo_msg.reply.assert_not_awaited()

    monkeypatch.setattr(commands, "_meta_and_poster", AsyncMock(return_value=(None, None)))
    text_msg = FakeMessage()
    await commands._reply_playing(text_msg, "▶ Playing: Inception", pl=pl)
    text_msg.reply.assert_awaited_once()
    text_msg.reply_photo.assert_not_awaited()


async def test_send_panel_photo_new_and_in_place_edit(tmp_path, settings, monkeypatch):
    pl = _playlist(tmp_path)
    poster = tmp_path / "poster.jpg"
    poster.write_bytes(b"jpg")
    monkeypatch.setattr(commands, "_current_playlist", AsyncMock(return_value=pl))
    monkeypatch.setattr(
        commands, "_meta_and_poster", AsyncMock(return_value=(_meta(), poster))
    )
    monkeypatch.setattr(
        commands,
        "_ipc",
        AsyncMock(return_value=(("🎬 Inception\n▶ playing 1:00 / 2:00", False, "/v.mp4"), None)),
    )

    new_msg = FakeMessage()
    await commands._send_panel(new_msg, edit=False)
    new_msg.reply_photo.assert_awaited_once()
    caption = new_msg.reply_photo.await_args.kwargs["caption"]
    assert "🎬 Inception (2010)" in caption
    assert "A thief enters dreams" in caption
    new_msg.reply.assert_not_awaited()

    photo_msg = FakeMessage(photo=[object()])
    await commands._send_panel(photo_msg, edit=True)
    photo_msg.edit_media.assert_awaited_once()
    photo_msg.edit_caption.assert_not_awaited()
    photo_msg.edit_text.assert_not_awaited()

    text_msg = FakeMessage()
    await commands._send_panel(text_msg, edit=True)
    text_msg.edit_text.assert_awaited_once()
    edited = text_msg.edit_text.await_args.args[0]
    assert "🎬 Inception (2010)" in edited
    assert "A thief enters dreams" in edited
    text_msg.edit_caption.assert_not_awaited()


async def test_send_panel_replaces_photo_when_metadata_disappears(
    tmp_path, settings, monkeypatch
):
    pl = _playlist(tmp_path)
    monkeypatch.setattr(commands, "_current_playlist", AsyncMock(return_value=pl))
    monkeypatch.setattr(commands, "_meta_and_poster", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(
        commands,
        "_ipc",
        AsyncMock(return_value=(("▶ playing", False, "/v.mp4"), None)),
    )
    msg = FakeMessage(photo=[object()])
    await commands._send_panel(msg, edit=True)
    msg.answer.assert_awaited_once()
    msg.delete.assert_awaited_once()
    msg.edit_media.assert_not_awaited()
    msg.edit_caption.assert_not_awaited()
    msg.edit_text.assert_not_awaited()


async def test_cb_media_play_resolves_token_after_library_rescan(
    tmp_path, settings, monkeypatch
):
    pl = _playlist(tmp_path)
    other = Playlist(name="Other", category="movie", path=tmp_path / "other.m3u")
    plays = []
    monkeypatch.setattr(commands, "_all_playlists", lambda: [other, pl])
    monkeypatch.setattr(
        commands, "_meta_and_poster", AsyncMock(return_value=(None, None))
    )
    monkeypatch.setattr(commands, "panel_markup", AsyncMock(return_value="kb"))
    monkeypatch.setattr(commands.player, "play_async", _record_play(plays))
    msg = FakeMessage()
    query = FakeQuery(f"mplay:{metadata.playlist_token(pl.path)}", msg)

    await commands.cb_media_play(query)
    assert len(plays) == 1
    assert plays[0][1] == pl.path  # the original playlist, not whichever is at that index
    msg.reply.assert_awaited_once()


async def test_cb_media_play_rejects_malformed_callback(monkeypatch):
    plays = []
    monkeypatch.setattr(commands.player, "play_async", _record_play(plays))
    msg = FakeMessage()
    query = FakeQuery("mplay:bad", msg)
    await commands.cb_media_play(query)
    assert plays == []
    query.answer.assert_awaited_once()
    assert query.answer.await_args.kwargs.get("show_alert") is True


async def test_start_live_panel_posts_and_tracks_message(
    tmp_path, settings, monkeypatch
):
    commands._live_panel_sig = None
    commands._live_panel_edited_at = 0.0
    monkeypatch.setattr(
        commands,
        "_panel_payload",
        AsyncMock(return_value=("🎬 Title\n▶ playing", "kb", None, None)),
    )
    monkeypatch.setattr(commands, "_ipc", AsyncMock(return_value=(("sig",), None)))
    state.set_live_panel(settings.state_file, 123, 44)
    bot = FakeBot(55)
    await commands.start_live_panel(bot, 123, settings)
    bot.delete_message.assert_awaited_once_with(chat_id=123, message_id=44)
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.kwargs["text"] == "🎬 Title\n▶ playing"
    panel = state.live_panel(settings.state_file)
    assert panel == {
        "chat_id": 123,
        "message_id": 55,
        "photo": False,
        "poster": "",
    }


async def test_sync_live_panel_edits_once_and_throttles(
    tmp_path, settings, monkeypatch
):
    commands._live_panel_sig = None
    commands._live_panel_edited_at = 0.0
    state.set_live_panel(settings.state_file, 123, 55)
    bot = FakeBot()
    monkeypatch.setattr(commands, "_ipc", AsyncMock(return_value=(("sig",), None)))
    monkeypatch.setattr(
        commands,
        "_panel_payload",
        AsyncMock(return_value=("updated", "kb", None, None)),
    )
    assert await commands.sync_live_panel(bot, settings, force=True) is True
    bot.edit_message_text.assert_awaited_once_with(
        text="updated", chat_id=123, message_id=55, reply_markup="kb"
    )
    bot.edit_message_text.reset_mock()
    assert await commands.sync_live_panel(bot, settings) is False
    bot.edit_message_text.assert_not_awaited()


async def test_send_panel_falls_back_to_text_without_metadata(
    tmp_path, settings, monkeypatch
):
    pl = _playlist(tmp_path)
    monkeypatch.setattr(commands, "_current_playlist", AsyncMock(return_value=pl))
    monkeypatch.setattr(commands, "_meta_and_poster", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(
        commands,
        "_ipc",
        AsyncMock(return_value=(("🎬 Inception\n▶ playing", False, "/v.mp4"), None)),
    )
    msg = FakeMessage()
    await commands._send_panel(msg, edit=False)
    msg.reply.assert_awaited_once()
    msg.reply_photo.assert_not_awaited()


async def test_cb_play_opens_media_card_instead_of_playing(
    tmp_path, settings, monkeypatch
):
    pl = _playlist(tmp_path)
    poster = tmp_path / "poster.jpg"
    poster.write_bytes(b"jpg")
    plays = []
    monkeypatch.setattr(commands, "_all_playlists", lambda: [pl])
    monkeypatch.setattr(
        commands, "_meta_and_poster", AsyncMock(return_value=(_meta(), poster))
    )
    monkeypatch.setattr(commands.player, "play_async", _record_play(plays))
    msg = FakeMessage()
    query = FakeQuery("pl:0", msg)

    await commands.cb_play(query)
    assert plays == []
    msg.reply_photo.assert_awaited_once()
    kw = msg.reply_photo.await_args.kwargs
    assert "Inception (2010)" in kw["caption"]
    buttons = [b for row in kw["reply_markup"].inline_keyboard for b in row]
    token = metadata.playlist_token(pl.path)
    assert [(b.text, b.callback_data) for b in buttons] == [
        ("▶ Play", f"mplay:{token}"),
        ("← Back", "mback"),
    ]


async def test_cb_play_falls_back_to_immediate_play(tmp_path, settings, monkeypatch):
    pl = _playlist(tmp_path)
    plays = []
    monkeypatch.setattr(commands, "_all_playlists", lambda: [pl])
    monkeypatch.setattr(commands, "_meta_and_poster", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(commands, "panel_markup", AsyncMock(return_value="kb"))
    monkeypatch.setattr(commands.player, "play_async", _record_play(plays))
    msg = FakeMessage()
    query = FakeQuery("pl:0", msg)

    await commands.cb_play(query)
    assert len(plays) == 1
    msg.reply.assert_awaited_once()
    msg.reply_photo.assert_not_awaited()


async def test_cb_media_play_edits_card_into_photo_panel(
    tmp_path, settings, monkeypatch
):
    pl = _playlist(tmp_path)
    poster = tmp_path / "poster.jpg"
    poster.write_bytes(b"jpg")
    plays = []
    monkeypatch.setattr(commands, "_all_playlists", lambda: [pl])
    monkeypatch.setattr(
        commands, "_meta_and_poster", AsyncMock(return_value=(_meta(), poster))
    )
    monkeypatch.setattr(commands, "panel_markup", AsyncMock(return_value="kb"))
    monkeypatch.setattr(commands.player, "play_async", _record_play(plays))
    msg = FakeMessage(photo=[object()])
    query = FakeQuery(f"mplay:{metadata.playlist_token(pl.path)}", msg)

    await commands.cb_media_play(query)
    assert len(plays) == 1
    msg.edit_caption.assert_awaited_once()
    kw = msg.edit_caption.await_args.kwargs
    assert kw["caption"].startswith("▶ Playing: Inception 2010\n🎬 Inception (2010)")
    assert kw["reply_markup"] == "kb"
    msg.reply_photo.assert_not_awaited()


async def test_cb_media_back_deletes_card(tmp_path, settings):
    msg = FakeMessage()
    query = FakeQuery("mback", msg)
    await commands.cb_media_back(query)
    msg.delete.assert_awaited_once()
    query.answer.assert_awaited_once()
