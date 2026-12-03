"""Provider registry and the default wiring.

``build_default_registry`` is the only place in the codebase that names
concrete providers; everything else goes through :class:`ProviderRegistry`.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Iterable

from apple_music_tui.providers.base import Collection, PlaybackBackend, Provider

if TYPE_CHECKING:
    from apple_music_tui.config import AppConfig
    from apple_music_tui.library_cache import LibraryCache

_log = logging.getLogger(__name__)


class ProviderRegistry:
    """Ordered set of providers; their collections become browser tabs.

    Also owns which backend is active: the one the app polls and sends
    transport commands to. Playing from a collection of a different provider
    stops the previous backend first, so two sources never play at once.
    """

    def __init__(self, providers: Iterable[Provider] = ()) -> None:
        """Create a registry.

        Args:
            providers: Providers to register, in tab order.
        """
        self._providers: list[Provider] = []
        self._collections: dict[str, Collection] = {}
        self.active_backend: PlaybackBackend | None = None
        for provider in providers:
            self.register(provider)

    def register(self, provider: Provider) -> None:
        """Add a provider after the existing ones.

        Args:
            provider: The provider to add.

        Raises:
            ValueError: If the provider id or one of its collection ids is
                already registered.
        """
        if any(p.id == provider.id for p in self._providers):
            raise ValueError(f"Provider {provider.id!r} is already registered")
        for collection in provider.collections:
            if collection.id in self._collections:
                raise ValueError(f"Collection {collection.id!r} is already registered")
        self._providers.append(provider)
        self._collections.update((c.id, c) for c in provider.collections)
        if self.active_backend is None:
            self.active_backend = provider.backend

    @property
    def providers(self) -> tuple[Provider, ...]:
        """Registered providers in registration order."""
        return tuple(self._providers)

    @property
    def collections(self) -> list[Collection]:
        """All collections across providers, in tab order."""
        return list(self._collections.values())

    def collection(self, collection_id: str) -> Collection:
        """Look up a collection by id.

        Args:
            collection_id: The collection's id.

        Raises:
            KeyError: If no such collection is registered.
        """
        return self._collections[collection_id]

    async def play(self, collection: Collection, key: str, child_index: int | None = None) -> None:
        """Play from a collection, switching the active backend if needed.

        Args:
            collection: Collection the item belongs to.
            key: Item key within the collection.
            child_index: 1-based track within the item, or None for the item.
        """
        previous = self.active_backend
        if previous is not None and previous is not collection.backend:
            try:
                await previous.stop()
            except Exception:
                _log.exception("Failed to stop previous backend")
        self.active_backend = collection.backend
        await collection.play(key, child_index)

    async def aclose(self) -> None:
        """Close every provider, logging (not raising) individual failures."""
        for provider in self._providers:
            try:
                await provider.aclose()
            except Exception:
                _log.exception("Failed to close provider %s", provider.id)


def build_default_registry(config: AppConfig, cache: LibraryCache | None) -> ProviderRegistry:
    """Build the registry of built-in providers.

    Args:
        config: User configuration (decides which optional providers load).
        cache: Shared library cache, or None if it couldn't be opened.

    Returns:
        A registry with Apple Music first, then SiriusXM if credentials are
        configured (otherwise SiriusXM doesn't appear at all).
    """
    from apple_music_tui.providers.apple import AppleMusicProvider
    from apple_music_tui.providers.siriusxm import SiriusXMProvider

    providers = (cls.from_config(config, cache) for cls in (AppleMusicProvider, SiriusXMProvider))
    return ProviderRegistry(p for p in providers if p is not None)
