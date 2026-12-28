from pathlib import Path

import pytest

from src.config import Settings
from src.player import (
    _hook_env,
    _run_hook,
    _stop_current,
    _ytdl_cli_args,
    build_fetch_command,
    build_launch_command,
    build_pipe_player_command,
)


def _settings(**kw) -> Settings:
    base = dict(bot_token="x", mpv_socket="/tmp/sock", mpv_runner="/tmp/mpv-runner.sh")
    base.update(kw)
    return Settings(**base)


def test_uses_runner_when_present(tmp_path):
    runner = tmp_path / "mpv-runner.sh"
    runner.write_text('#!/bin/bash\nexec mpv "$@"\n')
    runner.chmod(0o755)
    s = _settings(mpv_runner=str(runner))
    cmd = build_launch_command(s, Path("/media/show.m3u"))
    assert cmd[0] == str(runner)  # no setsid prefix; Popen(start_new_session) detaches
    assert "--playlist=/media/show.m3u" in cmd
    assert "--input-ipc-server=/tmp/sock" in cmd
    assert "--force-window" in cmd
    assert "--save-position-on-quit" in cmd


def test_falls_back_to_mpv_when_runner_absent(tmp_path):
    s = _settings(mpv_runner=str(tmp_path / "nonexistent.sh"))
    cmd = build_launch_command(s, Path("/media/show.m3u"))
    # mpv may resolve to an absolute path depending on the host
    assert cmd[0] == "mpv" or cmd[0].endswith("/mpv")
    assert cmd[1:] == [
        "--playlist=/media/show.m3u",
        "--input-ipc-server=/tmp/sock",
        "--force-window",
        "--alang=en,eng",
        "--slang=en,eng",
        "--save-position-on-quit",
    ]


def test_empty_runner_uses_mpv():
    s = _settings(mpv_runner="")
    cmd = build_launch_command(s, Path("/x.m3u"))
    assert cmd[0] == "mpv" or cmd[0].endswith("/mpv")


def test_launch_command_playlist_start_only_selects_entry():
    s = _settings(mpv_runner="")
    cmd = build_launch_command(s, Path("/media/show.m3u"), playlist_start=2)
    assert "--playlist-start=2" in cmd
    # --start applies to every playlist entry in mpv, so it must never be here
    assert not any(arg.startswith("--start") for arg in cmd)
    assert "--playlist-start=0" not in build_launch_command(
        s, Path("/media/show.m3u"), playlist_start=0
    )


async def test_play_resumes_from_watch_state(tmp_path, monkeypatch):
    from src import player, watch_state

    playlist = tmp_path / "Show.m3u"
    first_episode = tmp_path / "Show S01E01.mkv"
    first_episode.write_bytes(b"x")
    episode = tmp_path / "Show S01E02.mkv"
    episode.write_bytes(b"x")
    playlist.write_text(f"{first_episode}\n{episode}\n")
    s = _settings(
        mpv_runner="",
        state_file=tmp_path / "state" / "state.json",
        mpv_socket="/tmp/test-mpv.sock",
    )
    watch_state.record_progress(
        watch_state.db_path(s.state_file),
        episode,
        300.0,
        1000.0,
        playlist,
    )
    calls = {}

    class Proc:
        pass

    def fake_launch(settings, cmd, env):
        calls["cmd"] = cmd
        return Proc()

    monkeypatch.setattr(player, "_kill_and_launch", fake_launch)
    monkeypatch.setattr(
        player,
        "_spawn_seek_retry",
        lambda proc, sock, start: calls.setdefault("seek", (sock, start)),
    )

    await player.play_async(s, playlist)
    assert "--playlist-start=1" in calls["cmd"]
    assert not any(arg.startswith("--start") for arg in calls["cmd"])
    assert calls["seek"] == ("/tmp/test-mpv.sock", 300.0)


async def test_play_without_watch_state_starts_at_index_zero(tmp_path, monkeypatch):
    from src import player

    playlist = tmp_path / "Show.m3u"
    playlist.write_text("/x.mkv\n")
    s = _settings(
        mpv_runner="",
        state_file=tmp_path / "state" / "state.json",
        mpv_socket="/tmp/test-mpv.sock",
    )
    calls = {}

    class Proc:
        pass

    monkeypatch.setattr(
        player,
        "_kill_and_launch",
        lambda settings, cmd, env: calls.setdefault("cmd", cmd) and Proc(),
    )
    monkeypatch.setattr(
        player,
        "_spawn_seek_retry",
        lambda *args: calls.setdefault("seek", args),
    )
    await player.play_async(s, playlist)
    assert not any(arg.startswith("--playlist-start") for arg in calls["cmd"])
    assert not any(arg.startswith("--start") for arg in calls["cmd"])
    assert "seek" not in calls


async def test_play_file_resumes_from_watch_state(tmp_path, monkeypatch):
    from src import player, watch_state

    movie = tmp_path / "Movie.mkv"
    movie.write_bytes(b"x")
    s = _settings(
        mpv_runner="",
        state_file=tmp_path / "state" / "state.json",
    )
    watch_state.record_progress(
        watch_state.db_path(s.state_file), movie, 180.0, 1000.0
    )
    calls = {}
    monkeypatch.setattr(
        player,
        "_kill_and_launch",
        lambda settings, cmd, env: calls.setdefault("cmd", cmd),
    )
    await player.play_file_async(s, movie, "Movie")
    assert "--start=180" in calls["cmd"]


def test_fetch_command_shape(tmp_path):
    s = _settings(mpv_runner="")
    info = tmp_path / "info.json"
    cmd = build_fetch_command(s, info)
    # downloads from the saved info JSON (no re-extraction), streams to stdout
    assert "--load-info-json" in cmd and str(info) in cmd
    assert cmd[-2:] == ["-o", "-"]
    assert "-f" not in cmd  # single-stream: yt-dlp uses the probed format


def test_fetch_command_per_format(tmp_path):
    s = _settings(mpv_runner="")
    cmd = build_fetch_command(s, tmp_path / "i.json", format_id="303")
    assert cmd[cmd.index("-f") + 1] == "303"


def test_fetch_command_keeps_network_args(tmp_path):
    # URLs are minted for the probe's network path — fetchers must use it too
    s = _settings(mpv_runner="", ytdl_options="force-ipv4,extractor-args=x=y")
    cmd = build_fetch_command(s, tmp_path / "i.json")
    assert "--force-ipv4" in cmd
    assert "--extractor-args" not in cmd  # no extraction happens here


def test_file_command_shape():
    from src.player import build_file_command

    s = _settings(mpv_runner="")
    cmd = build_file_command(s, Path("/tmp/tg-mpv-files/movie.mkv"), "movie")
    assert cmd[1] == "/tmp/tg-mpv-files/movie.mkv"  # positional file, not --playlist
    assert "--force-media-title=movie" in cmd
    assert "--save-position-on-quit" in cmd
    assert "--input-ipc-server=/tmp/sock" in cmd


def test_parse_radio_results():
    from src.player import _parse_radio_results

    raw = [
        {
            "name": "A",
            "url_resolved": "https://a/x",
            "codec": "MP3",
            "bitrate": 192,
            "countrycode": "DE",
        },
        {"name": "no-url", "url_resolved": "", "url": ""},  # dropped
        {"name": "B", "url": "http://b/y", "codec": "AAC+", "bitrate": 48, "countrycode": "RU"},
        {"name": "C", "url": "http://c/z"},
    ]
    out = _parse_radio_results(raw, n=2)
    assert [s["name"] for s in out] == ["A", "B"]  # capped at n, no-url dropped
    assert out[0]["url"] == "https://a/x"
    assert out[1]["country"] == "RU"


def test_station_art_url():
    from src.player import _station_art_url

    assert _station_art_url("https://somafm.com/thetrip.pls") == (
        "https://api.somafm.com/logos/512/thetrip512.jpg"
    )
    assert _station_art_url("https://radiorecord.hostingradio.ru/techno96.aacp") is None


def test_radio_placeholder_asset_exists():
    from src.player import _RADIO_PLACEHOLDER

    assert _RADIO_PLACEHOLDER.is_file(), "bundled cover art missing from assets/"


def test_radio_command_cover():
    from src.player import build_radio_command

    s = _settings(mpv_runner="")
    cmd = build_radio_command(s, "https://x/r.pls", "R", cover=Path("/tmp/c.png"))
    assert "--cover-art-files=/tmp/c.png" in cmd
    assert not any("cover" in a for a in build_radio_command(s, "https://x/r.pls", "R"))


def test_direct_command_cover_and_audio_only():
    from src.player import _is_audio_only, build_direct_command

    assert _is_audio_only({"url": "https://a", "vcodec": "none"})
    # vcodec absent + acodec absent = unknown (HLS etc.) → not audio-only
    assert not _is_audio_only({"requested_formats": [{"url": "https://a"}]})
    # vcodec absent + acodec present = true audio-only (SoundCloud pattern)
    assert _is_audio_only({"url": "https://a", "acodec": "mp4a.40.2"})
    assert not _is_audio_only({"url": "https://v", "vcodec": "vp9"})
    s = _settings(mpv_runner="")
    cmd = build_direct_command(s, {"url": "https://a/t"}, "T", cover=Path("/tmp/c.png"))
    assert "--cover-art-files=/tmp/c.png" in cmd


def test_radio_command_shape(monkeypatch):
    from src.player import build_radio_command

    monkeypatch.setattr("src.player._proxy_reachable", lambda proxy: True)
    s = _settings(mpv_runner="", media_proxy="http://127.0.0.1:2080")
    cmd = build_radio_command(s, "https://somafm.com/thetrip.pls", "The Trip")
    assert cmd[1] == "https://somafm.com/thetrip.pls"
    assert "--force-media-title=The Trip" in cmd
    assert "--http-proxy=http://127.0.0.1:2080" in cmd
    # live streams: no resume/save-position flags
    assert not any("save-position" in a or a.startswith("--start") for a in cmd)


def test_needs_pipe_only_for_youtube():
    from src.player import needs_pipe

    # googlevideo URLs are IP-locked → pipe required
    assert needs_pipe({"extractor": "youtube", "url": "https://rr1.googlevideo.com/x"})
    assert needs_pipe({"requested_formats": [{"url": "https://rr3---sn.googlevideo.com/v"}]})
    # generic hosts play better from the direct URL (range requests → moov-at-end
    # progressive MP4s actually start; the pipe deadlocked on an 858 MB one)
    assert not needs_pipe({"extractor": "SomeSite", "url": "https://cdn.videohost.example/v.mp4"})
    assert not needs_pipe({"extractor": "soundcloud", "url": "https://cf-media.sndcdn.com/x"})


def test_direct_command_single_and_headers():
    from src.player import build_direct_command

    s = _settings(mpv_runner="")
    info = {
        "url": "https://cdn.example/v.mp4",
        "http_headers": {"User-Agent": "UA/1", "Referer": "https://site.example/"},
    }
    cmd = build_direct_command(s, info, "My Title", start=120.7)
    assert cmd[1] == "https://cdn.example/v.mp4"
    assert "--force-media-title=My Title" in cmd
    assert "--user-agent=UA/1" in cmd
    assert "--referrer=https://site.example/" in cmd
    assert "--start=120" in cmd
    assert "--save-position-on-quit" not in cmd  # resolved URLs expire


def test_direct_command_split_av():
    from src.player import build_direct_command

    s = _settings(mpv_runner="")
    info = {
        "requested_formats": [
            {"url": "https://v.example/v", "http_headers": {}},
            {"url": "https://a.example/a"},
        ]
    }
    cmd = build_direct_command(s, info, "T")
    assert cmd[1] == "https://v.example/v"
    assert "--audio-file=https://a.example/a" in cmd


def test_pipe_player_single_stream_stdin():
    s = _settings(mpv_runner="")
    cmd = build_pipe_player_command(s, "My Title")
    assert cmd[1] == "-"  # stdin
    assert "--force-media-title=My Title" in cmd
    assert "--cache=yes" in cmd
    assert "--input-ipc-server=/tmp/sock" in cmd
    assert not any(a.startswith("--audio-file") for a in cmd)


def test_subs_command_shape(tmp_path):
    from src.player import build_subs_command

    s = _settings(ytdl_sub_langs="en.*,ru.*", ytdl_options="force-ipv4")
    cmd = build_subs_command(s, tmp_path / "i.json")
    assert "--skip-download" in cmd and "--write-auto-subs" in cmd
    assert cmd[cmd.index("--sub-langs") + 1] == "en.*,ru.*"
    assert "--force-ipv4" in cmd  # same network path as the probe
    assert "--load-info-json" in cmd  # no re-extraction


def test_fetch_subtitles_skips_when_none_advertised(tmp_path):
    from src.player import fetch_subtitles

    s = _settings(ytdl_sub_langs="en.*")
    # no subtitles/automatic_captions in the info → no subprocess spawn
    assert fetch_subtitles(s, {"title": "x"}, tmp_path / "i.json") == []
    s_off = _settings(ytdl_sub_langs="")
    assert fetch_subtitles(s_off, {"subtitles": {"en": []}}, tmp_path / "i.json") == []


def test_pipe_player_never_carries_start():
    # mpv drops --start outright on a non-seekable pipe, so the argv must not
    # pretend: the resume happens over IPC (seek_when_buffered) instead.
    s = _settings(mpv_runner="")
    assert not any(a.startswith("--start") for a in build_pipe_player_command(s, "T"))
    assert not any(
        a.startswith("--start") for a in build_pipe_player_command(s, "T", video_fd=7, audio_fd=9)
    )


class _LiveProc:
    """Stand-in for Popen: poll() stays None until ``exits_after`` calls."""

    def __init__(self, exits_after: int | None = None):
        self.exits_after = exits_after
        self.calls = 0

    def poll(self):
        self.calls += 1
        if self.exits_after is not None and self.calls > self.exits_after:
            return 0
        return None


def _resume_client(monkeypatch, positions):
    """Patch src.player.MpvClient with a fake serving ``positions`` in order."""
    from src import player

    created = []

    class FakeClient:
        def __init__(self, path):
            self.path = path
            self.seeks = []
            created.append(self)

        def seek_absolute(self, seconds):
            self.seeks.append(seconds)

        def get_property(self, name):
            assert name == "time-pos"
            return positions.pop(0) if len(positions) > 1 else (positions[0] if positions else 0.0)

    monkeypatch.setattr(player, "MpvClient", FakeClient)
    return created


def test_seek_when_buffered_retries_until_the_cache_covers_the_target(monkeypatch):
    from src import player

    # cache is still short of the target twice, then the readahead lands
    created = _resume_client(monkeypatch, [0.0, 1.3, 11.6, 30.0])
    assert player.seek_when_buffered(_LiveProc(), "/tmp/sock", 11.5, timeout=5, poll=0.001)
    assert len(created[0].seeks) == 3
    assert created[0].path == "/tmp/sock"


def test_seek_when_buffered_gives_up_when_the_position_never_lands(monkeypatch):
    from src import player

    created = _resume_client(monkeypatch, [0.0])
    assert not player.seek_when_buffered(_LiveProc(), "/tmp/sock", 60.0, timeout=0.05, poll=0.001)
    assert created[0].seeks, "it should have kept trying until the deadline"


def test_seek_when_buffered_survives_a_socket_that_is_not_ready_yet(monkeypatch):
    from src import player
    from src.mpv_ipc import MpvNotRunning

    created = []

    class FlakyClient:
        def __init__(self, path):
            self.seeks = 0
            created.append(self)

        def seek_absolute(self, seconds):
            self.seeks += 1
            if self.seeks < 3:  # socket not listening yet
                raise MpvNotRunning("mpv is not running")

        def get_property(self, name):
            return 42.0

    monkeypatch.setattr(player, "MpvClient", FlakyClient)
    assert player.seek_when_buffered(_LiveProc(), "/tmp/sock", 42.0, timeout=5, poll=0.001)
    assert created[0].seeks == 3


def test_seek_when_buffered_stops_once_its_own_mpv_is_gone(monkeypatch):
    from src import player

    _resume_client(monkeypatch, [0.0])
    # the position never lands, but the process exits after one poll
    assert not player.seek_when_buffered(
        _LiveProc(exits_after=1), "/tmp/sock", 60.0, timeout=5, poll=0.001
    )


def test_spawn_seek_retry_only_runs_when_there_is_an_offset(monkeypatch):
    from types import SimpleNamespace

    from src import player

    spawned = []

    class FakeThread:
        def __init__(self, target=None, args=(), name=None, daemon=None):
            spawned.append((target, args, name, daemon))

        def start(self):
            pass

    monkeypatch.setattr(player, "threading", SimpleNamespace(Thread=FakeThread))
    live, dead = _LiveProc(), _LiveProc(exits_after=0)
    player._spawn_seek_retry(live, "/tmp/sock", None)
    player._spawn_seek_retry(live, "/tmp/sock", 0)
    player._spawn_seek_retry(dead, "/tmp/sock", 5)
    assert spawned == []
    player._spawn_seek_retry(live, "/tmp/sock", 5)
    target, args, name, daemon = spawned[0]
    assert target is player.seek_when_buffered
    assert args == (live, "/tmp/sock", 5.0)
    assert name == "mpv-resume" and daemon is True


def test_spawn_seek_retry_actually_runs_the_resume(monkeypatch):
    import threading as _threading

    from src import player

    done = _threading.Event()
    calls = []

    def fake_seek(proc, path, target):
        calls.append((path, target))
        done.set()
        return True

    monkeypatch.setattr(player, "seek_when_buffered", fake_seek)
    player._spawn_seek_retry(_LiveProc(), "/tmp/sock", 7.5)
    assert done.wait(2)
    assert calls == [("/tmp/sock", 7.5)]


def test_url_launches_carry_the_start_offset():
    from src import player

    s = _settings(mpv_runner="")
    assert "--start=42" in player._build_mpv_ytdl_command(s, "https://x/y", start=42.9)
    assert not any(
        a.startswith("--start") for a in player._build_mpv_ytdl_command(s, "https://x/y")
    )
    assert "--start=42" in player.build_resolved_command(
        s, "https://cdn/v.mp4", None, "T", start=42.9
    )
    assert not any(
        a.startswith("--start")
        for a in player.build_resolved_command(s, "https://cdn/v.mp4", None, "T")
    )


def test_launch_non_youtube_forwards_start(monkeypatch):
    from src import player

    seen = []
    monkeypatch.setattr(
        player,
        "_launch_mpv_ytdl",
        lambda settings, url, start=None: seen.append(start) or _LiveProc(),
    )
    monkeypatch.setattr(player, "_early_exit", lambda proc, secs: None)
    player._launch_non_youtube(_launch_settings(), "https://x/y", None, start=12.0)
    assert seen == [12.0]

    seen.clear()
    player._launch_non_youtube(_launch_settings(), "https://x/y", None)
    assert seen == [None]


def test_pipe_player_sub_files():
    s = _settings(mpv_runner="")
    cmd = build_pipe_player_command(s, "T", sub_files=[Path("/tmp/tg-mpv-sub.en.vtt")])
    assert "--sub-file=/tmp/tg-mpv-sub.en.vtt" in cmd


def test_pipe_player_split_streams_use_fds():
    # split A/V can't share one pipe (interleaved bytes = garbage): each
    # stream gets its own fd and mpv muxes them itself.
    s = _settings(mpv_runner="")
    cmd = build_pipe_player_command(s, "T", video_fd=7, audio_fd=9)
    assert cmd[1] == "fd://7"
    assert "--audio-file=fd://9" in cmd


def test_ytdl_cli_args_translation():
    s = _settings(ytdl_options="format-sort=res:1080,no-check-certificates")
    assert _ytdl_cli_args(s, "https://youtu.be/x") == [
        "--format-sort",
        "res:1080",
        "--no-check-certificates",
    ]


def test_ytdl_cli_args_value_with_equals_and_semicolons():
    # the lean-YouTube extractor-args value embeds '=' and ';' — only the
    # FIRST '=' splits key from value
    s = _settings(
        ytdl_options="extractor-args=youtube:player_client=android_vr;player_skip=webpage"
    )
    assert _ytdl_cli_args(s, "https://youtu.be/x") == [
        "--extractor-args",
        "youtube:player_client=android_vr;player_skip=webpage",
    ]


def test_ytdl_cli_args_network_keys_youtube_only():
    # Some CDNs embed the requester's IP in minted URLs and reject mpv's
    # fetch when the probe ran over a different egress — so the force-ipv4
    # proxy pin must not leak beyond YouTube.
    s = _settings(ytdl_options="force-ipv4,format-sort=res:1080")
    assert _ytdl_cli_args(s, "https://youtu.be/x") == [
        "--force-ipv4",
        "--format-sort",
        "res:1080",
    ]
    assert _ytdl_cli_args(s, "https://www.videohost.example/video-x/y/") == [
        "--format-sort",
        "res:1080",
    ]


def test_media_proxy_non_youtube_only(monkeypatch):
    from src.player import _proxy_cache

    _proxy_cache.clear()
    monkeypatch.setattr("src.player._proxy_reachable", lambda proxy: True)
    s = _settings(media_proxy="http://127.0.0.1:2080", ytdl_options="force-ipv4")
    # generic site: proxy in, network pin out
    args = _ytdl_cli_args(s, "https://www.videohost.example/v/x")
    assert args == ["--proxy", "http://127.0.0.1:2080"]
    # YouTube keeps its own working path — no proxy
    assert _ytdl_cli_args(s, "https://youtu.be/x") == ["--force-ipv4"]


def test_media_proxy_skipped_when_unreachable(monkeypatch):
    monkeypatch.setattr("src.player._proxy_reachable", lambda proxy: False)
    s = _settings(media_proxy="http://127.0.0.1:2080")
    args = _ytdl_cli_args(s, "https://www.videohost.example/v/x")
    assert args == []


def test_direct_command_uses_media_proxy(monkeypatch):
    from src.player import build_direct_command

    monkeypatch.setattr("src.player._proxy_reachable", lambda proxy: True)
    s = _settings(mpv_runner="", media_proxy="http://127.0.0.1:2080")
    cmd = build_direct_command(s, {"url": "https://cdn.example/v.mp4"}, "T")
    assert "--http-proxy=http://127.0.0.1:2080" in cmd
    # without the setting the flag is absent
    s2 = _settings(mpv_runner="")
    assert not any("http-proxy" in a for a in build_direct_command(s2, {"url": "https://c/v"}, "T"))


def test_ytdl_cli_args_cookies_gated_only():
    s = _settings(ytdl_cookies_browser="firefox")
    assert _ytdl_cli_args(s, "https://www.instagram.com/reel/x") == [
        "--cookies-from-browser",
        "firefox",
    ]
    assert _ytdl_cli_args(s, "https://youtu.be/x") == []


def _probe_attempts(monkeypatch, settings, fail_first_with, second=({"title": "ok"}, "")):
    import src.player as player

    attempts = []

    def fake_probe(settings_, url, extra_args, timeout):
        attempts.append(extra_args)
        if len(attempts) == 1:
            return None, fail_first_with
        return second

    monkeypatch.setattr(player, "_run_probe", fake_probe)
    return attempts


@pytest.mark.parametrize(
    "error",
    [
        "ERROR: Sign in to confirm you're not a bot.",
        "ERROR: Requested format is not available. Use --list-formats …",
        "site did not respond within 120s (rate-limited?)",
    ],
)
def test_probe_escalates_on_degraded_client(monkeypatch, error):
    # YouTube cycles failure modes on flagged IPs — every non-terminal
    # failure of the lean fast path must trigger the stock+cookies retry.
    import src.player as player

    s = _settings(ytdl_cookies_browser="firefox", ytdl_options="extractor-args=x")
    attempts = _probe_attempts(monkeypatch, s, error)
    info, _ = player.probe_url(s, "https://youtu.be/x")
    assert info == {"title": "ok"}
    assert "--extractor-args" in attempts[0]  # fast path first…
    assert "--cookies-from-browser" not in attempts[0]
    assert attempts[1] == ["--cookies-from-browser", "firefox"]  # …stock args + cookies


def test_probe_reports_escalation_progress(monkeypatch):
    import src.player as player

    s = _settings(ytdl_cookies_browser="firefox", ytdl_options="extractor-args=x")
    _probe_attempts(monkeypatch, s, "ERROR: Sign in to confirm you're not a bot.")
    stages = []
    player.probe_url(s, "https://youtu.be/x", progress=stages.append)
    assert stages == ["escalating"]  # the slow rung announces itself


def test_probe_escalation_keeps_network_args(monkeypatch):
    # falling back from the lean client must NOT fall back to a dead address
    # family — force-ipv4/proxy flags carry over into the retry.
    import src.player as player

    s = _settings(
        ytdl_cookies_browser="firefox",
        ytdl_options="force-ipv4,extractor-args=youtube:player_client=android_vr",
    )
    attempts = _probe_attempts(monkeypatch, s, "ERROR: Requested format is not available")
    player.probe_url(s, "https://youtu.be/x")
    assert attempts[1] == ["--force-ipv4", "--cookies-from-browser", "firefox"]
    assert "--extractor-args" not in attempts[1]  # client pinning is dropped


def test_probe_playlist_url_sentinel(monkeypatch):
    # -j emits one JSON line per entry for listing URLs → sentinel, no escalation
    import src.player as player

    def fake_run(cmd, **kw):
        class R:
            returncode = 0
            stderr = ""
            stdout = '{"id": "a"}\n{"id": "b"}\n'

        return R()

    monkeypatch.setattr(player.subprocess, "run", fake_run)
    monkeypatch.setattr(player, "_ytdlp_bin", lambda: "/v/yt-dlp")
    s = _settings(ytdl_cookies_browser="firefox")
    with pytest.raises(player.UrlPlaybackError, match=player.PLAYLIST_URL):
        player.probe_url(s, "https://youtube.com/playlist?list=X")


def test_listing_command_shape():
    from src.player import build_listing_command

    s = _settings(ytdl_options="force-ipv4")
    cmd = build_listing_command(s, "https://youtube.com/playlist?list=X", limit=8)
    assert "--flat-playlist" in cmd and "-J" in cmd
    assert cmd[cmd.index("--playlist-items") + 1] == "1:8"
    assert "--force-ipv4" in cmd
    assert cmd[-1] == "https://youtube.com/playlist?list=X"


def test_probe_fails_fast_on_terminal_errors(monkeypatch):
    import src.player as player

    s = _settings(ytdl_cookies_browser="firefox")
    attempts = _probe_attempts(monkeypatch, s, "ERROR: Video unavailable")
    with pytest.raises(player.UrlPlaybackError, match="unavailable"):
        player.probe_url(s, "https://youtu.be/x")
    assert len(attempts) == 1  # no slow retry for an error no retry can fix


def test_update_ytdlp_reports_versions(monkeypatch):
    import src.player as player

    versions = iter(["2026.05.25", "2026.06.05"])  # before, after

    def fake_run(cmd, **kw):
        class R:
            returncode = 0
            stderr = ""
            stdout = next(versions) + "\n" if "--version" in cmd else ""

        return R()

    monkeypatch.setattr(player.subprocess, "run", fake_run)
    monkeypatch.setattr(player, "_ytdlp_bin", lambda: "/v/yt-dlp")
    monkeypatch.setattr(player.Path, "exists", lambda self: True)
    assert player.update_ytdlp() == "✅ yt-dlp updated: 2026.05.25 → 2026.06.05"


def test_update_ytdlp_pip_failure(monkeypatch):
    import src.player as player

    def fake_run(cmd, **kw):
        class R:
            returncode = 0 if "--version" in cmd else 1
            stderr = "resolution impossible"
            stdout = "2026.05.25\n"

        return R()

    monkeypatch.setattr(player.subprocess, "run", fake_run)
    monkeypatch.setattr(player, "_ytdlp_bin", lambda: "/v/yt-dlp")
    monkeypatch.setattr(player.Path, "exists", lambda self: True)
    assert player.update_ytdlp().startswith("❌ pip failed: resolution impossible")


def test_stop_current_dead_socket_no_pkill(tmp_path):
    # No mpv at the socket and stray-killing off → must be a quiet no-op.
    s = _settings(mpv_socket=str(tmp_path / "no.sock"), kill_stray_mpv=False)
    _stop_current(s)  # must not raise


# ── pre/post-play hooks ──────────────────────────────────────────────


def test_hook_env_exposes_playlist_info():
    s = _settings(display=":7")
    env = _hook_env(s, "/media/shows/playlists/deadwood.m3u", "deadwood")
    assert env["PLAYLIST"] == "/media/shows/playlists/deadwood.m3u"
    assert env["PLAYLIST_NAME"] == "deadwood"
    assert env["MPV_SOCKET"] == "/tmp/sock"
    assert env["DISPLAY"] == ":7"


def test_run_hook_executes_with_env(tmp_path):
    out = tmp_path / "out"
    env = _hook_env(_settings(), "/x/futurama.m3u", "futurama")
    _run_hook("pre-play", f'echo "$PLAYLIST_NAME" > {out}', env)
    assert out.read_text().strip() == "futurama"


def test_run_hook_empty_is_noop():
    _run_hook("pre-play", "", {})  # must not raise


def test_run_hook_failure_never_raises(caplog):
    env = _hook_env(_settings(), "/x.m3u", "x")
    _run_hook("pre-play", "exit 3", env)  # non-zero exit
    _run_hook("pre-play", "/nonexistent-cmd-xyz", env)  # command not found
    assert any("hook" in r.message for r in caplog.records)


def test_build_resolved_command_carries_referer_and_headers(tmp_path):
    from src import player
    from src.config import Settings

    s = Settings(bot_token="t", mpv_socket=str(tmp_path / "sock"), mpv_runner="")
    cmd = player.build_resolved_command(
        s, "https://cdn/x.m3u8", "https://embed/", "Page",
        {"User-Agent": "UA", "Origin": "https://embed"},
    )
    assert "https://cdn/x.m3u8" in cmd
    assert "--referrer=https://embed/" in cmd
    assert "--user-agent=UA" in cmd
    assert "--http-header-fields=Origin: https://embed" in cmd
    assert not any("protocol_whitelist" in a for a in cmd)

    local = player.build_resolved_command(s, "file:///tmp/a.m3u8", None, "Page")
    assert any("protocol_whitelist" in a for a in local)
    assert not any(a.startswith("--referrer") for a in local)


class _FakeProc:
    """Stand-in for Popen: ``rc`` is what wait() reports, None = still running."""

    def __init__(self, rc):
        self.rc = rc

    def wait(self, timeout=None):
        import subprocess

        if self.rc is None:
            raise subprocess.TimeoutExpired("mpv", timeout)
        return self.rc


def test_early_exit_only_reports_nonzero_exits():
    from src import player

    assert player._early_exit(_FakeProc(None), 0.01) is None  # still running
    assert player._early_exit(_FakeProc(0), 0.01) is None  # played to the end
    assert player._early_exit(_FakeProc(2), 0.01) == 2  # failed to load


def _stub_launches(monkeypatch, *, plugin=False, hook_rc=None, resolved_rc=None):
    from src import player, plugins

    calls = []
    if plugin:
        monkeypatch.setattr(plugins, "load_plugins", lambda d: [object()])
        monkeypatch.setattr(
            plugins, "resolve_with_plugins",
            lambda url, loaded: plugins.ResolveResult("https://cdn/x.m3u8", "https://ref/"),
        )
    monkeypatch.setattr(
        player, "_launch_resolved",
        lambda *a, **k: calls.append("resolved") or _FakeProc(resolved_rc),
    )
    monkeypatch.setattr(
        player, "_launch_mpv_ytdl", lambda *a, **k: calls.append("hook") or _FakeProc(hook_rc)
    )
    return calls


def _launch_settings(**kw):
    from src.config import Settings

    return Settings(bot_token="t", plugin_dir="/plugins" if kw.pop("plugin", False) else "", **kw)


def test_plugin_stream_that_fails_to_load_is_reported(monkeypatch):
    import pytest

    from src import player

    _stub_launches(monkeypatch, plugin=True, resolved_rc=2)
    monkeypatch.setattr(player, "_mpv_log_hint", lambda *a: "HTTP error 403 Forbidden")
    with pytest.raises(player.UrlPlaybackError, match="403 Forbidden"):
        player._launch_non_youtube(_launch_settings(plugin=True), "https://site/p", None)


def test_plugin_stream_that_plays_is_not_reported(monkeypatch):
    from src import player

    calls = _stub_launches(monkeypatch, plugin=True, resolved_rc=None)
    player._launch_non_youtube(_launch_settings(plugin=True), "https://site/p", None)
    assert calls == ["resolved"]  # no fallthrough to the ytdl hook


def test_hook_failure_without_browser_fallback_is_reported(monkeypatch):
    import pytest

    from src import player

    _stub_launches(monkeypatch, hook_rc=2)
    monkeypatch.setattr(player, "_mpv_log_hint", lambda *a: "")
    with pytest.raises(player.UrlPlaybackError, match="exit code 2"):
        player._launch_non_youtube(_launch_settings(enable_browser_fallback=False), "https://x/y", None)


def test_hook_failure_falls_back_to_browser_then_checks_it_too(monkeypatch):
    import pytest

    from src import browser, player

    calls = _stub_launches(monkeypatch, hook_rc=2, resolved_rc=1)
    monkeypatch.setattr(player, "_mpv_log_hint", lambda *a: "")
    monkeypatch.setattr(browser, "resolve_media_url", lambda u, t: ("https://cdn/v.m3u8", "https://r/"))
    with pytest.raises(player.UrlPlaybackError, match="sniffed stream"):
        player._launch_non_youtube(_launch_settings(), "https://x/y", None)
    assert calls == ["hook", "resolved"]

    # and when the sniffed stream plays, no error
    calls.clear()
    _stub_launches(monkeypatch, hook_rc=2, resolved_rc=None)
    player._launch_non_youtube(_launch_settings(), "https://x/y", None)


def test_mpv_log_hint_skips_progress_and_exit_lines(tmp_path, monkeypatch):
    from src import player

    monkeypatch.setattr(player.tempfile, "gettempdir", lambda: str(tmp_path))
    (tmp_path / "tg-mpv-bot-mpv.log").write_text(
        "Failed to open https://x/y.\nAV: 00:00:01 / 00:10:00 (0%)\nExiting... (Errors when loading file)\n"
    )
    assert player._mpv_log_hint() == "Failed to open https://x/y."
    assert player._mpv_log_hint("missing.log") == ""
