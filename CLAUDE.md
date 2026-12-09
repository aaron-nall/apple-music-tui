# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Install dependencies
poetry install

# Run the app
poetry run apple-music-tui

# Run tests
poetry run pytest
poetry run pytest tests/test_music_client.py  # single file
poetry run pytest -v                          # verbose
```

## Architecture

Python 3.12+ TUI application built on [Textual](https://github.com/Textualize/textual). Controls Apple Music on macOS via osascript/AppleScript. No Apple Music API — all communication goes through `osascript` subprocess calls.

### Core modules

- **`app.py`** — `AppleMusicApp(App)`: root of the Textual app. Owns the 1-second polling loop (`_poll_state`), keyboard bindings, and synchronized lyrics orchestration. Talks to music sources **only** through `providers/base.py` interfaces and `providers/registry.py` — never import a concrete provider or `music_client` from `app.py` or `widgets/` (a test enforces this).
- **`providers/`** — pluggable music sources:
  - `base.py` — `PlaybackBackend` (transport + `get_state()` snapshot), `Collection` (one browser tab: list/arrange/children/play/locate), `Provider` (backend + collections + start/sync/aclose), `Capabilities` flags, and the normalized `PlayerState`.
  - `registry.py` — `ProviderRegistry` (tab order, active backend, switching stops the previous backend); `build_default_registry()` is the only place naming concrete providers.
  - `apple/` — one provider, one osascript backend (owns album/playlist continuation), two collections (playlists, albums).
  - `siriusxm/` — two tabs over one login and one mpv: live channels (one HLS broadcast each) and Xtra channels (a queue of separate songs handed out three at a time; the backend keeps mpv's playlist topped up from `get_state()`, moves on by itself when a song fails or stalls, and spends a rationed skip on "next"). `api.py` is the only module importing `aiosxm` (unofficial API, pinned) and mounts its HLS proxy on a random localhost port (the proxy adds auth headers and refreshes tokens/signed URLs). `player.py` drives `mpv` over JSON IPC on an inherited socketpair, so mpv exits whenever the app does (even on SIGKILL). `credentials.py` decrypts the gpg file named by `siriusxm_credentials_file` (line 1 username, line 2 password); never log or display its contents. Registered only when that config key is set. Requires `mpv` (`brew install mpv`).
- **`music_client.py`** — `MusicClient`: async wrapper around osascript, used by the Apple provider.
- **`library_cache.py`** — `LibraryCache`: SQLite cache (30-day TTL) for albums, tracks, playlists, and fetched lyrics, plus a generic `collection_items` table for provider lists (SiriusXM channels, 24h refresh TTL).
- **`lyrics.py`** — Fetches time-synced lyrics from lrclib.net, parses LRC format, and detects "gaps" (long silences between lyric lines).
- **`config.py`** — `AppConfig` (Pydantic Settings): persists user preferences (theme, `siriusxm_credentials_file`, `favorites` keyed by collection id) to `~/.config/apple-music-tui/config.json`. Write changes through `edit_config()`, which re-reads the file first and refuses to save when it couldn't be parsed (so a typo never gets replaced by defaults).
- **`themes.py`** — Custom Textual themes: `amber-terminal` and `green-terminal` (CRT phosphor styles).

### Widgets (`widgets/`)

Each widget is a self-contained Textual component mounted by `app.py`:

| Widget | Role |
|---|---|
| `now_playing.py` | Scrolling marquee for track/artist/album |
| `controls.py` | Play/pause, shuffle/repeat toggles, clickable volume bar |
| `browser.py` | Tabbed browser, one tab per registered collection, with expandable rows; favorites (matched by `BrowseItem.name`) are pinned to a section on top |
| `lyrics_overlay.py` | Full-screen overlay with synchronized lyrics; click a line to seek |
| `airplay_picker.py` | AirPlay device selection overlay |
| `status_bar.py` | Status display bar |

### Key patterns

- **State polling**: `app.py` polls the registry's active backend every second (`backend.get_state()`). Widget updates flow from this poll — don't implement separate polling inside widgets. Per-tick provider work (e.g. continuation) belongs in the backend's `get_state()`.
- **Capabilities**: each `PlayerState` carries `Capabilities`; widgets and actions show/hide/no-op controls from these flags instead of checking which provider is active. A backend that declines an action (e.g. out of skips) raises `PlaybackRefused`; the app shows its message as a notification.
- **Reactive properties**: Textual's `reactive` is used for data binding between app state and widget display.
- **Shutdown race**: Textual sets `App.is_running` False before removing widgets, but in-flight awaits (osascript, network) still resume. In `app.py`, check `self.is_running` after an await before touching widgets.
- **Album continuation**: `providers/apple/backend.py` auto-advances through album/playlist tracks when the current track ends, driven from `get_state()` (i.e. the app's poll loop).
- **Lyrics sync**: after fetching from lrclib.net (with library cache), lyrics lines are matched to the current playback position in the poll loop; gap lines are animated.
- **osascript calls are async**: all `MusicClient` methods are `async def` and should be awaited; they shell out to `osascript` under the hood.
