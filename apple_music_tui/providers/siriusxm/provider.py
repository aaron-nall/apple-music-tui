"""SiriusXM provider: login, the channel list, and an mpv-backed player."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Awaitable, Callable

from apple_music_tui.config import AppConfig
from apple_music_tui.library_cache import LibraryCache
from apple_music_tui.providers.base import ProgressCallback
from apple_music_tui.providers.siriusxm.api import LINEAR, XTRA, SxmApi, SxmApiError
from apple_music_tui.providers.siriusxm.backend import SiriusXMBackend
from apple_music_tui.providers.siriusxm.collections import ChannelsCollection
from apple_music_tui.providers.siriusxm.credentials import CredentialsError, load_credentials
from apple_music_tui.providers.siriusxm.player import MpvPlayer

_log = logging.getLogger(__name__)

ApiFactory = Callable[[str, str], SxmApi]
CredentialLoader = Callable[[Path], Awaitable[tuple[str, str]]]


def _aiosxm_api(username: str, password: str) -> SxmApi:
    # Imported lazily so aiosxm/aiohttp only load when SiriusXM is configured.
    from apple_music_tui.providers.siriusxm.api import AiosxmApi

    return AiosxmApi(username, password)


class SiriusXMProvider:
    """SiriusXM: live channels and Xtra song-queue channels, one tab each."""

    id = "siriusxm"
    name = "SiriusXM"

    def __init__(
        self,
        credentials_file: Path,
        cache: LibraryCache | None,
        *,
        api_factory: ApiFactory = _aiosxm_api,
        player: MpvPlayer | None = None,
        load_creds: CredentialLoader = load_credentials,
    ) -> None:
        """Create the provider; nothing is decrypted or sent until :meth:`start`.

        Args:
            credentials_file: gpg-encrypted file with username and password lines.
            cache: Library cache for the channel list, or None.
            api_factory: Builds the API client from credentials (injectable for tests).
            player: mpv wrapper (injectable for tests).
            load_creds: Credential loader (injectable for tests).
        """
        self._credentials_file = credentials_file
        self._api_factory = api_factory
        self._load_creds = load_creds
        self.backend = SiriusXMBackend(player or MpvPlayer())
        self.channels = ChannelsCollection(
            self.backend, cache, collection_id="siriusxm.channels", title="SiriusXM", entity_type=LINEAR,
        )
        # Curated song queues: skips, a progress bar, and synced lyrics.
        self.xtra = ChannelsCollection(
            self.backend, cache, collection_id="siriusxm.xtra", title="SiriusXM Xtra", entity_type=XTRA,
        )
        self.collections = (self.channels, self.xtra)

    @classmethod
    def from_config(cls, config: AppConfig, cache: LibraryCache | None) -> SiriusXMProvider | None:
        """Build the provider if credentials are configured; otherwise None (no tab)."""
        if not config.siriusxm_credentials_file:
            return None
        return cls(Path(config.siriusxm_credentials_file).expanduser(), cache)

    async def start(self) -> None:
        """Decrypt credentials and log in; failures become the tab's message."""
        try:
            username, password = await self._load_creds(self._credentials_file)
            api = await asyncio.to_thread(self._api_factory, username, password)
            await api.connect()
        except (CredentialsError, SxmApiError) as err:
            self._set_status(str(err))
            return
        except Exception:
            # Deliberately not formatting the exception: it could echo request data.
            _log.exception("SiriusXM start failed")
            self._set_status("SiriusXM is unavailable (see log for details)")
            return
        self.backend.api = api
        self._set_status(None)

    def _set_status(self, message: str | None) -> None:
        for collection in self.collections:
            collection.status_message = message

    async def sync(
        self,
        *,
        force: bool = False,
        progress: ProgressCallback | None = None,
        on_updated: Callable[[str], None] | None = None,
    ) -> None:
        """Refresh the channel lineups when the cached ones are stale (or forced)."""
        api = self.backend.api
        if force and api is not None:
            try:
                await api.channels(refresh=True)  # re-walk the lineup once; each tab then reads it
            except Exception:
                _log.warning("SiriusXM channel list fetch failed", exc_info=True)
        for collection in self.collections:
            items = await collection.refresh(force=force)
            if progress:
                progress(f"{collection.id}: {len(items)} channels fetched" if items else f"{collection.id}: fresh")
            if items and on_updated:
                on_updated(collection.id)

    async def aclose(self) -> None:
        """Quit mpv, stop the proxy, close the session."""
        api = self.backend.api
        await self.backend.aclose()
        if api is not None:
            await api.close()
