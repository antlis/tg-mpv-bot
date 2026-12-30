import json
import socket
import threading

import pytest

from src.mpv_ipc import CTL_ACTIONS, MpvClient, MpvError, MpvNotRunning


class FakeMpv:
    """Minimal mpv IPC server over a Unix socket for tests.

    Handles one connection per command (matching MpvClient's behaviour),
    maintains a tiny property store, and can be told to emit a spurious
    ``event`` line before the reply to exercise the skip-events read loop.
    """

    def __init__(self, path: str, emit_event: bool = False):
        self.path = path
        self.emit_event = emit_event
        self.props = {
            "volume": 50.0, "pause": False, "media-title": "Test Clip",
            "loop-playlist": "no", "playlist-pos": 0, "mute": False,
        }
        self.commands: list[list] = []
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(path)
        self._srv.listen(8)
        self._srv.settimeout(5)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except (TimeoutError, OSError):
                break
            with conn:
                data = b""
                while b"\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                if b"\n" not in data:
                    continue
                line = data.split(b"\n", 1)[0]
                req = json.loads(line.decode())
                reply = self._handle(req)
                out = b""
                if self.emit_event:
                    out += json.dumps({"event": "tick"}).encode() + b"\n"
                out += json.dumps(reply).encode() + b"\n"
                conn.sendall(out)

    def _handle(self, req: dict) -> dict:
        cmd = req.get("command", [])
        rid = req.get("request_id")
        self.commands.append(list(cmd))
        name = cmd[0] if cmd else None
        if name == "get_property":
            key = cmd[1]
            if key in self.props:
                return {"error": "success", "data": self.props[key], "request_id": rid}
            return {"error": "property unavailable", "request_id": rid}
        if name == "set_property":
            self.props[cmd[1]] = cmd[2]
            return {"error": "success", "request_id": rid}
        if name == "cycle":
            prop = cmd[1] if len(cmd) > 1 else None
            if prop == "sub":  # advance the subtitle track id
                self.props["sid"] = (self.props.get("sid") or 0) + 1
            elif prop == "aid":  # advance the audio track id
                self.props["aid"] = (self.props.get("aid") or 0) + 1
            elif prop in ("pause", "mute"):  # flip the boolean
                self.props[prop] = not self.props.get(prop, False)
            return {"error": "success", "request_id": rid}
        if name in ("af", "vf"):  # filter add/remove with @label syntax
            op, spec = cmd[1], cmd[2]
            filters = self.props.setdefault(name, [])
            if op == "add" and spec.startswith("@"):
                label, _, fname = spec[1:].partition(":")
                filters.append({"name": fname.split("=")[0], "label": label})
            elif op == "remove" and spec.startswith("@"):
                self.props[name] = [f for f in filters if f.get("label") != spec[1:]]
            return {"error": "success", "request_id": rid}
        if name in ("seek", "quit", "playlist-next", "playlist-prev", "playlist-shuffle"):
            return {"error": "success", "request_id": rid}
        return {"error": "success", "request_id": rid}

    def close(self):
        self._stop.set()
        self._srv.close()


@pytest.fixture
def fake_mpv(tmp_path):
    srv = FakeMpv(str(tmp_path / "mpv.sock"))
    yield srv
    srv.close()


@pytest.fixture
def fake_mpv_with_events(tmp_path):
    srv = FakeMpv(str(tmp_path / "mpv.sock"), emit_event=True)
    yield srv
    srv.close()


def test_not_running(tmp_path):
    client = MpvClient(str(tmp_path / "does-not-exist.sock"))
    with pytest.raises(MpvNotRunning):
        client.get_property("volume")


def test_get_property(fake_mpv):
    client = MpvClient(fake_mpv.path)
    assert client.get_property("media-title") == "Test Clip"


def test_set_property_roundtrip(fake_mpv):
    client = MpvClient(fake_mpv.path)
    client.set_pause(True)
    assert client.get_property("pause") is True


def test_toggle_pause_flips_and_returns_state(fake_mpv):
    client = MpvClient(fake_mpv.path)
    fake_mpv.props["pause"] = False
    assert client.toggle_pause() is True   # now paused
    assert client.toggle_pause() is False  # now playing


def test_property_unavailable_raises(fake_mpv):
    client = MpvClient(fake_mpv.path)
    with pytest.raises(MpvError):
        client.get_property("duration")  # not in the store


def test_adjust_volume_clamps_high(fake_mpv):
    client = MpvClient(fake_mpv.path)
    fake_mpv.props["volume"] = 125.0
    assert client.adjust_volume(10) == 130.0
    assert fake_mpv.props["volume"] == 130.0


def test_adjust_volume_clamps_low(fake_mpv):
    client = MpvClient(fake_mpv.path)
    fake_mpv.props["volume"] = 5.0
    assert client.adjust_volume(-10) == 0.0


def test_adjust_volume_normal(fake_mpv):
    client = MpvClient(fake_mpv.path)
    fake_mpv.props["volume"] = 50.0
    assert client.adjust_volume(10) == 60.0


def test_skips_event_lines(fake_mpv_with_events):
    client = MpvClient(fake_mpv_with_events.path)
    # reply is preceded by an {"event": ...} line that must be skipped
    assert client.get_property("volume") == 50.0


def test_simple_commands_succeed(fake_mpv):
    client = MpvClient(fake_mpv.path)
    client.seek(30)
    client.cycle_mute()
    client.quit()
    client.playlist_next()
    client.playlist_prev()
    client.toggle_sub_visibility()
    client.shuffle()


def test_toggle_loop(fake_mpv):
    client = MpvClient(fake_mpv.path)
    fake_mpv.props["loop-playlist"] = "no"
    assert client.toggle_loop() is True
    assert fake_mpv.props["loop-playlist"] == "inf"
    assert client.toggle_loop() is False
    assert fake_mpv.props["loop-playlist"] == "no"


def test_set_playlist_pos(fake_mpv):
    client = MpvClient(fake_mpv.path)
    client.set_playlist_pos(4)
    assert fake_mpv.props["playlist-pos"] == 4


def test_get_playlist(fake_mpv):
    client = MpvClient(fake_mpv.path)
    fake_mpv.props["playlist"] = [{"filename": "/a.mkv"}, {"filename": "/b.mkv", "current": True}]
    assert client.get_playlist()[1]["current"] is True
    fake_mpv.props["playlist"] = "garbage"  # non-list → normalised to []
    assert client.get_playlist() == []


def test_set_speed_clamps(fake_mpv):
    client = MpvClient(fake_mpv.path)
    assert client.set_speed(1.5) == 1.5
    assert fake_mpv.props["speed"] == 1.5
    assert client.set_speed(99) == 5.0    # clamped high
    assert client.set_speed(0.01) == 0.1  # clamped low


def test_toggle_night(fake_mpv):
    client = MpvClient(fake_mpv.path)
    assert client.toggle_night() is True   # adds the labelled loudnorm filter
    assert fake_mpv.props["af"] == [{"name": "loudnorm", "label": "night"}]
    assert client.toggle_night() is False  # second call removes it
    assert fake_mpv.props["af"] == []


def test_toggle_video_night(fake_mpv):
    client = MpvClient(fake_mpv.path)
    assert client.video_night_enabled() is False
    assert client.toggle_video_night() is True
    assert fake_mpv.props["vf"] == [{"name": "eq", "label": "night"}]
    assert client.toggle_video_night() is False
    assert fake_mpv.props["vf"] == []


def test_screenshot_to_file(fake_mpv):
    client = MpvClient(fake_mpv.path)
    client.screenshot_to_file("/tmp/x.jpg")            # flags: subtitles
    client.screenshot_to_file("/tmp/x.jpg", include_subs=False)  # flags: video


def test_actions_emit_osd(fake_mpv, monkeypatch):
    # each user-facing action should push an OSD message to mpv (show-text /
    # show-progress) so there's visual feedback on the video itself.
    seen: list = []
    orig = fake_mpv._handle

    def spy(req):
        seen.append(req.get("command", [])[:1])
        return orig(req)

    monkeypatch.setattr(fake_mpv, "_handle", spy)
    client = MpvClient(fake_mpv.path)
    client.set_pause(True)
    client.adjust_volume(10)
    client.seek(30)
    cmds = [c[0] for c in seen if c]
    assert "show-text" in cmds      # pause/volume feedback
    assert "show-progress" in cmds  # seek feedback


def test_cycle_sub_advances_track(fake_mpv):
    client = MpvClient(fake_mpv.path)
    fake_mpv.props["sid"] = 1
    client.cycle_sub()
    assert fake_mpv.props["sid"] == 2


def test_cycle_audio_advances_track(fake_mpv):
    client = MpvClient(fake_mpv.path)
    fake_mpv.props["aid"] = 1
    client.cycle_audio()
    assert fake_mpv.props["aid"] == 2


def test_cycle_sub_text_reports_track(fake_mpv):
    from src.commands import _cycle_sub_text

    client = MpvClient(fake_mpv.path)
    fake_mpv.props["sid"] = 0
    # cycles 0 -> 1; title/lang properties are absent so it falls back to "track N"
    assert _cycle_sub_text(client) == "💬 Subtitles: track 1"


# ── read_status (GET /status) ───────────────────────────────────


STATUS_FIELDS = {
    "playing", "title", "icy", "path", "position", "duration", "percent",
    "paused", "volume", "mute", "speed", "playlist_pos", "playlist_count", "loop",
}


def test_read_status_reports_what_is_playing(fake_mpv):
    fake_mpv.props["duration"] = 600.0
    fake_mpv.props["time-pos"] = 42.0
    status = MpvClient(fake_mpv.path).read_status()
    assert status["playing"] is True
    assert status["title"] == "Test Clip"
    assert status["position"] == 42.0
    assert status["duration"] == 600.0
    assert status["volume"] == 50.0
    assert status["paused"] is False
    assert status["loop"] is False
    assert status["icy"] is None


def test_read_status_keeps_the_same_fields_when_idle(fake_mpv):
    fake_mpv.props.pop("media-title")
    status = MpvClient(fake_mpv.path).read_status()
    assert status["playing"] is False
    assert status["title"] is None
    assert set(status) == STATUS_FIELDS  # a stable shape to parse against


def test_read_status_exposes_icy_only_when_it_adds_something(fake_mpv):
    fake_mpv.props["metadata/icy-title"] = "Now: Some Track"
    assert MpvClient(fake_mpv.path).read_status()["icy"] == "Now: Some Track"
    fake_mpv.props["metadata/icy-title"] = "Test Clip"  # same as the title → dropped
    assert MpvClient(fake_mpv.path).read_status()["icy"] is None


def test_read_status_is_none_not_an_error_for_missing_properties(fake_mpv):
    # time-pos / duration / percent-pos aren't in the fake's store at all
    status = MpvClient(fake_mpv.path).read_status()
    assert status["duration"] is None
    assert status["percent"] is None


def test_read_status_raises_when_mpv_is_down(tmp_path):
    with pytest.raises(MpvNotRunning):
        MpvClient(str(tmp_path / "gone.sock")).read_status()


# ── CTL_ACTIONS (panel buttons + remote POST /ctl) ──────────────


@pytest.mark.parametrize("action_name", sorted(CTL_ACTIONS))
def test_every_action_runs_against_a_client(fake_mpv, action_name):
    """A typo'd method name in the shared table would blow up both the panel and /ctl."""
    CTL_ACTIONS[action_name](MpvClient(fake_mpv.path))


def test_action_table_covers_the_transport_controls():
    assert {"toggle", "pause", "resume", "back", "fwd", "next", "prev",
            "volup", "voldown", "mute", "unmute", "stop"} <= set(CTL_ACTIONS)


def test_action_table_covers_subtitle_delay():
    assert {"sub", "subdelay-", "subdelay+"} <= set(CTL_ACTIONS)


def test_add_subtitle_sends_sub_add(fake_mpv):
    client = MpvClient(fake_mpv.path)
    client.add_subtitle("/state/subtitles/x.en.srt", "OpenSubtitles EN", "en")
    assert ["sub-add", "/state/subtitles/x.en.srt", "select", "OpenSubtitles EN", "en"] in (
        fake_mpv.commands
    )


def test_sub_delay_set_adjust_and_clamp(fake_mpv):
    client = MpvClient(fake_mpv.path)
    assert client.get_sub_delay() == 0.0
    assert client.set_sub_delay(2.5) == 2.5
    assert fake_mpv.props["sub-delay"] == 2.5
    assert client.adjust_sub_delay(0.5) == 3.0
    assert client.get_sub_delay() == 3.0
    assert client.set_sub_delay(1000) == 60.0
    assert client.set_sub_delay(-1000) == -60.0
    assert client.set_sub_delay(0) == 0.0


# ── track list / selection ───────────────────────────────────────


def test_read_tracks_normalizes_audio_and_subtitle_tracks(fake_mpv):
    fake_mpv.props["track-list"] = [
        {"id": 1, "type": "audio", "title": "English", "selected": True},
        {"id": 2, "type": "audio", "lang": "es", "selected": False},
        {"id": 3, "type": "sub", "lang": "en", "selected": False},
        {"id": 0, "type": "video", "selected": True},
        {"id": True, "type": "audio"},
    ]
    tracks = MpvClient(fake_mpv.path).read_tracks()
    assert tracks == {
        "audio": [
            {"id": 1, "label": "English", "selected": True},
            {"id": 2, "label": "es", "selected": False},
        ],
        "sub": [{"id": 3, "label": "en", "selected": False}],
    }


def test_read_tracks_returns_empty_when_property_missing(fake_mpv):
    assert MpvClient(fake_mpv.path).read_tracks() == {"audio": [], "sub": []}


def test_set_track_selects_or_disables(fake_mpv):
    client = MpvClient(fake_mpv.path)
    client.set_track("audio", 2)
    assert fake_mpv.props["aid"] == 2
    client.set_track("sub", "no")
    assert fake_mpv.props["sid"] == "no"
    client.set_track("sub", "0")
    assert fake_mpv.props["sid"] == "no"


def test_set_track_rejects_bad_input(fake_mpv):
    client = MpvClient(fake_mpv.path)
    with pytest.raises(ValueError):
        client.set_track("video", 1)
    for bad in (True, -1, "abc"):
        with pytest.raises(ValueError):
            client.set_track("audio", bad)
