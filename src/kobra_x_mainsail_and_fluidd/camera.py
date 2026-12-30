"""Camera support: FLV/RTSP -> MJPEG via ffmpeg (optional, only if ffmpeg exists).

The printer's camera endpoint only tolerates a single client, so all viewers and
snapshots share one upstream ffmpeg process per camera URL through a small hub.
"""

from __future__ import annotations

import asyncio
import atexit
import functools
import logging
import re
import shutil
import subprocess
import time
from typing import Any, Awaitable

from aiohttp import web

log = logging.getLogger("kobra_x_mainsail_and_fluidd.camera")

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"
FIRST_FRAME_TIMEOUT = 10.0
IDLE_GRACE = 4.0
SNAPSHOT_FRAME_MAX_AGE = 2.0
HUB_SNAPSHOT_WAIT = 2.0
FAILURE_COOLDOWN_BASE = 5.0
FAILURE_COOLDOWN_MAX = 15.0
QUEUE_MAXSIZE = 2


def ffmpeg_path() -> str | None:
    return shutil.which("ffmpeg")


@functools.lru_cache(maxsize=1)
def _ffmpeg_version() -> tuple[int, int] | None:
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        return None
    try:
        out = subprocess.run(
            [ffmpeg, "-version"], capture_output=True, text=True, timeout=5, check=False
        ).stdout
    except Exception:  # noqa: BLE001
        return None
    m = re.search(r"ffmpeg version n?(\d+)\.(\d+)", out)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _fps_mode_args() -> list[str]:
    """-vsync was removed in FFmpeg 9; -fps_mode appeared in FFmpeg 5.1."""
    version = _ffmpeg_version()
    if version is None:
        return []
    if version >= (5, 1):
        return ["-fps_mode", "passthrough"]
    return ["-vsync", "passthrough"]


def _input_args(url: str) -> list[str]:
    base = ["-fflags", "nobuffer", "-flags", "low_delay", "-timeout", "10000000"]
    if url.lower().startswith("rtsp://"):
        return [*base, "-probesize", "32", "-analyzeduration", "0", "-rtsp_transport", "tcp"]
    return [
        *base,
        "-use_wallclock_as_timestamps",
        "1",
        "-probesize",
        "500000",
        "-analyzeduration",
        "500000",
    ]


def _stream_args(url: str) -> list[str]:
    return [
        "-loglevel",
        "error",
        *_input_args(url),
        "-i",
        url,
        *_fps_mode_args(),
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-q:v",
        "3",
        "-flush_packets",
        "1",
        "pipe:1",
    ]


def _snapshot_args(url: str) -> list[str]:
    return [
        "-loglevel",
        "error",
        *_input_args(url),
        "-i",
        url,
        "-frames:v",
        "1",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-q:v",
        "3",
        "pipe:1",
    ]


def _extract_jpeg(buf: bytes) -> bytes | None:
    start = buf.find(SOI)
    if start == -1:
        return None
    end = buf.find(EOI, start + 2)
    if end == -1:
        return None
    return buf[start : end + 2]


def _clean_stderr(data: bytes | str | None) -> str:
    if isinstance(data, bytes):
        text = data.decode(errors="replace")
    else:
        text = str(data or "")
    return " | ".join(line.strip() for line in text.splitlines() if line.strip())[-600:]


async def _drain_stderr(
    proc: asyncio.subprocess.Process, holder: list[str], tail: int = 2000
) -> None:
    """Read ffmpeg's stderr so the pipe never blocks; keep the last few KB for logs."""
    assert proc.stderr is not None
    chunks: list[bytes] = []
    size = 0
    try:
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
            while size > tail and chunks:
                size -= len(chunks[0])
                chunks.pop(0)
        holder[0] = _clean_stderr(b"".join(chunks)[-tail:])
    except Exception:  # noqa: BLE001
        pass


# --- failure cooldown -------------------------------------------------------

# url -> (cooldown_until_monotonic, consecutive_failures)
_backoff: dict[str, tuple[float, int]] = {}


def _cooldown_remaining(url: str) -> float:
    until, _ = _backoff.get(url, (0.0, 0))
    return max(0.0, until - time.monotonic())


def _record_failure(url: str) -> None:
    _, failures = _backoff.get(url, (0.0, 0))
    failures += 1
    delay = min(FAILURE_COOLDOWN_BASE * (2 ** (failures - 1)), FAILURE_COOLDOWN_MAX)
    _backoff[url] = (time.monotonic() + delay, failures)
    log.debug("camera failure cooldown %s for %.1fs (attempt %d)", url, delay, failures)


def _reset_backoff(url: str) -> None:
    _backoff.pop(url, None)


# --- shared stream hub ------------------------------------------------------

_background_tasks: set[asyncio.Task[Any]] = set()


def _spawn(coro: Awaitable[Any]) -> None:
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        close = getattr(coro, "close", None)
        if close is not None:
            close()
        return
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _push_frame(queue: asyncio.Queue[bytes], jpeg: bytes) -> None:
    """Drop the oldest frame when a viewer is slow so the reader never blocks."""
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        queue.put_nowait(jpeg)
    except asyncio.QueueFull:
        pass


class _CameraHub:
    """One upstream ffmpeg stream for one camera URL, fanned out to viewers."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.loop = asyncio.get_running_loop()
        self.closed = asyncio.Event()
        self.subscribers: set[asyncio.Queue[bytes]] = set()
        self.latest: bytes | None = None
        self.latest_at = 0.0
        self.proc: asyncio.subprocess.Process | None = None
        self.reader_task: asyncio.Task[None] | None = None
        self.drain_task: asyncio.Task[None] | None = None
        self.stderr_holder: list[str] = [""]
        self.idle_handle: asyncio.TimerHandle | None = None
        self.stopping = False

    async def start(self) -> None:
        ffmpeg = ffmpeg_path()
        if not ffmpeg:
            raise RuntimeError("ffmpeg is not available")
        proc = await asyncio.create_subprocess_exec(
            ffmpeg,
            *_stream_args(self.url),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self.proc = proc
        self.drain_task = asyncio.create_task(_drain_stderr(proc, self.stderr_holder))
        self.reader_task = asyncio.create_task(self._read_loop())

    def add_subscriber(self, *, push_latest: bool) -> asyncio.Queue[bytes]:
        if self.idle_handle is not None:
            self.idle_handle.cancel()
            self.idle_handle = None
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=QUEUE_MAXSIZE)
        self.subscribers.add(queue)
        if push_latest and self.latest is not None:
            _push_frame(queue, self.latest)
        return queue

    def remove_subscriber(self, queue: asyncio.Queue[bytes]) -> None:
        self.subscribers.discard(queue)
        if not self.subscribers and not self.closed.is_set() and not self.stopping:
            if self.idle_handle is None:
                self.idle_handle = self.loop.call_later(IDLE_GRACE, self._on_idle)

    def _on_idle(self) -> None:
        self.idle_handle = None
        if self.subscribers or self.closed.is_set() or self.stopping:
            return
        _spawn(_stop_hub(self))

    async def _read_loop(self) -> None:
        proc = self.proc
        assert proc is not None and proc.stdout is not None
        buf = b""
        got_frame = False
        try:
            while True:
                timeout = None if got_frame else FIRST_FRAME_TIMEOUT
                try:
                    jpeg, buf = await _next_jpeg(proc, buf, timeout)
                except asyncio.CancelledError:
                    self.stopping = True
                    raise
                except Exception as e:  # noqa: BLE001
                    log.debug("camera stream read error: %s", e)
                    break
                if jpeg is None:
                    break
                if not got_frame:
                    got_frame = True
                    _reset_backoff(self.url)
                self.latest = jpeg
                self.latest_at = time.monotonic()
                for queue in list(self.subscribers):
                    _push_frame(queue, jpeg)
        finally:
            await self._cleanup(proc, got_frame)

    async def _cleanup(self, proc: asyncio.subprocess.Process, got_frame: bool) -> None:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            await proc.wait()
        except Exception:  # noqa: BLE001
            pass
        drain = self.drain_task
        if drain is not None:
            try:
                await asyncio.wait_for(asyncio.shield(drain), 2.0)
            except Exception:  # noqa: BLE001
                drain.cancel()
                await asyncio.gather(drain, return_exceptions=True)
        if self.idle_handle is not None:
            self.idle_handle.cancel()
            self.idle_handle = None
        if _hubs.get(self.url) is self:
            _hubs.pop(self.url, None)
        self.closed.set()
        if not self.stopping:
            if got_frame:
                log.warning("camera stream ended (%s)", self.stderr_holder[0])
            else:
                log.warning("camera stream produced no frame (%s)", self.stderr_holder[0])
            _record_failure(self.url)


_hubs: dict[str, _CameraHub] = {}


def _kill_all_hubs() -> None:
    """Best-effort kill of upstream ffmpeg processes on interpreter shutdown."""
    for hub in list(_hubs.values()):
        proc = hub.proc
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
    _hubs.clear()


atexit.register(_kill_all_hubs)


def _active_hub(url: str) -> _CameraHub | None:
    hub = _hubs.get(url)
    if hub is None:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    if hub.loop is not loop or loop.is_closed():
        # Left over from a closed event loop (tests, shutdown); forget it.
        _hubs.pop(url, None)
        return None
    if hub.closed.is_set() or hub.stopping:
        return None
    return hub


async def _stop_hub(hub: _CameraHub) -> None:
    if hub.stopping:
        return
    hub.stopping = True
    if hub.idle_handle is not None:
        hub.idle_handle.cancel()
        hub.idle_handle = None
    if _hubs.get(hub.url) is hub:
        _hubs.pop(hub.url, None)
    proc = hub.proc
    if proc is not None and proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    task = hub.reader_task
    if task is not None and not task.done():
        try:
            await asyncio.wait_for(asyncio.shield(task), 5.0)
        except asyncio.TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        except Exception:  # noqa: BLE001
            pass
    hub.closed.set()


def _unsubscribe(hub: _CameraHub, queue: asyncio.Queue[bytes]) -> None:
    hub.remove_subscriber(queue)


async def _subscribe(url: str) -> tuple[_CameraHub, asyncio.Queue[bytes]]:
    hub = _active_hub(url)
    if hub is not None:
        return hub, hub.add_subscriber(push_latest=True)
    if _cooldown_remaining(url) > 0:
        raise web.HTTPServiceUnavailable(text="Camera stream unavailable")
    hub = _CameraHub(url)
    _hubs[url] = hub
    queue = hub.add_subscriber(push_latest=False)
    try:
        await hub.start()
    except Exception as e:  # noqa: BLE001
        log.warning("camera stream failed to start: %s", e)
        hub.stopping = True
        if _hubs.get(url) is hub:
            _hubs.pop(url, None)
        hub.closed.set()
        hub.remove_subscriber(queue)
        _record_failure(url)
        raise web.HTTPServiceUnavailable(text="Camera stream unavailable") from None
    return hub, queue


async def _wait_frame(
    hub: _CameraHub, queue: asyncio.Queue[bytes], timeout: float | None
) -> bytes | None:
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    while True:
        if not queue.empty():
            return queue.get_nowait()
        if hub.closed.is_set() or hub.loop is not loop:
            return None
        remaining = None if deadline is None else deadline - loop.time()
        if remaining is not None and remaining <= 0:
            return None
        get_task = asyncio.create_task(queue.get())
        closed_task = asyncio.create_task(hub.closed.wait())
        try:
            done, pending = await asyncio.wait(
                {get_task, closed_task},
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            for task in (get_task, closed_task):
                task.cancel()
            await asyncio.gather(get_task, closed_task, return_exceptions=True)
            raise
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if get_task in done and not get_task.cancelled():
            exc = get_task.exception()
            if exc is None:
                return get_task.result()
        # Either closed, timed out, or a frame raced with cleanup; re-check at top.


# --- snapshot ---------------------------------------------------------------

_url_locks: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}


def _snapshot_lock(url: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    entry = _url_locks.get(url)
    if entry is None or entry[0] is not loop or loop.is_closed():
        lock = asyncio.Lock()
        _url_locks[url] = (loop, lock)
        return lock
    return entry[1]


async def _snapshot_from_hub(hub: _CameraHub, timeout: float) -> bytes | None:
    latest = hub.latest
    if latest is not None and time.monotonic() - hub.latest_at < SNAPSHOT_FRAME_MAX_AGE:
        return latest
    queue = hub.add_subscriber(push_latest=False)
    try:
        frame = await _wait_frame(hub, queue, min(timeout, HUB_SNAPSHOT_WAIT))
        if frame is not None:
            return frame
        latest = hub.latest
        if latest is not None and time.monotonic() - hub.latest_at < SNAPSHOT_FRAME_MAX_AGE:
            return latest
        return None
    finally:
        hub.remove_subscriber(queue)


async def snapshot(url: str, timeout: float = 10.0) -> bytes | None:
    if not ffmpeg_path() or not url:
        return None
    hub = _active_hub(url)
    if hub is not None:
        return await _snapshot_from_hub(hub, timeout)
    async with _snapshot_lock(url):
        hub = _active_hub(url)
        if hub is not None:
            return await _snapshot_from_hub(hub, timeout)
        if _cooldown_remaining(url) > 0:
            log.debug("camera snapshot skipped during cooldown")
            return None
        return await _snapshot_oneshot(url, timeout)


async def _snapshot_oneshot(url: str, timeout: float) -> bytes | None:
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg,
            *_snapshot_args(url),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception as e:  # noqa: BLE001
        log.warning("camera snapshot failed to start: %s", e)
        _record_failure(url)
        return None
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        try:
            out, err = await proc.communicate()
        except Exception:  # noqa: BLE001
            out, err = b"", b""
        log.warning("camera snapshot timed out (%s)", _clean_stderr(err))
        _record_failure(url)
        return None
    except Exception:  # noqa: BLE001
        proc.kill()
        try:
            await proc.communicate()
        except Exception:  # noqa: BLE001
            pass
        return None
    jpeg = _extract_jpeg(out)
    if jpeg is None:
        log.warning("camera snapshot produced no frame (%s)", _clean_stderr(err))
        _record_failure(url)
    else:
        _reset_backoff(url)
    return jpeg


async def _next_jpeg(
    proc: asyncio.subprocess.Process, buf: bytes, timeout: float | None
) -> tuple[bytes | None, bytes]:
    assert proc.stdout is not None
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    while True:
        start = buf.find(SOI)
        if start == -1:
            buf = b""
        else:
            end = buf.find(EOI, start + 2)
            if end != -1:
                return buf[start : end + 2], buf[end + 2 :]
            buf = buf[start:]
        wait = None
        if deadline is not None:
            wait = deadline - loop.time()
            if wait <= 0:
                return None, buf
        try:
            chunk = await asyncio.wait_for(proc.stdout.read(65536), wait)
        except asyncio.TimeoutError:
            return None, buf
        if not chunk:
            return None, buf
        buf += chunk


def _frame_part(jpeg: bytes) -> bytes:
    return (
        b"--frame\r\n"
        b"Content-Type: image/jpeg\r\n"
        + f"Content-Length: {len(jpeg)}\r\n\r\n".encode()
        + jpeg
        + b"\r\n"
    )


async def stream(url: str, request: web.Request) -> web.StreamResponse:
    if not ffmpeg_path() or not url:
        raise web.HTTPServiceUnavailable(text="Camera not available (no URL or ffmpeg)")
    hub, queue = await _subscribe(url)
    try:
        first = await _wait_frame(hub, queue, FIRST_FRAME_TIMEOUT)
        if first is None:
            raise web.HTTPServiceUnavailable(text="Camera stream unavailable")
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "multipart/x-mixed-replace; boundary=frame",
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
            },
        )
        try:
            await resp.prepare(request)
            await resp.write(_frame_part(first))
            while True:
                jpeg = await _wait_frame(hub, queue, None)
                if jpeg is None:
                    break
                await resp.write(_frame_part(jpeg))
        except (asyncio.CancelledError, ConnectionError) as e:
            # ConnectionError covers ConnectionResetError, BrokenPipeError and
            # aiohttp's ClientConnectionResetError; clients reconnect aggressively.
            log.debug("camera stream client disconnected: %s", e or type(e).__name__)
        except Exception as e:  # noqa: BLE001
            log.debug("camera stream ended: %s", e)
        return resp
    finally:
        _unsubscribe(hub, queue)
