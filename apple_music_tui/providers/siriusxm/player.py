"""mpv as an external audio player, controlled over JSON IPC.

mpv is started with one end of a socketpair (``--input-ipc-client=fd://N``)
instead of a named socket. mpv quits as soon as that socket closes, and the OS
closes it whenever this process exits -- normally, by exception, or by
SIGKILL -- so mpv can never outlive the app.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import shutil
import socket
from typing import Any, Awaitable, Callable

from apple_music_tui.providers.base import PlaybackStatus

_log = logging.getLogger(__name__)

Spawn = Callable[..., Awaitable[asyncio.subprocess.Process]]

MPV_MISSING = "mpv is not installed; install it with: brew install mpv"


class PlayerUnavailable(Exception):
    """mpv is missing, failed to start, or exited; the message is user-facing."""


class MpvPlayer:
    """One long-lived mpv process, started lazily and restarted if it dies."""

    def __init__(self, binary: str = "mpv", *, spawn: Spawn = asyncio.create_subprocess_exec) -> None:
        """Create the player (no process is started yet).

        Args:
            binary: mpv executable name or path.
            spawn: Process factory; injectable for tests.
        """
        self._binary = binary
        self._spawn = spawn
        self._proc: asyncio.subprocess.Process | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._ids = itertools.count(1)
        self._volume = 50
        # Pushed by mpv via observe_property, so status() needs no round-trip.
        self._props: dict[str, Any] = {}
        self._start_lock = asyncio.Lock()
        self._path: str | None = shutil.which(binary)

    @property
    def installed(self) -> bool:
        """Whether the mpv binary was found (re-checked when starting fails)."""
        return self._path is not None

    @property
    def volume(self) -> int:
        """Current (or next-launch) volume, 0-100."""
        return self._volume

    @property
    def running(self) -> bool:
        """Whether the mpv process is alive and connected."""
        return self._proc is not None and self._proc.returncode is None and self._writer is not None

    async def _ensure_started(self) -> None:
        async with self._start_lock:
            if self.running:
                return
            await self._teardown()
            self._path = path = shutil.which(self._binary)
            if path is None:
                raise PlayerUnavailable(MPV_MISSING)
            ours, theirs = socket.socketpair()
            try:
                self._proc = await self._spawn(
                    path,
                    "--idle=yes",
                    "--no-video",
                    "--no-terminal",
                    f"--volume={self._volume}",
                    f"--input-ipc-client=fd://{theirs.fileno()}",
                    pass_fds=(theirs.fileno(),),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
            except OSError as err:
                ours.close()
                raise PlayerUnavailable(f"Couldn't start mpv ({err.strerror or err})") from err
            finally:
                theirs.close()  # mpv holds its own copy now
            reader, self._writer = await asyncio.open_unix_connection(sock=ours)
            self._props = {"idle-active": True, "pause": False, "playlist-pos": -1}
            self._read_task = asyncio.create_task(self._read_loop(reader))
            for observe_id, prop in enumerate(self._props, start=1):
                self._send({"command": ["observe_property", observe_id, prop]})

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        """Route replies to waiting commands and cache observed property changes."""
        try:
            while line := await reader.readline():
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("event") == "property-change" and msg.get("name") in self._props:
                    self._props[msg["name"]] = msg.get("data")
                    continue
                fut = self._pending.pop(msg.get("request_id"), None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)
        finally:
            self._writer = None
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(PlayerUnavailable("mpv exited"))
            self._pending.clear()

    async def command(self, *args: Any, timeout: float = 3.0) -> Any:
        """Send one IPC command, starting mpv if needed, and return its data.

        Raises:
            PlayerUnavailable: mpv is missing, died, or didn't answer.
        """
        await self._ensure_started()
        request_id = next(self._ids)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = fut
        try:
            self._send({"command": list(args), "request_id": request_id})
            assert self._writer is not None
            await self._writer.drain()
            reply = await asyncio.wait_for(fut, timeout)
        except (OSError, asyncio.TimeoutError) as err:
            raise PlayerUnavailable("mpv isn't responding") from err
        finally:
            self._pending.pop(request_id, None)
        if reply.get("error") != "success":
            _log.debug("mpv %s -> %s", args[0], reply.get("error"))
            return None
        return reply.get("data")

    def _send(self, msg: dict[str, Any]) -> None:
        assert self._writer is not None
        self._writer.write(json.dumps(msg).encode() + b"\n")

    async def load(self, url: str, *, start: float = 0.0) -> None:
        """Replace the whole playlist with ``url`` and play it.

        Args:
            url: What to play.
            start: Seconds into it to start.
        """
        if start > 0:
            await self.command("loadfile", url, "replace", -1, f"start={start:.3f}")
        else:
            await self.command("loadfile", url, "replace")
        await self.command("set_property", "pause", False)

    async def append(self, url: str) -> None:
        """Add ``url`` to the end of the playlist, starting it if mpv has run dry."""
        await self.command("loadfile", url, "append-play")

    async def next(self) -> None:
        """Move to the next playlist entry."""
        if self.running:
            await self.command("playlist-next", "force")

    async def seek(self, seconds: float) -> None:
        """Seek to an absolute position in the current entry."""
        if self.running:
            await self.command("seek", seconds, "absolute")

    async def position(self) -> float | None:
        """Seconds into the current entry, or None when nothing is loaded."""
        if not self.running:
            return None
        value = await self.command("get_property", "time-pos")
        return float(value) if isinstance(value, (int, float)) else None

    @property
    def playlist_pos(self) -> int:
        """Index of the current playlist entry (-1 when none)."""
        pos = self._props.get("playlist-pos")
        return pos if isinstance(pos, int) and self.running else -1

    async def set_pause(self, paused: bool) -> None:
        """Pause or unpause (no-op when mpv isn't running)."""
        if self.running:
            await self.command("set_property", "pause", paused)

    async def set_volume(self, level: int) -> None:
        """Set volume 0-100; remembered for the next start if not running."""
        self._volume = max(0, min(100, level))
        if self.running:
            await self.command("set_property", "volume", self._volume)

    async def stop(self) -> None:
        """Stop playback but keep the (idle) process."""
        if self.running:
            await self.command("stop")

    def status(self) -> PlaybackStatus:
        """Current transport status, from observed properties (no IPC)."""
        if not self.running or self._props.get("idle-active"):
            return "stopped"
        return "paused" if self._props.get("pause") else "playing"

    async def close(self) -> None:
        """Quit mpv, escalating to terminate/kill if it doesn't exit promptly."""
        proc = self._proc
        if proc is not None and proc.returncode is None:
            if self.running:
                try:
                    await self.command("quit", timeout=1.0)
                except PlayerUnavailable:
                    pass
            try:
                if not await self._exited(proc):
                    proc.terminate()
                    if not await self._exited(proc):
                        proc.kill()
                        await self._exited(proc)
            except ProcessLookupError:
                pass  # already gone
        await self._teardown()

    @staticmethod
    async def _exited(proc: asyncio.subprocess.Process, timeout: float = 2.0) -> bool:
        try:
            await asyncio.wait_for(proc.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def _teardown(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._writer = None
        if self._read_task is not None:
            self._read_task.cancel()
            try:
                await self._read_task
            except (asyncio.CancelledError, Exception):
                pass
            self._read_task = None
        self._proc = None
