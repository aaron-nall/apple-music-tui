"""Apple Music's two browsable collections: playlists and albums."""
from __future__ import annotations

from typing import Sequence

from apple_music_tui.library_cache import LibraryCache
from apple_music_tui.providers.apple.backend import KEY_SEP, AppleMusicBackend, album_key, split_album_key
from apple_music_tui.providers.base import BrowseItem, PlayerState


class PlaylistsCollection:
    """User and subscription playlists, in Music.app's order."""

    id = "apple.playlists"
    title = "Playlists"
    sort_modes: Sequence[str] = ()
    status_message: str | None = None

    def __init__(self, backend: AppleMusicBackend, cache: LibraryCache | None) -> None:
        """Create the collection.

        Args:
            backend: Shared Apple Music backend.
            cache: Library cache, or None.
        """
        self.backend = backend
        self._cache = cache
        self._names: set[str] = set()

    def _items(self, names: list[str]) -> list[BrowseItem]:
        self._names = set(names)
        return [BrowseItem(key=name, label=name) for name in names]

    def cached_items(self) -> list[BrowseItem]:
        """Playlist names from the cache."""
        if self._cache is None or not self._cache.has_playlists():
            return []
        return self._items(self._cache.get_playlists())

    async def load_items(self) -> list[BrowseItem]:
        """Live playlist names (one cheap osascript call)."""
        names = await self.backend.client.get_playlists()
        return self._items(names) if names else []

    def arrange(self, items: Sequence[BrowseItem], sort_mode: str) -> list[BrowseItem]:
        """Keep Music.app's own ordering."""
        return list(items)

    async def children(self, key: str) -> list[str]:
        """Track names in the playlist."""
        return await self.backend.playlist_tracks(key)

    async def play(self, key: str, child_index: int | None = None) -> None:
        """Play the playlist, or one track of it."""
        if child_index is None:
            await self.backend.play_playlist(key)
        else:
            await self.backend.play_playlist_track(key, child_index)

    def locate(self, state: PlayerState) -> str | None:
        """The playing playlist, if it's one we list.

        Jumping to a track detaches it into the "Music" library node (which
        Music.app then reports as the current playlist); that's excluded from
        the list, so it's ignored rather than collapsing the view.
        """
        return state.source if state.source in self._names else None


class AlbumsCollection:
    """Albums from the library cache, sortable by title or artist."""

    id = "apple.albums"
    title = "Albums"
    sort_modes: Sequence[str] = ("title", "artist")
    status_message: str | None = None

    def __init__(self, backend: AppleMusicBackend, cache: LibraryCache | None) -> None:
        """Create the collection.

        Args:
            backend: Shared Apple Music backend.
            cache: Library cache, or None.
        """
        self.backend = backend
        self._cache = cache
        self._artists_by_album: dict[str, list[str]] = {}
        self._last_children: tuple[str, list[str]] = ("", [])  # (key, tracks) last shown

    def cached_items(self) -> list[BrowseItem]:
        """Albums from the cache (populated by the provider's sync)."""
        if self._cache is None or self._cache.is_empty():
            return []
        albums = self._cache.get_albums()
        self._last_children = ("", [])  # library changed; don't reuse stale tracks
        self._artists_by_album = {}
        for album, artist in albums:
            self._artists_by_album.setdefault(album, []).append(artist)
        return [
            BrowseItem(key=album_key(album, artist), label=f"{album} - {artist}" if artist else album)
            for album, artist in albums
        ]

    async def load_items(self) -> list[BrowseItem]:
        """Nothing fresher than the cache; the provider's sync refreshes albums."""
        return []

    def arrange(self, items: Sequence[BrowseItem], sort_mode: str) -> list[BrowseItem]:
        """Sort by album title or album artist (case-insensitive, stable)."""
        part = 1 if sort_mode == "artist" else 0
        return sorted(items, key=lambda item: split_album_key(item.key)[part].lower())

    async def children(self, key: str) -> list[str]:
        """Track names on the album, in track-number order.

        The last album's list is reused, since playing an album and then
        expanding it ask for the same tracks back to back.
        """
        last_key, tracks = self._last_children
        if last_key != key:
            tracks = await self.backend.album_tracks(*split_album_key(key))
            self._last_children = (key, tracks)
        return list(tracks)

    async def play(self, key: str, child_index: int | None = None) -> None:
        """Play the album from the top, or from one track."""
        album, artist = split_album_key(key)
        if child_index is None:
            self._last_children = (key, await self.backend.play_album(album, artist))
        else:
            await self.backend.play_album_track(album, child_index, await self.children(key), artist)

    def locate(self, state: PlayerState) -> str | None:
        """The listed album the current track belongs to.

        Prefers the queued album artist; otherwise disambiguates same-named
        albums by the track artist.
        """
        album = state.context
        if not album:
            return None
        if KEY_SEP in state.source and split_album_key(state.source)[0] == album:
            return state.source
        artists = self._artists_by_album.get(album)
        if not artists:
            return None
        return album_key(album, state.artist if state.artist in artists else artists[0])
