"""Watch-state SQLite storage, resume/next-up selection and Continue rows."""

from pathlib import Path

from src import watch_state


def _db(tmp_path: Path) -> Path:
    return watch_state.db_path(tmp_path / "state" / "state.json")


def _episode(tmp_path: Path, name: str) -> Path:
    path = tmp_path / f"{name}.mkv"
    path.write_bytes(b"x")
    return path


def _playlist(tmp_path: Path, name: str, entries: list[Path | str]) -> Path:
    path = tmp_path / f"{name}.m3u"
    path.write_text("\n".join(str(entry) for entry in entries) + "\n")
    return path


def test_db_path_sits_next_to_state_file(tmp_path):
    assert watch_state.db_path(tmp_path / "data" / "state.json") == (
        tmp_path / "data" / "watch_state.db"
    )


def test_progress_roundtrip_and_resume_target(tmp_path):
    db = _db(tmp_path)
    episode = _episode(tmp_path, "Show S01E01")
    show = _playlist(tmp_path, "Show", [episode])

    watch_state.record_progress(db, episode, 120.9, 1000.0, show)

    entry = watch_state.get_entry(db, episode)
    assert entry is not None
    assert entry.media_path == str(episode.resolve())
    assert entry.playlist_path == str(show.resolve())
    assert entry.position == 120.9
    assert entry.duration == 1000.0
    assert entry.watched is False
    assert watch_state.watched_status(db, episode) is False
    assert watch_state.resume_for_media(db, episode) == 120.9

    target = watch_state.resume_target(db, show)
    assert target is not None
    assert target.index == 0
    assert target.media_path == str(episode.resolve())
    assert target.position == 120.9


def test_non_local_and_url_media_are_ignored(tmp_path):
    db = _db(tmp_path)
    for url in (
        "https://www.youtube.com/watch?v=x",
        "rtsp://camera/live",
        "rtmp://server/app",
        "ftp://host/file.mkv",
    ):
        watch_state.record_progress(db, url, 200.0, 1000.0)
        assert watch_state.get_entry(db, url) is None
        assert watch_state.watched_status(db, url) is None
        assert watch_state.toggle_watched(db, url) is None
        assert watch_state.mark_watched(db, url) is None
    assert watch_state.continue_watching(db) == []


def test_progress_below_resume_threshold_is_not_continue(tmp_path):
    db = _db(tmp_path)
    movie = _episode(tmp_path, "Movie")
    watch_state.record_progress(db, movie, 10.0, 1000.0)
    assert watch_state.continue_watching(db) == []
    assert watch_state.resume_for_media(db, movie) == 0.0


def test_progress_near_end_marks_watched_and_resets_position(tmp_path):
    db = _db(tmp_path)
    movie = _episode(tmp_path, "Movie")
    watch_state.record_progress(db, movie, 950.0, 1000.0)
    entry = watch_state.get_entry(db, movie)
    assert entry is not None
    assert entry.watched is True
    assert entry.position == 0.0
    assert watch_state.resume_for_media(db, movie) == 0.0
    assert watch_state.continue_watching(db) == []


def test_watched_survives_later_progress_checkpoints(tmp_path):
    db = _db(tmp_path)
    movie = _episode(tmp_path, "Movie")
    watch_state.record_progress(db, movie, 300.0, 1000.0)
    assert watch_state.toggle_watched(db, movie) is True
    watch_state.record_progress(db, movie, 310.0, 1000.0)
    entry = watch_state.get_entry(db, movie)
    assert entry.watched is True
    assert entry.position == 0.0
    assert watch_state.continue_watching(db) == []

    auto = _episode(tmp_path, "Auto")
    watch_state.record_progress(db, auto, 950.0, 1000.0)
    assert watch_state.get_entry(db, auto).watched is True
    watch_state.record_progress(db, auto, 100.0, 1000.0)
    assert watch_state.get_entry(db, auto).watched is True


def test_toggle_and_explicit_watched_state(tmp_path):
    db = _db(tmp_path)
    movie = _episode(tmp_path, "Movie")
    watch_state.record_progress(db, movie, 300.0, 1000.0)
    assert watch_state.toggle_watched(db, movie) is True
    assert watch_state.get_entry(db, movie).watched is True
    assert watch_state.get_entry(db, movie).position == 0.0
    assert watch_state.toggle_watched(db, movie) is False
    assert watch_state.get_entry(db, movie).watched is False

    assert watch_state.mark_watched(db, movie) is True
    entry = watch_state.get_entry(db, movie)
    assert entry.watched is True and entry.position == 0.0
    assert watch_state.mark_unwatched(db, movie) is False
    entry = watch_state.get_entry(db, movie)
    assert entry.watched is False and entry.position == 0.0


def test_next_up_starts_after_most_recently_watched_entry(tmp_path):
    db = _db(tmp_path)
    episodes = [_episode(tmp_path, f"Show S01E0{i}") for i in (1, 2, 3)]
    show = _playlist(tmp_path, "Show", episodes)

    assert watch_state.resume_target(db, show) is None
    watch_state.mark_watched(db, episodes[0], show)
    target = watch_state.resume_target(db, show)
    assert target is not None
    assert target.index == 1
    assert target.media_path == str(episodes[1].resolve())
    assert target.position == 0.0

    watch_state.record_progress(db, episodes[1], 200.0, 1000.0, show)
    target = watch_state.resume_target(db, show)
    assert target is not None and target.index == 1 and target.position == 200.0

    watch_state.mark_watched(db, episodes[1], show)
    target = watch_state.resume_target(db, show)
    assert target is not None and target.index == 2 and target.position == 0.0

    watch_state.mark_watched(db, episodes[2], show)
    assert watch_state.resume_target(db, show) is None


def test_deleted_in_progress_episode_does_not_block_next_up(tmp_path):
    db = _db(tmp_path)
    episodes = [_episode(tmp_path, f"Show S01E0{i}") for i in (1, 2, 3)]
    show = _playlist(tmp_path, "Show", episodes)
    watch_state.mark_watched(db, episodes[0], show)
    watch_state.record_progress(db, episodes[1], 200.0, 1000.0, show)
    episodes[1].unlink()

    target = watch_state.resume_target(db, show)
    assert target is not None
    assert target.index == 2
    assert target.media_path == str(episodes[2].resolve())
    entries = watch_state.continue_watching(db)
    assert len(entries) == 1
    assert entries[0].kind == "next"
    assert entries[0].media_path == str(episodes[2].resolve())


def test_continue_watching_builds_continue_and_next_up_rows(tmp_path, monkeypatch):
    db = _db(tmp_path)
    movie = _episode(tmp_path, "Some Movie")
    movie_pl = _playlist(tmp_path, "Some Movie (2020)", [movie])
    show_episodes = [
        _episode(tmp_path, "Deadwood S01E01"),
        _episode(tmp_path, "Deadwood S01E02"),
    ]
    show = _playlist(tmp_path, "Deadwood", show_episodes)

    ticks = iter([100, 101, 102, 103])
    monkeypatch.setattr(watch_state.time, "time", lambda: next(ticks))
    watch_state.record_progress(db, movie, 300.0, 1000.0, movie_pl)
    watch_state.mark_watched(db, show_episodes[0], show)

    entries = watch_state.continue_watching(db)
    assert [entry.kind for entry in entries] == ["next", "continue"]
    next_entry, continue_entry = entries
    assert next_entry.target == str(show.resolve())
    assert next_entry.media_path == str(show_episodes[1].resolve())
    assert next_entry.title == "Deadwood"
    assert next_entry.episode == "Deadwood S01E02"
    assert next_entry.display == "⏭ Next up: Deadwood — Deadwood S01E02"
    assert next_entry.token == watch_state.token_for(next_entry.target)

    assert continue_entry.target == str(movie_pl.resolve())
    assert continue_entry.media_path == str(movie.resolve())
    assert continue_entry.title == "Some Movie (2020)"
    assert continue_entry.episode == ""
    assert continue_entry.display == "▶ Continue: Some Movie (2020)"
    assert continue_entry.position == 300.0

    limited = watch_state.continue_watching(db, limit=1)
    assert len(limited) == 1 and limited[0].kind == "next"


def test_continue_watching_direct_file_and_missing_entries(tmp_path):
    db = _db(tmp_path)
    direct = _episode(tmp_path, "downloaded_video")
    watch_state.record_progress(db, direct, 120.0, 600.0)
    entries = watch_state.continue_watching(db)
    assert len(entries) == 1
    assert entries[0].target == str(direct.resolve())
    assert entries[0].media_path == str(direct.resolve())
    assert entries[0].kind == "continue"
    assert entries[0].title == "Downloaded Video"

    watch_state.record_progress(db, direct, 600.0, 600.0)
    assert watch_state.continue_watching(db) == []

    missing = _playlist(tmp_path, "Gone", [direct])
    missing_episode = tmp_path / "missing.mkv"
    watch_state.record_progress(db, missing_episode, 200.0, 1000.0, missing)
    assert watch_state.continue_watching(db) == []


def test_playlist_relative_and_file_uri_entries(tmp_path):
    db = _db(tmp_path)
    subdir = tmp_path / "playlists"
    subdir.mkdir()
    media = subdir / "Episode One.mkv"
    media.write_bytes(b"x")
    playlist = subdir / "Series.m3u"
    playlist.write_text("Episode One.mkv\n")

    watch_state.record_progress(
        db, media.as_uri(), 90.0, 1000.0, playlist.as_uri()
    )
    entry = watch_state.get_entry(db, media)
    assert entry is not None
    assert entry.media_path == str(media.resolve())
    assert entry.playlist_path == str(playlist.resolve())
    target = watch_state.resume_target(db, playlist)
    assert target is not None
    assert target.index == 0 and target.position == 90.0


def test_corrupt_db_is_fail_safe(tmp_path):
    db = _db(tmp_path)
    db.parent.mkdir(parents=True)
    db.write_bytes(b"not a sqlite database")
    movie = _episode(tmp_path, "Movie")
    watch_state.record_progress(db, movie, 200.0, 1000.0)
    assert watch_state.get_entry(db, movie) is None
    assert watch_state.watched_status(db, movie) is False
    assert watch_state.continue_watching(db) == []
    assert watch_state.resume_target(db, _playlist(tmp_path, "X", [movie])) is None
    assert watch_state.toggle_watched(db, movie) is None


def test_invalid_positions_and_durations_are_tolerated(tmp_path):
    db = _db(tmp_path)
    movie = _episode(tmp_path, "Movie")
    watch_state.record_progress(db, movie, "bad", 1000.0)
    assert watch_state.get_entry(db, movie) is None
    watch_state.record_progress(db, movie, -5.0, -10.0)
    entry = watch_state.get_entry(db, movie)
    assert entry is not None
    assert entry.position == 0.0
    assert entry.duration is None
    watch_state.record_progress(db, movie, 50.0, True)
    assert watch_state.get_entry(db, movie).duration is None
