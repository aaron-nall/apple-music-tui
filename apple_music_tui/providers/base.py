"""Provider-neutral interfaces shared by the UI and every music provider.

The UI layer (``app.py`` and ``widgets/``) talks only to the types in this
module plus the registry. Three concerns are kept deliberately separate:

* :class:`PlaybackBackend` -- transport control and a normalized
  :class:`PlayerState` snapshot, polled once a second by the app.
* :class:`Collection` -- something that fills one browser tab (playlists,
  albums, channels) and knows how to list, expand, and play its items.
* :class:`Capabilities` -- flags the UI reads to show, hide, or adapt controls.
  They travel with each snapshot so they can vary by what is playing.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Literal, Protocol, Sequence, TypedDict, runtime_checkable

PlaybackStatus = Literal["playing", "paused", "stopped"]
RepeatMode = Literal["off", "one", "all"]
ProgressCallback = Callable[[str], None]


@dataclass(frozen=True, slots=True)
class Capabilities:
    """What the current playback source supports.

    Attributes:
        can_seek: Position can be changed (progress-bar click, lyric click).
        has_duration: Items have a known length, so the position is
            interpolated between polls and shown with a progress bar.
        has_track_list: What's playing belongs to an expandable list of
            tracks, so the browser auto-expands the playing item.
        supports_shuffle_repeat: Shuffle and repeat toggles apply.
        supports_lyrics: Lyrics lookup is meaningful for what is playing.
        supports_airplay: Output can be routed to AirPlay devices.
        is_live: The source is a live stream; the UI shows a LIVE marker in
            place of elapsed/total time.
        can_skip: Next/previous track controls apply.
    """

    can_seek: bool = False
    has_duration: bool = False
    has_track_list: bool = False
    supports_shuffle_repeat: bool = False
    supports_lyrics: bool = False
    supports_airplay: bool = False
    is_live: bool = False
    can_skip: bool = False

    @classmethod
    def full(cls) -> Capabilities:
        """Everything a seekable, skippable track player supports (not live)."""
        return cls(
            can_seek=True, has_duration=True, has_track_list=True, supports_shuffle_repeat=True,
            supports_lyrics=True, supports_airplay=True, is_live=False, can_skip=True,
        )


@dataclass(frozen=True, slots=True)
class PlayerState:
    """One normalized playback snapshot from a backend.

    Attributes:
        capabilities: Effective capabilities for what is currently playing.
        available: False when the backend can't be reached (app not running,
            player binary missing, not logged in).
        message: Human-readable reason shown when ``available`` is False.
        status: Transport status.
        title: Track or song title.
        artist: Track artist.
        context: Second display line: album for tracks, channel name for radio.
        album: Album of the current track, or "" if unknown. Used for lyrics
            lookup and caching, so it must never hold a channel name.
        position: Seconds into the current item.
        duration: Length in seconds, or None when unknown or live.
        volume: Output volume, 0-100.
        shuffle: Whether shuffle is on.
        repeat: Repeat mode.
        track_index: 1-based index of the track within the collection item
            being played, used to disambiguate duplicate track names.
        source: Provider-private locator of what is playing (e.g. a playlist
            name or channel id). Opaque to the UI; only the provider's own
            collections interpret it, in :meth:`Collection.locate`.
    """

    capabilities: Capabilities
    available: bool = True
    message: str = ""
    status: PlaybackStatus = "stopped"
    title: str = ""
    artist: str = ""
    context: str = ""
    album: str = ""
    position: float = 0.0
    duration: float | None = None
    volume: int = 50
    shuffle: bool = False
    repeat: RepeatMode = "off"
    track_index: int | None = None
    source: str = ""

    @property
    def playing(self) -> bool:
        """Whether the backend is actively playing."""
        return self.status == "playing"


@dataclass(frozen=True, slots=True)
class BrowseItem:
    """One row in a collection tab.

    Attributes:
        key: Stable identifier, opaque to the UI; passed back to the collection.
        label: Display text.
        expandable: Whether selecting the row also expands it into tracks.
        header: Non-selectable group heading (e.g. a channel category).
        name: Human-readable identity (e.g. what favorites are saved as);
            defaults to ``label``. Set it when the label carries decoration
            (e.g. a channel number) that shouldn't be part of the identity.
    """

    key: str
    label: str
    expandable: bool = True
    header: bool = False
    name: str = ""

    def __post_init__(self) -> None:
        if not self.name:
            object.__setattr__(self, "name", self.label)


class OutputDevice(TypedDict):
    """An audio output route (e.g. an AirPlay speaker)."""

    name: str
    kind: str
    selected: bool
    index: int


class PlaybackRefused(Exception):
    """The source declined an action (e.g. out of skips); the message is user-facing.

    Any :class:`PlaybackBackend` action may raise it; the UI shows it as a notification.
    """


@runtime_checkable
class PlaybackBackend(Protocol):
    """Transport control for one playback engine.

    ``get_state`` is called by the app's 1-second poll loop and is the only
    place a backend should do periodic work (e.g. queue continuation or
    refreshing now-playing metadata); widgets never poll a backend directly.
    Capabilities are reported per snapshot in :attr:`PlayerState.capabilities`.
    """

    async def get_state(self) -> PlayerState:
        """Return the current snapshot and run any per-tick housekeeping."""
        ...

    async def play_pause(self) -> None:
        """Toggle between playing and paused."""
        ...

    async def stop(self) -> None:
        """Stop or pause output; called when another backend takes over."""
        ...

    async def next_track(self) -> None:
        """Skip forward."""
        ...

    async def previous_track(self) -> None:
        """Skip backward."""
        ...

    async def seek(self, seconds: float) -> None:
        """Move the play position."""
        ...

    async def set_volume(self, level: int) -> None:
        """Set output volume, 0-100."""
        ...

    async def set_shuffle(self, enabled: bool) -> None:
        """Turn shuffle on or off."""
        ...

    async def set_repeat(self, mode: RepeatMode) -> None:
        """Set the repeat mode."""
        ...

    async def get_output_devices(self) -> list[OutputDevice]:
        """List selectable output devices."""
        ...

    async def set_output_device(self, index: int, selected: bool) -> None:
        """Select or deselect an output device by its index."""
        ...

    async def aclose(self) -> None:
        """Release resources (processes, sessions)."""
        ...


@runtime_checkable
class Collection(Protocol):
    """A browsable list of playable items that fills one browser tab."""

    id: str
    title: str
    backend: PlaybackBackend
    sort_modes: Sequence[str]
    status_message: str | None  # shown in place of the list (e.g. a login error)

    def cached_items(self) -> list[BrowseItem]:
        """Return items available without I/O, for instant first paint."""
        ...

    async def load_items(self) -> list[BrowseItem]:
        """Fetch a fresh item list.

        Returns [] when there's nothing fresher than :meth:`cached_items`
        (including transient failures); callers keep what they have.
        """
        ...

    def arrange(self, items: Sequence[BrowseItem], sort_mode: str) -> list[BrowseItem]:
        """Order items for display, optionally inserting header rows."""
        ...

    async def children(self, key: str) -> list[str]:
        """Return the track names inside an item ([] if it has none)."""
        ...

    async def play(self, key: str, child_index: int | None = None) -> None:
        """Play an item, or the 1-based ``child_index`` track within it."""
        ...

    def locate(self, state: PlayerState) -> str | None:
        """Return the key of the item that ``state`` is playing from, if any."""
        ...


@runtime_checkable
class Provider(Protocol):
    """A music source: one backend plus the collections it exposes."""

    id: str
    name: str
    backend: PlaybackBackend
    collections: Sequence[Collection]

    async def start(self) -> None:
        """Connect or log in; called once in the background after mount."""
        ...

    async def sync(
        self,
        *,
        force: bool = False,
        progress: ProgressCallback | None = None,
        on_updated: Callable[[str], None] | None = None,
    ) -> None:
        """Refresh cached library data.

        Args:
            force: Ignore any minimum interval between syncs.
            progress: Receives human-readable progress lines.
            on_updated: Called with a collection id as soon as that
                collection's data has changed, so the UI can re-list it.
        """
        ...

    async def aclose(self) -> None:
        """Shut down the provider and its backend."""
        ...
