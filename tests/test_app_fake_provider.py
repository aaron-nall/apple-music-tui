"""Drive the real app with a fake provider: proves the UI is provider-agnostic.

The app and widgets are run headless via Textual's pilot with a registry
containing only in-test fakes, so nothing here touches osascript or the network.
"""
from __future__ import annotations

import ast
import json
from dataclasses import replace
from pathlib import Path
from typing import Sequence

import pytest
from textual.widgets import Button, ListView, Tabs

from apple_music_tui import app as app_mod
from apple_music_tui.providers.base import (
    BrowseItem,
    Capabilities,
    OutputDevice,
    PlaybackRefused,
    PlayerState,
    RepeatMode,
)
from apple_music_tui.providers.registry import ProviderRegistry
from apple_music_tui.widgets.airplay_picker import AirPlayPicker
from apple_music_tui.widgets.browser import Browser
from apple_music_tui.widgets.lyrics_overlay import LyricsOverlay
from apple_music_tui.widgets.now_playing import NowPlaying, ScrollingLabel

LIVE = Capabilities(is_live=True)
FULL = Capabilities.full()


class FakeBackend:
    def __init__(self, caps: Capabilities) -> None:
        self.state = PlayerState(capabilities=caps)
        self.calls: list[tuple] = []

    async def get_state(self) -> PlayerState:
        return self.state

    async def _record(self, *call) -> None:
        self.calls.append(call)

    async def play_pause(self) -> None: await self._record("play_pause")
    async def stop(self) -> None: await self._record("stop")
    async def next_track(self) -> None: await self._record("next")
    async def previous_track(self) -> None: await self._record("previous")
    async def seek(self, seconds: float) -> None: await self._record("seek", seconds)
    async def set_volume(self, level: int) -> None: await self._record("volume", level)
    async def set_shuffle(self, enabled: bool) -> None: await self._record("shuffle", enabled)
    async def set_repeat(self, mode: RepeatMode) -> None: await self._record("repeat", mode)
    async def get_output_devices(self) -> list[OutputDevice]: return []
    async def set_output_device(self, index: int, selected: bool) -> None: ...
    async def aclose(self) -> None: await self._record("aclose")


class FakeCollection:
    sort_modes: Sequence[str] = ()
    status_message: str | None = None

    def __init__(self, cid: str, title: str, backend: FakeBackend, items: dict[str, list[str]]) -> None:
        self.id, self.title, self.backend = cid, title, backend
        self._items = items  # key -> children
        self.played: list[tuple[str, int | None]] = []

    def cached_items(self) -> list[BrowseItem]:
        return [BrowseItem(key=k, label=k.upper(), expandable=bool(c)) for k, c in self._items.items()]

    async def load_items(self) -> list[BrowseItem]:
        return []

    def arrange(self, items: Sequence[BrowseItem], sort_mode: str) -> list[BrowseItem]:
        return list(items)

    async def children(self, key: str) -> list[str]:
        return self._items.get(key, [])

    async def play(self, key: str, child_index: int | None = None) -> None:
        self.played.append((key, child_index))

    def locate(self, state: PlayerState) -> str | None:
        return state.source or None


class FakeProvider:
    def __init__(self, pid: str, collections: list[FakeCollection], backend: FakeBackend) -> None:
        self.id, self.name, self.collections, self.backend = pid, pid, collections, backend
        self.started = False

    async def start(self) -> None:
        self.started = True

    async def sync(self, *, force=False, progress=None, on_updated=None) -> None: ...

    async def aclose(self) -> None:
        await self.backend.aclose()


@pytest.fixture
def setup(config_file: Path):
    # The app reads (and on toggles, writes) a temp config file, never the real one.
    tracks_backend, radio_backend = FakeBackend(FULL), FakeBackend(LIVE)
    books = FakeCollection("fake.books", "Books", tracks_backend, {"b1": ["ch1", "ch2"], "b2": ["x"]})
    radio = FakeCollection("radio.stations", "Stations", radio_backend, {"s1": [], "s2": []})
    registry = ProviderRegistry([
        FakeProvider("fake", [books], tracks_backend),
        FakeProvider("radio", [radio], radio_backend),
    ])
    app = app_mod.AppleMusicApp(registry=registry, audio_meter=False)
    return app, registry, books, radio, tracks_backend, radio_backend


def _list_labels(app) -> list[str]:
    lv = app.query_one(Browser).query_one(ListView)
    return [str(item.query_one("Label").renderable) for item in lv.children]


async def test_tabs_come_from_registry_and_providers_start(setup) -> None:
    app, registry, *_ = setup
    async with app.run_test() as pilot:
        await pilot.pause()
        tabs = app.query_one(Browser).query_one(Tabs)
        assert [str(t.label) for t in tabs.query("Tab")] == ["Books", "Stations"]
        assert all(p.started for p in registry.providers)
        assert _list_labels(app) == ["B1", "B2"]


async def test_selecting_expands_plays_and_highlights(setup) -> None:
    app, registry, books, _radio, tracks, _ = setup
    async with app.run_test() as pilot:
        await pilot.pause()
        browser = app.query_one(Browser)
        await app.on_browser_item_selected(Browser.ItemSelected("fake.books", "b1", True))
        await pilot.pause()
        assert books.played == [("b1", None)]
        assert _list_labels(app) == ["B1", "  ch1", "  ch2", "B2"]
        await app.on_browser_child_selected(Browser.ChildSelected("fake.books", "b1", 2))
        assert books.played[-1] == ("b1", 2)

        tracks.state = replace(tracks.state, status="playing", title="ch2", source="b1", track_index=2)
        await app._poll_state()
        await pilot.pause()
        rows = list(browser.query_one(ListView).children)
        assert [i for i, r in enumerate(rows) if r.has_class("playing-track")] == [2]

        # Playback moving to another item auto-expands it on the next poll.
        tracks.state = replace(tracks.state, title="x", source="b2", track_index=1)
        await app._poll_state()
        await pilot.pause()
        assert browser.expanded_key("fake.books") == "b2"
        assert _list_labels(app) == ["B1", "B2", "  x"]


async def test_switching_provider_stops_previous_and_adapts_controls(setup) -> None:
    app, registry, _books, radio, tracks, radio_backend = setup
    async with app.run_test() as pilot:
        await app._poll_state()
        await pilot.pause()
        controls = app.query_one("Controls")
        assert controls.query_one("#btn-shuffle", Button).display
        assert app.query_one(AirPlayPicker).display

        app.query_one(Browser).next_tab()
        await pilot.pause()
        assert _list_labels(app) == ["S1", "S2"]
        await app.on_browser_item_selected(Browser.ItemSelected("radio.stations", "s2", False))
        assert ("stop",) in tracks.calls
        assert registry.active_backend is radio_backend
        assert radio.played == [("s2", None)]

        radio_backend.state = replace(
            radio_backend.state, status="playing", title="Song", artist="Band", context="Station 2", source="s2",
        )
        await app._poll_state()
        await pilot.pause()
        # Capability flags hide controls that a live stream can't honor.
        for btn in ("#btn-shuffle", "#btn-repeat", "#btn-prev", "#btn-next"):
            assert not controls.query_one(btn, Button).display, btn
        assert not app.query_one(AirPlayPicker).display
        np = app.query_one(NowPlaying)
        assert "LIVE" in str(np.query_one("#time-display").renderable)
        assert np.query_one("#album-name", ScrollingLabel).text == "Station 2"
        # The playing leaf item (channel) is highlighted.
        rows = list(app.query_one(Browser).query_one(ListView).children)
        assert [i for i, r in enumerate(rows) if r.has_class("playing-track")] == [1]
        # ...without auto-expanding it: a live source has no track list.
        assert app.query_one(Browser).expanded_key("radio.stations") is None

        # Transport keys route to the active backend; unsupported ones are no-ops.
        await pilot.press("space", "l", "s")
        assert radio_backend.calls == [("play_pause",)]
        await pilot.press("y")
        assert not app._lyrics_visible


async def test_lyrics_on_live_source_use_album_not_channel(setup, monkeypatch: pytest.MonkeyPatch) -> None:
    app, registry, _books, _radio, _tracks, radio_backend = setup
    calls: list[tuple] = []

    def fake_fetch(track, artist, album, duration):
        calls.append((track, artist, album, duration))
        return {"synced_lyrics": "[00:01.00] line one\n[00:05.00] line two", "plain_lyrics": None}

    monkeypatch.setattr(app_mod, "fetch_lyrics", fake_fetch)
    async with app.run_test() as pilot:
        registry.active_backend = radio_backend
        radio_backend.state = replace(
            radio_backend.state, status="playing", title="Song", artist="Band", context="Station 2",
            capabilities=replace(LIVE, supports_lyrics=True),
        )
        await app._poll_state()
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert calls == [("Song", "Band", "", 0.0)]
        overlay = app.query_one(LyricsOverlay)
        lines = [str(l.renderable) for l in overlay.query(".lyrics-line")]
        assert lines == ["line one", "line two"]  # synced lyrics shown as plain: no position to follow

        # An ad comes on while the overlay is open: no lookup, just "no lyrics".
        radio_backend.state = replace(radio_backend.state, title="Commercial break", artist="", capabilities=LIVE)
        await app._poll_state()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(calls) == 1
        assert [str(l.renderable) for l in overlay.query(".lyrics-status")] == ["No lyrics available"]


async def test_unavailable_backend_shows_its_message(setup) -> None:
    app, _registry, _b, _r, tracks, _ = setup
    tracks.state = replace(tracks.state, available=False, message="Fake player is offline")
    async with app.run_test() as pilot:
        await app._poll_state()
        await pilot.pause()
        assert app.query_one(NowPlaying).query_one("#track-name", ScrollingLabel).text == "Fake player is offline"


async def test_status_message_replaces_list(setup) -> None:
    app, _registry, books, *_ = setup
    books.status_message = "Log in first"
    async with app.run_test() as pilot:
        await pilot.pause()
        assert _list_labels(app) == ["Log in first"]


async def test_quit_closes_providers(setup) -> None:
    app, _registry, _b, _r, tracks, radio_backend = setup
    async with app.run_test() as pilot:
        await pilot.pause()
    assert ("aclose",) in tracks.calls and ("aclose",) in radio_backend.calls


async def test_favorites_pinned_in_config_order(setup, config_file: Path) -> None:
    _app, registry, *_ = setup
    config_file.write_text(json.dumps({"favorites": {"fake.books": ["B2", "gone"]}}), encoding="utf-8")
    app = app_mod.AppleMusicApp(registry=registry, audio_meter=False)  # reads the config written above
    async with app.run_test() as pilot:
        await pilot.pause()
        # A favorite with no match ("gone") is ignored, not an error.
        assert _list_labels(app) == ["★ Favorites", "B2", "All Books", "B1"]


async def test_f_toggles_favorite_and_saves(setup, config_file: Path) -> None:
    app, *_ = setup
    async with app.run_test() as pilot:
        await pilot.pause()
        lv = app.query_one(Browser).query_one(ListView)
        lv.index = 1  # B2
        await pilot.press("f")
        await pilot.pause()
        assert _list_labels(app) == ["★ Favorites", "B2", "All Books", "B1"]
        assert json.loads(config_file.read_text())["favorites"] == {"fake.books": ["B2"]}
        assert lv.index == 1  # the cursor followed the item to the top

        await pilot.press("f")
        await pilot.pause()
        assert _list_labels(app) == ["B1", "B2"]
        assert json.loads(config_file.read_text())["favorites"] == {}
        assert lv.index == 1


async def test_cursor_stays_on_its_item_when_list_refreshes(setup) -> None:
    app, *_ = setup
    async with app.run_test() as pilot:
        await pilot.pause()
        browser = app.query_one(Browser)
        lv = browser.query_one(ListView)
        lv.index = 1  # B2
        browser.set_items("fake.books", [BrowseItem("b0", "B0"), *browser._tab("fake.books").items])
        await pilot.pause()
        assert _list_labels(app) == ["B0", "B1", "B2"]
        assert lv.index == 2


async def test_f_on_track_row_favorites_its_parent(setup, config_file: Path) -> None:
    app, *_ = setup
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.on_browser_item_selected(Browser.ItemSelected("fake.books", "b1", True))
        await pilot.pause()
        app.query_one(Browser).query_one(ListView).index = 2  # "  ch2" under B1
        await pilot.press("f")
        await pilot.pause()
        assert json.loads(config_file.read_text())["favorites"] == {"fake.books": ["B1"]}
        assert _list_labels(app) == ["★ Favorites", "B1", "  ch1", "  ch2", "All Books", "B2"]


async def test_refused_skip_is_a_notification(setup, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _registry, _b, _r, tracks, _ = setup

    async def refuse() -> None:
        raise PlaybackRefused("No skips left on this channel right now")

    tracks.next_track = refuse
    notes: list[str] = []
    monkeypatch.setattr(app, "notify", lambda message, **_kw: notes.append(message))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        assert notes == ["No skips left on this channel right now"]
        assert app.is_running


_UI_FILES = [Path(app_mod.__file__)] + sorted((Path(app_mod.__file__).parent / "widgets").glob("*.py"))


@pytest.mark.parametrize("path", _UI_FILES, ids=lambda p: p.name)
def test_ui_imports_no_concrete_provider(path: Path) -> None:
    """The UI may import only the abstract interfaces and the registry."""
    allowed = {"apple_music_tui.providers.base", "apple_music_tui.providers.registry"}
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            mod = node.module
            if mod.startswith("apple_music_tui.providers"):
                assert mod in allowed, f"{path.name} imports {mod}"
            assert mod != "apple_music_tui.music_client", f"{path.name} imports music_client"
