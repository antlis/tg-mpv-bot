"""SQLite watch state for local media (resume, watched, next up).

The old ``state.json`` history records *launches* (playlist or URL). This
module records per-file progress so the bot can behave like a small media
server: remember where each local file was left, mark finished items watched,
and derive Continue Watching / Next up for playlists.

Rows are keyed by resolved local media path; ``playlist_path`` groups files
for next-episode lookups. URLs/streams are intentionally excluded and keep
using the existing history resume point.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import playlists

logger = logging.getLogger(__name__)

DB_FILENAME = "watch_state.db"
RESUME_MIN = 30.0  # seconds; shorter abandonments are not offered as Continue
WATCHED_FRACTION = 0.9  # checkpoint >= 90% of a known duration marks watched

_SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_state (
    media_path TEXT PRIMARY KEY,
    playlist_path TEXT NOT NULL,
    position REAL NOT NULL DEFAULT 0,
    duration REAL,
    watched INTEGER NOT NULL DEFAULT 0,
    manual_watched INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_watch_state_playlist
    ON watch_state(playlist_path);
CREATE INDEX IF NOT EXISTS idx_watch_state_updated
    ON watch_state(updated_at);
"""


@dataclass(frozen=True)
class WatchEntry:
    media_path: str
    playlist_path: str
    position: float
    duration: float | None
    watched: bool
    updated_at: int
    manual_watched: bool = False


@dataclass(frozen=True)
class ResumeTarget:
    index: int  # 0-based playlist entry index
    media_path: str
    position: float


@dataclass(frozen=True)
class ContinueEntry:
    target: str  # playlist path (or direct media file)
    media_path: str
    title: str
    episode: str
    position: float
    duration: float | None
    kind: str  # "continue" or "next"
    updated_at: int
    token: str

    @property
    def display(self) -> str:
        prefix = "▶ Continue" if self.kind == "continue" else "⏭ Next up"
        text = self.title
        if self.episode:
            text = f"{text} — {self.episode}"
        return f"{prefix}: {text}"


def db_path(state_file: Path | str) -> Path:
    """Watch DB lives next to the existing JSON state file."""
    return Path(state_file).with_name(DB_FILENAME)


def token_for(target: str | Path) -> str:
    """Stable short callback token for a playlist/media target."""
    return hashlib.sha1(str(target).encode()).hexdigest()[:16]


def _local_text(raw: object) -> str | None:
    """Return a local path string or ``None`` for URLs/non-file schemes."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    parsed = urlparse(text)
    scheme = parsed.scheme.lower()
    if scheme and scheme != "file":
        return None
    if scheme == "file":
        if parsed.netloc not in ("", "localhost"):
            return None
        text = unquote(parsed.path)
        if not text:
            return None
    return text


def _local_path(raw: object) -> str | None:
    text = _local_text(raw)
    if text is None:
        return None
    try:
        path = Path(text).expanduser().resolve(strict=False)
    except OSError:
        path = Path(text).expanduser()
    return str(path)


def _entry_path(entry: str, playlist_dir: Path) -> str | None:
    text = _local_text(entry)
    if text is None:
        return None
    path = Path(text)
    if not path.is_absolute():
        path = playlist_dir / path
    return _local_path(path)


def _playlist_entries(playlist_path: Path) -> list[str | None]:
    try:
        raw = playlists.read_entries(playlist_path)
    except OSError:
        return []
    return [_entry_path(entry, playlist_path.parent) for entry in raw]


def playlist_contains(playlist_path: str | Path, media_path: str | Path) -> bool:
    """Whether ``media_path`` resolves to an entry of the playlist."""
    playlist = _local_path(playlist_path)
    media = _local_path(media_path)
    if playlist is None or media is None:
        return False
    path = Path(playlist)
    if not path.is_file():
        return False
    return media in [entry for entry in _playlist_entries(path) if entry is not None]


@contextmanager
def _connection(db_file: Path):
    path = Path(db_file)
    conn = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.executescript(_SCHEMA)
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(watch_state)")
        }
        if "manual_watched" not in columns:
            conn.execute(
                "ALTER TABLE watch_state "
                "ADD COLUMN manual_watched INTEGER NOT NULL DEFAULT 0"
            )
        yield conn
    finally:
        if conn is not None:
            conn.close()


def _row_to_entry(row: sqlite3.Row) -> WatchEntry:
    return WatchEntry(
        media_path=str(row["media_path"]),
        playlist_path=str(row["playlist_path"]),
        position=float(row["position"] or 0),
        duration=float(row["duration"]) if row["duration"] is not None else None,
        watched=bool(row["watched"]),
        updated_at=int(row["updated_at"] or 0),
        manual_watched=bool(row["manual_watched"]),
    )


def _valid_duration(duration: object) -> float | None:
    if isinstance(duration, bool):
        return None
    if isinstance(duration, (int, float)) and duration > 0:
        return float(duration)
    return None


def _is_near_end(position: float, duration: float | None) -> bool:
    return bool(duration and duration > 0 and position >= duration * WATCHED_FRACTION)


def _upsert(
    conn: sqlite3.Connection,
    *,
    media_path: str,
    playlist_path: str,
    position: float,
    duration: float | None,
    watched: bool,
    manual_watched: bool,
    updated_at: int,
) -> None:
    conn.execute(
        """
        INSERT INTO watch_state
            (media_path, playlist_path, position, duration, watched,
             manual_watched, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(media_path) DO UPDATE SET
            playlist_path = excluded.playlist_path,
            position = excluded.position,
            duration = excluded.duration,
            watched = excluded.watched,
            manual_watched = excluded.manual_watched,
            updated_at = excluded.updated_at
        """,
        (
            media_path,
            playlist_path,
            float(position),
            duration,
            int(watched),
            int(manual_watched),
            int(updated_at),
        ),
    )


def record_progress(
    db_file: Path,
    media_path: str | Path,
    position: float,
    duration: float | None = None,
    playlist_path: str | Path | None = None,
) -> None:
    """Upsert playback progress for one local media file (best-effort)."""
    media = _local_path(media_path)
    if media is None:
        return
    try:
        pos = max(0.0, float(position or 0))
    except (TypeError, ValueError):
        return
    dur = _valid_duration(duration)
    playlist = _local_path(playlist_path) if playlist_path is not None else None
    now = int(time.time())
    try:
        with _connection(db_file) as conn:
            row = conn.execute(
                "SELECT * FROM watch_state WHERE media_path = ?", (media,)
            ).fetchone()
            existing = _row_to_entry(row) if row is not None else None
            watched = existing.watched if existing is not None else False
            manual = existing.manual_watched if existing is not None else False
            if dur is None and existing is not None:
                dur = existing.duration
            if watched and manual:
                # explicit panel/mark_watched wins over later automatic checkpoints
                pos = 0.0
            elif dur is not None and pos >= dur * WATCHED_FRACTION:
                watched = True
                manual = False
                pos = 0.0
            elif pos >= RESUME_MIN:
                watched = False
                manual = False
            stored_playlist = (
                playlist
                or (existing.playlist_path if existing is not None else None)
                or media
            )
            _upsert(
                conn,
                media_path=media,
                playlist_path=stored_playlist,
                position=pos,
                duration=dur,
                watched=watched,
                manual_watched=manual,
                updated_at=now,
            )
            conn.commit()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Watch state write failed (%s): %s", db_file, exc)


def _set_watched(
    db_file: Path,
    media_path: str | Path,
    watched: bool,
    playlist_path: str | Path | None = None,
) -> bool | None:
    media = _local_path(media_path)
    if media is None:
        return None
    playlist = _local_path(playlist_path) if playlist_path is not None else None
    now = int(time.time())
    try:
        with _connection(db_file) as conn:
            row = conn.execute(
                "SELECT * FROM watch_state WHERE media_path = ?", (media,)
            ).fetchone()
            existing = _row_to_entry(row) if row is not None else None
            stored_playlist = (
                playlist
                or (existing.playlist_path if existing is not None else None)
                or media
            )
            duration = existing.duration if existing is not None else None
            _upsert(
                conn,
                media_path=media,
                playlist_path=stored_playlist,
                position=0.0,
                duration=duration,
                watched=watched,
                manual_watched=watched,
                updated_at=now,
            )
            conn.commit()
        return watched
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Watch state write failed (%s): %s", db_file, exc)
        return None


def mark_watched(
    db_file: Path,
    media_path: str | Path,
    playlist_path: str | Path | None = None,
) -> bool | None:
    return _set_watched(db_file, media_path, True, playlist_path)


def mark_unwatched(
    db_file: Path,
    media_path: str | Path,
    playlist_path: str | Path | None = None,
) -> bool | None:
    return _set_watched(db_file, media_path, False, playlist_path)


def toggle_watched(
    db_file: Path,
    media_path: str | Path,
    playlist_path: str | Path | None = None,
) -> bool | None:
    """Flip watched state; returns the new state (``None`` for non-local media)."""
    media = _local_path(media_path)
    if media is None:
        return None
    try:
        with _connection(db_file) as conn:
            row = conn.execute(
                "SELECT * FROM watch_state WHERE media_path = ?", (media,)
            ).fetchone()
            existing = _row_to_entry(row) if row is not None else None
            new_watched = not (existing.watched if existing is not None else False)
            playlist = _local_path(playlist_path) if playlist_path is not None else None
            stored_playlist = (
                playlist
                or (existing.playlist_path if existing is not None else None)
                or media
            )
            duration = existing.duration if existing is not None else None
            _upsert(
                conn,
                media_path=media,
                playlist_path=stored_playlist,
                position=0.0,
                duration=duration,
                watched=new_watched,
                manual_watched=new_watched,
                updated_at=int(time.time()),
            )
            conn.commit()
        return new_watched
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Watch state write failed (%s): %s", db_file, exc)
        return None


def get_entry(db_file: Path, media_path: str | Path) -> WatchEntry | None:
    media = _local_path(media_path)
    if media is None:
        return None
    try:
        with _connection(db_file) as conn:
            row = conn.execute(
                "SELECT * FROM watch_state WHERE media_path = ?", (media,)
            ).fetchone()
            return _row_to_entry(row) if row is not None else None
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Watch state read failed (%s): %s", db_file, exc)
        return None


def watched_status(db_file: Path, media_path: str | Path) -> bool | None:
    """Watched flag for local media, or ``None`` for URLs/streams."""
    media = _local_path(media_path)
    if media is None:
        return None
    entry = get_entry(db_file, media)
    return entry.watched if entry is not None else False


def resume_for_media(db_file: Path, media_path: str | Path) -> float:
    """Saved in-progress position for a single local file, else 0."""
    entry = get_entry(db_file, media_path)
    if entry is None or entry.watched:
        return 0.0
    if entry.position < RESUME_MIN:
        return 0.0
    if _is_near_end(entry.position, entry.duration):
        return 0.0
    return entry.position


def _rows_for_playlist(conn: sqlite3.Connection, playlist_path: str) -> list[WatchEntry]:
    rows = conn.execute(
        "SELECT * FROM watch_state WHERE playlist_path = ?", (playlist_path,)
    ).fetchall()
    return [_row_to_entry(row) for row in rows]


def _choose_entry(
    entries: list[str | None], rows: list[WatchEntry]
) -> tuple[str, str, float, int] | None:
    """Choose (kind, media_path, position, updated_at) for one playlist."""
    index_by_path: dict[str, int] = {}
    for index, path in enumerate(entries):
        if path is not None and path not in index_by_path:
            index_by_path[path] = index
    by_path = {row.media_path: row for row in rows if row.media_path in index_by_path}
    in_progress = [
        row
        for row in by_path.values()
        if not row.watched
        and row.position >= RESUME_MIN
        and not _is_near_end(row.position, row.duration)
    ]
    for row in sorted(in_progress, key=lambda item: item.updated_at, reverse=True):
        if Path(row.media_path).is_file():
            return "continue", row.media_path, row.position, row.updated_at
    watched = [row for row in by_path.values() if row.watched]
    if watched:
        last = max(
            watched,
            key=lambda item: (item.updated_at, index_by_path[item.media_path]),
        )
        start = index_by_path[last.media_path]
        watched_paths = {row.media_path for row in watched}
        for path in entries[start + 1 :]:
            if (
                path is not None
                and path not in watched_paths
                and Path(path).is_file()
            ):
                return "next", path, 0.0, last.updated_at
    return None


def resume_target(db_file: Path, playlist_path: str | Path) -> ResumeTarget | None:
    """Where a playlist launch should start (in-progress or next unwatched)."""
    playlist = _local_path(playlist_path)
    if playlist is None:
        return None
    path = Path(playlist)
    if not path.is_file():
        return None
    entries = _playlist_entries(path)
    if not entries:
        return None
    try:
        with _connection(db_file) as conn:
            rows = _rows_for_playlist(conn, playlist)
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Watch state read failed (%s): %s", db_file, exc)
        return None
    choice = _choose_entry(entries, rows)
    if choice is None:
        return None
    _, media, position, _ = choice
    if not Path(media).is_file():
        return None
    try:
        index = entries.index(media)
    except ValueError:
        return None
    return ResumeTarget(index=index, media_path=media, position=position)


def _make_entry(
    *,
    target: str,
    media_path: str,
    title: str,
    episode: str,
    position: float,
    duration: float | None,
    kind: str,
    updated_at: int,
) -> ContinueEntry:
    return ContinueEntry(
        target=target,
        media_path=media_path,
        title=title,
        episode=episode,
        position=position,
        duration=duration,
        kind=kind,
        updated_at=updated_at,
        token=token_for(target),
    )


def continue_watching(
    db_file: Path, limit: int | None = 3
) -> list[ContinueEntry]:
    """Continue Watching / Next up rows, newest activity first."""
    try:
        with _connection(db_file) as conn:
            rows = [
                _row_to_entry(row)
                for row in conn.execute(
                    "SELECT * FROM watch_state ORDER BY updated_at DESC"
                ).fetchall()
            ]
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Watch state read failed (%s): %s", db_file, exc)
        return []
    if not rows:
        return []

    groups: dict[str, list[WatchEntry]] = {}
    for row in rows:
        groups.setdefault(row.playlist_path, []).append(row)

    out: list[ContinueEntry] = []
    for playlist_raw, group_rows in groups.items():
        path = Path(playlist_raw)
        if path.suffix.lower() == ".m3u":
            if not path.is_file():
                continue
            entries = _playlist_entries(path)
            choice = _choose_entry(entries, group_rows)
            if choice is None:
                continue
            kind, media, position, updated_at = choice
            if not Path(media).is_file():
                continue
            local_entries = [entry for entry in entries if entry is not None]
            title = playlists.prettify(path.stem) or path.stem
            episode = (
                playlists.prettify(Path(media).stem)
                if len(local_entries) > 1
                else ""
            )
            duration = next(
                (row.duration for row in group_rows if row.media_path == media),
                None,
            )
            out.append(
                _make_entry(
                    target=str(path),
                    media_path=media,
                    title=title,
                    episode=episode,
                    position=position,
                    duration=duration,
                    kind=kind,
                    updated_at=updated_at,
                )
            )
            continue
        if not path.is_file():
            continue
        in_progress = [
            row
            for row in group_rows
            if not row.watched
            and row.position >= RESUME_MIN
            and not _is_near_end(row.position, row.duration)
        ]
        if not in_progress:
            continue
        row = max(in_progress, key=lambda item: item.updated_at)
        title = playlists.prettify(path.stem) or path.stem
        out.append(
            _make_entry(
                target=str(path),
                media_path=row.media_path,
                title=title,
                episode="",
                position=row.position,
                duration=row.duration,
                kind="continue",
                updated_at=row.updated_at,
            )
        )

    out.sort(key=lambda entry: entry.updated_at, reverse=True)
    if limit is not None:
        out = out[: max(0, limit)]
    return out
