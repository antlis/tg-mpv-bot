"""The PlaybackMonitor state machine — event semantics, no I/O.

The contract: "eof then start-file" = advanced to the next episode,
"eof then disconnect" = playlist finished, anything else stays silent.
"""

from src import notify, state, watch_state
from src.config import Settings
from src.notify import PlaybackMonitor


def test_natural_advance_notifies():
    m = PlaybackMonitor()
    assert m.on_event({"event": "end-file", "reason": "eof"}) is None
    assert m.on_event({"event": "start-file"}) == "advanced"


def test_finish_on_disconnect_after_eof():
    m = PlaybackMonitor()
    m.on_event({"event": "end-file", "reason": "eof"})
    assert m.on_disconnect() == "finished"
    assert m.on_disconnect() is None  # one-shot


def test_manual_skip_is_silent():
    # /next, /ep etc. end the file with reason "stop"
    m = PlaybackMonitor()
    assert m.on_event({"event": "end-file", "reason": "stop"}) is None
    assert m.on_event({"event": "start-file"}) is None


def test_our_own_relaunch_is_silent():
    # _stop_current quits mpv over IPC → reason "quit", then socket closes
    m = PlaybackMonitor()
    assert m.on_event({"event": "end-file", "reason": "quit"}) is None
    assert m.on_disconnect() is None


def test_error_surfaces():
    m = PlaybackMonitor()
    assert m.on_event({"event": "end-file", "reason": "error"}) == "error"


def test_first_start_after_launch_is_silent():
    # no preceding eof — the bot already replied "Playing: …" itself
    m = PlaybackMonitor()
    assert m.on_event({"event": "start-file"}) is None


def test_unrelated_events_ignored():
    m = PlaybackMonitor()
    m.on_event({"event": "end-file", "reason": "eof"})
    # property chatter between eof and the next file must not eat the flag
    assert m.on_event({"event": "property-change", "name": "pause"}) is None
    assert m.on_event({"event": "start-file"}) == "advanced"


def _settings(tmp_path):
    return Settings(
        bot_token="t",
        mpv_socket="/tmp/test.sock",
        state_file=tmp_path / "state" / "state.json",
    )


def test_active_local_target_prefers_playlist_and_matches_file(tmp_path):
    sf = tmp_path / "state.json"
    playlist = tmp_path / "Show.m3u"
    media = tmp_path / "Show S01E01.mkv"
    media.write_bytes(b"x")
    playlist.write_text(f"{media}\n")
    state.record_last_played(sf, playlist)
    assert state.active_local_target(sf, str(media)) == str(playlist)
    other = tmp_path / "Other.mkv"
    other.write_bytes(b"x")
    assert state.active_local_target(sf, str(other)) is None
    state.record_last_played(sf, media, name="Episode")
    assert state.active_local_target(sf, str(media)) == str(media)
    state.record_last_played(sf, "https://example.com/v", name="Video")
    assert state.active_local_target(sf, str(media)) is None


async def test_checkpoint_position_records_url_and_watch_state(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    playlist = tmp_path / "Show.m3u"
    playlist.write_text("/videos/Show S01E01.mkv\n")
    state.record_last_played(settings.state_file, playlist)

    class FakeClient:
        def __init__(self, socket_path):
            assert socket_path == settings.mpv_socket

        def _safe_get(self, name):
            return {
                "path": "/videos/Show S01E01.mkv",
                "time-pos": 121.5,
                "duration": 3600.0,
            }.get(name)

    monkeypatch.setattr(notify, "MpvClient", FakeClient)
    recorded = []
    monkeypatch.setattr(
        notify.watch_state,
        "record_progress",
        lambda *args: recorded.append(args),
    )
    positions = []
    monkeypatch.setattr(
        notify.state, "update_position", lambda sf, pos: positions.append((sf, pos))
    )

    await notify._checkpoint_position(settings)
    assert positions == [(settings.state_file, 121.5)]
    assert recorded == [
        (
            watch_state.db_path(settings.state_file),
            "/videos/Show S01E01.mkv",
            121.5,
            3600.0,
            str(playlist),
        )
    ]


async def test_checkpoint_ignores_url_or_zero_position(tmp_path, monkeypatch):
    settings = _settings(tmp_path)

    class FakeClient:
        def __init__(self, socket_path):
            self.pos = 0.0

        def _safe_get(self, name):
            return {"path": "https://example.com/v", "time-pos": self.pos}.get(name)

    monkeypatch.setattr(notify, "MpvClient", FakeClient)
    recorded = []
    monkeypatch.setattr(
        notify.watch_state, "record_progress", lambda *args: recorded.append(args)
    )
    await notify._checkpoint_position(settings)
    assert recorded == []


async def test_mark_current_watched_uses_playlist_target(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    playlist = tmp_path / "Show.m3u"
    playlist.write_text("/videos/Show S01E01.mkv\n")
    state.record_last_played(settings.state_file, playlist)
    calls = []
    monkeypatch.setattr(
        notify.watch_state,
        "mark_watched",
        lambda *args: calls.append(args),
    )
    await notify._mark_current_watched(settings, "/videos/Show S01E01.mkv")
    assert calls == [
        (
            watch_state.db_path(settings.state_file),
            "/videos/Show S01E01.mkv",
            str(playlist),
        )
    ]
