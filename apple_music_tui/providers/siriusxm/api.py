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
from typing import Any, Protocol

_log = logging.getLogger(__name__)


class SxmApiError(Exception):
    """A failure whose message is safe to show in the UI (never contains secrets)."""


@dataclass(frozen=True, slots=True)
class Channel:
    """A live SiriusXM channel."""

    id: str
    entity_type: str
    name: str
    number: int | None = None
    genre: str = ""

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


class SxmApi(Protocol):
    """The subset of SiriusXM the provider needs."""

    async def connect(self) -> None:
        """Log in and start the local stream proxy. Raises :class:`SxmApiError`."""
        ...

    async def channels(self, refresh: bool = False) -> list[Channel]:
        """Return live channels the account can play."""
        ...

    async def now_playing(self) -> dict[str, NowPlaying]:
        """Return now-playing info for every live channel, keyed by channel id."""
        ...

    def stream_url(self, channel: Channel) -> str:
        """A local HLS URL for the channel that a player can open directly."""
        ...

    async def close(self) -> None:
        """Stop the proxy and close the session."""
        ...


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
            raise SxmApiError(f"SiriusXM is unavailable ({type(err).__name__})") from err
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
        """Live, entitled channels (Xtra track-queue channels are skipped)."""
        return [
            Channel(
                id=c.id,
                entity_type=c.type,
                name=c.title,
                number=_to_int(c.channel_number),
                genre=c.genre or "",
            )
            for c in await self._client.get_channels(refresh=refresh)
            if c.is_linear and not c.unentitled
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

    async def close(self) -> None:
        """Stop the proxy, then close the HTTP session."""
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        await self._client.disconnect()
