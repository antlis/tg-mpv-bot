"""Tiny JSON state file — watch history across restarts.

Written by :func:`src.player.play` / :func:`src.player.play_url` (the only
launch paths, so button taps, ``/play``, bare-URL messages and
``/last`` itself all count) and read by ``/last`` / ``/history``.
mpv's ``--save-position-on-quit`` already restores the position within the
file or stream; this restores *what was playing*.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

HISTORY_LIMIT = 5000


@dataclass(frozen=True)
class HistoryEntry:
    target: str  # playlist path or URL
    name: str    # display name: playlist stem, or media title for URLs
    at: int      # unix timestamp of the last launch
    pos: int = 0  # last checkpointed position (seconds) — used to resume URLs
    thumb: str = ""  # URL artwork, when the extractor provided one

    @property
    def is_url(self) -> bool:
        return self.target.startswith(("http://", "https://"))


def _read_doc(state_file: Path) -> dict:
    try:
        data = json.loads(state_file.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_doc(state_file: Path, doc: dict) -> None:
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(doc))
    except OSError as exc:  # a broken state file must never break playback
        logger.warning("Could not write state file %s: %s", state_file, exc)


def _load(state_file: Path) -> list[dict]:
    data = _read_doc(state_file)
    raw = data.get("history", [])
    if not raw and data.get("last_played"):  # migrate the pre-history format
        raw = [{"target": data["last_played"], "at": data.get("at", 0)}]
    return [e for e in raw if isinstance(e, dict) and e.get("target")]


def record_last_played(
    state_file: Path,
    target: str | Path,
    name: str | None = None,
    thumb: str | None = None,
) -> None:
    """Prepend ``target`` to the watch history (deduped, best-effort)."""
    target = str(target)
    entry = {
        "target": target,
        "name": name or (target if "://" in target else Path(target).stem),
        "at": int(time.time()),
    }
    old = next((e for e in _load(state_file) if e["target"] == target), None)
    if old and old.get("pos"):
        entry["pos"] = old["pos"]  # replaying keeps the saved resume point
    if thumb is None and old:
        thumb = old.get("thumb")
    if thumb:
        entry["thumb"] = str(thumb)
    entries = [e for e in _load(state_file) if e["target"] != target]
    entries.insert(0, entry)
    doc = _read_doc(state_file)
    doc.pop("last_played", None)  # superseded by history
    doc.pop("at", None)
    doc["history"] = entries[:HISTORY_LIMIT]
    _write_doc(state_file, doc)


def update_history_thumb(state_file: Path, target: str, thumb: str) -> None:
    """Attach extractor artwork to an existing history entry without reordering it."""
    if not thumb:
        return
    doc = _read_doc(state_file)
    entries = doc.get("history") or []
    for entry in entries:
        if isinstance(entry, dict) and entry.get("target") == target:
            if entry.get("thumb") != thumb:
                entry["thumb"] = thumb
                _write_doc(state_file, doc)
            return


def update_position(state_file: Path, seconds: float) -> None:
    """Checkpoint the playback position onto the newest history entry.

    Written periodically by the notification listener; mpv's own
    ``--save-position-on-quit`` can't resume piped streams (a pipe has no
    stable resume key), so the bot remembers the position itself and
    relaunches URLs with ``--start``.
    """
    doc = _read_doc(state_file)
    entries = doc.get("history") or []
    if not entries or not isinstance(entries[0], dict):
        return
    entries[0]["pos"] = max(0, int(seconds))
    _write_doc(state_file, doc)


def set_notify_chat(state_file: Path, chat_id: int) -> None:
    """Remember the chat that last started playback (notification target)."""
    doc = _read_doc(state_file)
    if doc.get("notify_chat") != chat_id:
        doc["notify_chat"] = chat_id
        _write_doc(state_file, doc)


def notify_chat(state_file: Path) -> int | None:
    chat = _read_doc(state_file).get("notify_chat")
    return chat if isinstance(chat, int) else None


def set_notify_enabled(state_file: Path, enabled: bool) -> None:
    doc = _read_doc(state_file)
    doc["notify_enabled"] = enabled
    _write_doc(state_file, doc)


def notify_enabled(state_file: Path) -> bool:
    return bool(_read_doc(state_file).get("notify_enabled", True))


def set_live_panel(
    state_file: Path,
    chat_id: int,
    message_id: int,
    *,
    photo: bool = False,
    poster: str = "",
) -> None:
    """Remember the Telegram now-playing message that mirrors mpv state."""
    doc = _read_doc(state_file)
    doc["live_panel"] = {
        "chat_id": int(chat_id),
        "message_id": int(message_id),
        "photo": bool(photo),
        "poster": str(poster or ""),
    }
    _write_doc(state_file, doc)


def live_panel(state_file: Path) -> dict | None:
    value = _read_doc(state_file).get("live_panel")
    if (
        isinstance(value, dict)
        and isinstance(value.get("chat_id"), int)
        and isinstance(value.get("message_id"), int)
    ):
        return {
            "chat_id": value["chat_id"],
            "message_id": value["message_id"],
            "photo": bool(value.get("photo")),
            "poster": str(value.get("poster") or ""),
        }
    return None


def clear_live_panel(state_file: Path, *, message_id: int | None = None) -> None:
    doc = _read_doc(state_file)
    panel = doc.get("live_panel")
    if message_id is not None and isinstance(panel, dict):
        if panel.get("message_id") != message_id:
            return
    if doc.pop("live_panel", None) is not None:
        _write_doc(state_file, doc)


def set_mini_app_menu_button(state_file: Path, url: str, text: str) -> None:
    doc = _read_doc(state_file)
    doc["mini_app_menu_button"] = {"url": url, "text": text}
    _write_doc(state_file, doc)


def mini_app_menu_button(state_file: Path) -> dict | None:
    value = _read_doc(state_file).get("mini_app_menu_button")
    if (
        isinstance(value, dict)
        and isinstance(value.get("url"), str)
        and isinstance(value.get("text"), str)
    ):
        return value
    return None


def clear_mini_app_menu_button(state_file: Path) -> None:
    doc = _read_doc(state_file)
    if doc.pop("mini_app_menu_button", None) is not None:
        _write_doc(state_file, doc)


def history(state_file: Path) -> list[HistoryEntry]:
    """Watch history, newest first. Local playlists that no longer exist on
    disk are dropped (library reorganised); URLs always survive."""
    out: list[HistoryEntry] = []
    for e in _load(state_file):
        target = str(e["target"])
        if not target.startswith(("http://", "https://")) and not Path(target).is_file():
            continue
        out.append(
            HistoryEntry(
                target=target,
                name=str(e.get("name") or Path(target).stem),
                at=int(e.get("at") or 0),
                pos=int(e.get("pos") or 0),
                thumb=str(e.get("thumb") or ""),
            )
        )
    return out


def last_played(state_file: Path) -> str | None:
    """The most recent playlist path or URL; ``None`` if unknown/gone/corrupt."""
    entries = history(state_file)
    return entries[0].target if entries else None


def active_local_target(
    state_file: Path, media_path: str | None = None
) -> str | None:
    """Playlist target for the current local playback (or direct file target)."""
    entries = history(state_file)
    if not entries or entries[0].is_url:
        return None
    target = Path(entries[0].target)
    if target.suffix.lower() == ".m3u":
        if media_path is None:
            return None
        from .watch_state import playlist_contains

        return (
            str(target)
            if playlist_contains(target, media_path)
            else None
        )
    if media_path is not None:
        try:
            if target.resolve() == Path(media_path).resolve():
                return str(target)
        except OSError:
            pass
    return None


def delete_history_entry(state_file: Path, target: str) -> None:
    """Remove one entry from the watch history by target URL/path."""
    doc = _read_doc(state_file)
    entries = doc.get("history") or []
    if not entries and doc.get("last_played"):
        entries = [{"target": doc["last_played"], "at": doc.get("at", 0)}]
    doc["history"] = [
        e for e in entries if isinstance(e, dict) and e.get("target") != target
    ]
    doc.pop("last_played", None)
    doc.pop("at", None)
    _write_doc(state_file, doc)
