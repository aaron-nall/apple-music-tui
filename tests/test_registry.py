"""Tests for the provider registry."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apple_music_tui.config import AppConfig
from apple_music_tui.library_cache import LibraryCache
from apple_music_tui.providers.base import Collection, PlaybackBackend, Provider
from apple_music_tui.providers.registry import ProviderRegistry, build_default_registry


def _provider(pid: str, *collection_ids: str, close_error: bool = False) -> SimpleNamespace:
    closed: list[str] = []

    async def aclose() -> None:
        closed.append(pid)
        if close_error:
            raise RuntimeError("boom")

    return SimpleNamespace(
        id=pid,
        backend=object(),
        collections=[SimpleNamespace(id=cid) for cid in collection_ids],
        aclose=aclose,
        closed=closed,
    )


class TestRegistration:
    def test_collections_follow_provider_order(self) -> None:
        reg = ProviderRegistry([_provider("a", "a.1", "a.2"), _provider("b", "b.1")])
        assert [c.id for c in reg.collections] == ["a.1", "a.2", "b.1"]
        assert [p.id for p in reg.providers] == ["a", "b"]

    def test_duplicate_provider_rejected(self) -> None:
        reg = ProviderRegistry([_provider("a", "a.1")])
        with pytest.raises(ValueError, match="Provider"):
            reg.register(_provider("a", "a.2"))

    def test_duplicate_collection_rejected(self) -> None:
        reg = ProviderRegistry([_provider("a", "x")])
        with pytest.raises(ValueError, match="Collection"):
            reg.register(_provider("b", "x"))
        assert [p.id for p in reg.providers] == ["a"]

    def test_lookup_by_collection_id(self) -> None:
        reg = ProviderRegistry([_provider("a", "a.1"), _provider("b", "b.1")])
        assert reg.collection("b.1").id == "b.1"
        with pytest.raises(KeyError):
            reg.collection("nope")

    def test_first_provider_backend_is_active_initially(self) -> None:
        first = _provider("a", "a.1")
        reg = ProviderRegistry([first, _provider("b", "b.1")])
        assert reg.active_backend is first.backend
        assert ProviderRegistry().active_backend is None


def _playable(pid: str, cid: str) -> SimpleNamespace:
    backend = SimpleNamespace(stop=AsyncMock())
    collection = SimpleNamespace(id=cid, backend=backend, play=AsyncMock())
    return SimpleNamespace(id=pid, backend=backend, collections=[collection])


async def test_play_switches_backend_and_stops_previous() -> None:
    a, b = _playable("a", "a.1"), _playable("b", "b.1")
    reg = ProviderRegistry([a, b])
    await reg.play(reg.collection("b.1"), "key", 3)
    a.backend.stop.assert_awaited_once()
    b.collections[0].play.assert_awaited_once_with("key", 3)
    assert reg.active_backend is b.backend


async def test_play_within_same_backend_does_not_stop() -> None:
    a = _playable("a", "a.1")
    reg = ProviderRegistry([a])
    await reg.play(reg.collection("a.1"), "key")
    a.backend.stop.assert_not_awaited()


async def test_play_survives_failing_stop() -> None:
    a, b = _playable("a", "a.1"), _playable("b", "b.1")
    a.backend.stop.side_effect = RuntimeError("gone")
    reg = ProviderRegistry([a, b])
    await reg.play(reg.collection("b.1"), "key")
    assert reg.active_backend is b.backend


async def test_aclose_closes_all_even_if_one_fails() -> None:
    bad, good = _provider("a", "a.1", close_error=True), _provider("b", "b.1")
    await ProviderRegistry([bad, good]).aclose()
    assert bad.closed == ["a"] and good.closed == ["b"]


def test_default_registry_has_apple_with_two_collections(cache: LibraryCache) -> None:
    reg = build_default_registry(AppConfig.model_construct(theme="textual-dark"), cache)
    (apple,) = reg.providers
    assert isinstance(apple, Provider)
    assert isinstance(apple.backend, PlaybackBackend)
    assert all(isinstance(c, Collection) for c in reg.collections)
    assert [c.id for c in reg.collections] == ["apple.playlists", "apple.albums"]
    # One provider, one backend shared by both tabs.
    assert all(c.backend is apple.backend for c in reg.collections)
