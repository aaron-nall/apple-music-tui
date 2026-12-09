"""Thin adapter over aiosxm -- the only module that imports it.

SiriusXM has no official API; aiosxm tracks the web player's private one and
will break when SiriusXM changes it. Keeping every aiosxm call behind
:class:`SxmApi` means a breaking upstream change (or a swap to another
library) is contained to this file.

Playback goes through aiosxm's HLS proxy, mounted on a random localhost port:
SiriusXM requires an Authorization header on playlist and key requests that
mpv can't send, and the proxy also re-signs stream URLs and refreshes the
access token as they near expiry. The URL handed to the player therefore
never expires.
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from typing import Any, Protocol

_log = logging.getLogger(__name__)


LINEAR = "channel-linear"  # a live broadcast: one continuous HLS stream
XTRA = "channel-xtra"  # a curated track queue: separate songs, three at a time


class SxmApiError(Exception):
    """A failure whose message is safe to show in the UI (never contains secrets)."""


def _unavailable(err: Exception) -> SxmApiError:
    """The UI-safe error for an aiosxm failure (names the error type only)."""
    return SxmApiError(f"SiriusXM is unavailable ({type(err).__name__})")


@dataclass(frozen=True, slots=True)
class Channel:
    """A live SiriusXM channel."""

    id: str
    entity_type: str
    name: str
    number: int | None = None
    genre: str = ""

    @property
    def is_xtra(self) -> bool:
        """An Xtra channel: a queue of songs rather than a live broadcast."""
        return self.entity_type == XTRA

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the library cache."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Channel:
        """Inverse of :meth:`to_dict`."""
        return cls(**{f.name: data[f.name] for f in fields(cls) if f.name in data})


@dataclass(frozen=True, slots=True)
class NowPlaying:
    """What a channel is airing right now."""

    title: str = ""
    artist: str = ""
    show: str = ""
    is_ad: bool = False


@dataclass(frozen=True, slots=True)
class Track:
    """One song in an Xtra channel's queue."""

    id: str
    title: str
    artist: str = ""
    album: str = ""
    duration: float | None = None
    start_offset: float = 0.0  # non-zero for a song already in progress when tuned


class SxmApi(Protocol):
    """The subset of SiriusXM the provider needs."""

    async def connect(self) -> None:
        """Log in and start the local stream proxy. Raises :class:`SxmApiError`."""
        ...

    async def channels(self, refresh: bool = False) -> list[Channel]:
        """Return live and Xtra channels the account can play."""
        ...

    async def now_playing(self) -> dict[str, NowPlaying]:
        """Return now-playing info for every live channel, keyed by channel id."""
        ...

    def stream_url(self, channel: Channel) -> str:
        """A local HLS URL for a live channel that a player can open directly."""
        ...

    async def xtra_tracks(self, channel: Channel, *, fresh: bool) -> list[Track]:
        """Songs from an Xtra channel's queue.

        Args:
            channel: An Xtra channel.
            fresh: Tune the channel anew (its opening batch) rather than
                continue the current queue (its next batch, which may repeat
                songs already returned).
        """
        ...

    def track_url(self, channel: Channel, track: Track) -> str:
        """A local HLS URL for one queued Xtra song."""
        ...

    async def skip(self, channel: Channel) -> None:
        """Spend one of the account's rationed forward skips on an Xtra channel.

        Raises:
            SxmApiError: None are left right now, or SiriusXM refused it.
        """
        ...

    async def close(self) -> None:
        """Stop the proxy and close the session."""
        ...


def _out_of_skips(more_skips_at: str | None) -> str:
    """User-facing message, with the local refill time when SiriusXM gives one."""
    message = "No skips left on this channel right now"
    if more_skips_at:
        try:
            when = datetime.fromisoformat(more_skips_at.replace("Z", "+00:00")).astimezone()
            return f"{message}; more at {when:%-I:%M %p}"
        except ValueError:
            pass
    return message


def _to_int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


class AiosxmApi:
    """:class:`SxmApi` backed by aiosxm and its embedded HLS proxy."""

    def __init__(self, username: str, password: str) -> None:
        """Create the client. Nothing is sent until :meth:`connect`.

        Imports aiosxm/aiohttp, so construct it off the event loop
        (``asyncio.to_thread``) to keep the UI responsive.

        Args:
            username: SiriusXM account email.
            password: SiriusXM password (kept only in the aiosxm client).
        """
        from aiosxm import SxmClient
        from aiosxm.proxy import make_routes  # noqa: F401  (warm the import here, off the loop)

        self._client = SxmClient(username, password)
        self._runner: Any = None
        self._base_url = ""
        self._tuned: set[tuple[str, str]] = set()  # streams aiosxm has tuned (and cached) already

    async def connect(self) -> None:
        """Log in, check the subscription, and start the proxy."""
        from aiohttp import web
        from aiosxm import AuthenticationError, SxmError
        from aiosxm.proxy import make_routes

        try:
            await self._client.connect()
            entitled = await self._client.is_entitled()
        except AuthenticationError as err:
            raise SxmApiError("SiriusXM login failed; check the credentials file") from err
        except SxmError as err:
            raise _unavailable(err) from err
        if not entitled:
            raise SxmApiError("This SiriusXM account has no active subscription")

        app = web.Application()
        for method, path, handler in make_routes(self._client, stream_only=True):
            app.router.add_route(method, path, handler)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)  # port 0: any free port
        await site.start()
        port = self._runner.addresses[0][1]
        self._base_url = f"http://127.0.0.1:{port}"
        _log.info("SiriusXM stream proxy listening on %s", self._base_url)

    async def channels(self, refresh: bool = False) -> list[Channel]:
        """Entitled live and Xtra channels (other entity types are skipped)."""
        return [
            Channel(
                id=c.id,
                entity_type=c.type,
                name=c.title,
                number=_to_int(c.channel_number),
                genre=c.genre or "",
            )
            for c in await self._client.get_channels(refresh=refresh)
            if c.type in (LINEAR, XTRA) and not c.unentitled
        ]

    async def now_playing(self) -> dict[str, NowPlaying]:
        """One request covering every channel."""
        return {
            channel_id: NowPlaying(
                title=np.title or "", artist=np.artist or "", show=np.show or "", is_ad=np.is_ad,
            )
            for channel_id, np in (await self._client.get_now_playing_all()).items()
        }

    def stream_url(self, channel: Channel) -> str:
        """Proxy URL for the channel's live playlist."""
        return f"{self._base_url}/stream/{channel.entity_type}/{channel.id}/playlist.m3u8"

    async def xtra_tracks(self, channel: Channel, *, fresh: bool) -> list[Track]:
        """The opening batch of a new tune, or the next batch of the current queue."""
        from aiosxm import SxmError

        key = (channel.entity_type, channel.id)
        try:
            # aiosxm tunes a stream when it first creates it, then caches it.
            stream = await self._client.get_stream(*key)
            if key not in self._tuned:
                self._tuned.add(key)
            elif fresh:
                await stream.refresh()  # re-tune: a new opening batch
            tracks = stream.tracks if fresh else await stream.next_tracks()
        except SxmError as err:
            raise _unavailable(err) from err
        return [
            Track(
                id=t.id, title=t.title or "", artist=t.artist or "", album=t.album or "",
                duration=t.duration, start_offset=t.start_offset,
            )
            for t in tracks
            if t.url
        ]

    def track_url(self, channel: Channel, track: Track) -> str:
        """Proxy URL for one queued song (the proxy adds auth and the song's key)."""
        return f"{self._base_url}/stream/{channel.entity_type}/{channel.id}/track/{track.id}/playlist.m3u8"

    async def skip(self, channel: Channel) -> None:
        """Register a forward skip; raises :class:`SxmApiError` when out of skips."""
        from aiosxm import SkipNotAllowedError, SxmError

        try:
            stream = await self._client.get_stream(channel.entity_type, channel.id)
            await stream.skip(forward=True)
        except SkipNotAllowedError as err:
            raise SxmApiError(_out_of_skips(err.more_skips_at)) from err
        except SxmError as err:
            raise _unavailable(err) from err

    async def close(self) -> None:
        """Stop the proxy, then close the HTTP session."""
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        await self._client.disconnect()
