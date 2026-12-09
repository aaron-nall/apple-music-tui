"""SiriusXM playback backend: live and Xtra channels through one mpv subprocess.

Live channels are a single HLS broadcast. Xtra channels are a queue of
separate songs handed out three at a time: the backend keeps mpv's playlist
topped up from the poll tick, and recovers on its own when a song fails or
stalls (as SiriusXM's own apps are known to do) by moving to the next one.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace

from apple_music_tui.providers.base import (
    Capabilities,
    OutputDevice,
    PlaybackRefused,
    PlaybackStatus,
    PlayerState,
    RepeatMode,
)
from apple_music_tui.providers.siriusxm.api import Channel, NowPlaying, SxmApi, SxmApiError, Track
from apple_music_tui.providers.siriusxm.player import MPV_MISSING, MpvPlayer, PlayerUnavailable

_log = logging.getLogger(__name__)

SXM_CAPABILITIES = Capabilities(is_live=True)
# While a song (not an ad or talk segment) is on, its lyrics can be looked up by
# artist + title. There's no position within the song, so they can't follow along.
SXM_SONG_CAPABILITIES = replace(SXM_CAPABILITIES, supports_lyrics=True)
# Xtra songs have a length and a position, and "next" spends a rationed skip.
# Seeking stays off: it's unclear SiriusXM allows scrubbing within Xtra songs.
XTRA_CAPABILITIES = Capabilities(has_duration=True, supports_lyrics=True, can_skip=True)
NOW_PLAYING_TTL = 20.0  # seconds between now-playing feed refreshes
QUEUE_LOW = 1  # top up the Xtra queue when this many songs or fewer follow the current one
STALL_TIMEOUT = 20.0  # seconds an Xtra song may sit "playing" without progress before moving on
REFILL_RETRY = 10.0  # seconds between refill attempts while mpv has run dry


class SiriusXMBackend:
    """Plays one channel at a time; shuffle, repeat and AirPlay don't apply."""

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
        # Xtra: songs in mpv's playlist order, plus refill and stall bookkeeping.
        self._queue: list[Track] = []
        self._refill_task: asyncio.Task | None = None
        self._refill_at = float("-inf")
        self._progress = (-1, None)  # (playlist index, position) last seen moving
        self._progress_at = 0.0

    async def play_channel(self, channel: Channel) -> None:
        """Tune to a channel (switching channels reuses the same mpv process)."""
        self._channel = channel
        await self._tune()

    async def _tune(self) -> None:
        """(Re)load the current channel: the live edge, or a fresh Xtra queue."""
        channel, api = self._channel, self.api
        if channel is None or api is None:
            return
        try:
            if channel.is_xtra:
                await self._start_queue(api, channel, await api.xtra_tracks(channel, fresh=True))
            else:
                await self.player.load(api.stream_url(channel))
            self._error = ""
        except (PlayerUnavailable, SxmApiError) as err:
            self._error = str(err)
        self._now_playing_at = 0.0  # fetch what's on right away

    # --- Xtra queue ---

    async def _start_queue(self, api: SxmApi, channel: Channel, tracks: list[Track]) -> None:
        """Replace mpv's playlist with ``tracks``."""
        self._cancel_refill()
        self._mark_progress()
        if not tracks:
            self._queue = []
            raise SxmApiError(f"{channel.name} has nothing to play right now")
        first, *rest = tracks
        await self.player.load(api.track_url(channel, first), start=first.start_offset)
        self._queue = [first]
        await self._append(api, channel, rest)

    async def _append(self, api: SxmApi, channel: Channel, tracks: list[Track]) -> None:
        for track in tracks:
            await self.player.append(api.track_url(channel, track))
            self._queue.append(track)

    def _maybe_refill(self, channel: Channel, index: int, idle: bool) -> None:
        """Top up the queue in the background when it runs low (never blocks the poll)."""
        if self._refill_task is not None and not self._refill_task.done():
            return
        if idle:
            if time.monotonic() - self._refill_at < REFILL_RETRY:
                return
        elif index < 0 or len(self._queue) - index - 1 > QUEUE_LOW:
            return
        self._refill_at = time.monotonic()
        self._refill_task = asyncio.create_task(self._refill(channel))

    async def _refill(self, channel: Channel) -> None:
        """Append the queue's next songs, re-tuning if it only repeats old ones."""
        api = self.api
        if api is None:
            return
        queued = {t.id for t in self._queue}
        try:
            for fresh in (False, True):
                new = [t for t in await api.xtra_tracks(channel, fresh=fresh) if t.id not in queued]
                if new:
                    break
            if channel is self._channel:
                await self._append(api, channel, new)  # "append-play": restarts mpv if it ran dry
        except (SxmApiError, PlayerUnavailable):
            _log.warning("SiriusXM Xtra refill failed for %s", channel.name, exc_info=True)

    def _cancel_refill(self) -> None:
        if self._refill_task is not None:
            self._refill_task.cancel()
            self._refill_task = None

    def _mark_progress(self, index: int = -1, position: float | None = None) -> None:
        self._progress = (index, position)
        self._progress_at = time.monotonic()

    async def _recover_if_stalled(self, index: int, position: float | None, status: PlaybackStatus) -> None:
        """Move to the next song when the current one stops progressing while "playing"."""
        if status != "playing" or (index, position) != self._progress:
            self._mark_progress(index, position)
            return
        if time.monotonic() - self._progress_at < STALL_TIMEOUT:
            return
        _log.warning("SiriusXM Xtra song stalled at %s; moving to the next one", position)
        self._mark_progress(index, position)
        await self.player.next()

    async def _xtra_state(self, channel: Channel, status: PlaybackStatus) -> PlayerState:
        index = self.player.playlist_pos
        track = self._queue[index] if 0 <= index < len(self._queue) else None
        position = await self.player.position() if track is not None else None
        try:
            await self._recover_if_stalled(index, position, status)
        except PlayerUnavailable as err:
            self._error = str(err)
        self._maybe_refill(channel, index, idle=status == "stopped")
        return PlayerState(
            capabilities=XTRA_CAPABILITIES,
            available=not self._error,
            message=self._error,
            status=status,
            title=track.title if track else channel.name,
            artist=track.artist if track else "",
            album=track.album if track else "",
            context=_channel_context(channel),
            position=position or 0.0,
            duration=track.duration if track else None,
            volume=self.player.volume,
            source=channel.id,
        )

    # --- live now-playing ---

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

    def _live_state(self, channel: Channel, status: PlaybackStatus) -> PlayerState:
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
            context=_channel_context(channel),
            duration=None,
            volume=self.player.volume,
            source=channel.id,
        )

    # --- PlaybackBackend ---

    async def get_state(self) -> PlayerState:
        """Snapshot of mpv's status plus what the channel is playing."""
        if not self.player.installed:
            return PlayerState(capabilities=SXM_CAPABILITIES, available=False, message=MPV_MISSING)
        channel = self._channel
        if channel is None:
            return PlayerState(capabilities=SXM_CAPABILITIES, volume=self.player.volume)
        status = self.player.status()
        if channel.is_xtra:
            return await self._xtra_state(channel, status)
        return self._live_state(channel, status)

    async def play_pause(self) -> None:
        """Pause or resume.

        Resuming a live channel rejoins the broadcast rather than lagging
        behind it; an Xtra song simply continues.
        """
        channel = self._channel
        if channel is None:
            return
        status = self.player.status()
        if status == "playing":
            await self.player.set_pause(True)
        elif channel.is_xtra and status == "paused":
            await self.player.set_pause(False)
        else:
            await self._tune()

    async def stop(self) -> None:
        """Stop playback (another backend is taking over); mpv stays idle."""
        self._channel = None
        self._queue = []
        self._cancel_refill()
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

    async def next_track(self) -> None:
        """Xtra only: spend a rationed skip and move to the next song.

        Raises:
            PlaybackRefused: Out of skips, or SiriusXM refused it.
        """
        channel, api = self._channel, self.api
        if channel is None or api is None or not channel.is_xtra:
            return
        try:
            await api.skip(channel)
        except SxmApiError as err:
            raise PlaybackRefused(str(err)) from err
        await self.player.next()

    async def previous_track(self) -> None:
        """Xtra only: restart the current song (the one backward skip is kept)."""
        if self._channel is not None and self._channel.is_xtra:
            await self.player.seek(0)

    # Not applicable; the UI hides these via capabilities.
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
        """Stop background work and quit mpv."""
        if self._refresh_task is not None:
            self._refresh_task.cancel()
        self._cancel_refill()
        await self.player.close()


def _channel_context(channel: Channel) -> str:
    return f"{channel.number}  {channel.name}" if channel.number is not None else channel.name
