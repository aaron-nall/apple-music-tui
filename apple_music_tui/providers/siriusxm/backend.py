"""SiriusXM playback backend: live channels through an mpv subprocess."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace

from apple_music_tui.providers.base import Capabilities, OutputDevice, PlayerState, RepeatMode
from apple_music_tui.providers.siriusxm.api import Channel, NowPlaying, SxmApi
from apple_music_tui.providers.siriusxm.player import MPV_MISSING, MpvPlayer, PlayerUnavailable

_log = logging.getLogger(__name__)

SXM_CAPABILITIES = Capabilities(is_live=True)
# While a song (not an ad or talk segment) is on, its lyrics can be looked up by
# artist + title. There's no position within the song, so they can't follow along.
SXM_SONG_CAPABILITIES = replace(SXM_CAPABILITIES, supports_lyrics=True)
NOW_PLAYING_TTL = 20.0  # seconds between now-playing feed refreshes


class SiriusXMBackend:
    """Plays one live channel at a time; seek, skip, shuffle and AirPlay don't apply."""

    def __init__(self, player: MpvPlayer) -> None:
        """Create the backend.

        Args:
            player: The mpv wrapper (started lazily on first play).
        """
        self.player = player
        self.api: SxmApi | None = None  # set by the provider once logged in
        self._channel: Channel | None = None
        self._error = ""
        self._now_playing: dict[str, NowPlaying] = {}
        self._now_playing_at = 0.0
        self._refresh_task: asyncio.Task | None = None

    async def play_channel(self, channel: Channel) -> None:
        """Tune to a channel (switching channels reuses the same mpv process)."""
        self._channel = channel
        await self._tune()

    async def _tune(self) -> None:
        """(Re)load the current channel at its live edge."""
        if self._channel is None or self.api is None:
            return
        try:
            await self.player.load(self.api.stream_url(self._channel))
            self._error = ""
        except PlayerUnavailable as err:
            self._error = str(err)
        self._now_playing_at = 0.0  # fetch what's on right away

    def _maybe_refresh_now_playing(self) -> None:
        """Refresh the now-playing feed in the background when it's stale.

        Runs off the poll tick (no timer of its own) and never blocks it.
        """
        if self.api is None or time.monotonic() - self._now_playing_at < NOW_PLAYING_TTL:
            return
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        self._now_playing_at = time.monotonic()
        self._refresh_task = asyncio.create_task(self._refresh_now_playing(self.api))

    async def _refresh_now_playing(self, api: SxmApi) -> None:
        try:
            self._now_playing = await api.now_playing()
        except Exception:
            _log.warning("SiriusXM now-playing refresh failed", exc_info=True)

    async def get_state(self) -> PlayerState:
        """Snapshot of mpv's status plus the channel's now-playing info."""
        if not self.player.installed:
            return PlayerState(capabilities=SXM_CAPABILITIES, available=False, message=MPV_MISSING)
        channel = self._channel
        if channel is None:
            return PlayerState(capabilities=SXM_CAPABILITIES, volume=self.player.volume)
        status = self.player.status()
        if status == "playing":
            self._maybe_refresh_now_playing()
        now = self._now_playing.get(channel.id, NowPlaying())
        is_song = bool(now.title and now.artist and not now.is_ad)
        if now.is_ad:
            title, artist = "Commercial break", ""
        else:
            title, artist = now.title or now.show or channel.name, now.artist
        return PlayerState(
            capabilities=SXM_SONG_CAPABILITIES if is_song else SXM_CAPABILITIES,
            available=not self._error,
            message=self._error,
            status=status,
            title=title,
            artist=artist,
            context=f"{channel.number}  {channel.name}" if channel.number is not None else channel.name,
            duration=None,
            volume=self.player.volume,
            source=channel.id,
        )

    async def play_pause(self) -> None:
        """Pause; resuming rejoins the live broadcast rather than lagging behind it."""
        if self._channel is None:
            return
        if self.player.status() == "playing":
            await self.player.set_pause(True)
        else:
            await self._tune()

    async def stop(self) -> None:
        """Stop playback (another backend is taking over); mpv stays idle."""
        self._channel = None
        try:
            await self.player.stop()
        except PlayerUnavailable:
            pass

    async def set_volume(self, level: int) -> None:
        """Set mpv's volume."""
        try:
            await self.player.set_volume(level)
        except PlayerUnavailable as err:
            self._error = str(err)

    # Not applicable to live radio; the UI hides these via capabilities.
    async def next_track(self) -> None:
        """No-op."""

    async def previous_track(self) -> None:
        """No-op."""

    async def seek(self, seconds: float) -> None:
        """No-op."""

    async def set_shuffle(self, enabled: bool) -> None:
        """No-op."""

    async def set_repeat(self, mode: RepeatMode) -> None:
        """No-op."""

    async def get_output_devices(self) -> list[OutputDevice]:
        """mpv plays to the system output; no device routing."""
        return []

    async def set_output_device(self, index: int, selected: bool) -> None:
        """No-op."""

    async def aclose(self) -> None:
        """Stop the metadata refresh and quit mpv."""
        if self._refresh_task is not None:
            self._refresh_task.cancel()
        await self.player.close()
