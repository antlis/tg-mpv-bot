"""The GTA radio catalog and the flat "All radios" composition."""

from src.gta_radio import GTA_STATIONS, all_stations, station_art_url


def test_catalog_entries_are_unique_and_streamable():
    assert GTA_STATIONS
    urls = [s[1] for stations in GTA_STATIONS.values() for s in stations]
    assert len(urls) == len(set(urls)), "duplicate stream URLs"
    assert all(u.startswith("https://audio.gtamusic.fun/") for u in urls)
    assert all(len(s) == 4 for stations in GTA_STATIONS.values() for s in stations)


def test_station_art_url():
    assert station_art_url("gta1", "head-radio") == (
        "https://gtamusic.fun/logos/gta1/head-radio.webp"
    )


def test_all_stations_is_presets_then_every_gta_station():
    presets = [("FIP", "https://icecast.radiofrance.fr/fip-midfi.mp3")]
    stations = all_stations(presets)
    assert stations[0] == ("FIP", "https://icecast.radiofrance.fr/fip-midfi.mp3", None)

    first_game = next(iter(GTA_STATIONS))
    assert stations[1][0].startswith(f"{first_game} — ")
    assert stations[1][2].startswith("https://gtamusic.fun/logos/")

    gta_count = sum(len(v) for v in GTA_STATIONS.values())
    assert len(stations) == len(presets) + gta_count
    assert all(art is not None for _, _, art in stations[1:])
