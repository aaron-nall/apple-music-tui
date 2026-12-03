"""Apple Music playback backend (osascript via :class:`MusicClient`)."""
from __future__ import annotations

import logging
import time
from typing import Literal

from apple_music_tui.library_cache import LibraryCache
from apple_music_tui.music_client import MusicClient, MusicState
from apple_music_tui.providers.base import Capabilities, OutputDevice, PlayerState, RepeatMode

_log = logging.getLogger(__name__)

QueueKind = Literal["", "album", "playlist"]
KEY_SEP = "\x1f"  # unit separator: can't appear in album/artist names

APPLE_CAPABILITIES = Capabilities(
    can_seek=True,
    has_duration=True,
    has_track_list=True,
    supports_shuffle_repeat=True,
    supports_lyrics=True,
    supports_airplay=True,
    is_live=False,
    can_skip=True,
)


def album_key(album: str, artist: str) -> str:
    """Encode an (album, artist) pair as a single key."""
    return f"{album}{KEY_SEP}{artist}"


def split_album_key(key: str) -> tuple[str, str]:
    """Decode a key built by :func:`album_key`."""
    album, _, artist = key.partition(KEY_SEP)
    return album, artist


class AppleMusicBackend:
    """Drives Music.app and owns the album/playlist continuation queue.

    Apple Music doesn't auto-continue after a single-track album play or
    ``play track N of <playlist>`` (which detaches the track into the library),
    so :meth:`get_state` advances through a remembered track list when the
    current track ends. The app's poll loop is what calls ``get_state``.
    """

    def __init__(self, client: MusicClient | None = None, cache: LibraryCache | None = None) -> None:
        """Create the backend.

        Args:
            client: osascript wrapper; a new one is created if omitted.
            cache: Library cache for track-list lookups, or None.
        """
        self.client = client or MusicClient()
        self._cache = cache
        self._queue_kind: QueueKind = ""
        self._queue_name: str = ""  # album or playlist name currently queued
        self._queue_artist: str = ""  # album artist (unused for playlists)
        self._queue_track_list: list[str] = []
        self._queue_track_idx: int = 0
        self._queue_awaiting_play: bool = False  # True after advancing, until "playing" seen
        self._queue_awaiting_since: float = 0.0
        self._queue_play_retries: int = 0

    # --- library lookups (cache first, osascript fallback) ---

    async def album_tracks(self, album: str, artist: str = "") -> list[str]:
        """Album track names, from the cache when possible."""
        if self._cache is not None and not self._cache.is_empty():
            tracks = self._cache.get_album_tracks(album, artist)
            if tracks:
                return tracks
        return await self.client.get_album_tracks(album, artist)

    async def playlist_tracks(self, playlist: str) -> list[str]:
        """Playlist track names, from the cache when possible."""
        if self._cache is not None and self._cache.has_playlists():
            tracks = self._cache.get_playlist_tracks(playlist)
            if tracks:
                return tracks
        return await self.client.get_playlist_tracks(playlist)

    # --- playback entry points used by the collections ---

    async def play_playlist(self, name: str) -> None:
        """Play a whole playlist; Music.app continues natively, so no queue."""
        self._clear_queue()
        await self.client.play_playlist(name)

    async def play_playlist_track(self, name: str, track_index: int) -> None:
        """Play the 1-based ``track_index`` of a playlist and queue the rest."""
        await self.client.play_playlist_track(name, track_index)
        self.set_queue("playlist", name, await self.playlist_tracks(name), track_index - 1)

    async def play_album(self, name: str, artist: str = "") -> None:
        """Play an album from its first track and queue the rest."""
        await self.client.play_album(name, artist)
        self.set_queue("album", name, await self.album_tracks(name, artist), 0, artist)

    async def play_album_track(self, name: str, track_index: int, tracks: list[str], artist: str = "") -> None:
        """Play the 1-based ``track_index`` of an album and queue the rest.

        Args:
            name: Album name.
            track_index: 1-based track position.
            tracks: The album's track names, as already shown to the user.
            artist: Album artist.
        """
        track_name = tracks[track_index - 1] if 0 < track_index <= len(tracks) else ""
        await self.client.play_album_track(name, track_index, track_name, artist)
        self.set_queue("album", name, tracks, track_index - 1, artist)

    # --- continuation queue ---

    def set_queue(self, kind: QueueKind, name: str, tracks: list[str], start_idx: int, artist: str = "") -> None:
        """Start app-driven continuation through ``tracks`` from ``start_idx``."""
        self._queue_kind = kind
        self._queue_name = name
        self._queue_artist = artist
        self._queue_track_list = tracks
        self._queue_track_idx = start_idx
        self._queue_awaiting_play = False
        self._queue_play_retries = 0

    def _clear_queue(self) -> None:
        self._queue_kind = ""
        self._queue_awaiting_play = False

    @property
    def _queue_active(self) -> bool:
        return bool(self._queue_kind and self._queue_track_list)

    async def _queue_play_index(self, idx: int) -> None:
        """Play the track at idx of the active queue (album or playlist)."""
        name = self._queue_track_list[idx]
        if self._queue_kind == "playlist":
            await self.client.play_playlist_track(self._queue_name, idx + 1)
        else:
            await self.client.play_album_track(self._queue_name, idx + 1, name, self._queue_artist)

    async def _handle_continuation(self, state: MusicState) -> None:
        """Advance to the next queued track when playback stops at a boundary.

        The _queue_awaiting_play flag prevents a second "stopped" poll from
        double-advancing or prematurely clearing the queue before the new
        track starts.
        """
        if state["state"] == "playing":
            self._queue_awaiting_play = False
            self._queue_play_retries = 0
            track = state["track"]
            if track in self._queue_track_list:
                # Use current index if it still matches to handle duplicate track names;
                # otherwise find the next matching index after the current position.
                if (
                    self._queue_track_idx >= len(self._queue_track_list)
                    or self._queue_track_list[self._queue_track_idx] != track
                ):
                    for i, name in enumerate(self._queue_track_list):
                        if name == track and i >= self._queue_track_idx:
                            self._queue_track_idx = i
                            break
                    else:
                        self._queue_track_idx = next(
                            i for i, name in enumerate(self._queue_track_list) if name == track
                        )
        elif state["state"] == "stopped":
            now = time.monotonic()
            if self._queue_awaiting_play:
                # The advance command may have silently failed; retry the
                # same track, and give up continuation if it won't start.
                if now - self._queue_awaiting_since > 5.0:
                    if self._queue_play_retries >= 2:
                        _log.info("queue continue: giving up after failed retries")
                        self._clear_queue()
                    else:
                        self._queue_play_retries += 1
                        self._queue_awaiting_since = now
                        _log.info("queue continue: retry %d for track %d", self._queue_play_retries, self._queue_track_idx + 1)
                        await self._queue_play_index(self._queue_track_idx)
            elif self._queue_track_idx < len(self._queue_track_list) - 1:
                self._queue_track_idx += 1
                self._queue_awaiting_play = True
                self._queue_awaiting_since = now
                _log.info("queue continue: track %d/%d", self._queue_track_idx + 1, len(self._queue_track_list))
                await self._queue_play_index(self._queue_track_idx)
            else:
                self._clear_queue()  # reached end of queue

    def _source(self, raw: MusicState) -> str:
        """Opaque locator for the collections: queued album key, else current playlist."""
        if self._queue_kind == "album" and self._queue_artist:
            return album_key(self._queue_name, self._queue_artist)
        return raw["current_playlist"]

    # --- PlaybackBackend ---

    async def get_state(self) -> PlayerState:
        """Fetch Music.app state, drive queue continuation, and normalize."""
        raw = await self.client.get_state()
        if self._queue_active:
            try:
                await self._handle_continuation(raw)
            except Exception:
                _log.exception("Queue continuation failed")
        track_index = (self._queue_track_idx + 1) if self._queue_active else (raw.get("track_index") or None)
        return PlayerState(
            capabilities=APPLE_CAPABILITIES,
            available=raw["running"],
            message="" if raw["running"] else "Apple Music is not running",
            status=raw["state"],  # type: ignore[arg-type]  # MusicClient normalizes this
            title=raw["track"],
            artist=raw["artist"],
            context=raw["album"],
            position=raw["position"],
            duration=raw["duration"] or None,
            volume=raw["volume"],
            shuffle=raw["shuffle"],
            repeat=raw["repeat"],  # type: ignore[arg-type]
            track_index=track_index,
            source=self._source(raw),
        )

    async def play_pause(self) -> None:
        """Toggle play/pause."""
        await self.client.play_pause()

    async def stop(self) -> None:
        """Pause Music.app (another backend is taking over)."""
        self._clear_queue()
        await self.client.pause()

    async def next_track(self) -> None:
        """Next track, staying inside the continuation queue if one is active."""
        if self._queue_active:
            if self._queue_track_idx < len(self._queue_track_list) - 1:
                self._queue_track_idx += 1
                await self._queue_play_index(self._queue_track_idx)
        else:
            await self.client.next_track()

    async def previous_track(self) -> None:
        """Previous track, staying inside the continuation queue if one is active."""
        if self._queue_active:
            if self._queue_track_idx > 0:
                self._queue_track_idx -= 1
                await self._queue_play_index(self._queue_track_idx)
        else:
            await self.client.previous_track()

    async def seek(self, seconds: float) -> None:
        """Set the player position."""
        await self.client.set_position(seconds)

    async def set_volume(self, level: int) -> None:
        """Set Music.app's volume."""
        await self.client.set_volume(level)

    async def set_shuffle(self, enabled: bool) -> None:
        """Toggle shuffle."""
        await self.client.set_shuffle(enabled)

    async def set_repeat(self, mode: RepeatMode) -> None:
        """Set repeat mode."""
        await self.client.set_repeat(mode)

    async def get_output_devices(self) -> list[OutputDevice]:
        """List AirPlay devices."""
        return await self.client.get_airplay_devices()

    async def set_output_device(self, index: int, selected: bool) -> None:
        """Select or deselect an AirPlay device."""
        await self.client.set_airplay_device_selected(index, selected)

    async def aclose(self) -> None:
        """Nothing to release; Music.app keeps running."""
