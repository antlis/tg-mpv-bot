"""Tests for OpenSubtitles subtitle lookup, download caching and query parsing."""

import gzip
from pathlib import Path

import pytest

from src import subtitles
from src.config import Settings
from src.metadata import MediaMeta


@pytest.fixture(autouse=True)
def _clear_tokens():
    subtitles._TOKEN_CACHE.clear()
    yield
    subtitles._TOKEN_CACHE.clear()


def _settings(tmp_path, **kw):
    base = dict(
        bot_token="t",
        state_file=tmp_path / "state" / "state.json",
        opensubtitles_api_key="key",
        opensubtitles_username="user",
        opensubtitles_password="pass",
    )
    base.update(kw)
    return Settings(**base)


# ── query parsing ───────────────────────────────────────────────────


def test_build_query_movie_from_filename():
    query = subtitles.build_query(Path("/media/Inception.2010.1080p.BluRay.x265.mkv"))
    assert query == subtitles.SubtitleQuery("Inception", 2010, None, None)
    assert not query.is_episode


@pytest.mark.parametrize(
    "name, title, season, episode",
    [
        ("Deadwood.S01E04.1080p.WEB.x265.mkv", "Deadwood", 1, 4),
        ("Show.Name.Season.2.Episode.10.720p.mkv", "Show Name", 2, 10),
        ("Show 3x05.mp4", "Show", 3, 5),
    ],
)
def test_build_query_episode_from_filename(name, title, season, episode):
    query = subtitles.build_query(Path("/tv") / name)
    assert query.title == title
    assert (query.season, query.episode) == (season, episode)
    assert query.is_episode


def test_build_query_prefers_tmdb_metadata():
    meta = MediaMeta(
        kind="tv", title="Deadwood", year=2004, overview="", poster_url="", season=1
    )
    query = subtitles.build_query(Path("/tv/Deadwood.S01E04.mkv"), meta)
    assert query == subtitles.SubtitleQuery("Deadwood", 2004, 1, 4)
    # The per-file season marker wins over the playlist's season number.
    query = subtitles.build_query(Path("/tv/Deadwood.S02E03.mkv"), meta)
    assert query == subtitles.SubtitleQuery("Deadwood", 2004, 2, 3)

    # A movie playlist never becomes an episode search, even with an odd filename.
    movie = MediaMeta(kind="movie", title="Inception", year=2010, overview="", poster_url="")
    query = subtitles.build_query(Path("/movie/Inception.S01E02.mkv"), movie)
    assert query == subtitles.SubtitleQuery("Inception", 2010, None, None)
    assert not query.is_episode


def test_build_query_episode_only_marker_uses_metadata_season():
    meta = MediaMeta(kind="tv", title="Show", year=None, overview="", poster_url="", season=2)
    query = subtitles.build_query(Path("/tv/Show.E03.720p.mkv"), meta)
    assert query == subtitles.SubtitleQuery("Show", None, 2, 3)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("en", "en"),
        ("PT_BR", "pt-br"),
        (" eng ", "eng"),
        ("ru", "ru"),
        ("english", None),
        ("e", None),
        ("en/us", None),
        ("en;rm", None),
        ("", None),
    ],
)
def test_normalize_language(raw, expected):
    assert subtitles.normalize_language(raw) == expected


def test_local_media_path():
    assert subtitles.local_media_path("/media/x.mkv") == Path("/media/x.mkv")
    assert subtitles.local_media_path("file:///media/My%20Movie.mkv") == Path("/media/My Movie.mkv")
    assert subtitles.local_media_path("https://example.com/x.mkv") is None
    assert subtitles.local_media_path("ytdl://video") is None
    assert subtitles.local_media_path("") is None
    assert subtitles.local_media_path(None) is None


def test_search_params_movie_and_episode():
    movie = subtitles.SubtitleQuery("Inception", year=2010)
    assert subtitles.search_params(movie, "en") == {
        "query": "Inception",
        "languages": "en",
        "type": "movie",
        "year": "2010",
    }
    movie_no_year = subtitles.SubtitleQuery("Inception")
    assert subtitles.search_params(movie_no_year, "en") == {
        "query": "Inception",
        "languages": "en",
        "type": "movie",
    }
    episode = subtitles.SubtitleQuery("Deadwood", year=2004, season=1, episode=4)
    assert subtitles.search_params(episode, "pt-br") == {
        "query": "Deadwood",
        "languages": "pt-br",
        "type": "episode",
        "season_number": "1",
        "episode_number": "4",
    }


# ── result parsing and selection ────────────────────────────────────


def test_parse_results_and_pick_best():
    payload = {
        "data": [
            {
                "attributes": {
                    "language": "en",
                    "release": "AI Auto",
                    "download_count": 9999,
                    "machine_translated": True,
                    "files": [{"file_id": 1}],
                }
            },
            {
                "attributes": {
                    "language": "en",
                    "release": "Good Release",
                    "download_count": 100,
                    "files": [{"file_id": 2}],
                }
            },
            {
                "attributes": {
                    "language": "en",
                    "release": "Tie Release",
                    "download_count": 100,
                    "ai_translated": True,
                    "files": [{"file_id": 3}],
                }
            },
            {
                "attributes": {
                    "language": "fr",
                    "release": "FR Release",
                    "download_count": 500,
                    "files": [{"file_id": "4"}],
                }
            },
            {"attributes": {"language": "en", "files": []}},
            {"attributes": {"language": "en", "files": [{"file_id": True}]}},
            "bad",
        ]
    }
    results = subtitles.parse_results(payload)
    assert [(r.file_id, r.language, r.machine_translated) for r in results] == [
        (1, "en", True),
        (2, "en", False),
        (3, "en", True),
        (4, "fr", False),
    ]
    assert subtitles.pick_best(results, "en").file_id == 2
    assert subtitles.pick_best(results, "fr").file_id == 4
    assert subtitles.pick_best(results, "de") is None
    assert subtitles.parse_results(None) == []
    assert subtitles.parse_results({"data": "bad"}) == []


def test_pick_best_tie_breaks_by_file_id():
    results = [
        subtitles.SubtitleResult(9, "en", "b", 50, False),
        subtitles.SubtitleResult(4, "en", "a", 50, False),
    ]
    assert subtitles.pick_best(results, "en").file_id == 4


# ── downloaded file handling ────────────────────────────────────────


def test_prepare_subtitle_plain_and_gzip(monkeypatch):
    data, ext = subtitles.prepare_subtitle(b"1\nsubtitle", "movie.en.srt")
    assert (data, ext) == (b"1\nsubtitle", ".srt")

    compressed = gzip.compress(b"1\ngzipped")
    data, ext = subtitles.prepare_subtitle(compressed, "movie.en.srt.gz")
    assert (data, ext) == (b"1\ngzipped", ".srt")

    _, ext = subtitles.prepare_subtitle(b"x", "movie.ASS")
    assert ext == ".ass"
    _, ext = subtitles.prepare_subtitle(b"x", "movie.exe")
    assert ext == ".srt"

    monkeypatch.setattr(subtitles, "MAX_SUBTITLE_BYTES", 8)
    with pytest.raises(subtitles.SubtitleError, match="too large"):
        subtitles.prepare_subtitle(b"x" * 9, "x.srt")
    with pytest.raises(subtitles.SubtitleError, match="too large"):
        subtitles.prepare_subtitle(gzip.compress(b"x" * 9), "x.srt.gz")
    with pytest.raises(subtitles.SubtitleError, match="empty"):
        subtitles.prepare_subtitle(b"", "x.srt")
    with pytest.raises(subtitles.SubtitleError, match="corrupt"):
        subtitles.prepare_subtitle(b"\x1f\x8bnot-a-gzip-stream", "x.srt.gz")


# ── HTTP login/download behaviour (mocked) ──────────────────────────


async def test_login_caches_token(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    calls = []

    async def fake_api(method, path, settings, *, params=None, payload=None, token=None):
        calls.append((method, path, payload))
        return 200, {"token": "jwt"}

    monkeypatch.setattr(subtitles, "_api_json", fake_api)
    assert await subtitles._login(settings) == "jwt"
    assert await subtitles._login(settings) == "jwt"
    assert len(calls) == 1
    assert calls[0][2] == {"username": "user", "password": "pass"}


async def test_download_reauthenticates_once_on_401(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    subtitles._TOKEN_CACHE[(settings.opensubtitles_api_key, settings.opensubtitles_username)] = "stale"
    calls = []

    async def fake_api(method, path, settings, *, params=None, payload=None, token=None):
        calls.append((path, token))
        if path == "/login":
            return 200, {"token": "fresh"}
        if token == "stale":
            return 401, {}
        return 200, {"link": "https://dl.opensubtitles.org/sub.srt", "file_name": "sub.srt"}

    async def fake_bytes(url):
        assert url == "https://dl.opensubtitles.org/sub.srt"
        return b"subtitle bytes"

    monkeypatch.setattr(subtitles, "_api_json", fake_api)
    monkeypatch.setattr(subtitles, "_get_bytes", fake_bytes)
    data, name = await subtitles._download_remote(settings, 42)
    assert (data, name) == (b"subtitle bytes", "sub.srt")
    assert calls == [("/download", "stale"), ("/login", None), ("/download", "fresh")]
    assert subtitles._TOKEN_CACHE[(settings.opensubtitles_api_key, settings.opensubtitles_username)] == "fresh"


async def test_login_failure_is_user_facing(tmp_path, monkeypatch):
    settings = _settings(tmp_path)

    async def fake_api(*args, **kwargs):
        return 401, {}

    monkeypatch.setattr(subtitles, "_api_json", fake_api)
    with pytest.raises(subtitles.SubtitleError, match="login failed"):
        await subtitles._login(settings)


@pytest.mark.parametrize(
    "status, fragment",
    [(401, "API key"), (429, "rate limit"), (500, "search failed")],
)
async def test_search_subtitles_http_errors(tmp_path, monkeypatch, status, fragment):
    async def fake_api(*args, **kwargs):
        return status, {}

    monkeypatch.setattr(subtitles, "_api_json", fake_api)
    with pytest.raises(subtitles.SubtitleError, match=fragment):
        await subtitles.search_subtitles(_settings(tmp_path), subtitles.SubtitleQuery("X"), "en")


async def test_download_quota_and_bad_link_errors(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    subtitles._TOKEN_CACHE[(settings.opensubtitles_api_key, settings.opensubtitles_username)] = "tok"

    async def quota(*args, **kwargs):
        return 406, {}

    monkeypatch.setattr(subtitles, "_api_json", quota)
    with pytest.raises(subtitles.SubtitleError, match="quota"):
        await subtitles._download_remote(settings, 1)

    async def bad_link(*args, **kwargs):
        return 200, {"link": "file:///etc/passwd", "file_name": "x.srt"}

    monkeypatch.setattr(subtitles, "_api_json", bad_link)
    with pytest.raises(subtitles.SubtitleError, match="invalid download link"):
        await subtitles._download_remote(settings, 1)


# ── cache + end-to-end fetch ────────────────────────────────────────


async def test_fetch_downloads_then_reuses_cache(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    media = tmp_path / "media" / "Inception.2010.mkv"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"x")
    calls = []

    async def fake_search(settings, query, lang):
        calls.append(("search", lang))
        return [subtitles.SubtitleResult(42, lang, "Inception 2010 BluRay", 500, False)]

    async def fake_download(settings, file_id):
        calls.append(("download", file_id))
        return gzip.compress(b"1\nsubtitle"), "Inception.srt.gz"

    monkeypatch.setattr(subtitles, "search_subtitles", fake_search)
    monkeypatch.setattr(subtitles, "_download_remote", fake_download)
    query = subtitles.build_query(media)

    first = await subtitles.fetch_subtitle(settings, media, query, "en")
    assert first.cached is False
    assert first.release == "Inception 2010 BluRay"
    assert first.path.parent == tmp_path / "state" / "subtitles"
    assert first.path.suffix == ".srt"
    assert first.path.read_bytes() == b"1\nsubtitle"
    assert not list(first.path.parent.glob("*.tmp"))

    second = await subtitles.fetch_subtitle(settings, media, query, "en")
    assert second.cached is True
    assert second.path == first.path
    assert calls == [("search", "en"), ("download", 42)]


@pytest.mark.parametrize(
    "url",
    [
        "https://dl.opensubtitles.org/en/download/sub/1",
        "https://www.opensubtitles.com/download/1",
        "https://cdn.opensubtitles.com/sub.srt",
    ],
)
def test_validate_download_url_allows_opensubtitles_hosts(url):
    assert subtitles._validate_download_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://dl.opensubtitles.org/x.srt",
        "file:///etc/passwd",
        "https://evil.example/x.srt",
        "https://opensubtitles.com.evil.example/x.srt",
        "https://evilopensubtitles.com/x.srt",
        "https://opensubtitles.com:8443/x.srt",
        "https://user@opensubtitles.com/x.srt",
        "https:///x.srt",
    ],
)
def test_validate_download_url_rejects_untrusted_urls(url):
    with pytest.raises(subtitles.SubtitleError, match="invalid|untrusted"):
        subtitles._validate_download_url(url)


@pytest.mark.parametrize(
    "ip, public",
    [
        ("8.8.8.8", True),
        ("2606:4700:4700::1111", True),
        ("127.0.0.1", False),
        ("10.0.0.1", False),
        ("169.254.169.254", False),
        ("172.16.0.1", False),
        ("192.168.1.1", False),
        ("0.0.0.0", False),
        ("::1", False),
        ("fe80::1", False),
        ("fc00::1", False),
        ("::ffff:127.0.0.1", False),
        ("not-an-ip", False),
    ],
)
def test_is_public_ip(ip, public):
    assert subtitles._is_public_ip(ip) is public


async def test_public_resolver_rejects_private_addresses(monkeypatch):
    async def fake_resolve(self, host, port=0, family=0):
        return [
            {
                "hostname": host,
                "host": "10.0.0.5",
                "port": 443,
                "family": 2,
                "proto": 6,
                "flags": 0,
            }
        ]

    monkeypatch.setattr(subtitles.ThreadedResolver, "resolve", fake_resolve)
    resolver = subtitles._PublicResolver()
    with pytest.raises(OSError, match="non-public"):
        await resolver.resolve("dl.opensubtitles.org", 443)


async def test_public_resolver_allows_public_addresses(monkeypatch):
    async def fake_resolve(self, host, port=0, family=0):
        return [
            {
                "hostname": host,
                "host": "8.8.8.8",
                "port": 443,
                "family": 2,
                "proto": 6,
                "flags": 0,
            }
        ]

    monkeypatch.setattr(subtitles.ThreadedResolver, "resolve", fake_resolve)
    resolver = subtitles._PublicResolver()
    assert (await resolver.resolve("dl.opensubtitles.org", 443))[0]["host"] == "8.8.8.8"


async def test_check_public_host_rejects_private_addresses(monkeypatch):
    monkeypatch.setattr(
        subtitles.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(2, 1, 6, "", ("192.168.1.20", 443))],
    )
    with pytest.raises(subtitles.SubtitleError, match="blocked"):
        await subtitles._check_public_host("dl.opensubtitles.org", 443)


async def test_check_public_host_allows_public_addresses(monkeypatch):
    monkeypatch.setattr(
        subtitles.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )
    await subtitles._check_public_host("dl.opensubtitles.org", 443)


async def test_cache_key_changes_when_media_file_changes(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    media = tmp_path / "movie.mkv"
    media.write_bytes(b"one")
    calls = []

    async def fake_search(settings, query, lang):
        calls.append("search")
        return [subtitles.SubtitleResult(1, lang, "Release", 10, False)]

    async def fake_download(settings, file_id):
        calls.append("download")
        return b"1\nsubtitle", "movie.srt"

    monkeypatch.setattr(subtitles, "search_subtitles", fake_search)
    monkeypatch.setattr(subtitles, "_download_remote", fake_download)
    query = subtitles.SubtitleQuery("Movie")

    first = await subtitles.fetch_subtitle(settings, media, query, "en")
    assert first.cached is False
    again = await subtitles.fetch_subtitle(settings, media, query, "en")
    assert again.cached is True
    assert calls == ["search", "download"]

    media.write_bytes(b"two-different-size")
    replaced = await subtitles.fetch_subtitle(settings, media, query, "en")
    assert replaced.cached is False
    assert replaced.path != first.path
    assert calls == ["search", "download", "search", "download"]


async def test_fetch_no_results_raises(tmp_path, monkeypatch):
    settings = _settings(tmp_path)

    async def no_results(settings, query, lang):
        return []

    monkeypatch.setattr(subtitles, "search_subtitles", no_results)
    with pytest.raises(subtitles.SubtitleError, match="No en subtitles found for Inception"):
        await subtitles.fetch_subtitle(
            settings, tmp_path / "Inception.mkv", subtitles.SubtitleQuery("Inception"), "en"
        )


async def test_fetch_disabled_does_not_touch_network(tmp_path, monkeypatch):
    settings = _settings(tmp_path, opensubtitles_api_key="")
    assert settings.subtitles_enabled is False

    async def fail(*args, **kwargs):
        raise AssertionError("network must not be called")

    monkeypatch.setattr(subtitles, "search_subtitles", fail)
    with pytest.raises(subtitles.SubtitleError, match="not configured"):
        await subtitles.fetch_subtitle(
            settings, tmp_path / "Inception.mkv", subtitles.SubtitleQuery("Inception"), "en"
        )
