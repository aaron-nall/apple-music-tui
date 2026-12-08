"""Tabbed browser: one tab per provider collection, with expandable rows."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping, Sequence

from textual.app import ComposeResult
from textual.events import Click
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Label, ListItem, ListView, Tab, Tabs

from apple_music_tui.providers.base import BrowseItem, Collection


@dataclass
class _Row:
    """What a ListView row maps back to."""

    widget: ListItem
    kind: str  # "item" | "child" | "info"
    key: str = ""
    expandable: bool = False
    child_index: int = 0  # 1-based, for "child" rows
    name: str = ""  # child track name


@dataclass
class _TabState:
    """Per-collection view state, kept while other tabs are shown."""

    collection: Collection
    items: list[BrowseItem] = field(default_factory=list)
    sort_idx: int = 0
    expanded_key: str | None = None
    children: list[str] = field(default_factory=list)
    favorites: list[str] = field(default_factory=list)  # favorite names, in pin order

    @property
    def sort_mode(self) -> str:
        modes = self.collection.sort_modes
        return modes[self.sort_idx] if modes else ""


class Browser(Widget):
    """Scrollable browser with a tab per collection."""

    DEFAULT_CSS = """
    Browser {
        height: 1fr;
        width: 1fr;
        border-top: solid $accent-darken-2;
        padding: 0 0;
    }
    Browser > Tabs {
        dock: top;
        height: 3;
        background: $surface;
    }
    Browser > #sort-label {
        height: 1;
        width: 1fr;
        text-align: right;
        padding: 0 2;
        color: $text-muted;
        display: none;
    }
    Browser > #sort-label.visible {
        display: block;
    }
    Browser > ListView {
        height: 1fr;
        width: 1fr;
        background: transparent;
        padding: 0 1;
    }
    Browser > ListView > ListItem {
        background: transparent;
        padding: 0 1;
    }
    Browser > ListView > ListItem.-highlight {
        background: $accent 15%;
        color: $foreground;
        text-style: none;
    }
    Browser > ListView:focus > ListItem.-highlight {
        background: $accent 30%;
        color: $foreground;
        text-style: none;
    }
    Browser > ListView > ListItem.playing-track {
        background: $accent 40%;
        color: $foreground;
        text-style: bold;
    }
    Browser > ListView > ListItem.group-header {
        color: $accent;
        text-style: bold;
    }
    Browser > ListView > ListItem.info-row {
        color: $text-muted;
        text-style: italic;
    }
    """

    def __init__(
        self,
        collections: Sequence[Collection],
        favorites: Mapping[str, Sequence[str]] | None = None,
        **kwargs,
    ) -> None:
        """Create the browser.

        Args:
            collections: Collections to show, one tab each, in order.
            favorites: Favorite item names per collection id, pinned to the top.
            **kwargs: Passed to :class:`Widget`.
        """
        super().__init__(**kwargs)
        favorites = favorites or {}
        self._tabs: list[_TabState] = [_TabState(c, favorites=list(favorites.get(c.id, ()))) for c in collections]
        self._active: int = 0
        # Now-playing marker for the active tab: (located key, title, track index).
        self._now_playing: tuple[str | None, str | None, int | None] = (None, None, None)
        # Rows of the current list, holding their own ListItems: ListView.clear()
        # removes old children asynchronously, so its children can't be indexed.
        self._rows: list[_Row] = []
        self._highlighted: _Row | None = None

    def compose(self) -> ComposeResult:
        yield Tabs(*(Tab(t.collection.title, id=f"tab-{i}") for i, t in enumerate(self._tabs)))
        yield Label("", id="sort-label")
        yield ListView()

    # --- tabs ---

    @property
    def _active_tab(self) -> _TabState | None:
        return self._tabs[self._active] if self._tabs else None

    @property
    def active_collection(self) -> Collection | None:
        """The collection shown in the selected tab."""
        tab = self._active_tab
        return tab.collection if tab else None

    def expanded_key(self, collection_id: str) -> str | None:
        """Key of the item currently expanded in a collection's tab."""
        tab = self._tab(collection_id)
        return tab.expanded_key if tab else None

    def next_tab(self) -> None:
        """Select the next tab, wrapping around."""
        if self._tabs:
            self.query_one(Tabs).active = f"tab-{(self._active + 1) % len(self._tabs)}"

    def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
        new = int(event.tab.id.removeprefix("tab-")) if event.tab and event.tab.id else 0
        if new != self._active:
            self._active = new
            self._now_playing = (None, None, None)
            self._rebuild_list(keep_cursor=False)
        self._update_sort_label()

    def _tab(self, collection_id: str) -> _TabState | None:
        return next((t for t in self._tabs if t.collection.id == collection_id), None)

    def _is_active(self, tab: _TabState) -> bool:
        return self._active_tab is tab

    # --- sort ---

    def _update_sort_label(self) -> None:
        label = self.query_one("#sort-label", Label)
        tab = self._active_tab
        sortable = tab is not None and len(tab.collection.sort_modes) > 1
        label.update(f"↑↓ {tab.sort_mode}" if sortable else "")
        label.set_class(sortable, "visible")

    def on_click(self, event: Click) -> None:
        if event.widget is not None and event.widget.id == "sort-label":
            self.cycle_sort()

    def cycle_sort(self) -> str | None:
        """Advance the active tab to its next sort mode.

        Returns:
            The new sort mode, or None if the tab has fewer than two.
        """
        tab = self._active_tab
        if tab is None or len(tab.collection.sort_modes) < 2:
            return None
        tab.sort_idx = (tab.sort_idx + 1) % len(tab.collection.sort_modes)
        self._rebuild_list()
        self._update_sort_label()
        return tab.sort_mode

    # --- data ---

    def set_items(self, collection_id: str, items: list[BrowseItem]) -> None:
        """Replace a collection's item list."""
        tab = self._tab(collection_id)
        if tab is None or tab.items == items:
            return
        tab.items = list(items)
        if self._is_active(tab):
            self._rebuild_list()

    def refresh_collection(self, collection_id: str) -> None:
        """Re-render a collection (e.g. after its status message changed)."""
        tab = self._tab(collection_id)
        if tab is not None and self._is_active(tab):
            self._rebuild_list()

    def set_favorites(self, collection_id: str, names: Sequence[str]) -> None:
        """Replace a collection's favorites (pinned to the top in this order).

        Args:
            collection_id: The collection.
            names: Favorite names (see :attr:`BrowseItem.name`).
        """
        tab = self._tab(collection_id)
        if tab is None or tab.favorites == list(names):
            return
        tab.favorites = list(names)
        if self._is_active(tab):
            self._rebuild_list()

    def _cursor_row(self) -> _Row | None:
        idx = self.query_one(ListView).index
        return self._rows[idx] if idx is not None and idx < len(self._rows) else None

    def highlighted_item(self) -> tuple[str, BrowseItem] | None:
        """The item under the cursor (a track row counts as its album/playlist).

        Returns:
            (collection id, item), or None if the cursor isn't on an item.
        """
        row = self._cursor_row()
        tab = self._active_tab
        if tab is None or row is None or row.kind == "info":
            return None
        item = next((i for i in tab.items if i.key == row.key), None)
        return (tab.collection.id, item) if item is not None else None

    def expand(self, collection_id: str, key: str, children: list[str]) -> None:
        """Show ``children`` under the item ``key``, collapsing any other."""
        tab = self._tab(collection_id)
        if tab is None:
            return
        tab.expanded_key = key
        tab.children = list(children)
        if self._is_active(tab):
            self._rebuild_list()

    def set_now_playing(self, located_key: str | None, title: str | None, track_index: int | None) -> None:
        """Mark what's playing in the active tab.

        Args:
            located_key: Item the active collection says is playing, if any.
            title: Current track title (matched against child rows).
            track_index: 1-based track index, to disambiguate duplicate titles.
        """
        new = (located_key, title, track_index)
        if new != self._now_playing:
            self._now_playing = new
            self._update_track_highlight()

    # --- rendering ---

    def _row_index(self, key: str | None, child_index: int = 0) -> int | None:
        """Index of the row for item ``key`` (or its track ``child_index``)."""
        matches = [i for i, row in enumerate(self._rows) if row.kind != "info" and row.key == key]
        return next((i for i in matches if self._rows[i].child_index == child_index), matches[0] if matches else None)

    def _rebuild_list(self, *, keep_cursor: bool = True) -> None:
        """Re-render the active tab, keeping the cursor on the same row if it's still listed."""
        lv = self.query_one(ListView)
        cursor = self._cursor_row() if keep_cursor else None
        lv.clear()
        self._rows = []
        self._highlighted = None
        tab = self._active_tab
        if tab is None:
            return
        message = tab.collection.status_message
        if message:
            self._rows.append(_Row(ListItem(Label(message), classes="info-row", disabled=True), "info"))
        else:
            self._build_rows(tab)
        lv.extend(row.widget for row in self._rows)
        # Both after the refresh: until then the cleared rows are still children.
        # The cursor goes first, so the scroll to the expanded item wins.
        if cursor is not None and cursor.kind != "info":
            cursor_row = self._row_index(cursor.key, cursor.child_index)
            if cursor_row is not None:
                self.call_after_refresh(setattr, lv, "index", cursor_row)
        expanded_row = self._row_index(tab.expanded_key)
        if expanded_row is not None:
            self.call_after_refresh(lv.scroll_to, 0, expanded_row, animate=False)
        self._update_track_highlight()

    def _arranged(self, tab: _TabState) -> list[BrowseItem]:
        """The collection's arrangement, with favorites moved to a section on top."""
        arranged = tab.collection.arrange(tab.items, tab.sort_mode)
        by_name = {item.name: item for item in arranged if not item.header}
        pinned = [by_name[name] for name in dict.fromkeys(tab.favorites) if name in by_name]
        if not pinned:
            return arranged
        pinned_keys = {item.key for item in pinned}
        rest = [item for item in arranged if item.key not in pinned_keys]
        # Drop group headers left with no items under them.
        rest = [
            item for i, item in enumerate(rest)
            if not item.header or (i + 1 < len(rest) and not rest[i + 1].header)
        ]
        favorites_header = BrowseItem(key="", label="★ Favorites", expandable=False, header=True)
        if rest and not rest[0].header:
            rest.insert(0, BrowseItem(key="", label=f"All {tab.collection.title}", expandable=False, header=True))
        return [favorites_header, *pinned, *rest]

    def _build_rows(self, tab: _TabState) -> None:
        for item in self._arranged(tab):
            if item.header:
                self._rows.append(_Row(ListItem(Label(item.label), classes="group-header", disabled=True), "info"))
                continue
            self._rows.append(_Row(ListItem(Label(item.label)), "item", key=item.key, expandable=item.expandable))
            if item.key == tab.expanded_key:
                for i, track in enumerate(tab.children, start=1):
                    self._rows.append(
                        _Row(ListItem(Label(f"  {track}")), "child", key=item.key, child_index=i, name=track)
                    )

    def _is_playing_row(self, row: _Row) -> bool:
        located, title, track_index = self._now_playing
        if row.kind == "item":
            # Leaf items (e.g. channels) are highlighted themselves.
            return not row.expandable and row.key == located
        if row.kind != "child" or row.name != title:
            return False
        if located is not None and row.key != located:
            return False
        return track_index is None or row.child_index == track_index

    def _update_track_highlight(self) -> None:
        new = next((row for row in self._rows if self._is_playing_row(row)), None)
        if new is self._highlighted:
            return
        if self._highlighted is not None:
            self._highlighted.widget.remove_class("playing-track")
        if new is not None:
            new.widget.add_class("playing-track")
        self._highlighted = new

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        row = self._cursor_row()
        tab = self._active_tab
        if row is None or tab is None:
            return
        cid = tab.collection.id
        if row.kind == "item":
            self.post_message(self.ItemSelected(cid, row.key, row.expandable))
        elif row.kind == "child":
            self.post_message(self.ChildSelected(cid, row.key, row.child_index))

    class ItemSelected(Message):
        """A top-level item was chosen."""

        def __init__(self, collection_id: str, key: str, expandable: bool) -> None:
            super().__init__()
            self.collection_id = collection_id
            self.key = key
            self.expandable = expandable

    class ChildSelected(Message):
        """A track inside an expanded item was chosen."""

        def __init__(self, collection_id: str, key: str, child_index: int) -> None:
            super().__init__()
            self.collection_id = collection_id
            self.key = key
            self.child_index = child_index
