"""SiriusXM channel lists: live and Xtra tabs, sortable by number, name, or category."""
from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import Sequence

from apple_music_tui.library_cache import LibraryCache
from apple_music_tui.providers.base import BrowseItem, PlayerState
from apple_music_tui.providers.siriusxm.api import Channel
from apple_music_tui.providers.siriusxm.backend import SiriusXMBackend

_log = logging.getLogger(__name__)

CHANNELS_TTL = timedelta(hours=24)  # the lineup changes rarely; walking it costs ~24 requests
CHANNELS_DISPLAY_TTL = timedelta(days=30)  # a stale list still beats an empty tab at startup
RETRY_AFTER = 60.0  # seconds before retrying a failed lineup fetch (unless forced)


def channel_label(channel: Channel) -> str:
    """Row label with the number right-aligned, e.g. ``" 26  Classic Vinyl"``.

    Pads with figure spaces: digit-width, and not stripped by Textual's Label.
    """
    if channel.number is None:
        return channel.name
    return f"{channel.number:>3}".replace(" ", "\u2007") + f"  {channel.name}"


class ChannelsCollection:
    """Channels of one kind (live or Xtra); selecting one tunes to it."""

    sort_modes: Sequence[str] = ("number", "name", "category")

    def __init__(
        self,
        backend: SiriusXMBackend,
        cache: LibraryCache | None,
        *,
        collection_id: str,
        title: str,
        entity_type: str,
    ) -> None:
        """Create the collection.

        Args:
            backend: The SiriusXM backend.
            cache: Library cache for the channel list, or None.
            collection_id: Tab id (also the cache and favorites key).
            title: Tab title.
            entity_type: Which channels this tab lists.
        """
        self.id = collection_id
        self.title = title
        self.backend = backend
        self._cache = cache
        self._entity_type = entity_type
        self._channels: dict[str, Channel] = {}
        self._last_attempt = float("-inf")
        self.status_message: str | None = "Signing in to SiriusXM…"

    def _items(self, channels: list[Channel]) -> list[BrowseItem]:
        self._channels = {c.id: c for c in channels}
        return [BrowseItem(key=c.id, label=channel_label(c), expandable=False, name=c.name) for c in channels]

    def cached_items(self) -> list[BrowseItem]:
        """The channel list from the cache, even if due for a refresh."""
        payload = self._cache.get_collection_items(self.id, CHANNELS_DISPLAY_TTL) if self._cache else None
        return self._items([Channel.from_dict(d) for d in payload]) if payload else []

    async def refresh(self, *, force: bool = False) -> list[BrowseItem]:
        """Fetch the lineup if the cached one is older than :data:`CHANNELS_TTL`.

        Returns:
            Fresh items, or [] if the cache was still fresh or the fetch failed.
        """
        api = self.backend.api
        if api is None:
            return []
        if not force and (
            (self._cache and self._cache.collection_is_fresh(self.id, CHANNELS_TTL))
            or time.monotonic() - self._last_attempt < RETRY_AFTER
        ):
            return []
        self._last_attempt = time.monotonic()
        try:
            # One lineup feeds both tabs. aiosxm caches it, so each tab asking
            # doesn't walk it again; a forced sync re-walks it once, in the provider.
            channels = [c for c in await api.channels() if c.entity_type == self._entity_type]
        except Exception:
            _log.warning("SiriusXM channel list fetch failed", exc_info=True)
            return []
        if channels and self._cache is not None:
            self._cache.store_collection_items(self.id, [c.to_dict() for c in channels])
        return self._items(channels) if channels else []

    async def load_items(self) -> list[BrowseItem]:
        """Same as :meth:`refresh` (fetches only when the cache is stale)."""
        return await self.refresh()

    def arrange(self, items: Sequence[BrowseItem], sort_mode: str) -> list[BrowseItem]:
        """Order by channel number or name, or group under category headers."""
        def channel(item: BrowseItem) -> Channel:
            return self._channels[item.key]

        def by_number(item: BrowseItem) -> tuple[int, str]:
            ch = channel(item)
            return (ch.number if ch.number is not None else 10_000, ch.name.lower())

        if sort_mode == "name":
            return sorted(items, key=lambda i: channel(i).name.lower())
        if sort_mode != "category":
            return sorted(items, key=by_number)
        arranged: list[BrowseItem] = []
        current = None
        for item in sorted(items, key=lambda i: ((channel(i).genre or "Other").lower(), by_number(i))):
            genre = channel(item).genre or "Other"
            if genre != current:
                current = genre
                arranged.append(BrowseItem(key=f"genre:{genre}", label=genre, expandable=False, header=True))
            arranged.append(item)
        return arranged

    async def children(self, key: str) -> list[str]:
        """Channels have no track list."""
        return []

    async def play(self, key: str, child_index: int | None = None) -> None:
        """Tune to the channel."""
        channel = self._channels.get(key)
        if channel is not None:
            await self.backend.play_channel(channel)

    def locate(self, state: PlayerState) -> str | None:
        """The playing channel, if listed."""
        return state.source if state.source in self._channels else None
