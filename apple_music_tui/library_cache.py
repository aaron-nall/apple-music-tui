"""SQLite cache for Apple Music library metadata."""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from apple_music_tui.config import CONFIG_DIR

_log = logging.getLogger(__name__)

DB_PATH = CONFIG_DIR / "library_cache.db"
LYRICS_CACHE_TTL = timedelta(days=30)
LYRICS_MISS_TTL = timedelta(days=3)

_SCHEMA = """\
CREATE TABLE IF NOT EXISTS tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    album TEXT NOT NULL,
    artist TEXT NOT NULL DEFAULT '',
    track_name TEXT NOT NULL,
    track_number INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tracks_album ON tracks(album);
CREATE TABLE IF NOT EXISTS playlists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_name TEXT NOT NULL,
    track_name TEXT NOT NULL,
    track_position INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_playlists_name ON playlists(playlist_name);
CREATE TABLE IF NOT EXISTS cache_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lyrics (
    track_name TEXT NOT NULL,
    artist TEXT NOT NULL,
    album TEXT NOT NULL,
    synced_lyrics TEXT,
    plain_lyrics TEXT,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (track_name, artist, album)
);
CREATE TABLE IF NOT EXISTS collection_items (
    collection_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
"""


def _as_utc(dt: datetime) -> datetime:
    """Treat timezone-naive stored timestamps as UTC so comparisons can't raise."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _expired(stored_iso: str, ttl: timedelta) -> bool:
    """Whether a stored ISO timestamp is older than ttl (unparseable counts as expired)."""
    try:
        return datetime.now(timezone.utc) - _as_utc(datetime.fromisoformat(stored_iso)) > ttl
    except ValueError:
        return True


class LibraryCache:
    """Read/write cache for library album and track metadata."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = db_path
        # One connection shared between the event-loop thread and executor
        # threads; serialize all access so transactions can't interleave.
        self._lock = threading.Lock()
        try:
            self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)
        except sqlite3.Error:
            _log.exception("Failed to open library cache")
            raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def is_empty(self) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()
        return row[0] == 0

    def get_albums(self) -> list[tuple[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT album, artist FROM tracks ORDER BY album COLLATE NOCASE"
            ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def get_album_tracks(self, album_name: str, artist: str = "") -> list[str]:
        with self._lock:
            if artist:
                rows = self._conn.execute(
                    "SELECT track_name FROM tracks WHERE album = ? AND artist = ? ORDER BY track_number",
                    (album_name, artist),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT track_name FROM tracks WHERE album = ? ORDER BY track_number",
                    (album_name,),
                ).fetchall()
        return [r[0] for r in rows]

    def get_playlists(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT playlist_name FROM playlists ORDER BY playlist_name COLLATE NOCASE"
            ).fetchall()
        return [r[0] for r in rows]

    def get_playlist_tracks(self, playlist_name: str) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT track_name FROM playlists WHERE playlist_name = ? ORDER BY track_position",
                (playlist_name,),
            ).fetchall()
        return [r[0] for r in rows]

    def replace_playlists(self, playlists: dict[str, list[str]]) -> None:
        """Replace all cached playlists with a fresh set."""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM playlists")
            rows = []
            for name, tracks in playlists.items():
                for pos, track in enumerate(tracks, start=1):
                    rows.append((name, track, pos))
            self._conn.executemany(
                "INSERT INTO playlists (playlist_name, track_name, track_position) VALUES (?, ?, ?)",
                rows,
            )

    def has_playlists(self) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM playlists").fetchone()
        return row[0] > 0

    def replace_all(self, tracks: list[dict]) -> None:
        """Replace all cached tracks with a fresh set."""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM tracks")
            self._conn.executemany(
                "INSERT INTO tracks (album, artist, track_name, track_number) VALUES (?, ?, ?, ?)",
                [(t["album"], t["artist"], t["track_name"], t["track_number"]) for t in tracks],
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO cache_meta (key, value) VALUES ('last_sync', ?)",
                (datetime.now(timezone.utc).isoformat(),),
            )

    def get_lyrics(self, track: str, artist: str, album: str) -> dict | None:
        """Return cached lyrics or None if not cached or expired."""
        with self._lock:
            row = self._conn.execute(
                "SELECT synced_lyrics, plain_lyrics, fetched_at FROM lyrics WHERE track_name = ? AND artist = ? AND album = ?",
                (track, artist, album),
            ).fetchone()
        if row is None:
            return None
        synced, plain, fetched_at_str = row
        if _expired(fetched_at_str, LYRICS_CACHE_TTL if (synced or plain) else LYRICS_MISS_TTL):
            return None
        return {"synced_lyrics": synced or None, "plain_lyrics": plain or None}

    def store_lyrics(
        self, track: str, artist: str, album: str, synced: str | None, plain: str | None
    ) -> None:
        """Cache lyrics for a track (upsert)."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO lyrics (track_name, artist, album, synced_lyrics, plain_lyrics, fetched_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (track, artist, album, synced or "", plain or "", datetime.now(timezone.utc).isoformat()),
            )

    def get_collection_items(self, collection_id: str, ttl: timedelta) -> list[dict] | None:
        """Return a provider collection's cached item payload, or None if absent or older than ttl."""
        with self._lock:
            row = self._conn.execute(
                "SELECT payload, fetched_at FROM collection_items WHERE collection_id = ?",
                (collection_id,),
            ).fetchone()
        if row is None or _expired(row[1], ttl):
            return None
        try:
            payload = json.loads(row[0])
        except ValueError:
            return None
        return payload if isinstance(payload, list) else None

    def collection_is_fresh(self, collection_id: str, ttl: timedelta) -> bool:
        """Whether a collection was cached within ttl (reads only the timestamp)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT fetched_at FROM collection_items WHERE collection_id = ?", (collection_id,)
            ).fetchone()
        return row is not None and not _expired(row[0], ttl)

    def store_collection_items(self, collection_id: str, items: list[dict]) -> None:
        """Cache a provider collection's items (JSON-serializable dicts), replacing any previous set."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO collection_items (collection_id, payload, fetched_at) VALUES (?, ?, ?)",
                (collection_id, json.dumps(items), datetime.now(timezone.utc).isoformat()),
            )

    def get_last_sync(self) -> datetime | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM cache_meta WHERE key = 'last_sync'"
            ).fetchone()
        if row:
            try:
                return _as_utc(datetime.fromisoformat(row[0]))
            except ValueError:
                return None
        return None
