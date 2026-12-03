"""Apple Music provider: one backend shared by the playlists and albums tabs."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Callable

from apple_music_tui.config import AppConfig
from apple_music_tui.library_cache import LibraryCache
from apple_music_tui.music_client import MusicClient
from apple_music_tui.providers.apple.backend import AppleMusicBackend
from apple_music_tui.providers.apple.collections import AlbumsCollection, PlaylistsCollection
from apple_music_tui.providers.base import ProgressCallback

SYNC_MIN_INTERVAL = 300  # seconds; skip a sync if the cache is fresher than this


class AppleMusicProvider:
    """Apple Music, controlled through osascript."""

    id = "apple"
    name = "Apple Music"

    def __init__(self, cache: LibraryCache | None, client: MusicClient | None = None) -> None:
        """Create the provider.

        Args:
            cache: Shared library cache, or None if unavailable.
            client: osascript wrapper; a new one is created if omitted.
        """
        self._cache = cache
        self.backend = AppleMusicBackend(client or MusicClient(), cache)
        self.playlists = PlaylistsCollection(self.backend, cache)
        self.albums = AlbumsCollection(self.backend, cache)
        self.collections = (self.playlists, self.albums)

    @classmethod
    def from_config(cls, config: AppConfig, cache: LibraryCache | None) -> AppleMusicProvider:
        """Apple Music is always available."""
        return cls(cache)

    async def start(self) -> None:
        """Nothing to connect; Music.app is reached per call."""

    async def sync(
        self,
        *,
        force: bool = False,
        progress: ProgressCallback | None = None,
        on_updated: Callable[[str], None] | None = None,
    ) -> None:
        """Bulk-refresh the album and playlist cache from Music.app.

        Args:
            force: Ignore the minimum interval between syncs.
            progress: Receives human-readable progress lines.
            on_updated: Called with a collection id once its cached data changed.
        """
        cache = self._cache
        if cache is None:
            return
        report = progress or (lambda _msg: None)
        client = self.backend.client
        if not force:
            last = cache.get_last_sync()
            if last is not None:
                age = (datetime.now(timezone.utc) - last).total_seconds()
                if age < SYNC_MIN_INTERVAL:
                    report(f"sync_library skipped (last sync {age:.0f}s ago)")
                    return
        report("sync_library start (AppleScript bulk fetch)")
        loop = asyncio.get_running_loop()
        tracks = await client.get_all_tracks()
        report(f"sync_library fetched {len(tracks)} tracks")
        if tracks:
            await loop.run_in_executor(None, cache.replace_all, tracks)
            report("sync_library cache updated")
            if on_updated:
                on_updated(self.albums.id)

        playlist_names = await client.get_playlists()
        report(f"sync_library fetched {len(playlist_names)} playlist names")
        if playlist_names:
            playlists: dict[str, list[str]] = {}
            for name in playlist_names:
                report(f"loading tracks for {name}")
                playlists[name] = await client.get_playlist_tracks(name)
            await loop.run_in_executor(None, cache.replace_playlists, playlists)
            report(f"sync_library playlists done ({len(playlists)} playlists)")
            if on_updated:
                on_updated(self.playlists.id)

    async def aclose(self) -> None:
        """Close the backend."""
        await self.backend.aclose()
