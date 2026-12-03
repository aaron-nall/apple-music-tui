"""Tests for the Apple Music provider: backend, continuation, and its two collections."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from apple_music_tui.library_cache import LibraryCache
from apple_music_tui.music_client import MusicState
from apple_music_tui.providers.apple.backend import AppleMusicBackend, album_key, split_album_key
from apple_music_tui.providers.apple.provider import AppleMusicProvider


def _raw(**overrides) -> MusicState:
    state: MusicState = {
        "running": True, "state": "playing", "track": "", "artist": "", "album": "",
        "position": 0.0, "duration": 200.0, "volume": 40, "shuffle": False,
        "repeat": "off", "current_playlist": "", "track_index": 0,
    }
    state.update(overrides)  # type: ignore[typeddict-item]
    return state


def _client() -> MagicMock:
    client = MagicMock()
    for name in (
        "get_state", "play_playlist", "play_playlist_track", "play_album", "play_album_track",
        "get_playlists", "get_playlist_tracks", "get_album_tracks", "get_all_tracks",
        "next_track", "previous_track", "pause",
    ):
        setattr(client, name, AsyncMock())
    client.get_playlists.return_value = []
    client.get_playlist_tracks.return_value = []
    client.get_album_tracks.return_value = []
    client.get_all_tracks.return_value = []
    return client


@pytest.fixture
def cache(cache: LibraryCache) -> LibraryCache:
    c = cache
    c.replace_all([
        {"track_name": "One", "album": "Same", "artist": "Artist A", "track_number": 1},
        {"track_name": "Two", "album": "Same", "artist": "Artist A", "track_number": 2},
        {"track_name": "Solo", "album": "Same", "artist": "Artist B", "track_number": 1},
        {"track_name": "Z1", "album": "Alpha", "artist": "Zed", "track_number": 1},
    ])
    c.replace_playlists({"Road Trip": ["r1", "r2", "r3"], "Chill": ["c1"]})
    return c


@pytest.fixture
def provider(cache: LibraryCache) -> AppleMusicProvider:
    return AppleMusicProvider(cache, client=_client())


# --- backend state normalization ---


async def test_get_state_normalizes_raw_state(provider: AppleMusicProvider) -> None:
    provider.backend.client.get_state.return_value = _raw(
        track="Song", artist="Art", album="Alb", position=12.5, duration=0.0, track_index=3,
        shuffle=True, repeat="all",
    )
    state = await provider.backend.get_state()
    assert (state.title, state.artist, state.context, state.album) == ("Song", "Art", "Alb", "Alb")
    assert state.playing and state.available and state.shuffle and state.repeat == "all"
    assert state.duration is None  # 0 means unknown (e.g. a radio station)
    assert state.track_index == 3
    assert state.capabilities.supports_airplay and not state.capabilities.is_live


async def test_get_state_reports_music_not_running(provider: AppleMusicProvider) -> None:
    provider.backend.client.get_state.return_value = _raw(running=False, state="stopped")
    state = await provider.backend.get_state()
    assert not state.available
    assert state.message == "Apple Music is not running"


async def test_track_index_comes_from_queue_when_queued(provider: AppleMusicProvider) -> None:
    backend = provider.backend
    backend.set_queue("playlist", "P", ["a", "b", "c"], 1)
    backend.client.get_state.return_value = _raw(track="b", track_index=57)
    assert (await backend.get_state()).track_index == 2


async def test_continuation_error_does_not_break_snapshot(provider: AppleMusicProvider) -> None:
    backend = provider.backend
    backend.set_queue("playlist", "P", ["a", "b"], 0)
    backend.client.play_playlist_track.side_effect = RuntimeError("osascript exploded")
    backend.client.get_state.return_value = _raw(state="stopped")
    state = await backend.get_state()
    assert state.status == "stopped"


# --- continuation (same scenarios as the original app-level tests) ---


@pytest.fixture
def backend() -> AppleMusicBackend:
    return AppleMusicBackend(_client(), cache=None)


async def test_playlist_track_end_advances_via_playlist_track(backend: AppleMusicBackend) -> None:
    backend.set_queue("playlist", "Serj Tankian Essentials", [f"t{i:02d}" for i in range(1, 16)], 11)
    await backend._handle_continuation(_raw(state="playing", track="t12"))
    await backend._handle_continuation(_raw(state="stopped"))
    assert backend._queue_track_idx == 12
    backend.client.play_playlist_track.assert_awaited_once_with("Serj Tankian Essentials", 13)
    backend.client.play_album_track.assert_not_awaited()


async def test_album_track_end_advances_via_album_track(backend: AppleMusicBackend) -> None:
    backend.set_queue("album", "Toxicity", ["a", "b", "c"], 0, artist="System of a Down")
    await backend._handle_continuation(_raw(state="playing", track="a"))
    await backend._handle_continuation(_raw(state="stopped"))
    assert backend._queue_track_idx == 1
    backend.client.play_album_track.assert_awaited_once_with("Toxicity", 2, "b", "System of a Down")
    backend.client.play_playlist_track.assert_not_awaited()


async def test_reaching_end_of_queue_clears_kind(backend: AppleMusicBackend) -> None:
    backend.set_queue("playlist", "P", ["x", "y"], 1)
    await backend._handle_continuation(_raw(state="stopped"))
    assert backend._queue_kind == ""
    backend.client.play_playlist_track.assert_not_awaited()


async def test_awaiting_play_prevents_double_advance(backend: AppleMusicBackend) -> None:
    backend.set_queue("playlist", "P", ["a", "b", "c"], 0)
    await backend._handle_continuation(_raw(state="stopped"))
    await backend._handle_continuation(_raw(state="stopped"))
    assert backend._queue_track_idx == 1
    backend.client.play_playlist_track.assert_awaited_once_with("P", 2)


async def test_playing_resyncs_index_for_duplicate_track_names(backend: AppleMusicBackend) -> None:
    backend.set_queue("playlist", "P", ["dup", "mid", "dup", "end"], 0)
    await backend._handle_continuation(_raw(state="playing", track="dup"))
    assert backend._queue_track_idx == 0
    backend._queue_track_idx = 2
    await backend._handle_continuation(_raw(state="playing", track="dup"))
    assert backend._queue_track_idx == 2


async def test_next_previous_stay_inside_queue(backend: AppleMusicBackend) -> None:
    backend.set_queue("album", "A", ["a", "b"], 0, artist="X")
    await backend.next_track()
    await backend.next_track()  # already at the end: no-op
    backend.client.play_album_track.assert_awaited_once_with("A", 2, "b", "X")
    await backend.previous_track()
    assert backend._queue_track_idx == 0
    backend.client.next_track.assert_not_awaited()


async def test_next_without_queue_uses_music_app(backend: AppleMusicBackend) -> None:
    await backend.next_track()
    backend.client.next_track.assert_awaited_once()


async def test_stop_pauses_and_clears_queue(backend: AppleMusicBackend) -> None:
    backend.set_queue("album", "A", ["a"], 0)
    await backend.stop()
    backend.client.pause.assert_awaited_once()
    assert backend._queue_kind == ""


# --- playlists collection ---


async def test_playlists_cached_and_live(provider: AppleMusicProvider) -> None:
    pl = provider.playlists
    assert [i.label for i in pl.cached_items()] == ["Chill", "Road Trip"]
    provider.backend.client.get_playlists.return_value = ["Road Trip", "New One"]
    items = await pl.load_items()
    assert [i.key for i in pl.arrange(items, "")] == ["Road Trip", "New One"]  # Music.app order kept


async def test_live_failure_or_nothing_fresher_returns_empty(provider: AppleMusicProvider) -> None:
    assert await provider.playlists.load_items() == []
    assert await provider.albums.load_items() == []  # albums refresh only via sync


async def test_playlist_children_prefer_cache(provider: AppleMusicProvider) -> None:
    assert await provider.playlists.children("Road Trip") == ["r1", "r2", "r3"]
    provider.backend.client.get_playlist_tracks.assert_not_awaited()
    provider.backend.client.get_playlist_tracks.return_value = ["x"]
    assert await provider.playlists.children("Uncached") == ["x"]


async def test_play_whole_playlist_uses_native_queue(provider: AppleMusicProvider) -> None:
    provider.backend.set_queue("album", "A", ["a"], 0)
    await provider.playlists.play("Road Trip")
    provider.backend.client.play_playlist.assert_awaited_once_with("Road Trip")
    assert provider.backend._queue_kind == ""


async def test_play_playlist_track_starts_continuation(provider: AppleMusicProvider) -> None:
    await provider.playlists.play("Road Trip", 2)
    provider.backend.client.play_playlist_track.assert_awaited_once_with("Road Trip", 2)
    assert provider.backend._queue_kind == "playlist"
    assert provider.backend._queue_track_idx == 1


async def test_playlist_locate_ignores_unlisted_library_node(provider: AppleMusicProvider) -> None:
    pl = provider.playlists
    pl.cached_items()
    provider.backend.client.get_state.return_value = _raw(current_playlist="Music")
    assert pl.locate(await provider.backend.get_state()) is None
    provider.backend.client.get_state.return_value = _raw(current_playlist="Chill")
    assert pl.locate(await provider.backend.get_state()) == "Chill"


# --- albums collection ---


def test_album_key_roundtrip() -> None:
    assert split_album_key(album_key("Act 1: Intro", "A - B")) == ("Act 1: Intro", "A - B")
    assert split_album_key(album_key("Solo", "")) == ("Solo", "")


def test_albums_sorted_by_title_or_artist(provider: AppleMusicProvider) -> None:
    al = provider.albums
    items = al.cached_items()
    assert [i.label for i in al.arrange(items, "title")] == [
        "Alpha - Zed", "Same - Artist A", "Same - Artist B",
    ]
    assert [i.label for i in al.arrange(items, "artist")] == [
        "Same - Artist A", "Same - Artist B", "Alpha - Zed",
    ]
    assert al.sort_modes[0] == "title"


async def test_album_children_disambiguate_by_artist(provider: AppleMusicProvider) -> None:
    assert await provider.albums.children(album_key("Same", "Artist A")) == ["One", "Two"]
    assert await provider.albums.children(album_key("Same", "Artist B")) == ["Solo"]


async def test_play_album_queues_tracks(provider: AppleMusicProvider) -> None:
    await provider.albums.play(album_key("Same", "Artist A"))
    provider.backend.client.play_album.assert_awaited_once_with("Same", "Artist A")
    assert provider.backend._queue_kind == "album"
    assert provider.backend._queue_track_list == ["One", "Two"]


async def test_play_album_track_passes_track_name(provider: AppleMusicProvider) -> None:
    await provider.albums.play(album_key("Same", "Artist A"), 2)
    provider.backend.client.play_album_track.assert_awaited_once_with("Same", 2, "Two", "Artist A")
    assert provider.backend._queue_track_idx == 1


async def test_play_album_track_reuses_shown_children(provider: AppleMusicProvider) -> None:
    key = album_key("Uncached", "X")
    provider.backend.client.get_album_tracks.return_value = ["u1", "u2"]
    await provider.albums.children(key)
    await provider.albums.play(key, 2)
    provider.backend.client.get_album_tracks.assert_awaited_once()  # not re-fetched before playing
    provider.backend.client.play_album_track.assert_awaited_once_with("Uncached", 2, "u2", "X")


async def test_album_locate(provider: AppleMusicProvider) -> None:
    al, backend = provider.albums, provider.backend
    al.cached_items()
    backend.client.get_state.return_value = _raw(album="Same", artist="Artist B")
    assert al.locate(await backend.get_state()) == album_key("Same", "Artist B")
    backend.client.get_state.return_value = _raw(album="Same", artist="Featured Guest")
    assert al.locate(await backend.get_state()) == album_key("Same", "Artist A")  # first match
    backend.client.get_state.return_value = _raw(album="Not Listed")
    assert al.locate(await backend.get_state()) is None
    # A queued album artist wins over the track artist.
    backend.set_queue("album", "Same", ["Solo"], 0, artist="Artist B")
    backend.client.get_state.return_value = _raw(album="Same", artist="Artist A", track="Solo")
    assert al.locate(await backend.get_state()) == album_key("Same", "Artist B")


# --- provider sync ---


async def test_sync_refreshes_cache_and_reports_updates(provider: AppleMusicProvider) -> None:
    client = provider.backend.client
    client.get_all_tracks.return_value = [
        {"track_name": "N", "album": "New", "artist": "Q", "track_number": 1},
    ]
    client.get_playlists.return_value = ["Fresh"]
    client.get_playlist_tracks.return_value = ["f1"]
    updated: list[str] = []
    await provider.sync(force=True, on_updated=updated.append)
    assert updated == ["apple.albums", "apple.playlists"]
    assert [i.label for i in provider.albums.cached_items()] == ["New - Q"]
    assert [i.label for i in provider.playlists.cached_items()] == ["Fresh"]


async def test_sync_is_throttled_unless_forced(provider: AppleMusicProvider) -> None:
    await provider.sync()  # the fixture's replace_all just stamped last_sync
    provider.backend.client.get_all_tracks.assert_not_awaited()


async def test_sync_without_cache_is_noop() -> None:
    p = AppleMusicProvider(None, client=_client())
    await p.sync(force=True)
    p.backend.client.get_all_tracks.assert_not_awaited()
