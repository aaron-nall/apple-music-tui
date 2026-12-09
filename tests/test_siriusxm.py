"""SiriusXM provider tests: mocked mpv subprocess, mocked API client, no network."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import stat
from datetime import timedelta
from pathlib import Path

import pytest

from apple_music_tui.config import AppConfig
from apple_music_tui.library_cache import LibraryCache
from apple_music_tui.providers.base import Collection, PlaybackBackend, PlaybackRefused, Provider
from apple_music_tui.providers.registry import build_default_registry
from apple_music_tui.providers.siriusxm import player as player_mod
from apple_music_tui.providers.siriusxm import backend as backend_mod
from apple_music_tui.providers.siriusxm.api import (
    Channel,
    NowPlaying,
    SxmApiError,
    Track,
    _out_of_skips,
)
from apple_music_tui.providers.siriusxm.backend import SiriusXMBackend
from apple_music_tui.providers.siriusxm.collections import ChannelsCollection
from apple_music_tui.providers.siriusxm.credentials import CredentialsError, load_credentials
from apple_music_tui.providers.siriusxm.player import MPV_MISSING, MpvPlayer, PlayerUnavailable
from apple_music_tui.providers.siriusxm.provider import SiriusXMProvider

CHANNELS = [
    Channel(id="c26", entity_type="channel-linear", name="Classic Vinyl", number=26, genre="Rock"),
    Channel(id="c2", entity_type="channel-linear", name="Hits 1", number=2, genre="Pop"),
    Channel(id="c9", entity_type="channel-linear", name="Alt Nation", number=36, genre="Rock"),
    Channel(id="x1", entity_type="channel-xtra", name="1st Wave Deep Cuts", number=1125, genre="Rock"),
]
XTRA = CHANNELS[3]


def song(n: int, **kw) -> Track:
    return Track(id=f"t{n}", title=f"Song {n}", artist="Band", album="LP", duration=200.0, **kw)


# --- fakes ---------------------------------------------------------------


class FakeMpvProcess:
    """Speaks mpv's JSON IPC on the fd it was handed, like the real binary."""

    def __init__(self, fd: int, *, respond_to_quit: bool = True) -> None:
        self.args: list[str] = []
        self.returncode: int | None = None
        self.props = {
            "pause": False, "idle-active": True, "volume": 50.0, "path": None, "playlist-pos": -1, "time-pos": None,
        }
        self.playlist: list[str] = []
        self.commands: list[list] = []
        self.observed: set[str] = set()
        self.respond_to_quit = respond_to_quit
        self.signals: list[str] = []
        self._sock = socket.socket(fileno=os.dup(fd))
        self._exited = asyncio.Event()
        self._task = asyncio.create_task(self._serve())

    def _goto(self, pos: int) -> None:
        """Play playlist entry ``pos``, or go idle past the end."""
        if 0 <= pos < len(self.playlist):
            self.props.update({"playlist-pos": pos, "path": self.playlist[pos], "idle-active": False, "time-pos": 0.0})
        else:
            self.props.update({"playlist-pos": -1, "path": None, "idle-active": True, "time-pos": None})

    async def advance(self) -> None:
        """The current entry ended (or failed): move on, like mpv does by itself."""
        before = dict(self.props)
        self._goto(self.props["playlist-pos"] + 1)
        self._notify(before)
        await self._writer.drain()

    def _notify(self, before: dict) -> None:
        for name in self.observed:
            if before.get(name, object()) != self.props[name]:
                self._send({"event": "property-change", "name": name, "data": self.props[name]})

    def _send(self, obj: dict) -> None:
        self._writer.write(json.dumps(obj).encode() + b"\n")

    async def _serve(self) -> None:
        reader, writer = await asyncio.open_unix_connection(sock=self._sock)
        self._writer = writer
        send = self._send

        try:
            while line := await reader.readline():
                msg = json.loads(line)
                cmd = msg["command"]
                self.commands.append(cmd)
                before = dict(self.props)
                data = None
                if cmd[0] == "observe_property":
                    self.observed.add(cmd[2])
                    before.pop(cmd[2])  # mpv reports the current value right away
                elif cmd[0] == "loadfile" and cmd[2:3] in ([], ["replace"]):
                    self.playlist = [cmd[1]]
                    self._goto(0)
                    if len(cmd) > 4:
                        self.props["time-pos"] = float(cmd[4].removeprefix("start="))
                elif cmd[0] == "loadfile":  # append-play
                    self.playlist.append(cmd[1])
                    if self.props["idle-active"]:
                        self._goto(len(self.playlist) - 1)
                elif cmd[0] == "playlist-next":
                    self._goto(self.props["playlist-pos"] + 1)
                elif cmd[0] == "seek":
                    self.props["time-pos"] = float(cmd[1])
                elif cmd[0] == "stop":
                    self.playlist = []
                    self._goto(-1)
                elif cmd[0] == "set_property":
                    self.props[cmd[1]] = cmd[2]
                elif cmd[0] == "get_property":
                    data = self.props[cmd[1]]
                elif cmd[0] == "quit" and not self.respond_to_quit:
                    continue  # hang, like a wedged process
                self._notify(before)
                if "request_id" in msg:
                    send({"request_id": msg["request_id"], "error": "success", "data": data})
                await writer.drain()
                if cmd[0] == "quit":
                    break
        finally:
            writer.close()
            self._exit(0)

    def _exit(self, code: int) -> None:
        if self.returncode is None:
            self.returncode = code
        self._exited.set()

    def crash(self) -> None:
        self._task.cancel()
        self._exit(-11)

    async def wait(self) -> int:
        await self._exited.wait()
        return self.returncode  # type: ignore[return-value]

    def terminate(self) -> None:
        self.signals.append("TERM")
        if self.respond_to_quit:
            self._task.cancel()
            self._exit(-15)

    def kill(self) -> None:
        self.signals.append("KILL")
        self._task.cancel()
        self._exit(-9)


class FakeSpawner:
    def __init__(self, **proc_kwargs) -> None:
        self.procs: list[FakeMpvProcess] = []
        self._kwargs = proc_kwargs

    async def __call__(self, path: str, *args: str, pass_fds=(), **_kw) -> FakeMpvProcess:
        proc = FakeMpvProcess(pass_fds[0], **self._kwargs)
        proc.args = [path, *args]
        self.procs.append(proc)
        return proc


class FakeApi:
    def __init__(self, channels: list[Channel] = CHANNELS, *, fail_connect: Exception | None = None) -> None:
        self._channels = channels
        self.fail_connect = fail_connect
        self.now: dict[str, NowPlaying] = {}
        self.channel_calls = 0
        self.connected = self.closed = False
        # Xtra: results of successive fresh tunes and next-batch calls.
        self.tunes: list[list[Track]] = []
        self.batches: list[list[Track]] = []
        self.skips_left = 6

    async def connect(self) -> None:
        if self.fail_connect:
            raise self.fail_connect
        self.connected = True

    async def channels(self, refresh: bool = False) -> list[Channel]:
        self.channel_calls += 1
        return list(self._channels)

    async def now_playing(self) -> dict[str, NowPlaying]:
        return dict(self.now)

    def stream_url(self, channel: Channel) -> str:
        return f"http://127.0.0.1:9/stream/{channel.entity_type}/{channel.id}/playlist.m3u8"

    async def xtra_tracks(self, channel: Channel, *, fresh: bool) -> list[Track]:
        source = self.tunes if fresh else self.batches
        return source.pop(0) if source else []

    def track_url(self, channel: Channel, track: Track) -> str:
        return f"http://127.0.0.1:9/stream/{channel.entity_type}/{channel.id}/track/{track.id}/playlist.m3u8"

    async def skip(self, channel: Channel) -> None:
        if not self.skips_left:
            raise SxmApiError("No skips left on this channel right now")
        self.skips_left -= 1

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def mpv_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(player_mod.shutil, "which", lambda name: f"/opt/fake/{name}")


@pytest.fixture
def spawner(mpv_installed) -> FakeSpawner:
    return FakeSpawner()


@pytest.fixture
async def player(spawner: FakeSpawner):
    p = MpvPlayer(spawn=spawner)
    yield p
    await p.close()


# --- credentials -----------------------------------------------------------


def _fake_gpg(tmp_path: Path, body: str) -> str:
    script = tmp_path / "gpg"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


@pytest.fixture
def creds_file(tmp_path: Path) -> Path:
    f = tmp_path / "siriusxm-auth"
    f.write_bytes(b"\x85encrypted")
    return f


async def test_credentials_decrypt_two_lines(tmp_path: Path, creds_file: Path) -> None:
    gpg = _fake_gpg(tmp_path, r"printf 'me@example.com\nsecret pass\r\n'")
    assert await load_credentials(creds_file, gpg=gpg) == ("me@example.com", "secret pass")


async def test_credentials_errors_never_echo_secrets(tmp_path: Path, creds_file: Path) -> None:
    gpg = _fake_gpg(tmp_path, "echo 'hunter2-only-line'")
    with pytest.raises(CredentialsError) as err:
        await load_credentials(creds_file, gpg=gpg)
    assert "hunter2" not in str(err.value)

    gpg = _fake_gpg(tmp_path, "echo 'gpg: decryption failed: hunter2' >&2; exit 2")
    with pytest.raises(CredentialsError, match="exit 2") as err:
        await load_credentials(creds_file, gpg=gpg)
    assert "hunter2" not in str(err.value)


async def test_credentials_missing_file_or_gpg(tmp_path: Path, creds_file: Path) -> None:
    with pytest.raises(CredentialsError, match="not found"):
        await load_credentials(tmp_path / "nope", gpg=_fake_gpg(tmp_path, "true"))
    with pytest.raises(CredentialsError, match="gpg is not installed"):
        await load_credentials(creds_file, gpg=str(tmp_path / "no-such-gpg"))


# --- mpv process + IPC -----------------------------------------------------


async def test_player_lifecycle_load_pause_stop(player: MpvPlayer, spawner: FakeSpawner) -> None:
    assert player.status() == "stopped" and not spawner.procs  # lazy start
    await player.load("http://x/1.m3u8")
    (proc,) = spawner.procs
    assert any(a.startswith("--input-ipc-client=fd://") for a in proc.args)
    assert "--volume=50" in proc.args and "--no-video" in proc.args
    assert proc.observed == {"idle-active", "pause", "playlist-pos"}  # pushed, not polled
    assert player.status() == "playing"
    await player.set_pause(True)
    assert player.status() == "paused"
    await player.load("http://x/2.m3u8")  # channel switch reuses the process
    assert len(spawner.procs) == 1 and proc.props["path"] == "http://x/2.m3u8"
    assert player.status() == "playing"
    await player.stop()
    assert player.status() == "stopped"


async def test_player_volume_before_and_after_start(player: MpvPlayer, spawner: FakeSpawner) -> None:
    await player.set_volume(130)  # clamped, remembered for launch
    await player.load("http://x")
    assert "--volume=100" in spawner.procs[0].args
    await player.set_volume(30)
    assert spawner.procs[0].props["volume"] == 30


async def test_player_close_quits_process(player: MpvPlayer, spawner: FakeSpawner) -> None:
    await player.load("http://x")
    await player.close()
    proc = spawner.procs[0]
    assert proc.returncode == 0 and ["quit"] in proc.commands
    assert not player.running


async def test_player_close_escalates_when_mpv_hangs(mpv_installed) -> None:
    spawner = FakeSpawner(respond_to_quit=False)
    player = MpvPlayer(spawn=spawner)
    await player.load("http://x")
    await asyncio.wait_for(player.close(), 10)
    assert spawner.procs[0].signals[-1] == "KILL"


async def test_player_restarts_after_crash(player: MpvPlayer, spawner: FakeSpawner) -> None:
    await player.load("http://x")
    spawner.procs[0].crash()
    await asyncio.sleep(0.05)
    assert player.status() == "stopped"
    await player.load("http://x")
    assert len(spawner.procs) == 2 and player.status() == "playing"


async def test_player_missing_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(player_mod.shutil, "which", lambda name: None)
    player = MpvPlayer(spawn=FakeSpawner())
    assert not player.installed
    with pytest.raises(PlayerUnavailable, match="brew install mpv"):
        await player.load("http://x")


@pytest.mark.skipif(shutil.which("mpv") is None, reason="mpv not installed")
async def test_real_mpv_ipc_roundtrip_and_quit() -> None:
    player = MpvPlayer()
    await player.set_volume(10)
    assert await player.command("get_property", "volume") == 10
    assert player.status() == "stopped"  # idle, nothing loaded
    proc = player._proc
    await player.close()
    assert proc is not None and proc.returncode is not None


# --- backend -----------------------------------------------------------------


@pytest.fixture
async def backend(player: MpvPlayer) -> SiriusXMBackend:
    b = SiriusXMBackend(player)
    b.api = FakeApi()
    return b


async def test_backend_plays_channel_and_reports_now_playing(backend: SiriusXMBackend, spawner) -> None:
    backend.api.now = {"c26": NowPlaying(title="Baba O'Riley", artist="The Who")}
    await backend.play_channel(CHANNELS[0])
    assert spawner.procs[0].props["path"].endswith("/channel-linear/c26/playlist.m3u8")
    state = await backend.get_state()
    assert state.status == "playing" and state.context == "26  Classic Vinyl"
    assert state.title == "Classic Vinyl"  # metadata fetch runs in the background...
    await asyncio.sleep(0)
    state = await backend.get_state()
    assert (state.title, state.artist) == ("Baba O'Riley", "The Who")  # ...and lands on a later tick
    assert state.source == "c26" and state.duration is None
    assert state.album == ""  # the channel is display context, never the album
    caps = state.capabilities
    assert caps.is_live and not (caps.can_seek or caps.can_skip or caps.supports_airplay or caps.has_duration)
    assert caps.supports_lyrics  # a song with artist + title: lyrics can be looked up


async def test_backend_commercial_and_show_fallback(backend: SiriusXMBackend) -> None:
    backend.api.now = {"c26": NowPlaying(is_ad=True, title="Car Ad"), "c2": NowPlaying(show="Morning Show")}
    await backend.play_channel(CHANNELS[0])
    await backend.get_state(); await asyncio.sleep(0)
    state = await backend.get_state()
    assert state.title == "Commercial break" and not state.capabilities.supports_lyrics
    await backend.play_channel(CHANNELS[1])
    await backend.get_state(); await asyncio.sleep(0)
    state = await backend.get_state()
    assert state.title == "Morning Show" and not state.capabilities.supports_lyrics


async def test_backend_pause_then_resume_rejoins_live(backend: SiriusXMBackend, spawner) -> None:
    await backend.play_channel(CHANNELS[0])
    await backend.play_pause()
    assert (await backend.get_state()).status == "paused"
    loads_before = sum(c[0] == "loadfile" for c in spawner.procs[0].commands)
    await backend.play_pause()
    assert (await backend.get_state()).status == "playing"
    assert sum(c[0] == "loadfile" for c in spawner.procs[0].commands) == loads_before + 1


async def test_backend_stop_and_volume(backend: SiriusXMBackend, spawner) -> None:
    await backend.play_channel(CHANNELS[0])
    await backend.set_volume(70)
    assert spawner.procs[0].props["volume"] == 70
    await backend.stop()
    state = await backend.get_state()
    assert state.status == "stopped" and state.volume == 70 and state.source == ""


async def test_backend_reports_missing_mpv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(player_mod.shutil, "which", lambda name: None)
    backend = SiriusXMBackend(MpvPlayer(spawn=FakeSpawner()))
    backend.api = FakeApi()
    await backend.play_channel(CHANNELS[0])  # doesn't raise
    state = await backend.get_state()
    assert not state.available and state.message == MPV_MISSING


# --- channels collection -----------------------------------------------------


def _live_tab(backend: SiriusXMBackend, cache: LibraryCache) -> ChannelsCollection:
    return ChannelsCollection(
        backend, cache, collection_id="siriusxm.channels", title="SiriusXM", entity_type="channel-linear",
    )


@pytest.fixture
def channels(backend: SiriusXMBackend, cache: LibraryCache) -> ChannelsCollection:
    return _live_tab(backend, cache)


async def test_channels_fetch_cache_and_ttl(channels: ChannelsCollection, cache: LibraryCache) -> None:
    items = await channels.load_items()
    assert {i.key for i in items} == {"c26", "c2", "c9"} and not any(i.expandable for i in items)
    assert await channels.load_items() == []  # cache is fresh: nothing new, no refetch
    assert channels.backend.api.channel_calls == 1
    fresh = _live_tab(channels.backend, cache)
    assert [i.label for i in fresh.arrange(fresh.cached_items(), "number")][0] == "\u2007\u20072  Hits 1"
    assert cache.get_collection_items(channels.id, timedelta(0)) is None  # expiry is honored
    assert await channels.refresh(force=True)
    assert channels.backend.api.channel_calls == 2


async def test_failed_fetch_is_not_retried_immediately(channels: ChannelsCollection) -> None:
    api = channels.backend.api

    async def boom(refresh: bool = False):
        api.channel_calls += 1
        raise RuntimeError("network down")

    api.channels = boom
    assert await channels.load_items() == []
    assert await channels.refresh() == []  # e.g. the sync right after startup
    assert api.channel_calls == 1
    await channels.refresh(force=True)
    assert api.channel_calls == 2


def test_collection_freshness_reads_timestamp_only(cache: LibraryCache) -> None:
    assert not cache.collection_is_fresh("x", timedelta(hours=1))
    cache.store_collection_items("x", [{"id": "1"}])
    assert cache.collection_is_fresh("x", timedelta(hours=1))
    assert not cache.collection_is_fresh("x", timedelta(0))


async def test_channels_need_login(channels: ChannelsCollection) -> None:
    channels.backend.api = None
    assert await channels.load_items() == []


async def test_channels_arrange_modes(channels: ChannelsCollection) -> None:
    items = await channels.load_items()
    assert [i.key for i in channels.arrange(items, "number")] == ["c2", "c26", "c9"]
    assert [i.key for i in channels.arrange(items, "name")] == ["c9", "c26", "c2"]
    grouped = channels.arrange(items, "category")
    assert [(i.label if i.header else i.key) for i in grouped] == ["Pop", "c2", "Rock", "c26", "c9"]
    assert all(i.header for i in grouped if i.label in ("Pop", "Rock"))


async def test_favorite_channels_pin_by_name_and_drop_empty_categories(channels: ChannelsCollection) -> None:
    from apple_music_tui.widgets.browser import Browser

    items = await channels.load_items()
    browser = Browser([channels], {channels.id: ["Hits 1", "Classic Vinyl"]})
    tab = browser._tab(channels.id)
    tab.items = items
    tab.sort_idx = channels.sort_modes.index("category")

    def shown(arranged):
        return [(i.label if i.header else i.key) for i in arranged]

    # Stored by name, not the "  2  Hits 1" label; "Pop" lost its only channel.
    assert shown(browser._arranged(tab)) == ["★ Favorites", "c2", "c26", "Rock", "c9"]
    tab.sort_idx = channels.sort_modes.index("number")
    assert shown(browser._arranged(tab)) == ["★ Favorites", "c2", "c26", "All SiriusXM", "c9"]


async def test_channels_play_and_locate(channels: ChannelsCollection, spawner) -> None:
    await channels.load_items()
    await channels.play("c9")
    state = await channels.backend.get_state()
    assert channels.locate(state) == "c9"
    assert await channels.children("c9") == []


# --- provider + registry ---------------------------------------------------------


def _provider(cache: LibraryCache, player: MpvPlayer, api: FakeApi, creds=("u@x", "pw")) -> SiriusXMProvider:
    async def load(_path: Path) -> tuple[str, str]:
        if isinstance(creds, Exception):
            raise creds
        return creds

    return SiriusXMProvider(Path("/dev/null"), cache, api_factory=lambda u, p: api, player=player, load_creds=load)


async def test_provider_start_sync_and_close(cache: LibraryCache, player: MpvPlayer) -> None:
    api = FakeApi()
    provider = _provider(cache, player, api)
    assert isinstance(provider, Provider) and isinstance(provider.backend, PlaybackBackend)
    assert isinstance(provider.channels, Collection)
    assert provider.channels.status_message  # "signing in" until started
    await provider.start()
    assert api.connected and provider.channels.status_message is None
    updated: list[str] = []
    await provider.sync(on_updated=updated.append)
    assert updated == ["siriusxm.channels", "siriusxm.xtra"]
    assert [i.key for i in provider.xtra.cached_items()] == ["x1"]  # each tab lists its own kind
    assert "x1" not in {i.key for i in provider.channels.cached_items()}
    await provider.sync(on_updated=updated.append)  # fresh cache: no refetch
    assert updated == ["siriusxm.channels", "siriusxm.xtra"]
    await provider.channels.play("c2")
    await provider.aclose()
    assert api.closed and not player.running


@pytest.mark.parametrize(
    ("creds", "api_error", "expected"),
    [
        (CredentialsError("SiriusXM credentials file not found: x"), None, "not found"),
        (("u", "pw"), SxmApiError("SiriusXM login failed; check the credentials file"), "login failed"),
        (("u", "pw"), RuntimeError("boom pw=pw"), "unavailable"),
    ],
)
async def test_provider_start_failures_become_tab_message(
    cache: LibraryCache, player: MpvPlayer, creds, api_error, expected
) -> None:
    provider = _provider(cache, player, FakeApi(fail_connect=api_error), creds=creds)
    await provider.start()
    assert expected in provider.channels.status_message
    assert provider.xtra.status_message == provider.channels.status_message
    assert "pw" not in provider.channels.status_message.replace("unavailable", "")
    assert provider.backend.api is None
    await provider.sync()  # no-op without a session


def test_registry_includes_siriusxm_only_when_configured(cache: LibraryCache, tmp_path: Path) -> None:
    unconfigured = build_default_registry(AppConfig.model_construct(theme="t"), cache)
    assert [p.id for p in unconfigured.providers] == ["apple"]
    configured = build_default_registry(
        AppConfig.model_construct(theme="t", siriusxm_credentials_file=str(tmp_path / "auth")), cache
    )
    assert [p.id for p in configured.providers] == ["apple", "siriusxm"]
    assert [c.id for c in configured.collections][-2:] == ["siriusxm.channels", "siriusxm.xtra"]


# --- Xtra channels ---------------------------------------------------------------


def _playlist_ids(proc) -> list[str]:
    return [url.split("/track/")[1].split("/")[0] for url in proc.playlist]


async def _song_ends(backend: SiriusXMBackend, proc) -> None:
    """The current song ends; returns once the player has seen mpv's notices.

    mpv answers a command only after sending earlier events, so one round
    trip is enough.
    """
    await proc.advance()
    await backend.player.command("get_property", "pause")


async def test_xtra_queues_songs_with_track_metadata(backend: SiriusXMBackend, spawner) -> None:
    backend.api.tunes = [[song(1, start_offset=42.0), song(2), song(3)]]
    await backend.play_channel(XTRA)
    (proc,) = spawner.procs
    assert _playlist_ids(proc) == ["t1", "t2", "t3"]
    state = await backend.get_state()
    assert (state.title, state.artist, state.album) == ("Song 1", "Band", "LP")
    assert state.duration == 200.0 and state.position == 42.0  # joined mid-song
    assert state.context == "1125  1st Wave Deep Cuts" and state.source == "x1"
    caps = state.capabilities
    assert caps.has_duration and caps.can_skip and caps.supports_lyrics
    assert not (caps.is_live or caps.can_seek or caps.supports_shuffle_repeat)


async def test_xtra_refills_when_low_and_retunes_when_queue_repeats(backend: SiriusXMBackend, spawner) -> None:
    api = backend.api
    api.tunes = [[song(1), song(2), song(3)], [song(5), song(6)]]
    api.batches = [[song(3), song(4)], [song(4)]]  # the next batch overlaps; later it only repeats
    await backend.play_channel(XTRA)
    proc = spawner.procs[0]
    await backend.get_state()  # 2 songs follow the current one: enough
    assert backend._refill_task is None

    await _song_ends(backend, proc)
    await backend.get_state()  # 1 follows: top up from the next batch, minus the repeat
    await backend._refill_task
    assert _playlist_ids(proc) == ["t1", "t2", "t3", "t4"]

    await _song_ends(backend, proc)
    await backend.get_state()  # next batch has nothing new: tune again
    await backend._refill_task
    assert _playlist_ids(proc) == ["t1", "t2", "t3", "t4", "t5", "t6"]


async def test_xtra_moves_on_when_a_song_stalls(backend: SiriusXMBackend, spawner, monkeypatch) -> None:
    monkeypatch.setattr(backend_mod, "STALL_TIMEOUT", 0.0)
    backend.api.tunes = [[song(1), song(2), song(3)]]
    await backend.play_channel(XTRA)
    proc = spawner.procs[0]
    await backend.player.set_pause(True)
    await backend.get_state()
    await backend.get_state()
    assert proc.props["playlist-pos"] == 0  # paused isn't stalled

    await backend.player.set_pause(False)
    await backend.get_state()  # first sight of this position
    await backend.get_state()  # no progress since: move on
    assert (await backend.get_state()).title == "Song 2"
    assert backend.api.skips_left == 6  # recovering doesn't spend a skip


async def test_xtra_restarts_after_running_dry(backend: SiriusXMBackend, spawner, monkeypatch) -> None:
    monkeypatch.setattr(backend_mod, "REFILL_RETRY", 0.0)
    backend.api.tunes = [[song(1)]]
    await backend.play_channel(XTRA)
    await backend.get_state()
    await backend._refill_task  # nothing new anywhere
    proc = spawner.procs[0]
    await _song_ends(backend, proc)  # the only song ends (or fails): mpv goes idle
    assert (await backend.get_state()).status == "stopped"
    await backend._refill_task

    backend.api.tunes = [[song(7)]]
    await backend.get_state()  # still dry: try again
    await backend._refill_task
    state = await backend.get_state()
    assert (state.status, state.title) == ("playing", "Song 7")


async def test_xtra_next_spends_a_skip_previous_restarts(backend: SiriusXMBackend, spawner) -> None:
    backend.api.tunes = [[song(1), song(2), song(3)]]
    backend.api.skips_left = 1
    await backend.play_channel(XTRA)
    proc = spawner.procs[0]
    await backend.next_track()
    assert proc.props["playlist-pos"] == 1 and backend.api.skips_left == 0
    with pytest.raises(PlaybackRefused, match="No skips left"):
        await backend.next_track()
    assert proc.props["playlist-pos"] == 1

    proc.props["time-pos"] = 90.0
    await backend.previous_track()
    assert proc.props["time-pos"] == 0.0 and proc.props["playlist-pos"] == 1

    await backend.play_pause()
    assert (await backend.get_state()).status == "paused"
    await backend.play_pause()  # resumes the song; no re-tune
    state = await backend.get_state()
    assert (state.status, state.title) == ("playing", "Song 2")


async def test_live_next_is_a_noop_and_switching_replaces_the_queue(backend: SiriusXMBackend, spawner) -> None:
    backend.api.tunes = [[song(1), song(2)]]
    await backend.play_channel(XTRA)
    await backend.play_channel(CHANNELS[0])
    proc = spawner.procs[0]
    assert proc.playlist == [backend.api.stream_url(CHANNELS[0])]
    await backend.next_track()
    assert backend.api.skips_left == 6


async def test_xtra_with_nothing_to_play_reports_it(backend: SiriusXMBackend) -> None:
    await backend.play_channel(XTRA)  # no tunes queued up
    state = await backend.get_state()
    assert not state.available and "nothing to play" in state.message


def test_out_of_skips_message_names_refill_time() -> None:
    assert "more at" in _out_of_skips("2026-12-09T18:30:00Z")
    assert _out_of_skips(None) == _out_of_skips("garbage") == "No skips left on this channel right now"
