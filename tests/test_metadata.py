"""Tests for TMDB metadata parsing, matching, caching and poster reuse."""
import json
from pathlib import Path

from src import metadata
from src.config import Settings
from src.playlists import Playlist


def _settings(tmp_path, key="test-key"):
    return Settings(
        bot_token="t",
        tmdb_api_key=key,
        state_file=tmp_path / "state" / "state.json",
    )


def _playlist(tmp_path, name, entries):
    playlists_dir = tmp_path / "movie" / "playlists"
    playlists_dir.mkdir(parents=True, exist_ok=True)
    path = playlists_dir / f"{name}.m3u"
    path.write_text("\n".join(entries) + "\n")
    for entry in entries:
        if not entry.startswith(("http://", "https://")):
            f = path.parent / entry
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"x")
    return Playlist(name=name, category="movie", path=path)


def _movie(data_title="Inception", year=2010, poster="/p.jpg", overview="Dreams."):
    return metadata.MediaMeta(
        kind="movie",
        title=data_title,
        year=year,
        overview=overview,
        poster_url=f"{metadata.TMDB_IMAGE_BASE}{poster}" if poster else "",
    )


def test_parse_playlist_name_movie_year():
    assert metadata.parse_playlist_name("Heavy.Metal.1981.1080p.BluRay.x265") == (
        "Heavy Metal",
        1981,
        None,
    )
    assert metadata.parse_playlist_name("Movie 2020 1080p") == ("Movie", 2020, None)


def test_parse_playlist_name_seasons():
    assert metadata.parse_playlist_name("Deadwood S01") == ("Deadwood", None, 1)
    assert metadata.parse_playlist_name("Show.Name.2020.Season 2") == (
        "Show Name",
        2020,
        2,
    )
    assert metadata.parse_playlist_name("Other Show S03E04") == ("Other Show", None, 3)


def test_parse_playlist_name_keeps_future_number_in_title():
    assert metadata.parse_playlist_name("Blade Runner 2049") == (
        "Blade Runner 2049",
        None,
        None,
    )


def test_store_cache_entry_preserves_other_entries(tmp_path):
    cache_file = tmp_path / "state" / "metadata_cache.json"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text(json.dumps({"other": {"fingerprint": "x", "meta": None}}))
    metadata._store_cache_entry(cache_file, "new", {"fingerprint": "y", "meta": None})
    data = json.loads(cache_file.read_text())
    assert set(data) == {"other", "new"}
    assert not list(cache_file.parent.glob("*.tmp"))


async def test_tmdb_search_uses_v3_query_or_v4_bearer(monkeypatch):
    calls = []

    async def fake_json(url, params, headers=None):
        calls.append((params, headers))
        return {"results": []}

    monkeypatch.setattr(metadata, "_get_json", fake_json)
    await metadata._tmdb_search("movie", "Inception", 2010, "abc123")
    assert calls[0][0]["api_key"] == "abc123"
    assert calls[0][1] is None

    await metadata._tmdb_search("tv", "Show", None, "eyJ.payload.token")
    assert "api_key" not in calls[1][0]
    assert calls[1][1] == {"Authorization": "Bearer eyJ.payload.token"}


async def test_tmdb_details_uses_auth_and_fetches_credits(monkeypatch):
    calls = []

    async def fake_json(url, params, headers=None):
        calls.append((url, params, headers))
        return {"genres": [{"name": "Sci-Fi"}]}

    monkeypatch.setattr(metadata, "_get_json", fake_json)
    await metadata._tmdb_details("movie", 27205, "abc123")
    assert calls[0][0] == f"{metadata.TMDB_API_BASE}/movie/27205"
    assert calls[0][1] == {
        "append_to_response": "credits",
        "api_key": "abc123",
    }
    assert calls[0][2] is None

    await metadata._tmdb_details("tv", 1396, "eyJ.payload.token")
    assert calls[1][0] == f"{metadata.TMDB_API_BASE}/tv/1396"
    assert "api_key" not in calls[1][1]
    assert calls[1][2] == {"Authorization": "Bearer eyJ.payload.token"}
    assert await metadata._tmdb_details("movie", 0, "abc123") is None


def test_playlist_token_is_stable():
    token = metadata.playlist_token(Path("/videos/movie/playlists/Inception.m3u"))
    assert token == metadata.playlist_token(Path("/videos/movie/playlists/Inception.m3u"))
    assert len(token) == 16
    assert token != metadata.playlist_token(Path("/videos/movie/playlists/Other.m3u"))


def test_playlist_kind(tmp_path):
    movie = _playlist(tmp_path, "Movie", ["film.mkv"])
    show = _playlist(tmp_path, "Show", ["ep1.mkv", "ep2.mkv"])
    url_only = _playlist(tmp_path, "Stream", ["https://example.com/v.mkv"])
    audio = _playlist(tmp_path, "Song", ["song.flac"])
    assert metadata.playlist_kind(movie.path) == "movie"
    assert metadata.playlist_kind(show.path) == "tv"
    assert metadata.playlist_kind(url_only.path) is None
    assert metadata.playlist_kind(audio.path) is None
    assert metadata.playlist_kind(tmp_path / "missing.m3u") is None


def test_parse_search_results_maps_movie_and_tv():
    movie_data = {
        "results": [
            {
                "id": 27205,
                "title": "Inception",
                "release_date": "2010-07-15",
                "overview": "Dreams within dreams.",
                "poster_path": "/inc.jpg",
            },
            {"title": "", "poster_path": "/bad.jpg"},
        ]
    }
    movies = metadata.parse_search_results("movie", movie_data)
    assert movies == [
        metadata.MediaMeta(
            kind="movie",
            title="Inception",
            year=2010,
            overview="Dreams within dreams.",
            poster_url="https://image.tmdb.org/t/p/w500/inc.jpg",
            tmdb_id=27205,
        )
    ]
    tv_data = {
        "results": [
            {
                "name": "Deadwood",
                "first_air_date": "2004-03-21",
                "overview": "Western.",
                "poster_path": None,
            }
        ]
    }
    shows = metadata.parse_search_results("tv", tv_data)
    assert shows[0].kind == "tv"
    assert shows[0].year == 2004
    assert shows[0].poster_url == ""
    assert metadata.parse_search_results("movie", {"results": "bad"}) == []
    assert metadata.parse_search_results("movie", None) == []


def test_parse_details_movie_and_tv_caps_and_normalizes():
    movie = metadata.parse_details(
        "movie",
        {
            "genres": [
                {"name": "Sci-Fi"},
                {"name": "Action"},
                {"name": "Sci-Fi"},
                {"name": " "},
            ],
            "runtime": 148,
            "vote_average": 8.438,
            "credits": {
                "cast": [{"name": f"Actor {i}"} for i in range(1, 8)],
                "crew": [
                    {"name": "Christopher Nolan", "job": "Director"},
                    {"name": "Emma Thomas", "job": "Producer"},
                    {"name": "Christopher Nolan", "job": "Director"},
                ],
            },
        },
    )
    assert movie.genres == ("Sci-Fi", "Action")
    assert movie.cast == tuple(f"Actor {i}" for i in range(1, 6))
    assert movie.creators == ("Christopher Nolan",)
    assert movie.runtime == 148
    assert movie.rating == 8.4

    tv = metadata.parse_details(
        "tv",
        {
            "genres": [{"name": "Western"}],
            "episode_run_time": [0, 55, 60],
            "vote_average": 8.2,
            "created_by": [{"name": "David Milch"}],
            "credits": {
                "cast": [{"name": "Timothy Olyphant"}],
                "crew": [{"name": "Ignored", "job": "Director"}],
            },
        },
    )
    assert tv.genres == ("Western",)
    assert tv.cast == ("Timothy Olyphant",)
    assert tv.creators == ("David Milch",)
    assert tv.runtime == 55
    assert tv.rating == 8.2


def test_parse_details_malformed_defaults():
    assert metadata.parse_details("movie", None) == metadata.MediaDetails()
    assert metadata.parse_details(
        "movie",
        {
            "genres": "bad",
            "runtime": -5,
            "vote_average": True,
            "credits": {"cast": "bad", "crew": "bad"},
        },
    ) == metadata.MediaDetails()
    assert (
        metadata.parse_details("tv", {"episode_run_time": "bad"})
        == metadata.MediaDetails()
    )


def test_pick_best_title_article_and_year():
    candidates = [
        _movie("The Thing", 1982),
        _movie("The Thing", 2011),
    ]
    assert metadata.pick_best(candidates, "Thing", 1982).year == 1982
    assert metadata.pick_best(candidates, "the thing", 2011).year == 2011
    assert metadata.pick_best(candidates, "The Thing", None).year == 1982
    assert metadata.pick_best(candidates, "The Thing", 1990) is None
    assert metadata.pick_best(candidates, "Other", None) is None


def test_cached_metadata_splits_hits_negatives_missing_and_tutorials(tmp_path):
    s = _settings(tmp_path)
    hit = _playlist(tmp_path, "Hit", ["film.mkv"])
    miss = _playlist(tmp_path, "Miss", ["film.mkv"])
    missing = _playlist(tmp_path, "Missing", ["film.mkv"])
    tutorial_path = _playlist(tmp_path, "Tutorial", ["lesson.mkv"]).path
    tutorial = Playlist(name="Tutorial", category="tutorials", path=tutorial_path)
    cache_file = tmp_path / "state" / "metadata_cache.json"
    for playlist, meta in ((hit, _movie("Inception", 2010)), (miss, None)):
        metadata._store_cache_entry(
            cache_file,
            str(playlist.path),
            {
                "version": metadata.META_VERSION,
                "fingerprint": metadata._playlist_fingerprint(playlist.path),
                "meta": metadata._meta_to_dict(meta) if meta else None,
            },
        )

    metas, missing_playlists = metadata.cached_metadata(
        s.state_file, [hit, miss, missing, tutorial]
    )

    assert metas[0] == _movie("Inception", 2010)
    assert metas[1:] == [None, None, None]
    assert missing_playlists == [missing]


async def test_resolve_caches_non_video_playlist(tmp_path, monkeypatch):
    async def fail_search(*args):
        raise AssertionError("non-video playlists must not search TMDB")

    monkeypatch.setattr(metadata, "_tmdb_search", fail_search)
    s = _settings(tmp_path)
    stream = _playlist(tmp_path, "Stream", ["https://example.com/v.mkv"])

    assert await metadata.resolve(s, stream) is None
    doc = json.loads((tmp_path / "state" / "metadata_cache.json").read_text())
    assert doc[str(stream.path)]["meta"] is None


async def test_resolve_caches_positive_and_negative(tmp_path, monkeypatch):
    calls = []

    async def fake_search(kind, title, year, api_key):
        calls.append((kind, title, year))
        if title == "Inception":
            return [_movie()]
        if title == "Nope":
            return []
        return []

    monkeypatch.setattr(metadata, "_tmdb_search", fake_search)
    s = _settings(tmp_path)
    movie = _playlist(tmp_path, "Inception.2010", ["film.mkv"])
    miss = _playlist(tmp_path, "Nope", ["film.mkv"])
    tutorial = _playlist(tmp_path, "Tutorial", ["lesson.mkv"])
    tutorial = Playlist(
        name="Tutorial", category="tutorials", path=tutorial.path
    )

    assert await metadata.resolve(s, tutorial) is None
    assert calls == []  # tutorials are out of scope

    first = await metadata.resolve(s, movie)
    second = await metadata.resolve(s, movie)
    assert first == second
    assert first.title == "Inception"
    assert isinstance(first, metadata.MediaMeta)
    assert len(calls) == 1  # movie hit on first try; second call uses cache

    assert await metadata.resolve(s, miss) is None
    miss_calls = len(calls)
    assert miss_calls == 3  # Inception movie hit + miss movie/tv tries
    assert await metadata.resolve(s, miss) is None
    assert len(calls) == miss_calls  # negative result is cached
    doc = json.loads((tmp_path / "state" / "metadata_cache.json").read_text())
    assert doc[str(miss.path)]["meta"] is None


async def test_resolve_rechecks_changed_playlist(tmp_path, monkeypatch):
    calls = []

    async def fake_search(kind, title, year, api_key):
        calls.append(kind)
        if kind == "movie":
            return [_movie()]
        return [
            metadata.MediaMeta(
                kind="tv",
                title="Inception",
                year=2010,
                overview="Now a series.",
                poster_url="https://image.tmdb.org/t/p/w500/tv.jpg",
            )
        ]

    monkeypatch.setattr(metadata, "_tmdb_search", fake_search)
    s = _settings(tmp_path)
    pl = _playlist(tmp_path, "Inception", ["film.mkv"])
    first = await metadata.resolve(s, pl)
    assert first.kind == "movie"
    assert calls == ["movie"]

    # Adding an episode changes the playlist's fingerprint and classification.
    pl.path.write_text(f"{pl.path.parent / 'film.mkv'}\n{pl.path.parent / 'ep2.mkv'}\n")
    second = await metadata.resolve(s, pl)
    assert second.kind == "tv"
    assert calls == ["movie", "tv"]


async def test_resolve_tv_season_and_fallback(tmp_path, monkeypatch):
    calls = []

    async def fake_search(kind, title, year, api_key):
        calls.append((kind, title, year))
        if kind == "tv":
            return [
                metadata.MediaMeta(
                    kind="tv",
                    title=title,
                    year=None,
                    overview="Show overview",
                    poster_url="https://image.tmdb.org/t/p/w500/show.jpg",
                )
            ]
        return []

    monkeypatch.setattr(metadata, "_tmdb_search", fake_search)
    s = _settings(tmp_path)
    show = _playlist(tmp_path, "Deadwood S02", ["ep1.mkv", "ep2.mkv"])
    meta = await metadata.resolve(s, show)
    assert meta.kind == "tv"
    assert meta.season == 2
    assert meta.title == "Deadwood"
    assert calls == [("tv", "Deadwood", None)]

    # A single-entry movie whose movie search misses falls back to TV search.
    calls.clear()
    movie = _playlist(tmp_path, "Unique Show", ["one.mkv"])
    meta = await metadata.resolve(s, movie)
    assert meta.kind == "tv"
    assert calls == [("movie", "Unique Show", None), ("tv", "Unique Show", None)]


async def test_resolve_disabled_or_network_failure(tmp_path, monkeypatch):
    calls = []

    async def fail_search(kind, title, year, api_key):
        calls.append((kind, title))
        return None  # network/API failure

    monkeypatch.setattr(metadata, "_tmdb_search", fail_search)
    movie = _playlist(tmp_path, "Inception", ["film.mkv"])
    off = _settings(tmp_path, key="")
    assert await metadata.resolve(off, movie) is None
    assert calls == []

    s = _settings(tmp_path)
    assert await metadata.resolve(s, movie) is None
    assert calls == [("movie", "Inception")]
    # transient failures are not cached as negative
    assert await metadata.resolve(s, movie) is None
    assert calls == [("movie", "Inception"), ("movie", "Inception")]


async def test_resolve_recovers_from_corrupt_cache(tmp_path, monkeypatch):
    async def fake_search(kind, title, year, api_key):
        return [_movie()] if kind == "movie" else []

    monkeypatch.setattr(metadata, "_tmdb_search", fake_search)
    s = _settings(tmp_path)
    cache_file = tmp_path / "state" / "metadata_cache.json"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text("{not json")
    movie = _playlist(tmp_path, "Inception", ["film.mkv"])
    assert (await metadata.resolve(s, movie)).title == "Inception"

    cache_file.write_text(json.dumps({str(movie.path): {"broken": True}}))
    assert (await metadata.resolve(s, movie)).title == "Inception"


async def test_resolve_fetches_and_caches_details(tmp_path, monkeypatch):
    searches = []
    detail_calls = []

    async def fake_search(kind, title, year, api_key):
        searches.append(kind)
        return [
            metadata.MediaMeta(
                kind="movie",
                title="Inception",
                year=2010,
                overview="Dreams.",
                poster_url="https://image.tmdb.org/t/p/w500/inc.jpg",
                tmdb_id=27205,
            )
        ]

    async def fake_details(kind, tmdb_id, api_key):
        detail_calls.append((kind, tmdb_id))
        return metadata.MediaDetails(
            genres=("Sci-Fi", "Action"),
            cast=("Leonardo DiCaprio", "Joseph Gordon-Levitt"),
            creators=("Christopher Nolan",),
            runtime=148,
            rating=8.4,
        )

    monkeypatch.setattr(metadata, "_tmdb_search", fake_search)
    monkeypatch.setattr(metadata, "_tmdb_details", fake_details)
    s = _settings(tmp_path)
    movie = _playlist(tmp_path, "Inception.2010", ["film.mkv"])

    first = await metadata.resolve(s, movie)
    assert first.tmdb_id == 27205
    assert first.genres == ("Sci-Fi", "Action")
    assert first.cast == ("Leonardo DiCaprio", "Joseph Gordon-Levitt")
    assert first.creators == ("Christopher Nolan",)
    assert first.runtime == 148
    assert first.rating == 8.4

    second = await metadata.resolve(s, movie)
    assert second == first
    assert searches == ["movie"]
    assert detail_calls == [("movie", 27205)]
    doc = json.loads((tmp_path / "state" / "metadata_cache.json").read_text())
    entry = doc[str(movie.path)]
    assert entry["version"] == metadata.META_VERSION
    assert entry["meta"]["tmdb_id"] == 27205
    assert entry["meta"]["cast"] == ["Leonardo DiCaprio", "Joseph Gordon-Levitt"]


async def test_resolve_detail_failure_keeps_base_metadata_and_retries(
    tmp_path, monkeypatch
):
    searches = []
    detail_calls = []
    details_available = [False]

    async def fake_search(kind, title, year, api_key):
        searches.append(kind)
        return [
            metadata.MediaMeta(
                kind="movie",
                title="Inception",
                year=2010,
                overview="Dreams.",
                poster_url="",
                tmdb_id=27205,
            )
        ]

    async def fake_details(kind, tmdb_id, api_key):
        detail_calls.append((kind, tmdb_id))
        if not details_available[0]:
            return None
        return metadata.MediaDetails(cast=("Leonardo DiCaprio",), rating=8.4)

    monkeypatch.setattr(metadata, "_tmdb_search", fake_search)
    monkeypatch.setattr(metadata, "_tmdb_details", fake_details)
    movie = _playlist(tmp_path, "Inception", ["film.mkv"])
    s = _settings(tmp_path)

    first = await metadata.resolve(s, movie)
    assert first.title == "Inception"
    assert first.cast == ()
    assert first.rating is None
    assert not (tmp_path / "state" / "metadata_cache.json").exists()
    assert searches == ["movie"]
    assert detail_calls == [("movie", 27205)]

    details_available[0] = True
    second = await metadata.resolve(s, movie)
    assert second.cast == ("Leonardo DiCaprio",)
    assert second.rating == 8.4
    assert searches == ["movie", "movie"]
    assert detail_calls == [("movie", 27205), ("movie", 27205)]

    third = await metadata.resolve(s, movie)
    assert third == second
    assert len(searches) == 2
    assert len(detail_calls) == 2
    doc = json.loads((tmp_path / "state" / "metadata_cache.json").read_text())
    assert doc[str(movie.path)]["version"] == metadata.META_VERSION


async def test_resolve_skips_details_without_tmdb_id(tmp_path, monkeypatch):
    detail_calls = []

    async def fake_search(kind, title, year, api_key):
        return [_movie()]

    async def fake_details(kind, tmdb_id, api_key):
        detail_calls.append((kind, tmdb_id))
        return metadata.MediaDetails()

    monkeypatch.setattr(metadata, "_tmdb_search", fake_search)
    monkeypatch.setattr(metadata, "_tmdb_details", fake_details)
    movie = _playlist(tmp_path, "Inception", ["film.mkv"])
    meta = await metadata.resolve(_settings(tmp_path), movie)
    assert meta.title == "Inception"
    assert detail_calls == []


async def test_old_cache_entries_are_refetched(tmp_path, monkeypatch):
    searches = []

    async def fake_search(kind, title, year, api_key):
        searches.append(kind)
        return [_movie()]

    monkeypatch.setattr(metadata, "_tmdb_search", fake_search)
    movie = _playlist(tmp_path, "Inception", ["film.mkv"])
    cache_file = tmp_path / "state" / "metadata_cache.json"
    fingerprint = metadata._playlist_fingerprint(movie.path)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(
        json.dumps(
            {
                str(movie.path): {
                    "fingerprint": fingerprint,
                    "meta": {
                        "kind": "movie",
                        "title": "Stale",
                        "year": 2010,
                        "overview": "",
                        "poster_url": "",
                    },
                }
            }
        )
    )

    meta = await metadata.resolve(_settings(tmp_path), movie)
    assert meta.title == "Inception"
    assert searches == ["movie"]
    doc = json.loads(cache_file.read_text())
    assert doc[str(movie.path)]["version"] == metadata.META_VERSION


async def test_poster_file_downloads_once(tmp_path, monkeypatch):
    downloads = []

    async def fake_bytes(url):
        downloads.append(url)
        return b"jpeg-bytes"

    monkeypatch.setattr(metadata, "_get_bytes", fake_bytes)
    metadata._POSTER_FAILED.clear()
    s = _settings(tmp_path)
    pl = _playlist(tmp_path, "Inception", ["film.mkv"])
    meta = _movie()

    first = await metadata.poster_file(s, pl, meta)
    second = await metadata.poster_file(s, pl, meta)
    assert first == second
    assert first.read_bytes() == b"jpeg-bytes"
    assert len(downloads) == 1
    assert await metadata.poster_file(s, pl, _movie(poster="")) is None


async def test_poster_failure_is_cached_with_retry_window(tmp_path, monkeypatch):
    downloads = []

    async def fake_bytes(url):
        downloads.append(url)
        return None

    now = [100.0]
    monkeypatch.setattr(metadata, "_get_bytes", fake_bytes)
    monkeypatch.setattr(metadata.time, "monotonic", lambda: now[0])
    metadata._POSTER_FAILED.clear()
    s = _settings(tmp_path)
    pl = _playlist(tmp_path, "Inception", ["film.mkv"])
    meta = _movie(poster="/fail.jpg")

    assert await metadata.poster_file(s, pl, meta) is None
    assert await metadata.poster_file(s, pl, meta) is None
    assert len(downloads) == 1

    now[0] += metadata.POSTER_RETRY_AFTER + 1
    assert await metadata.poster_file(s, pl, meta) is None
    assert len(downloads) == 2
    metadata._POSTER_FAILED.clear()


def test_playlist_for_media_resolves_relative_and_absolute(tmp_path):
    rel = _playlist(tmp_path, "Movie", ["film.mkv"])
    movie_file = rel.path.parent / "film.mkv"
    assert metadata.playlist_for_media([rel], str(movie_file)) == rel
    assert metadata.playlist_for_media([rel], f"file://{movie_file}") == rel
    assert metadata.playlist_for_media([rel], "https://example.com/v.mkv") is None
    assert metadata.playlist_for_media([rel], str(tmp_path / "other.mkv")) is None

    spaced = _playlist(tmp_path, "Spaced", ["My Movie.mkv"])
    spaced_file = spaced.path.parent / "My Movie.mkv"
    encoded = spaced_file.as_uri()
    assert metadata.playlist_for_media([spaced], encoded) == spaced
    assert metadata.playlist_for_media([spaced], encoded.replace("file:///", "file://localhost/")) == spaced
    assert metadata.playlist_for_media([rel], "file://remote-host/tmp/film.mkv") is None
