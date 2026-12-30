"""Telegram command + callback handlers for mpv control.

Thin layer: IPC commands go straight to :mod:`src.mpv_ipc`, browsing uses the
inline keyboards in :mod:`src.keyboards`, and launching defers to
:mod:`src.player`. All blocking socket/subprocess work is pushed to a thread so
the aiogram event loop never stalls.
"""

from __future__ import annotations

import asyncio
import errno
import html
import logging
import math
import random
import re
import shutil
import socket
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path, PurePath
from typing import Any, TypeVar
from urllib.parse import quote

from aiogram import Bot, F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
    WebAppInfo,
)

from . import (
    download,
    generate,
    keyboards,
    metadata,
    player,
    playlists,
    recorder,
    state,
    subtitles,
    watch_state,
)
from .config import Settings, get_settings
from .gta_radio import GTA_STATIONS, all_stations, station_art_url
from .keyboards import (
    PER_PAGE,
    categories_keyboard,
    chapters_keyboard,
    episodes_keyboard,
    gta_games_keyboard,
    gta_stations_keyboard,
    has_subcategories,
    history_keyboard,
    listing_keyboard,
    media_card_keyboard,
    now_playing_keyboard,
    page_count,
    playlists_keyboard,
    radio_keyboard,
    radio_menu_keyboard,
    radio_search_keyboard,
    search_results_keyboard,
    speed_keyboard,
    subcategories_keyboard,
    yt_results_keyboard,
)
from .miniapp import is_mini_app_url, make_browser_token
from .mpv_ipc import CTL_ACTIONS, MpvClient, MpvError, MpvNotRunning

logger = logging.getLogger(__name__)
router = Router(name="mpv_commands")

_live_panel_sig: tuple[Any, ...] | None = None
_live_panel_edited_at = 0.0
_LIVE_PANEL_POSITION_SECS = 15.0

T = TypeVar("T")


def _client() -> MpvClient:
    return MpvClient(get_settings().mpv_socket)


async def _ipc(fn: Callable[[MpvClient], T]) -> tuple[T | None, str | None]:
    """Run a blocking IPC call in a thread.

    Returns ``(result, None)`` on success or ``(None, error_message)`` with a
    user-facing string when mpv is unreachable or rejects the command.
    """

    def run() -> T:
        return fn(_client())

    try:
        return await asyncio.to_thread(run), None
    except MpvNotRunning:
        return None, "❌ mpv is not running — use /library to start something."
    except MpvError as exc:
        return None, f"❌ mpv error: {exc}"
    except Exception as exc:  # noqa: BLE001 — surface anything else to the user
        logger.exception("IPC call failed")
        return None, f"❌ Internal error: {exc}"


async def _do(message: Message, fn: Callable[[MpvClient], Any], ok: str) -> None:
    """Run an IPC action and reply with ``ok`` (or the error)."""
    _, err = await _ipc(fn)
    await message.reply(err or ok)


# ── Playback control ────────────────────────────────────────────────


@router.message(Command("pause"))
async def cmd_pause(message: Message) -> None:
    await _do(message, lambda c: c.set_pause(True), "⏸ Paused")


@router.message(Command("unpause", "resume"))
async def cmd_unpause(message: Message) -> None:
    await _do(message, lambda c: c.set_pause(False), "▶ Resumed")


@router.message(Command("toggle", "playpause"))
async def cmd_toggle(message: Message) -> None:
    paused, err = await _ipc(lambda c: c.toggle_pause())
    await message.reply(err or ("⏸ Paused" if paused else "▶ Resumed"))


@router.message(Command("quit", "stop"))
async def cmd_quit(message: Message) -> None:
    await _do(message, lambda c: c.quit(), "⏹ Stopped")


@router.message(Command("mute"))
async def cmd_mute(message: Message) -> None:
    await _do(message, lambda c: c.cycle_mute(), "🔇 Mute toggled")


@router.message(Command("fwd", "forward"))
async def cmd_fwd(message: Message) -> None:
    await _do(message, lambda c: c.seek(30), "⏩ +30s")


@router.message(Command("back", "rewind"))
async def cmd_back(message: Message) -> None:
    await _do(message, lambda c: c.seek(-10), "⏪ -10s")


@router.message(Command("next"))
async def cmd_next(message: Message) -> None:
    await _do(message, lambda c: c.playlist_next(), "⏭ Next")


@router.message(Command("prev", "previous"))
async def cmd_prev(message: Message) -> None:
    await _do(message, lambda c: c.playlist_prev(), "⏮ Previous")


def _cycle_sub_text(client: MpvClient) -> str:
    """Switch to the next subtitle track and describe the result."""

    def safe(name: str) -> Any:
        try:
            return client.get_property(name)
        except MpvError:
            return None

    client.cycle_sub()
    sid = safe("sid")
    if not sid:  # False / None / "no" → subtitles off
        return "💬 Subtitles: off"
    label = safe("current-tracks/sub/title") or safe("current-tracks/sub/lang") or f"track {sid}"
    return f"💬 Subtitles: {label}"


async def _online_subtitle(lang: str) -> str:
    """Fetch (or reuse) a subtitle for the playing local file and attach it."""
    settings = get_settings()
    if not settings.subtitles_enabled:
        return (
            "💬 Online subtitles are off — set OPENSUBTITLES_API_KEY, "
            "OPENSUBTITLES_USERNAME and OPENSUBTITLES_PASSWORD."
        )
    raw, err = await _ipc(lambda c: c._safe_get("path"))
    if err:
        return err
    if not raw:
        return "⏹ Nothing is playing."
    media = subtitles.local_media_path(raw)
    if media is None:
        return (
            "💬 Online subtitles work for local media — stream subtitles are "
            "fetched automatically via YTDL_SUB_LANGS."
        )
    playlist = await _current_playlist(str(media))
    meta = await metadata.resolve(settings, playlist) if playlist is not None else None
    try:
        loaded = await subtitles.fetch_subtitle(
            settings, media, subtitles.build_query(media, meta), lang
        )
    except subtitles.SubtitleError as exc:
        return f"❌ {exc}"
    _, err = await _ipc(
        lambda c: c.add_subtitle(str(loaded.path), f"OpenSubtitles {lang.upper()}", lang)
    )
    if err:
        return err
    if loaded.cached:
        return f"💬 Subtitles: {lang} (cached)"
    release = f" — {loaded.release[:80]}" if loaded.release else ""
    return f"💬 Subtitles: {lang}{release}"


@router.message(Command("sub", "subtitles"))
async def cmd_sub(message: Message, command: CommandObject) -> None:
    raw = (command.args or "").strip()
    if not raw:
        text, err = await _ipc(_cycle_sub_text)
        await message.reply(err or text)
        return
    lang = subtitles.normalize_language(raw)
    if lang is None:
        await message.reply("Usage: /sub [lang] — e.g. /sub en, /sub ru, /sub pt-br")
        return
    await message.reply(await _online_subtitle(lang))


@router.message(Command("sub_toggle"))
async def cmd_sub_toggle(message: Message) -> None:
    await _do(message, lambda c: c.toggle_sub_visibility(), "💬 Subtitles toggled")


def _parse_sub_delay(raw: str) -> float | None:
    """Parse a subtitle offset in seconds (``+0.5``, ``-0.25``, ``1s``), ±60s."""
    text = raw.strip().lower()
    if text.endswith("s"):
        text = text[:-1].strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if not math.isfinite(value) or abs(value) > subtitles.MAX_DELAY:
        return None
    return value


def _format_sub_delay(value: float) -> str:
    return f"{value:+.1f}s" if value else "0.0s"


@router.message(Command("subdelay", "sub_delay"))
async def cmd_subdelay(message: Message, command: CommandObject) -> None:
    raw = (command.args or "").strip()
    if not raw:
        delay, err = await _ipc(lambda c: c.get_sub_delay())
        await message.reply(err or f"💬 Subtitle delay: {_format_sub_delay(delay)}")
        return
    value = _parse_sub_delay(raw)
    if value is None:
        await message.reply(
            "Usage: /subdelay [±seconds] — e.g. /subdelay +0.5, or /subdelay 0 to reset."
        )
        return
    delay, err = await _ipc(lambda c: c.set_sub_delay(value))
    await message.reply(err or f"💬 Subtitle delay: {_format_sub_delay(delay)}")


def _cycle_audio_text(client: MpvClient) -> str:
    """Switch to the next audio track and describe the result."""

    def safe(name: str) -> Any:
        try:
            return client.get_property(name)
        except MpvError:
            return None

    client.cycle_audio()
    aid = safe("aid")
    if not aid:
        return "🎧 Audio: off"
    label = (
        safe("current-tracks/audio/title") or safe("current-tracks/audio/lang") or f"track {aid}"
    )
    return f"🎧 Audio: {label}"


@router.message(Command("audio", "atrack"))
async def cmd_audio(message: Message) -> None:
    text, err = await _ipc(_cycle_audio_text)
    await message.reply(err or text)


@router.message(Command("volup"))
async def cmd_volup(message: Message) -> None:
    vol, err = await _ipc(lambda c: c.adjust_volume(10))
    await message.reply(err or f"🔊 Volume: {vol:.0f}")


@router.message(Command("voldown"))
async def cmd_voldown(message: Message) -> None:
    vol, err = await _ipc(lambda c: c.adjust_volume(-10))
    await message.reply(err or f"🔉 Volume: {vol:.0f}")


@router.message(Command("shuffle"))
async def cmd_shuffle(message: Message) -> None:
    await _do(message, lambda c: c.shuffle(), "🔀 Shuffled")


@router.message(Command("loop"))
async def cmd_loop(message: Message) -> None:
    looping, err = await _ipc(lambda c: c.toggle_loop())
    await message.reply(err or ("🔁 Loop on" if looping else "➡ Loop off"))


def _episode_list(client: MpvClient) -> tuple[list[str], int | None]:
    """Display names + current index of mpv's playlist (for the picker)."""
    names: list[str] = []
    current: int | None = None
    for i, item in enumerate(client.get_playlist()):
        if item.get("current"):
            current = i
        title = item.get("title") or PurePath(item.get("filename", "")).stem
        names.append(playlists.prettify(title)[:48] if title else f"item {i + 1}")
    return names, current


def _episodes_text(names: list[str], current: int | None) -> str:
    where = f" (now: #{current + 1})" if current is not None else ""
    return f"📜 {len(names)} items{where} — tap to jump:"


@router.message(Command("ep", "episode"))
async def cmd_ep(message: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip()
    if arg.isdigit() and int(arg) >= 1:
        await _do(message, lambda c: c.set_playlist_pos(int(arg) - 1), f"▶ Jumped to #{arg}")
        return
    if arg:
        await message.reply(
            "Usage:\n"
            "  /ep           — pick an episode with buttons\n"
            "  /ep <number>  — jump straight to that item"
        )
        return
    res, err = await _ipc(_episode_list)
    if err:
        await message.reply(err)
        return
    names, current = res
    if not names:
        await message.reply("⏹ Playlist is empty")
        return
    page = (current or 0) // PER_PAGE  # open on the page with the current item
    await message.reply(
        _episodes_text(names, current),
        reply_markup=episodes_keyboard(names, current, page),
    )


async def _refresh_episode_picker(query: CallbackQuery, page: int) -> None:
    """Re-render the picker message (current marker / page changed)."""
    res, err = await _ipc(_episode_list)
    if err or not res[0]:
        return  # leave the old picker; the tap itself was already answered
    names, current = res
    try:
        await query.message.edit_text(
            _episodes_text(names, current),
            reply_markup=episodes_keyboard(names, current, page),
        )
    except TelegramBadRequest:
        pass  # "message is not modified" — ignore


@router.callback_query(F.data.startswith("eps:"))
async def cb_episodes_page(query: CallbackQuery) -> None:
    await _refresh_episode_picker(query, int(query.data[len("eps:") :]))
    await query.answer()


@router.callback_query(F.data.startswith("ep:"))
async def cb_episode(query: CallbackQuery) -> None:
    n = int(query.data[len("ep:") :])
    _, err = await _ipc(lambda c: c.set_playlist_pos(n))
    await query.answer(err.replace("❌ ", "") if err else f"▶ #{n + 1}")
    if not err:
        await _refresh_episode_picker(query, n // PER_PAGE)


def _parse_goto(arg: str) -> tuple[str, float] | None:
    """``1:23:45`` / ``23:45`` / ``90`` → ('time', seconds); ``75%`` → ('percent', 75)."""
    arg = arg.strip()
    if not arg:
        return None
    if arg.endswith("%"):
        try:
            pct = float(arg[:-1])
        except ValueError:
            return None
        return ("percent", pct) if 0 <= pct <= 100 else None
    parts = arg.split(":")
    if len(parts) > 3:
        return None
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if any(n < 0 for n in nums):
        return None
    seconds = 0.0
    for n in nums:
        seconds = seconds * 60 + n
    return ("time", seconds)


@router.message(Command("goto", "seek"))
async def cmd_goto(message: Message, command: CommandObject) -> None:
    parsed = _parse_goto(command.args or "")
    if parsed is None:
        await message.reply(
            "Usage: /goto <position>\n"
            "  /goto 1:23:45   — h:mm:ss\n"
            "  /goto 23:45     — mm:ss\n"
            "  /goto 90        — seconds\n"
            "  /goto 75%       — percent of the file"
        )
        return
    kind, value = parsed
    if kind == "percent":
        _, err = await _ipc(lambda c: c.seek_percent(value))
        await message.reply(err or f"⏩ → {value:g}%")
    else:
        _, err = await _ipc(lambda c: c.seek_absolute(value))
        await message.reply(err or f"⏩ → {_fmt_time(value)}")


# ── Chapters ────────────────────────────────────────────────────────


def _chapters_text(n: int, current: int | None) -> str:
    where = f" (now: #{current + 1})" if current is not None else ""
    return f"📖 {n} chapters{where} — tap to jump:"


@router.message(Command("chapters", "ch"))
async def cmd_chapters(message: Message) -> None:
    """Browse the current file's chapters as jump buttons."""
    res, err = await _ipc(lambda c: c.get_chapters())
    if err:
        await message.reply(err)
        return
    chapters, current = res
    if not chapters:
        await message.reply("📖 This file has no chapters")
        return
    page = (current or 0) // PER_PAGE
    await message.reply(
        _chapters_text(len(chapters), current),
        reply_markup=chapters_keyboard(chapters, current, page),
    )


async def _refresh_chapters(query: CallbackQuery, page: int) -> None:
    res, err = await _ipc(lambda c: c.get_chapters())
    if err or not res[0]:
        return  # keep the old picker; the tap was already answered
    chapters, current = res
    try:
        await query.message.edit_text(
            _chapters_text(len(chapters), current),
            reply_markup=chapters_keyboard(chapters, current, page),
        )
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("chs:"))
async def cb_chapters_page(query: CallbackQuery) -> None:
    await _refresh_chapters(query, int(query.data[len("chs:") :]))
    await query.answer()


@router.callback_query(F.data.startswith("ch:"))
async def cb_chapter(query: CallbackQuery) -> None:
    n = int(query.data[len("ch:") :])
    _, err = await _ipc(lambda c: c.set_chapter(n))
    await query.answer(err.replace("❌ ", "") if err else f"📖 #{n + 1}")
    if not err:
        await _refresh_chapters(query, n // PER_PAGE)


# Results of the most recent radio search (rdq:<i> callbacks).
_radio_search_cache: list[dict] = []


@router.message(Command("radio", "fm"))
async def cmd_radio(message: Message, command: CommandObject) -> None:
    """GTA / All radios menu — or search ~50k stations with an argument."""
    query = (command.args or "").strip()
    if not query:
        await message.reply(
            "📻 Radio — choose a folder (or search: /radio jazz tokyo):",
            reply_markup=radio_menu_keyboard(),
        )
        return
    note = await message.reply(f"🔎 Searching stations for '{query}'…")
    try:
        results = await asyncio.to_thread(player.search_radio, get_settings(), query)
    except player.UrlPlaybackError as exc:
        await note.edit_text(f"❌ Radio search failed: {exc}")
        return
    _radio_search_cache[:] = results
    await note.edit_text(
        f"📻 Stations matching '{query}' — tap to tune in:",
        reply_markup=radio_search_keyboard(results),
    )


@router.callback_query(F.data.startswith("rdq:"))
async def cb_radio_search(query: CallbackQuery) -> None:
    i = int(query.data[len("rdq:") :])
    if not (0 <= i < len(_radio_search_cache)):
        await query.answer("Search expired — run /radio <query> again", show_alert=True)
        return
    s = _radio_search_cache[i]
    _remember_chat(query.message)
    await asyncio.to_thread(
        player.play_radio, get_settings(), s["url"], s["name"], s.get("favicon")
    )
    await query.answer(f"📻 {s['name'][:60]}")
    await _reply_playing(query.message, f"📻 Tuned to {s['name']}")


@router.callback_query(F.data.in_(("rdmenu", "rmenu")))
async def cb_radio_menu(query: CallbackQuery) -> None:
    try:
        await query.message.edit_text(
            "📻 Radio — choose a folder (or search: /radio jazz tokyo):",
            reply_markup=radio_menu_keyboard(),
        )
    except TelegramBadRequest:
        pass
    await query.answer()


@router.callback_query(F.data == "rgta")
async def cb_radio_gta(query: CallbackQuery) -> None:
    try:
        await query.message.edit_text(
            "📻 GTA — choose a game:",
            reply_markup=gta_games_keyboard(list(GTA_STATIONS)),
        )
    except TelegramBadRequest:
        pass
    await query.answer()


@router.callback_query(F.data.startswith("rgame:"))
async def cb_radio_game(query: CallbackQuery) -> None:
    game_idx = int(query.data[len("rgame:") :])
    games = list(GTA_STATIONS)
    if not (0 <= game_idx < len(games)):
        await query.answer("Station list changed — run /radio again", show_alert=True)
        return
    game = games[game_idx]
    try:
        await query.message.edit_text(
            f"📻 {game} — pick a station:",
            reply_markup=gta_stations_keyboard(game_idx, GTA_STATIONS[game]),
        )
    except TelegramBadRequest:
        pass
    await query.answer()


@router.callback_query(F.data.startswith("rpage:"))
async def cb_radio_game_page(query: CallbackQuery) -> None:
    _, game_s, page_s = query.data.split(":")
    game_idx, page = int(game_s), int(page_s)
    games = list(GTA_STATIONS)
    if not (0 <= game_idx < len(games)):
        await query.answer("Station list changed — run /radio again", show_alert=True)
        return
    game = games[game_idx]
    try:
        await query.message.edit_text(
            f"📻 {game} — pick a station:",
            reply_markup=gta_stations_keyboard(game_idx, GTA_STATIONS[game], page),
        )
    except TelegramBadRequest:
        pass
    await query.answer()


@router.callback_query(F.data.startswith("rtune:"))
async def cb_radio_gta_station(query: CallbackQuery) -> None:
    _, game_s, station_s = query.data.split(":")
    game_idx, station_idx = int(game_s), int(station_s)
    games = list(GTA_STATIONS)
    if not (0 <= game_idx < len(games)):
        await query.answer("Station list changed — run /radio again", show_alert=True)
        return
    stations = GTA_STATIONS[games[game_idx]]
    if not (0 <= station_idx < len(stations)):
        await query.answer("Station list changed — run /radio again", show_alert=True)
        return
    name, url, game_id, slug = stations[station_idx]
    _remember_chat(query.message)
    await asyncio.to_thread(
        player.play_radio, get_settings(), url, name, station_art_url(game_id, slug)
    )
    await query.answer(f"📻 {name[:60]}")
    await _reply_playing(query.message, f"📻 Tuned to {name}")


@router.callback_query(F.data.startswith("rds:"))
async def cb_radio_page(query: CallbackQuery) -> None:
    page = int(query.data[len("rds:") :])
    stations = all_stations(get_settings().radio_stations)
    try:
        await query.message.edit_text(
            "📻 All radios — pick a station:",
            reply_markup=radio_keyboard(stations, page),
        )
    except TelegramBadRequest:
        pass
    await query.answer()


@router.callback_query(F.data.startswith("rd:"))
async def cb_radio(query: CallbackQuery) -> None:
    i = int(query.data[len("rd:") :])
    stations = all_stations(get_settings().radio_stations)
    if not (0 <= i < len(stations)):
        await query.answer("Station list changed — run /radio again", show_alert=True)
        return
    name, url, art_url = stations[i]
    _remember_chat(query.message)
    await asyncio.to_thread(player.play_radio, get_settings(), url, name, art_url)
    await query.answer(f"📻 {name[:60]}")
    await _reply_playing(query.message, f"📻 Tuned to {name}")


@router.message(Command("random", "surprise"))
async def cmd_random(message: Message, command: CommandObject) -> None:
    """Play a random playlist — optionally from one category."""
    arg = (command.args or "").strip()
    pls = await asyncio.to_thread(_all_playlists, refresh=True)
    if not pls:
        await message.reply("❌ No playlists found.")
        return
    pool = pls
    if arg:
        cats = {c.lower(): c for c in keyboards.categories(pls)}
        cat = cats.get(arg.lower())
        if cat is None:
            await message.reply(f"❌ No category '{arg}'. Have: {', '.join(sorted(cats.values()))}")
            return
        pool = [p for p in pls if p.category == cat]
    pl = random.choice(pool)
    _remember_chat(message)
    await player.play_async(get_settings(), pl.path)
    await _reply_playing(
        message, f"🎲 Random pick: {pl.display}  ({pl.category})", pl=pl
    )


@router.message(Command("night"))
async def cmd_night(message: Message) -> None:
    """Toggle loudness normalization for late-night viewing."""
    on, err = await _ipc(lambda c: c.toggle_night())
    await message.reply(
        err
        or ("🌙 Night mode ON — quiet dialogue up, explosions down" if on else "🔊 Night mode off")
    )


@router.message(Command("video_night"))
async def cmd_video_night(message: Message) -> None:
    """Toggle the warm, dimmed video filter for late-night viewing."""
    on, err = await _ipc(lambda c: c.toggle_video_night())
    await message.reply(
        err
        or (
            "🌙 Video night mode ON — warm, dimmed video"
            if on
            else "☀ Video night mode off"
        )
    )


# ── Sleep timer ─────────────────────────────────────────────────────

_sleep_task: asyncio.Task | None = None
_sleep_until: float = 0.0  # event-loop clock; meaningful while _sleep_task runs


def _parse_sleep(arg: str) -> int | None:
    """``45`` / ``45m`` / ``90min`` / ``2h`` / ``1.5h`` → whole minutes."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(m|min|h|hour)?", arg)
    if not m:
        return None
    value = float(m.group(1)) * (60 if m.group(2) in ("h", "hour") else 1)
    minutes = round(value)
    return minutes if 1 <= minutes <= 24 * 60 else None


async def _sleep_fire(message: Message, minutes: int) -> None:
    global _sleep_task
    try:
        await asyncio.sleep(minutes * 60)
        _, err = await _ipc(lambda c: c.quit())
        await message.answer(
            "😴 Sleep timer: stopped playback"
            if not err
            else "😴 Sleep timer fired — nothing was playing"
        )
    finally:
        _sleep_task = None


@router.message(Command("sleep"))
async def cmd_sleep(message: Message, command: CommandObject) -> None:
    """Stop playback after N minutes (fall-asleep mode)."""
    global _sleep_task, _sleep_until
    arg = (command.args or "").strip().lower()
    if not arg:
        if _sleep_task:
            left = max(0, _sleep_until - asyncio.get_running_loop().time())
            await message.reply(
                f"😴 Sleep timer active — stopping in {left / 60:.0f} min. "
                "/sleep off to cancel."
            )
        else:
            await message.reply(
                "Usage: /sleep <time>  — stop playback after e.g. 45m, 1.5h\n"
                "  /sleep off — cancel"
            )
        return
    if arg in ("off", "cancel", "stop"):
        if _sleep_task:
            _sleep_task.cancel()
            _sleep_task = None
            await message.reply("⏰ Sleep timer cancelled")
        else:
            await message.reply("No sleep timer is set")
        return
    minutes = _parse_sleep(arg)
    if minutes is None:
        await message.reply("Can't parse that — try 30, 45m or 1.5h (max 24h)")
        return
    if _sleep_task:
        _sleep_task.cancel()
    _sleep_until = asyncio.get_running_loop().time() + minutes * 60
    _sleep_task = asyncio.create_task(_sleep_fire(message, minutes))
    await message.reply(f"😴 Will stop playback in {minutes} min (/sleep off to cancel)")


def _speed_text(speed: float) -> str:
    return f"⏩ Speed: {speed:g}× — pick:"


@router.message(Command("speed"))
async def cmd_speed(message: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip().rstrip("x×")
    if arg:
        try:
            val = float(arg)
        except ValueError:
            await message.reply(
                "Usage: /speed [value]  — e.g. /speed 1.5, or no arg for buttons"
            )
            return
        speed, err = await _ipc(lambda c: c.set_speed(val))
        await message.reply(err or f"⏩ Speed: {speed:g}×")
        return
    speed, err = await _ipc(lambda c: c.get_property("speed"))
    if err:
        await message.reply(err)
        return
    await message.reply(_speed_text(speed), reply_markup=speed_keyboard(speed))


@router.callback_query(F.data.startswith("spd:"))
async def cb_speed(query: CallbackQuery) -> None:
    val = float(query.data[len("spd:") :])
    speed, err = await _ipc(lambda c: c.set_speed(val))
    await query.answer(err.replace("❌ ", "") if err else f"{speed:g}×")
    if not err:
        try:
            await query.message.edit_text(_speed_text(speed), reply_markup=speed_keyboard(speed))
        except TelegramBadRequest:
            pass  # same speed tapped twice — nothing to update


# ── Screenshot ──────────────────────────────────────────────────────


def _take_screenshot(client: MpvClient) -> tuple[str, str]:
    """Save the current frame to a temp file; returns ``(path, caption)``.

    mpv's screenshot command can complete asynchronously (the IPC reply may
    arrive before the file hits disk), so poll briefly for the file.
    """
    path = Path(tempfile.gettempdir()) / f"tg-mpv-shot-{uuid.uuid4().hex}.jpg"
    client.screenshot_to_file(str(path))
    for _ in range(20):  # up to ~2s
        if path.is_file() and path.stat().st_size > 0:
            break
        time.sleep(0.1)
    title = client._safe_get("media-title") or "screenshot"
    pos = _fmt_time(client._safe_get("time-pos"))
    dur = _fmt_time(client._safe_get("duration"))
    return str(path), f"📸 {title} — {pos} / {dur}"


def _reply_kwargs(reply_to: int | None) -> dict[str, Any]:
    return {"reply_to_message_id": reply_to} if reply_to else {}


async def _send_chat_message(
    bot: Bot, chat_id: int, text: str, reply_to: int | None = None
) -> Message:
    return await bot.send_message(chat_id, text, **_reply_kwargs(reply_to))


async def send_screenshot(
    bot: Bot, chat_id: int, *, reply_to: int | None = None
) -> str | None:
    """Screenshot the current frame and send it to a Telegram chat.

    Shared by ``/shot``, the panel's 📸 button and the Mini App control.
    Returns the error text when capture failed, or ``None`` on success.
    """
    res, err = await _ipc(_take_screenshot)
    if err:
        await _send_chat_message(bot, chat_id, err, reply_to)
        return err
    path, caption = res
    shot = Path(path)
    if not shot.is_file() or shot.stat().st_size == 0:
        shot.unlink(missing_ok=True)
        err = "❌ mpv produced no screenshot (is video playing?)"
        await _send_chat_message(bot, chat_id, err, reply_to)
        return err
    try:
        await bot.send_photo(
            chat_id, FSInputFile(path), caption=caption, **_reply_kwargs(reply_to)
        )
    finally:
        shot.unlink(missing_ok=True)
    return None


async def _capture_and_send(target: Message) -> None:
    """Screenshot the current frame and reply with it to ``target``."""
    await send_screenshot(target.bot, target.chat.id, reply_to=target.message_id)


@router.message(Command("shot", "screenshot"))
async def cmd_shot(message: Message) -> None:
    await _capture_and_send(message)


# ── Record ──────────────────────────────────────────────────────────
# A single mpv ⇒ at most one active recording at a time.
_recording: dict | None = None


def _is_recording() -> bool:
    return _recording is not None


def _record_source(client: MpvClient) -> dict | None:
    """What's playing right now, as ffmpeg inputs. Raises MpvNotRunning if mpv
    is down (so _ipc surfaces the friendly error)."""
    src = client._safe_get("stream-open-filename") or client.get_property("path")
    if not src:
        return None
    return {
        "src": src,
        "pos": client._safe_get("time-pos") or 0,
        "dur": client._safe_get("duration") or 0,
        "video": bool(client._safe_get("width")),
        "vfmt": client._safe_get("video-format") or "",
        "name": client._safe_get("media-title") or client._safe_get("filename") or "recording",
    }


async def toggle_recording(
    bot: Bot,
    chat_id: int,
    secs: int = recorder.RECORD_MAX,
    start_secs: int | None = None,
    *,
    reply_to: int | None = None,
) -> tuple[bool, str | None]:
    """Start or stop recording the current media; returns ``(recording, error)``."""
    global _recording
    if _recording is not None:  # toggle off
        _recording["stop"].set()
        await _send_chat_message(bot, chat_id, "⏹ Stopping & sending the recording…", reply_to)
        return False, None
    info, err = await _ipc(_record_source)
    if err:
        await _send_chat_message(bot, chat_id, err, reply_to)
        return _recording is not None, err
    if not info:
        err = "⏹ Nothing is playing to record."
        await _send_chat_message(bot, chat_id, err, reply_to)
        return False, err
    is_http = str(info["src"]).startswith("http")
    not_downloaded_yet = False
    if start_secs is not None and not is_http:
        if info["dur"] and info["dur"] > 0 and start_secs >= info["dur"]:
            err = "❌ Start time is beyond the end of the track."
            await _send_chat_message(bot, chat_id, err, reply_to)
            return False, err
        not_downloaded_yet = start_secs > info["pos"] + 5
    ext = "mp4" if info["video"] else "ogg"
    out = str(Path(tempfile.gettempdir()) / f"tg-mpv-rec-{uuid.uuid4().hex}.{ext}")
    errlog = out + ".log"
    args = recorder.build_record_args(
        info["src"], info["pos"], info["dur"], info["video"], info["vfmt"], out, secs,
        start_secs=start_secs,
    )
    try:
        proc = await recorder.spawn(args, errlog)
    except Exception as exc:  # noqa: BLE001 — surface any spawn failure to the user
        err = f"❌ couldn't start recording: {exc}"
        await _send_chat_message(bot, chat_id, err, reply_to)
        return False, err
    kind = "video" if info["video"] else "audio"
    if start_secs is not None and not is_http:
        range_note = f"\n⏱ {_fmt_time(start_secs)} → {_fmt_time(start_secs + secs)}"
        if not_downloaded_yet:
            range_note += "\n⚠️ Start is ahead of playback — may be incomplete if not fully downloaded yet."
    elif start_secs is not None:
        range_note = f"\n(start offset ignored for live streams — recording {_fmt_time(secs)} from now)"
    else:
        range_note = ""
    status = await _send_chat_message(
        bot,
        chat_id,
        f"🔴 Recording {kind}: {html.escape(str(info['name'])[:60])}…{range_note}\n"
        "Send /record again (or tap ⏺ Stop) to finish.",
        reply_to,
    )
    _recording = {
        "proc": proc,
        "out": out,
        "errlog": errlog,
        "video": info["video"],
        "name": str(info["name"]),
        "stop": asyncio.Event(),
        "status": status,
        "bot": bot,
        "chat_id": chat_id,
        "start": time.time(),
    }
    asyncio.ensure_future(_record_watch())
    return True, None


async def _toggle_record(
    message: Message, secs: int = recorder.RECORD_MAX, start_secs: int | None = None
) -> None:
    """Start a recording of the current media, or stop & send the running one."""
    await toggle_recording(
        message.bot, message.chat.id, secs, start_secs, reply_to=message.message_id
    )


async def _record_watch() -> None:
    """Wait until the recording is stopped (toggle) or ffmpeg exits (cap reached),
    then remux + upload it."""
    global _recording
    rec = _recording
    if not rec:
        return
    proc = rec["proc"]
    while True:
        try:
            await asyncio.wait_for(rec["stop"].wait(), timeout=5)
        except TimeoutError:
            pass
        if rec["stop"].is_set() or proc.returncode is not None:
            break
    if proc.returncode is None:
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), 10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    _recording = None
    bot, chat_id = rec["bot"], rec["chat_id"]
    out, errlog = rec["out"], rec["errlog"]
    tail = ""
    try:
        tail = Path(errlog).read_text()[-600:]
    except OSError:
        pass
    Path(errlog).unlink(missing_ok=True)
    try:
        await rec["status"].delete()
    except Exception:
        pass
    if not (Path(out).exists() and Path(out).stat().st_size > 4096):
        logger.warning("recording produced no content. ffmpeg tail:\n%s", tail)
        Path(out).unlink(missing_ok=True)
        await bot.send_message(chat_id, "🚫 recording produced no content — check the logs.")
        return
    dur = _fmt_time(int(time.time() - rec["start"]))
    name = rec["name"][:60]
    try:
        if rec["video"]:
            await bot.send_video(
                chat_id,
                FSInputFile(out),
                caption=f"🎬 {name} · {dur}",
                supports_streaming=True,
            )
        else:
            await bot.send_voice(chat_id, FSInputFile(out), caption=f"🎙 {name} · {dur}")
    except Exception as exc:  # noqa: BLE001
        await bot.send_message(chat_id, f"🚫 couldn't send the recording: {exc}")
    finally:
        Path(out).unlink(missing_ok=True)


@router.message(Command("record", "rec"))
async def cmd_record(message: Message, command: CommandObject) -> None:
    start_secs = None
    secs = recorder.RECORD_MAX
    args = command.args.split() if command.args else []

    if len(args) >= 2:
        t0 = recorder.parse_time(args[0])
        t1 = recorder.parse_time(args[1])
        if t0 is None or t1 is None or t1 <= t0:
            await message.reply(
                "❌ Invalid times. Examples:\n"
                "• /record — record now\n"
                "• /record 30m — record for 30 minutes\n"
                "• /record 01:30:00 02:00:00 — clip from 1h30m to 2h"
            )
            return
        start_secs = t0
        secs = t1 - t0
    elif len(args) == 1:
        t = recorder.parse_time(args[0])
        if t is not None:
            secs = max(1, min(recorder.RECORD_MAX, t))

    await _toggle_record(message, secs, start_secs=start_secs)


# ── Status ──────────────────────────────────────────────────────────


def _fmt_time(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _status_text(client: MpvClient) -> str:
    """Build a human-readable now-playing summary. Raises MpvNotRunning."""

    def safe(name: str) -> Any:
        try:
            return client.get_property(name)
        except MpvError:
            return None

    title = safe("media-title") or safe("filename")
    if not title:
        return "⏹ Nothing playing"

    pos = _fmt_time(safe("time-pos"))
    dur = _fmt_time(safe("duration"))
    vol = safe("volume")
    paused = safe("pause")
    pct = safe("percent-pos")
    ppos = safe("playlist-pos-1")  # 1-based, -1/None if n/a
    pcount = safe("playlist-count")
    looping = safe("loop-playlist") not in (False, "no", None)

    state = "⏸ paused" if paused else "▶ playing"
    line2 = f"{state}   {pos} / {dur}"
    if isinstance(pct, (int, float)):
        line2 += f" ({pct:.0f}%)"
    parts = [f"🎬 {title}"]
    # Internet radio: the launcher forces media-title to the station name,
    # but the stream's ICY metadata still carries the live track.
    icy = safe("metadata/icy-title")
    if icy and icy != title:
        parts.append(f"🎵 {icy}")
    parts.append(line2)
    line3 = []
    if vol is not None:
        line3.append(f"🔊 {vol:.0f}")
    if isinstance(ppos, int) and ppos > 0 and isinstance(pcount, int) and pcount > 1:
        line3.append(f"▶ {ppos}/{pcount}")
    if looping:
        line3.append("🔁")
    if line3:
        parts.append("   ".join(line3))
    return "\n".join(parts)


def _panel_state(client: MpvClient) -> tuple[str, bool | None, str | None]:
    """Status text, current pause state, and mpv's current media path."""
    return _status_text(client), client._safe_get("pause"), client._safe_get("path")


_OVERVIEW_MAX = 320
_CAPTION_MAX = 1024


def _meta_heading(meta: metadata.MediaMeta) -> str:
    icon = "🎬" if meta.kind == "movie" else "📺"
    return f"{icon} {meta.heading}"


def _meta_detail_lines(meta: metadata.MediaMeta) -> list[str]:
    lines: list[str] = []
    facts: list[str] = []
    if meta.rating is not None:
        facts.append(f"⭐ {meta.rating:.1f}/10")
    if meta.runtime is not None:
        facts.append(f"⏱ {meta.runtime} min")
    if meta.genres:
        facts.append(", ".join(meta.genres[:3]))
    if facts:
        lines.append(" · ".join(facts))
    if meta.cast:
        lines.append("Cast: " + ", ".join(meta.cast[:5]))
    if meta.creators:
        role = "Director" if meta.kind == "movie" else "Creator"
        lines.append(f"{role}: " + ", ".join(meta.creators[:3]))
    return lines


def _short_text(value: str, limit: int = _OVERVIEW_MAX) -> str:
    text = " ".join(value.split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:")
    return f"{cut}…" if cut else text[:limit] + "…"


def _card_caption(meta: metadata.MediaMeta) -> str:
    caption = _meta_heading(meta)
    detail_lines = _meta_detail_lines(meta)
    if detail_lines:
        caption += "\n" + "\n".join(detail_lines)
    overview = _short_text(meta.overview, 500)
    if overview:
        caption += "\n\n" + overview
    return caption if len(caption) <= _CAPTION_MAX else caption[: _CAPTION_MAX - 1] + "…"


def _panel_caption(
    base: str, meta: metadata.MediaMeta, *, replace_title: bool = False
) -> str:
    heading = _meta_heading(meta)
    lines = base.splitlines() or [heading]
    if replace_title and meta.kind == "movie":
        lines[0] = heading
        insert_at = 1
    else:
        insert_at = 1 if len(lines) > 1 else len(lines)
        lines.insert(insert_at, heading)
        insert_at += 1
    detail_lines = _meta_detail_lines(meta)
    if detail_lines:
        lines[insert_at:insert_at] = detail_lines
    caption = "\n".join(lines).rstrip()
    overview = _short_text(meta.overview)
    if overview:
        caption += "\n\n" + overview
    if len(caption) > _CAPTION_MAX:
        caption = caption[: _CAPTION_MAX - 1].rstrip() + "…"
    return caption


async def _meta_and_poster(
    pl: playlists.Playlist | None,
) -> tuple[metadata.MediaMeta | None, Path | None]:
    if pl is None:
        return None, None
    settings = get_settings()
    meta = await metadata.resolve(settings, pl)
    if meta is None:
        return None, None
    return meta, await metadata.poster_file(settings, pl, meta)


def _playlist_from_m3u(path: Path) -> playlists.Playlist:
    """Rebuild the Playlist fields from a standard `<category>/playlists/...` path."""
    parent = path.parent
    subcategory = None
    if parent.name == "playlists":
        category = parent.parent.name
    elif parent.parent.name == "playlists":
        category, subcategory = parent.parent.parent.name, parent.name
    else:
        category = parent.name
    return playlists.Playlist(
        name=path.stem, category=category, path=path, subcategory=subcategory
    )


def _playlist_for_path(path: Path) -> playlists.Playlist | None:
    try:
        target = path.resolve()
    except OSError:
        target = path
    for pl in _all_playlists():
        try:
            if pl.path.resolve() == target:
                return pl
        except OSError:
            if pl.path == path:
                return pl
    return _playlist_from_m3u(path) if path.is_file() else None


async def _current_playlist(media_path: str | None) -> playlists.Playlist | None:
    if not media_path:
        return None
    def find() -> playlists.Playlist | None:
        # The newest history target is the playlist just launched; checking it
        # first avoids reading every .m3u (the media disk spins down).
        history = state.history(get_settings().state_file)
        if history and not history[0].is_url:
            target = Path(history[0].target)
            if target.suffix.lower() == ".m3u" and target.is_file():
                pl = _playlist_from_m3u(target)
                if metadata.playlist_for_media([pl], media_path) is not None:
                    return pl
        return metadata.playlist_for_media(_all_playlists(), media_path)
    return await asyncio.to_thread(find)


def _remember_live_panel(
    message: Any, *, photo: bool = False, poster: Path | None = None
) -> None:
    """Track the bot message that mirrors mpv state for all clients."""
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    message_id = getattr(message, "message_id", None)
    if not isinstance(chat_id, int) or not isinstance(message_id, int):
        return
    state.set_live_panel(
        get_settings().state_file,
        chat_id,
        message_id,
        photo=photo,
        poster=str(poster) if photo and poster else "",
    )


async def _panel_payload() -> tuple[
    str, InlineKeyboardMarkup, metadata.MediaMeta | None, Path | None
]:
    result, err = await _ipc(_panel_state)
    body, paused, media_path = result if result else (err, None, None)
    watched = await _watched_for_path(media_path)
    kb = now_playing_keyboard(
        paused,
        recording=_is_recording(),
        upload=get_settings().enable_upload,
        watched=watched,
    )
    meta, poster = await _meta_and_poster(await _current_playlist(media_path))
    caption = _panel_caption(body, meta, replace_title=True) if meta else body
    return caption, kb, meta, poster


def _panel_signature(client: MpvClient) -> tuple[Any, ...]:
    return (
        client._safe_get("media-title") or client._safe_get("filename"),
        client._safe_get("pause"),
        client._safe_get("volume"),
        client._safe_get("playlist-pos-1"),
        client._safe_get("playlist-count"),
        client._safe_get("loop-playlist"),
        client._safe_get("path"),
        client._safe_get("metadata/icy-title"),
    )


async def _send_new_panel(
    bot: Bot,
    chat_id: int,
    caption: str,
    kb: InlineKeyboardMarkup,
    meta: metadata.MediaMeta | None,
    poster: Path | None,
) -> Message | None:
    if meta is not None and poster is not None:
        try:
            return await bot.send_photo(
                chat_id=chat_id,
                photo=FSInputFile(poster),
                caption=caption,
                reply_markup=kb,
            )
        except TelegramBadRequest:
            pass  # bad/oversized poster — fall back to text
    return await bot.send_message(chat_id=chat_id, text=caption, reply_markup=kb)


async def start_live_panel(
    bot: Bot, chat_id: int, settings: Settings | None = None
) -> None:
    """Post a fresh now-playing panel for a playback started outside Telegram."""
    global _live_panel_sig, _live_panel_edited_at
    settings = settings or get_settings()
    old = state.live_panel(settings.state_file)
    if old is not None and old["chat_id"] == chat_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=old["message_id"])
        except Exception:  # noqa: BLE001 — old panel may already be gone
            pass
    for _ in range(6):  # let mpv finish mapping before rendering the first panel
        title, _ = await _ipc(
            lambda c: c._safe_get("media-title") or c._safe_get("filename")
        )
        if title:
            break
        await asyncio.sleep(0.5)
    caption, kb, meta, poster = await _panel_payload()
    sent = await _send_new_panel(bot, chat_id, caption, kb, meta, poster)
    if sent is None:
        return
    message_id = getattr(sent, "message_id", None)
    if isinstance(message_id, int):
        state.set_live_panel(
            settings.state_file,
            chat_id,
            message_id,
            photo=meta is not None and poster is not None,
            poster=str(poster) if meta is not None and poster is not None else "",
        )
    sig, _ = await _ipc(_panel_signature)
    _live_panel_sig = ("idle",) if sig is None else sig
    _live_panel_edited_at = time.monotonic()


async def sync_live_panel(
    bot: Bot, settings: Settings, *, force: bool = False
) -> bool:
    """Edit the tracked panel when mpv state changes; safe to call often."""
    global _live_panel_sig, _live_panel_edited_at
    panel = state.live_panel(settings.state_file)
    if panel is None:
        return False
    sig, _ = await _ipc(_panel_signature)
    sig_key = ("idle",) if sig is None else sig
    now = time.monotonic()
    if not force and sig_key == _live_panel_sig:
        if sig is None or now - _live_panel_edited_at < _LIVE_PANEL_POSITION_SECS:
            return False
    if sig is None:
        caption = "⏹ Nothing playing"
        kb = now_playing_keyboard(
            None,
            recording=_is_recording(),
            upload=settings.enable_upload,
            watched=None,
        )
        meta, poster = None, None
    else:
        caption, kb, meta, poster = await _panel_payload()
    photo = meta is not None and poster is not None
    poster_s = str(poster) if photo and poster is not None else ""
    chat_id, message_id = panel["chat_id"], panel["message_id"]
    try:
        if photo and panel["photo"]:
            if panel["poster"] == poster_s:
                await bot.edit_message_caption(
                    chat_id=chat_id,
                    message_id=message_id,
                    caption=caption,
                    reply_markup=kb,
                )
            else:
                await bot.edit_message_media(
                    chat_id=chat_id,
                    message_id=message_id,
                    media=InputMediaPhoto(
                        media=FSInputFile(poster), caption=caption
                    ),
                    reply_markup=kb,
                )
                state.set_live_panel(
                    settings.state_file,
                    chat_id,
                    message_id,
                    photo=True,
                    poster=poster_s,
                )
        elif not photo and not panel["photo"]:
            await bot.edit_message_text(
                text=caption,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=kb,
            )
        else:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
            sent = await _send_new_panel(
                bot, chat_id, caption, kb, meta, poster
            )
            sent_id = getattr(sent, "message_id", None)
            if not isinstance(sent_id, int):
                return False
            state.set_live_panel(
                settings.state_file,
                chat_id,
                sent_id,
                photo=photo,
                poster=poster_s,
            )
    except TelegramBadRequest as exc:
        text = str(exc)
        if "message is not modified" not in text:
            if "message to edit not found" in text or "message can't be edited" in text:
                state.clear_live_panel(settings.state_file, message_id=message_id)
            else:
                logger.warning("Live panel update failed: %s", exc)
            _live_panel_sig = None
            return False
    except Exception:  # noqa: BLE001 — panel decoration must not kill sync
        logger.exception("Live panel update failed")
        return False
    _live_panel_sig = sig_key
    _live_panel_edited_at = now
    return True


async def _send_panel(message: Message, *, edit: bool = False) -> None:
    """Render the now-playing panel (status text + transport buttons)."""
    caption, kb, meta, poster = await _panel_payload()
    if edit:
        if getattr(message, "photo", None):
            if meta is not None and poster is not None:
                try:
                    await message.edit_media(
                        InputMediaPhoto(media=FSInputFile(poster), caption=caption),
                        reply_markup=kb,
                    )
                    _remember_live_panel(message, photo=True, poster=poster)
                except TelegramBadRequest:
                    pass  # unchanged/unsupported media edit — keep the panel usable
            else:
                # A photo panel cannot become text in place; replace the message so
                # playback without metadata never shows the previous film's poster.
                try:
                    sent = await message.answer(caption, reply_markup=kb)
                    await message.delete()
                    _remember_live_panel(sent)
                except TelegramBadRequest:
                    pass
        else:
            try:
                await message.edit_text(caption, reply_markup=kb)
                _remember_live_panel(message)
            except TelegramBadRequest:
                pass  # "message is not modified" when nothing changed — ignore
        return
    if meta is not None and poster is not None:
        try:
            sent = await message.reply_photo(
                FSInputFile(poster), caption=caption, reply_markup=kb
            )
            _remember_live_panel(sent, photo=True, poster=poster)
            return
        except TelegramBadRequest:
            pass  # bad/oversized poster — fall back to text
    sent = await message.reply(caption, reply_markup=kb)
    _remember_live_panel(sent)


@router.message(Command("info", "status", "panel"))
async def cmd_info(message: Message) -> None:
    await _send_panel(message)


async def panel_markup() -> InlineKeyboardMarkup:
    """Current transport keyboard — pause/watched state fetched best-effort.

    Used by the short "▶ Playing: …" confirmations so every playback-started
    message carries the controls (WarMusicBot's control_panel behaviour); an
    unreachable mpv just renders the neutral ``⏯`` toggle. Shared with the
    IPTV card and the notification listener.
    """
    result, _ = await _ipc(lambda c: (c._safe_get("pause"), c._safe_get("path")))
    paused, media_path = result if result else (None, None)
    watched = await _watched_for_path(media_path)
    return now_playing_keyboard(
        paused if isinstance(paused, bool) else None,
        recording=_is_recording(),
        upload=get_settings().enable_upload,
        watched=watched,
    )


async def _reply_playing(
    message: Message, text: str, *, pl: playlists.Playlist | None = None
) -> None:
    """Reply with ``text`` plus the transport panel (poster photo if known)."""
    meta, poster = await _meta_and_poster(pl)
    kb = await panel_markup()
    if meta is not None and poster is not None:
        try:
            sent = await message.reply_photo(
                FSInputFile(poster),
                caption=_panel_caption(text, meta),
                reply_markup=kb,
            )
            _remember_live_panel(sent, photo=True, poster=poster)
            return
        except TelegramBadRequest:
            pass  # bad/oversized poster — fall back to text
    sent = await message.reply(text, reply_markup=kb)
    _remember_live_panel(sent)


async def _edit_playing(message: Message, text: str) -> None:
    """Edit ``message`` into ``text`` plus the transport panel."""
    try:
        await message.edit_text(text, reply_markup=await panel_markup())
        _remember_live_panel(message)
    except TelegramBadRequest:
        pass  # "message is not modified" when nothing changed — ignore


# ── Upload what's playing ───────────────────────────────────────────
# One transfer at a time: the local disk/bandwidth is shared and a second tap
# on 📥 should not start a duplicate download of the same thing.
_upload_lock = asyncio.Lock()
_UPLOAD_HEARTBEAT_SECS = 4


def _upload_probe(c: MpvClient) -> dict:
    """mpv's view of the current item (best-effort extras for the caption)."""
    return {
        "path": c.get_property("path"),
        "title": c._safe_get("media-title"),
        "duration": c._safe_get("duration"),
        "width": c._safe_get("width"),
        "height": c._safe_get("height"),
    }


async def _edit_status(note: Message, text: str) -> None:
    try:
        await note.edit_text(text)
    except TelegramBadRequest:
        pass  # unchanged text / message gone


async def _upload_current(target: Message) -> None:
    """Send the playing item to the chat: library files directly, streams via
    yt-dlp first (live progress bar), then a heartbeat while Telegram receives it."""
    if _upload_lock.locked():
        await target.reply("⏳ An upload is already in progress — wait for it to finish.")
        return
    async with _upload_lock:
        settings = get_settings()
        # mpv may have exited (movie watched to the end): that's fine, the
        # last-played history still says what to send.
        probe, _ = await _ipc(_upload_probe)
        probe = probe or {}
        entries = state.history(settings.state_file)
        src = download.resolve_source(
            probe.get("path"), entries[0].target if entries else None
        )
        if src is None:
            await target.reply(
                "❌ Nothing to upload — play a movie/link first (multi-episode playlists "
                "need the episode playing, so mpv knows which file)."
            )
            return
        if src.kind == "missing":
            await target.reply(
                f"❌ That file is gone from the server: {Path(src.value).name}\n"
                "It was deleted or moved, or the media disk isn't mounted."
            )
            return
        title = (probe.get("title") or (entries[0].name if entries else "") or "video")[:100]
        note = await target.reply(
            "📥 Preparing…"
            if src.kind == "file"
            else "📥 Streams aren't saved on disk, so I'm downloading the whole video first — "
            "it will be sent here as soon as the download finishes. Playback isn't affected."
        )
        workdir: Path | None = None
        try:
            if src.kind == "file":
                path = Path(src.value)
            else:
                workdir = download.make_workdir()

                async def on_progress(info: dict) -> None:
                    if info.get("stage") == "merging":
                        await _edit_status(note, "🔧 Merging video + audio…")
                        return
                    bar = download.render_progress_bar(info["percent"])
                    pct = f"{info['percent']:.0f}%" if info["percent"] is not None else "…"
                    await _edit_status(
                        note,
                        f"📥 Downloading {bar} {pct}\n{info['speed']} · ETA {info['eta']}\n"
                        "Will be sent here when the download is done.",
                    )

                path = await download.download(settings, src.value, workdir, on_progress)

            size = path.stat().st_size
            limit = download.upload_limit(settings)
            if size > limit:
                hint = (
                    ""
                    if settings.api_server_url
                    else " Set API_SERVER_URL to a local Bot API server to raise the limit to 2 GB."
                )
                await _edit_status(
                    note,
                    f"❌ {size / 1048576:.0f} MB is over the {limit // 1048576} MB upload "
                    f"limit.{hint}",
                )
                return

            hb = asyncio.create_task(_upload_heartbeat(note, size))
            try:
                bot = target.bot
                as_video = path.suffix.lower() in download.VIDEO_EXTS
                caption = f"🎬 {title}"
                if as_video:
                    dur, w, h = probe.get("duration"), probe.get("width"), probe.get("height")
                    await bot.send_video(
                        target.chat.id,
                        FSInputFile(path),
                        caption=caption,
                        supports_streaming=True,
                        duration=int(dur) if dur else None,
                        width=int(w) if w else None,
                        height=int(h) if h else None,
                        request_timeout=3600,
                    )
                else:  # mkv/avi/… don't play inline — send as a file
                    await bot.send_document(
                        target.chat.id, FSInputFile(path), caption=caption, request_timeout=3600
                    )
            finally:
                hb.cancel()
            try:
                await note.delete()
            except TelegramBadRequest:
                pass
        except download.DownloadError as exc:
            await _edit_status(note, f"❌ Download failed: {exc}")
        except FileNotFoundError:
            await _edit_status(
                note,
                "❌ The file was removed from the server before it could be sent — "
                "it may have been cleaned up. Start it again and retry.",
            )
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                await _edit_status(note, "❌ The server is out of disk space — free some and retry.")
            else:
                logger.exception("upload I/O error")
                await _edit_status(note, f"❌ Upload failed: {exc}")
        except Exception as exc:  # noqa: BLE001 — surface to the user, never hang
            logger.exception("upload failed")
            await _edit_status(note, f"❌ Upload failed: {exc}")
        finally:
            if workdir is not None:
                shutil.rmtree(workdir, ignore_errors=True)


async def _upload_heartbeat(note: Message, size: int) -> None:
    """Elapsed time + size while Telegram receives the file (no real %)."""
    start = time.monotonic()
    while True:
        await _edit_status(
            note,
            f"📤 Uploading… {int(time.monotonic() - start)}s · {size / 1048576:.0f} MB",
        )
        await asyncio.sleep(_UPLOAD_HEARTBEAT_SECS)


@router.callback_query(F.data.startswith("ctl:"))
async def cb_ctl(query: CallbackQuery) -> None:
    action = query.data[len("ctl:") :]
    if action == "close":  # drop this panel — no IPC involved
        await query.answer()
        try:
            await query.message.delete()
        except TelegramBadRequest:
            pass  # already deleted
        message_id = getattr(query.message, "message_id", None)
        if isinstance(message_id, int):
            state.clear_live_panel(get_settings().state_file, message_id=message_id)
        return
    if action == "snap":  # screenshot the current frame into the chat
        await query.answer("📸 capturing…")
        await _capture_and_send(query.message)
        return
    if action == "upload" and not get_settings().enable_upload:
        await query.answer("📥 upload is disabled (ENABLE_UPLOAD=false)", show_alert=True)
        return
    if action == "upload":  # download (if a stream) + send to the chat, with progress
        await query.answer("📥 preparing…")
        await _upload_current(query.message)
        return
    if action == "record":  # start/stop is async + stateful, not a simple IPC call
        await query.answer("⏹ stopping…" if _is_recording() else "⏺ recording…")
        await _toggle_record(query.message)
        await _send_panel(query.message, edit=True)
        return
    if action == "watched":  # flip local watch-state flag for the current file
        media_path, err = await _ipc(lambda c: c._safe_get("path"))
        if err or not media_path:
            await query.answer(err or "Nothing playing", show_alert=True)
            return
        watched = await asyncio.to_thread(_toggle_watched_state, str(media_path))
        if watched is None:
            await query.answer("Only local media has watch state", show_alert=True)
            return
        await query.answer("✅ Marked watched" if watched else "↩ Marked unwatched")
        await _send_panel(query.message, edit=True)
        return
    fn = CTL_ACTIONS.get(action)  # the table remote POST /ctl shares
    if fn is None:
        await query.answer()
        return
    _, err = await _ipc(fn)
    await query.answer(err.replace("❌ ", "") if err else "✓")
    await _send_panel(query.message, edit=True)


# ── Browse / play ───────────────────────────────────────────────────


_cache: list[playlists.Playlist] | None = None


def _all_playlists(*, refresh: bool = False) -> list[playlists.Playlist]:
    """Discovered playlists, cached.

    The media library lives on a spinning external disk, so re-scanning on
    every button tap can stall (drive spin-up). We scan on the explicit
    entry points (``/library``, ``/play``, ``/doctor``) and reuse the
    cached list for callback navigation — which also keeps the global indices
    encoded in button callbacks stable for the duration of a browse session.
    """
    global _cache
    if refresh or _cache is None:
        _cache = playlists.discover(get_settings().playlist_dirs)
    return _cache


def refresh_cache() -> None:
    """Force a re-scan of the playlist cache (used by the auto-scan loop)."""
    _all_playlists(refresh=True)


def _continue_label() -> str | None:
    entries = state.history(get_settings().state_file)
    if not entries:
        return None
    e = entries[0]
    return e.name if e.is_url else playlists.prettify(e.name)


def _watch_db() -> Path:
    return watch_state.db_path(get_settings().state_file)


def _toggle_watched_state(media_path: str) -> bool | None:
    target = state.active_local_target(get_settings().state_file, media_path)
    return watch_state.toggle_watched(_watch_db(), media_path, target)


async def _watched_for_path(media_path: str | None) -> bool | None:
    if not media_path:
        return None
    return await asyncio.to_thread(
        watch_state.watched_status, _watch_db(), media_path
    )


async def _continue_watching_entries(limit: int | None = 3):
    return await asyncio.to_thread(
        watch_state.continue_watching, _watch_db(), limit
    )


def _library_keyboard(pls: list[playlists.Playlist], entries):
    continue_label = None if entries else _continue_label()
    return categories_keyboard(
        pls, continue_label=continue_label, continue_entries=entries
    )


@router.message(Command("mini", "app"))
async def cmd_mini(message: Message) -> None:
    """Open the Telegram Mini App (library + remote control)."""
    settings = get_settings()
    url = settings.mini_app_url
    if not url:
        await message.reply(
            "📱 Mini App is off — set MINI_APP_URL to its public HTTPS URL "
            "(for example https://your-host/mini/) and restart the bot."
        )
        return
    if not is_mini_app_url(url):
        await message.reply(
            "📱 MINI_APP_URL must be an HTTPS URL ending in /mini/ "
            "(Telegram requires HTTPS for Mini Apps)."
        )
        return
    rows = [[InlineKeyboardButton(text="Open Mini App", web_app=WebAppInfo(url=url))]]
    bot_token = getattr(settings, "bot_token", "")
    user = getattr(message, "from_user", None)
    if bot_token and user is not None:
        token = make_browser_token(user.id, bot_token)
        browser_url = f"{url.rstrip('/')}/auth?token={quote(token, safe='')}"
        rows.append([InlineKeyboardButton(text="Open in browser", url=browser_url)])
    await message.reply(
        "📱 Open the Mini App:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.message(Command("library", "browse"))
async def cmd_list(message: Message) -> None:
    pls = await asyncio.to_thread(_all_playlists, refresh=True)
    entries = await _continue_watching_entries()
    text = (
        f"📋 {len(pls)} playlists — pick a category:"
        if pls
        else "📋 Library — pick a category (or Radio):"
    )
    await message.reply(text, reply_markup=_library_keyboard(pls, entries))


@router.callback_query(F.data == "noop")
async def cb_noop(query: CallbackQuery) -> None:
    await query.answer()


@router.callback_query(F.data == "cats")
async def cb_categories(query: CallbackQuery) -> None:
    pls = await asyncio.to_thread(_all_playlists)
    entries = await _continue_watching_entries()
    text = (
        f"📋 {len(pls)} playlists — pick a category:"
        if pls
        else "📋 Library — pick a category (or Radio):"
    )
    await query.message.edit_text(
        text,
        reply_markup=_library_keyboard(pls, entries),
    )
    await query.answer()


@router.callback_query(F.data.startswith("cw:"))
async def cb_continue(query: CallbackQuery) -> None:
    token = query.data[len("cw:") :]
    if not re.fullmatch(r"[0-9a-f]{16}", token):
        await query.answer("Invalid button", show_alert=True)
        return
    entries = await _continue_watching_entries(limit=None)
    entry = next((e for e in entries if e.token == token), None)
    if entry is None:
        await query.answer("Continue list changed — run /library again", show_alert=True)
        return
    await query.answer(entry.display[:60])
    await _replay(query.message, entry.target)


@router.callback_query(F.data.startswith("c:"))
async def cb_category(query: CallbackQuery) -> None:
    # c:<ci>  → subcat menu (if any) or playlist page 0
    # c:<ci>:<page>  → flat-category playlist page
    parts = query.data.split(":")
    pls = await asyncio.to_thread(_all_playlists)
    cats = keyboards.categories(pls)
    ci = int(parts[1])
    if not (0 <= ci < len(cats)):
        await query.answer("Category no longer available", show_alert=True)
        return
    cat = cats[ci]
    if len(parts) == 2 and has_subcategories(pls, cat):
        await query.message.edit_text(
            f"{cat} — pick a section:",
            reply_markup=subcategories_keyboard(pls, ci),
        )
    else:
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        await query.message.edit_text(
            f"{cat} — tap to play:",
            reply_markup=playlists_keyboard(pls, ci, None, page),
        )
    await query.answer()


@router.callback_query(F.data.startswith("s:"))
async def cb_subcategory(query: CallbackQuery) -> None:
    # s:<ci>:<si>[:<page>]
    parts = query.data.split(":")
    pls = await asyncio.to_thread(_all_playlists)
    cats = keyboards.categories(pls)
    ci = int(parts[1])
    if not (0 <= ci < len(cats)):
        await query.answer("Section no longer available", show_alert=True)
        return
    cat = cats[ci]
    subs = keyboards.subcategories(pls, cat)
    si = int(parts[2])
    if not (0 <= si < len(subs)):
        await query.answer("Section no longer available", show_alert=True)
        return
    page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
    await query.message.edit_text(
        f"{cat} / {keyboards.prettify(subs[si])} — tap to play:",
        reply_markup=playlists_keyboard(pls, ci, si, page),
    )
    await query.answer()


def _callback_index(data: str, prefix: str) -> int | None:
    raw = data[len(prefix) :]
    return int(raw) if raw.isdigit() else None


@router.callback_query(F.data.startswith("pl:"))
async def cb_play(query: CallbackQuery) -> None:
    idx = _callback_index(query.data, "pl:")
    if idx is None:
        await query.answer("Invalid button", show_alert=True)
        return
    pls = await asyncio.to_thread(_all_playlists)
    if not (0 <= idx < len(pls)):
        await query.answer("Playlist no longer available", show_alert=True)
        return
    pl = pls[idx]
    await query.answer()  # ack before metadata HTTP/poster I/O
    meta, poster = await _meta_and_poster(pl)
    if (
        meta is not None
        and poster is not None
        and await _send_media_card(query, metadata.playlist_token(pl.path), meta, poster)
    ):
        return
    _remember_chat(query.message)
    await player.play_async(get_settings(), pl.path)
    await _reply_playing(query.message, f"▶ Playing: {pl.display}", pl=pl)


async def _send_media_card(
    query: CallbackQuery, token: str, meta: metadata.MediaMeta, poster: Path
) -> bool:
    """Send the photo card for a matched movie/show; False if Telegram refuses it."""
    try:
        await query.message.reply_photo(
            FSInputFile(poster),
            caption=_card_caption(meta),
            reply_markup=media_card_keyboard(token),
        )
        return True
    except TelegramBadRequest:
        return False


@router.callback_query(F.data.startswith("mplay:"))
async def cb_media_play(query: CallbackQuery) -> None:
    token = query.data[len("mplay:") :]
    if not re.fullmatch(r"[0-9a-f]{16}", token):
        await query.answer("Invalid button", show_alert=True)
        return
    pls = await asyncio.to_thread(_all_playlists)
    pl = next((p for p in pls if metadata.playlist_token(p.path) == token), None)
    if pl is None:
        await query.answer("Playlist no longer available", show_alert=True)
        return
    await query.answer(f"▶ {pl.display[:60]}")
    _remember_chat(query.message)
    await player.play_async(get_settings(), pl.path)
    meta, poster = await _meta_and_poster(pl)
    kb = await panel_markup()
    base = f"▶ Playing: {pl.display}"
    caption = _panel_caption(base, meta) if meta else base
    if getattr(query.message, "photo", None):
        try:
            await query.message.edit_caption(caption=caption, reply_markup=kb)
            _remember_live_panel(
                query.message,
                photo=meta is not None and poster is not None,
                poster=poster,
            )
            return
        except TelegramBadRequest:
            pass
    if meta is not None and poster is not None:
        try:
            sent = await query.message.reply_photo(
                FSInputFile(poster), caption=caption, reply_markup=kb
            )
            _remember_live_panel(sent, photo=True, poster=poster)
            return
        except TelegramBadRequest:
            pass
    sent = await query.message.reply(base, reply_markup=kb)
    _remember_live_panel(sent)


@router.callback_query(F.data == "mback")
async def cb_media_back(query: CallbackQuery) -> None:
    try:
        await query.message.delete()
    except TelegramBadRequest:
        pass
    await query.answer()


@router.message(Command("play", "mpv"))
async def cmd_play(message: Message, command: CommandObject) -> None:
    query = (command.args or "").strip()
    if not query:
        await message.reply(
            "Usage:\n"
            "  /play <number>  — play by number\n"
            "  /play <name>    — search and play\n"
            "  /library           — browse with buttons"
        )
        return
    pls = await asyncio.to_thread(_all_playlists, refresh=True)
    pl = playlists.find(pls, query)
    if pl is None:
        await message.reply(f"❌ No playlist matching '{query}'. Try /library")
        return
    _remember_chat(message)
    await player.play_async(get_settings(), pl.path)
    await _reply_playing(message, f"▶ Playing: {pl.display}", pl=pl)


@router.message(Command("last", "continue"))
async def cmd_last(message: Message) -> None:
    """Relaunch the last-played playlist or URL (mpv restores the position)."""
    last = state.last_played(get_settings().state_file)
    if last is None:
        await message.reply("❌ No watch history yet — play something first.")
        return
    await _replay(message, last)


def _remember_chat(message: Message) -> None:
    """Point playback notifications at the chat that started playback."""
    state.set_notify_chat(get_settings().state_file, message.chat.id)


async def _replay(message: Message, target: str) -> None:
    """Launch a history target — URL, playlist or media file — the right way.

    The distinction matters: playlists go to mpv as ``--playlist=…``, but a
    media file (e.g. a downloaded Telegram video) handed to that flag makes
    mpv parse the video bytes as a playlist and play nothing. URLs resume
    from the listener's last position checkpoint.
    """
    station = next(((n, u) for n, u in get_settings().radio_stations if u == target), None)
    if station is not None:  # radio retunes directly — no probe, no resume
        name, url = station
        _remember_chat(message)
        await asyncio.to_thread(player.play_radio, get_settings(), url, name)
        await _reply_playing(message, f"📻 Tuned to {name}")
        return
    if target.startswith(("http://", "https://")):
        entry = next(
            (e for e in state.history(get_settings().state_file) if e.target == target),
            None,
        )
        start = float(entry.pos) if entry and entry.pos > 30 else None
        await _play_url(message, target, start=start)
        return
    _remember_chat(message)
    path = Path(target)
    title = playlists.prettify(path.stem)
    if path.suffix.lower() == ".m3u":
        await player.play_async(get_settings(), path)
        pl = await asyncio.to_thread(_playlist_for_path, path)
        await _reply_playing(message, f"▶ Playing: {title}", pl=pl)
        return
    await player.play_file_async(get_settings(), path, path.stem)
    await _reply_playing(message, f"▶ Playing: {title}")


@router.message(Command("notify"))
async def cmd_notify(message: Message) -> None:
    """Toggle the episode-finished / playlist-done notifications."""
    sf = get_settings().state_file
    enabled = not state.notify_enabled(sf)
    state.set_notify_enabled(sf, enabled)
    await message.reply(
        "🔔 Playback notifications ON — I'll message when an episode ends"
        if enabled
        else "🔕 Playback notifications OFF"
    )


@router.message(Command("history", "recent"))
async def cmd_history(message: Message) -> None:
    entries = state.history(get_settings().state_file)
    if not entries:
        await message.reply("❌ No watch history yet — play something first.")
        return
    await message.reply(
        f"🕘 Last {len(entries)} played — tap to replay:",
        reply_markup=history_keyboard(entries),
    )


@router.callback_query(F.data.startswith("h:"))
async def cb_history(query: CallbackQuery) -> None:
    i = int(query.data[len("h:") :])
    entries = state.history(get_settings().state_file)
    if not (0 <= i < len(entries)):
        await query.answer("History changed — run /history again", show_alert=True)
        return
    target = entries[i].target
    await query.answer(f"▶ {entries[i].name[:60]}")
    await _replay(query.message, target)
    # _replay calls record_last_played, which moves the entry to index 0.
    # Refresh the keyboard so remaining buttons reflect the new order.
    updated = state.history(get_settings().state_file)
    try:
        await query.message.edit_reply_markup(reply_markup=history_keyboard(updated, 0))
    except Exception:
        pass




@router.callback_query(F.data.startswith("hcp:"))
async def cb_history_copy(query: CallbackQuery) -> None:
    i = int(query.data[len("hcp:"):])
    entries = state.history(get_settings().state_file)
    if not (0 <= i < len(entries)):
        await query.answer("History changed", show_alert=True)
        return
    await query.answer()
    await query.message.reply(f"`{entries[i].target}`", parse_mode="Markdown")

@router.callback_query(F.data.startswith("hdel:"))
async def cb_history_delete(query: CallbackQuery) -> None:
    parts = query.data[len("hdel:"):].split(":")
    i, pg = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    sf = get_settings().state_file
    entries = state.history(sf)
    if not (0 <= i < len(entries)):
        await query.answer("Already gone", show_alert=True)
        return
    name = entries[i].name
    state.delete_history_entry(sf, entries[i].target)
    remaining = state.history(sf)
    if remaining:
        pg = min(pg, page_count(len(remaining)) - 1)
        await query.message.edit_reply_markup(reply_markup=history_keyboard(remaining, pg))
    else:
        await query.message.edit_text("🕘 History is now empty.")
    await query.answer(f"Removed: {name[:50]}")


@router.callback_query(F.data.startswith("hp:"))
async def cb_history_page(query: CallbackQuery) -> None:
    pg = int(query.data[len("hp:"):])
    entries = state.history(get_settings().state_file)
    if not entries:
        await query.answer("History is empty", show_alert=True)
        return
    await query.message.edit_reply_markup(reply_markup=history_keyboard(entries, pg))
    await query.answer()

SEARCH_PROMPT = "🔍 Reply with a title to search the library (e.g. 'docker' or 'tutorials docker')"


@router.message(Command("search", "find"))
async def cmd_search(message: Message, command: CommandObject) -> None:
    """Search playlists and show every hit as a play button.

    Unlike ``/play <name>`` (plays the *first* match), this lists all
    matches. A leading category name scopes the search:
    ``/search tutorials docker``.
    """
    raw = (command.args or "").strip()
    if not raw:
        await message.reply(
            "Usage:\n"
            "  /search <text>             — search all playlists\n"
            "  /search <category> <text>  — search one category\n"
            "                e.g. /search tutorials docker"
        )
        return
    await _run_search(message, raw)


@router.callback_query(F.data == "lsearch")
async def cb_library_search(query: CallbackQuery) -> None:
    """🔍 button in /library: prompt for text; the reply is handled below."""
    await query.message.answer(
        SEARCH_PROMPT, reply_markup=ForceReply(input_field_placeholder="title…")
    )
    await query.answer()


@router.message(F.text, F.reply_to_message.text == SEARCH_PROMPT)
async def on_search_reply(message: Message) -> None:
    text = (message.text or "").strip()
    if text and not text.startswith("/"):
        await _run_search(message, text)


async def _run_search(message: Message, raw: str) -> None:
    pls = await asyncio.to_thread(_all_playlists, refresh=True)

    # A first word naming a category scopes the search to it.
    category: str | None = None
    text = raw
    head, _, rest = raw.partition(" ")
    cats = {c.lower(): c for c in keyboards.categories(pls)}
    if rest.strip() and head.lower() in cats:
        category, text = cats[head.lower()], rest.strip()

    indices = playlists.search(pls, text, category=category)
    scope = f" in {category}" if category else ""
    if not indices:
        await message.reply(f"❌ Nothing matching '{text}'{scope}. Try /library")
        return
    title = f"🔍 {len(indices)} match(es) for '{text}'{scope} — tap to play:"
    if len(indices) > keyboards.MAX_SEARCH_RESULTS:
        title += f"\nShowing the first {keyboards.MAX_SEARCH_RESULTS} — refine your search."
    await message.reply(title, reply_markup=search_results_keyboard(pls, indices))


@router.message(Command("yt", "youtube"))
async def cmd_yt(message: Message, command: CommandObject) -> None:
    """Search YouTube and offer the top hits as tap-to-play buttons."""
    query = (command.args or "").strip()
    if not query:
        await message.reply("Usage: /yt <search terms>  — top results, tap to play")
        return
    note = await message.reply(f"🔎 Searching YouTube for '{query}'…")
    try:
        results = await asyncio.to_thread(player.search_youtube, get_settings(), query)
    except player.UrlPlaybackError as exc:
        await note.edit_text(f"❌ Search failed: {exc}")
        return
    caption = f"🔎 Results for '{query}' — tap to play:"
    kb = yt_results_keyboard(results)
    # Lead with the top hit's thumbnail (Telegram fetches the URL itself);
    # a text message can't become a photo, so replace the placeholder.
    thumb = results[0].get("thumb")
    if thumb:
        try:
            await message.reply_photo(thumb, caption=caption, reply_markup=kb)
            await note.delete()
            return
        except TelegramBadRequest:
            pass  # bad/oversized thumbnail — fall back to plain text
    await note.edit_text(caption, reply_markup=kb)


@router.callback_query(F.data.startswith("yt:"))
async def cb_yt(query: CallbackQuery) -> None:
    video_id = query.data[len("yt:") :]
    await query.answer("▶ Starting…")
    await _play_url(query.message, f"https://www.youtube.com/watch?v={video_id}")


# ── Telegram media files ────────────────────────────────────────────

_FILES_DIR = Path(tempfile.gettempdir()) / "tg-mpv-files"
# A TELEGRAM_LOCAL-mode Bot API server returns paths under this prefix.
_LOCAL_API_PREFIX = "/var/lib/telegram-bot-api"
# getFile doesn't answer until the server has pulled the whole file from
# Telegram's datacenter — minutes for a 2 GB video, so not the default 60s.
_FILE_TIMEOUT = 1800


def _local_api_path(file_path: str) -> Path | None:
    """Map a TELEGRAM_LOCAL getFile path to the host bind mount (if set)."""
    files_dir = get_settings().api_local_files_dir
    if files_dir and file_path.startswith(_LOCAL_API_PREFIX):
        return Path(file_path.replace(_LOCAL_API_PREFIX, files_dir, 1)).expanduser()
    return None


# Media dirs the local Bot API server creates per token; its bookkeeping
# (binlogs etc.) lives outside these and is never touched.
_MEDIA_SUBDIRS = {"videos", "documents", "music", "animations", "video_notes", "voice"}


def _prune_api_files(current: Path) -> None:
    """Delete previously fetched Telegram media, keeping ``current``.

    With a TELEGRAM_LOCAL server, files land on disk and nothing ever
    removes them — every forwarded movie would stay forever. The server
    re-downloads on demand, so old media is a pure disk leak. Failures are
    logged, never fatal (e.g. ACLs missing on someone else's setup).
    """
    if current.parent.name not in _MEDIA_SUBDIRS:
        return  # not a server media path — nothing to manage
    removed = 0
    for sub in current.parent.parent.iterdir():
        if not sub.is_dir() or sub.name not in _MEDIA_SUBDIRS:
            continue
        for f in sub.iterdir():
            if f.is_file() and f != current:
                try:
                    f.unlink()
                    removed += 1
                except OSError as exc:
                    logger.warning("Could not prune %s: %s", f, exc)
    if removed:
        logger.info("Pruned %d old Telegram media file(s)", removed)


async def _fetch_media(message: Message, media: Any, dest: Path) -> Path:
    """Make the file playable locally; returns the path mpv should open.

    With a TELEGRAM_LOCAL server the file already lands on our disk — play
    it from there instead of copying gigabytes through /tmp (tmpfs = RAM).
    """
    file = await message.bot.get_file(media.file_id, request_timeout=_FILE_TIMEOUT)
    local = _local_api_path(file.file_path or "")
    if local is not None and local.is_file():
        return local
    await message.bot.download_file(file.file_path, destination=dest, timeout=_FILE_TIMEOUT)
    return dest


@router.message(F.video | F.audio | F.document)
async def msg_media_file(message: Message) -> None:
    """Send/forward a video or audio file → it plays on the TV."""
    media = message.video or message.audio or message.document
    if message.document and not (
        (message.document.mime_type or "").startswith(("video/", "audio/"))
    ):
        return  # not a media document — none of our business
    name = Path(getattr(media, "file_name", None) or f"file-{media.file_unique_id}.mp4").name
    size_mb = (media.file_size or 0) / 1_000_000
    note = await message.reply(f"⬇️ Fetching {name} ({size_mb:.0f} MB)…")

    _FILES_DIR.mkdir(exist_ok=True)
    for old in _FILES_DIR.iterdir():  # one file plays at a time — drop the previous
        old.unlink(missing_ok=True)

    task = asyncio.create_task(_fetch_media(message, media, _FILES_DIR / name))
    started = time.monotonic()
    while True:  # live elapsed while Telegram transfers a big file
        done, _ = await asyncio.wait({task}, timeout=4)
        if done:
            break
        try:
            await note.edit_text(
                f"⬇️ Fetching {name} ({size_mb:.0f} MB)… {time.monotonic() - started:.0f}s"
            )
        except TelegramBadRequest:
            pass
    try:
        path = task.result()
    except Exception as exc:  # noqa: BLE001 — surface the reason (e.g. 20MB API cap)
        hint = (
            "\nFiles over 20 MB need a local Bot API server (API_SERVER_URL)."
            if not get_settings().api_server_url and size_mb > 19
            else ""
        )
        await note.edit_text(f"❌ Download failed: {exc}{hint}")
        return

    _remember_chat(message)
    title = Path(name).stem
    await player.play_file_async(get_settings(), path, title)
    await _edit_playing(note, f"▶ Playing: {title}")
    await asyncio.to_thread(_prune_api_files, path)  # old media = disk leak


# Anchored and whitespace-free: only a message that *is* a URL triggers
# playback, and the scheme anchor means it can never be parsed as an mpv flag.
_URL_RE = re.compile(r"^https?://\S+$")


_STAGE_TEXT = {
    "resolving": "⏳ Resolving link…",
    "retrying": "⏳ Retrying…",
    "escalating": "🍪 Site wants sign-in — retrying with browser cookies…",
    "subs": "💬 Fetching subtitles…",
    "browser": "🌐 No extractor matched — sniffing the page in a headless browser…",
    "starting": "▶ Starting playback…",
}
_SPINNER = "◔◑◕●"


# Entries of the most recently probed listing page (ple:<i> callbacks).
_listing_cache: list[dict] = []


async def _offer_listing(note: Message, url: str) -> bool:
    """If ``url`` is a listing yt-dlp understands, offer its entries."""
    entries = await asyncio.to_thread(player.probe_listing, get_settings(), url)
    if not entries:
        return False
    _listing_cache[:] = entries
    try:
        await note.edit_text(
            f"📜 That's a listing page — first {len(entries)} entries, tap to play:",
            reply_markup=listing_keyboard(entries),
        )
    except TelegramBadRequest:
        pass
    return True


async def _play_url(message: Message, url: str, start: float | None = None) -> None:
    _remember_chat(message)
    note = await message.reply(_STAGE_TEXT["resolving"])
    stage = {"name": "resolving"}  # written by the worker thread, read here
    started = time.monotonic()

    task = asyncio.create_task(
        asyncio.to_thread(
            player.play_url,
            get_settings(),
            url,
            lambda name: stage.__setitem__("name", name),
            start,
        )
    )
    # Live status while the probe runs: stage + spinner + elapsed seconds
    # (a real percentage doesn't exist — extraction time is up to the site).
    tick = 0
    while True:
        done, _ = await asyncio.wait({task}, timeout=3)
        if done:
            break
        tick += 1
        status = (
            f"{_STAGE_TEXT[stage['name']]} {_SPINNER[tick % len(_SPINNER)]} "
            f"{time.monotonic() - started:.0f}s"
        )
        try:
            await note.edit_text(status)
        except TelegramBadRequest:
            pass  # unchanged text / message gone — keep waiting either way
    playing = True
    try:
        text = f"▶ Streaming: {task.result()}"
        if start:
            text += f" (resuming at {_fmt_time(start)})"
    except player.UrlPlaybackError as exc:
        playing = False
        reason = str(exc)
        if reason == player.PLAYLIST_URL or "Unsupported URL" in reason:
            # Maybe it's a playlist/channel page — offer its entries instead.
            if await _offer_listing(note, url):
                return
        if "Unsupported URL" in reason:
            text = (
                "❌ That page doesn't contain a single playable video "
                "(a profile or gallery page?). Send a direct video link."
            )
        else:
            text = f"❌ Can't play that link: {exc}"
    if playing:  # transport panel rides on the success message only
        await _edit_playing(note, text)
        return
    try:
        await note.edit_text(text)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("ple:"))
async def cb_listing_entry(query: CallbackQuery) -> None:
    i = int(query.data[len("ple:") :])
    if not (0 <= i < len(_listing_cache)):
        await query.answer("Listing expired — send the link again", show_alert=True)
        return
    entry = _listing_cache[i]
    await query.answer(f"▶ {str(entry['title'])[:60]}")
    await _play_url(query.message, entry["url"])


@router.message(Command("url", "stream"))
async def cmd_url(message: Message, command: CommandObject) -> None:
    url = (command.args or "").strip()
    if not _URL_RE.match(url):
        await message.reply(
            "Usage: /url <link>\n"
            "Plays YouTube / SoundCloud / Twitter / Instagram / … via yt-dlp.\n"
            "Tip: just sending a link as a message works too."
        )
        return
    await _play_url(message, url)


@router.message(F.text.regexp(_URL_RE))
async def msg_url(message: Message) -> None:
    """A bare URL message plays it directly — no command needed."""
    await _play_url(message, message.text.strip())


# ── Doctor / help ───────────────────────────────────────────────────


def _health_report() -> str:
    """One screen: player, tooling, library, disks. Runs in a thread."""
    s = get_settings()
    lines = []

    try:
        v = MpvClient(s.mpv_socket).get_property("mpv-version")
        lines.append(f"✅ mpv running — {v}")
    except MpvNotRunning:
        lines.append("💤 mpv not running (normal when idle)")
    except MpvError as exc:
        lines.append(f"⚠️ mpv socket error: {exc}")

    ver = player.ytdlp_version()
    lines.append(f"{'✅' if ver else '❌'} yt-dlp {ver or 'MISSING — URL playback disabled'}")

    if s.api_server_url:
        from urllib.parse import urlparse as _up

        u = _up(s.api_server_url)
        try:
            socket.create_connection((u.hostname, u.port or 80), timeout=3).close()
            lines.append(f"✅ Bot API server reachable ({u.netloc})")
        except OSError:
            lines.append(f"❌ Bot API server unreachable ({u.netloc})")

    pls = _all_playlists(refresh=True)
    cats = {p.category for p in pls}
    lines.append(f"📋 {len(pls)} playlists in {len(cats)} categories")
    lines.append(f"🕘 {len(state.history(s.state_file))} history entries")

    seen_devs = set()
    for d in [*s.playlist_dirs, s.state_file.parent, Path(tempfile.gettempdir())]:
        probe = d if d.exists() else d.parent
        if not probe.exists():
            continue
        dev = probe.stat().st_dev
        if dev in seen_devs:
            continue
        seen_devs.add(dev)
        usage = shutil.disk_usage(probe)
        free_gb, total_gb = usage.free / 1e9, usage.total / 1e9
        flag = "⚠️" if usage.free < 0.05 * usage.total else "💾"
        lines.append(f"{flag} {probe}: {free_gb:.0f} / {total_gb:.0f} GB free")

    return "\n".join(lines)


@router.message(Command("health", "status_full"))
async def cmd_health(message: Message) -> None:
    report = await asyncio.to_thread(_health_report)
    await message.reply(f"<pre>{html.escape(report)}</pre>", parse_mode=ParseMode.HTML)


@router.message(Command("update_ytdlp"))
async def cmd_update_ytdlp(message: Message) -> None:
    """Update the venv's yt-dlp nightly (the fix when YouTube breaks)."""
    note = await message.reply("⏳ Updating yt-dlp to the latest nightly…")
    result = await asyncio.to_thread(player.update_ytdlp)
    try:
        await note.edit_text(result)
    except TelegramBadRequest:
        pass


@router.message(Command("doctor", "validate"))
async def cmd_doctor(message: Message) -> None:
    pls = await asyncio.to_thread(_all_playlists, refresh=True)
    results = await asyncio.to_thread(playlists.validate, pls)
    broken = [r for r in results if not r.ok]
    if not broken:
        await message.reply(f"✅ All {len(results)} playlists OK.")
        return
    lines = [f"⚠️ {len(broken)}/{len(results)} playlists have missing files:\n"]
    for r in broken[:30]:
        lines.append(f"• {r.playlist.name} — {len(r.missing)}/{r.total} missing")
    if len(broken) > 30:
        lines.append(f"…and {len(broken) - 30} more")
    lines.append("\nRun /fix to re-point moved files and prune dead entries.")
    text = html.escape("\n".join(lines))
    await message.reply(f"<pre>{text}</pre>", parse_mode=ParseMode.HTML)


@router.message(Command("fix", "repair"))
async def cmd_fix(message: Message) -> None:
    fixed = await asyncio.to_thread(generate.repair_playlists, get_settings())
    await asyncio.to_thread(_all_playlists, refresh=True)
    if not fixed:
        await message.reply("✅ Nothing to fix — no recoverable broken playlists.")
        return
    lines = [f"🔧 Repaired {len(fixed)} playlist(s) (backups saved as *.m3u.bak):\n"]
    lines += [f"• {f}" for f in fixed[:30]]
    if len(fixed) > 30:
        lines.append(f"…and {len(fixed) - 30} more")
    text = html.escape("\n".join(lines))
    await message.reply(f"<pre>{text}</pre>", parse_mode=ParseMode.HTML)


@router.message(Command("scan", "refresh"))
async def cmd_scan(message: Message) -> None:
    created = await asyncio.to_thread(generate.generate_missing, get_settings())
    await asyncio.to_thread(_all_playlists, refresh=True)  # pick the new ones up now
    if not created:
        await message.reply("✅ No new media — playlists already up to date.")
        return
    lines = [f"➕ Added {len(created)} playlist(s):"]
    lines += [f"• {c}" for c in created[:30]]
    if len(created) > 30:
        lines.append(f"…and {len(created) - 30} more")
    text = html.escape("\n".join(lines))
    await message.reply(f"<pre>{text}</pre>", parse_mode=ParseMode.HTML)


@router.message(Command("start", "help"))
async def cmd_help(message: Message) -> None:
    text = (
        "🎬 <b>tg-mpv-bot</b> — mpv remote control\n\n"
        "<b>/library</b> — browse playlists with Continue Watching / Next up rows\n"
        "<b>/mini</b> — open the Telegram Mini App (library + remote control)\n"
        "<b>/play</b> &lt;query&gt; — play by number or name\n"
        "<b>/search</b> [category] &lt;text&gt; — find playlists, tap to play\n"
        "<b>/last</b> — resume the last-played playlist/stream\n"
        "<b>/history</b> — recently played, tap to replay\n"
        "<b>/notify</b> — toggle episode-finished notifications\n"
        "<b>/url</b> &lt;link&gt; — stream YouTube/SoundCloud/… (or just send a link)\n"
        "<b>/yt</b> &lt;search&gt; — search YouTube, tap a result to play\n"
        "<b>/radio</b> [search] — internet radio: presets, or search 50k stations\n"
        "…or just <b>send a video/audio file</b> — it plays on the TV\n"
        "<b>/info</b> — now-playing panel (the same buttons ride on every ▶ Playing message)\n"
        "<b>/shot</b> — screenshot the current frame to chat\n"
        "<b>/record</b> [duration | START END] — record video/radio and send it; clip a range with two times e.g. <code>01:30:00 02:00:00</code> (tap again to stop)\n"
        "<b>/toggle</b> — play/pause (one tap)\n"
        "<b>/pause</b> · <b>/unpause</b> · <b>/quit</b>\n"
        "<b>/fwd</b> +30s · <b>/back</b> -10s · <b>/goto</b> &lt;pos&gt;\n"
        "<b>/next</b> · <b>/prev</b> · <b>/ep</b> [n] episode picker/jump\n"
        "<b>/chapters</b> — chapter picker for the current file\n"
        "<b>/speed</b> [x] — playback speed (buttons or value)\n"
        "<b>/sleep</b> &lt;time&gt; — stop playback after e.g. 45m / 1.5h\n"
        "<b>/random</b> [category] — play a random playlist\n"
        "<b>/night</b> — audio loudness normalization for late-night viewing\n"
        "<b>/video_night</b> — warm/dim video filter for late-night viewing\n"
        "<b>/shuffle</b> · <b>/loop</b>\n"
        "<b>/audio</b> switch audio track\n"
        "<b>/sub</b> [lang] — cycle tracks, or fetch subtitles for the current file (e.g. <code>/sub en</code>)\n"
        "<b>/sub_toggle</b> show/hide · <b>/subdelay</b> [±sec] — shift subtitle timing (<code>0</code> resets)\n"
        "<b>/volup</b> · <b>/voldown</b> · <b>/mute</b>\n"
        "<b>/doctor</b> — check for broken playlists\n"
        "<b>/health</b> — system health: player, tools, disks\n"
        "<b>/fix</b> — repair broken playlists\n"
        "<b>/scan</b> — create playlists for newly-added media\n"
        "<b>/update_ytdlp</b> — update yt-dlp (when YouTube breaks)\n\n"
        "<i>This product uses the TMDB API but is not endorsed or certified by TMDB.</i>"
    )
    await message.reply(text, parse_mode=ParseMode.HTML)
