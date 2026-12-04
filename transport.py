"""Byte sources: the serial port (live, read-only) and a capture file (replay).

The port is only ever read, never written: the device streams by itself. It is
opened exclusively twice over: pyserial's ``exclusive=True`` is an advisory
flock that a plain ``cat`` or the vendor tool ignore, so the tty is also put in
exclusive mode (TIOCEXCL): any other open fails with EBUSY. A process with
CAP_SYS_ADMIN (root on the host, a privileged container) bypasses TIOCEXCL.

The port buffers about 4.7 kB (about 210 ms at 4 blocks): ``ThreadedReader``
reads it in a thread into a bounded queue and drops (and counts) a chunk when the
queue is full, so the read loop never blocks on the consumer.
"""

import errno
import fcntl
import os
import queue
import termios
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import serial

from .errors import (
    PortBusyError,
    PortError,
    PortLostError,
    PortNotFoundError,
    PortPermissionError,
    UsageError,
)
from .protocol.constants import BAUD_RATE

READ_TIMEOUT_S = 0.1
CHUNK_SIZE = 4096
QUEUE_CHUNKS = 512  # about 5 s of stream

HINT_NOT_FOUND = (
    "check the port path in the config (prefer /dev/serial/by-id/...); in Docker, map the "
    "device into the container with the same path"
)
HINT_PERMISSION = (
    "add the user to the dialout group and log in again; in Docker, add group_add: [dialout] "
    "and map the device read-write"
)
HINT_BUSY = "another process holds the port: find it with fuser -v <port>"
# pyserial reports a failed exclusive lock (its flock) by this text, without an errno.
_LOCK_FAILURE_TEXT = "exclusively lock"
HINT_LOST = "unplugged? If the CP2102 does not come back: master off, replug USB, master on"


@dataclass(frozen=True, slots=True)
class Chunk:
    data: bytes  # b"" for a read timeout: no byte for READ_TIMEOUT_S
    t_mono_ns: int | None  # host monotonic stamp at read return; None in a replay


def port_error(port: str, exc: BaseException) -> PortError:
    """Map an open failure to its PortError kind, with a hint."""
    code = getattr(exc, "errno", None)
    detail = str(exc)
    if _LOCK_FAILURE_TEXT not in detail and isinstance(code, int):
        detail = f"cannot open: {os.strerror(code)}"
    if code in (errno.ENOENT, errno.ENODEV, errno.ENXIO):
        return PortNotFoundError(port, detail, HINT_NOT_FOUND)
    if code in (errno.EACCES, errno.EPERM):
        return PortPermissionError(port, detail, HINT_PERMISSION)
    if code in (errno.EBUSY, errno.EAGAIN) or _LOCK_FAILURE_TEXT in detail:
        return PortBusyError(port, detail, HINT_BUSY)
    return PortError(port, detail)


class SerialPort:
    """921600 baud 8N1, read-only; each chunk is stamped when the read returns."""

    def __init__(self, path: str, timeout: float = READ_TIMEOUT_S) -> None:
        self.path = path
        try:
            self._serial = serial.Serial(path, BAUD_RATE, timeout=timeout, exclusive=True)
        except (serial.SerialException, OSError, ValueError) as exc:
            raise port_error(path, exc) from exc
        try:
            fcntl.ioctl(self._serial.fileno(), termios.TIOCEXCL)
        except OSError as exc:
            self._serial.close()
            raise port_error(path, exc) from exc

    def fileno(self) -> int:
        return self._serial.fileno()

    def read(self) -> Chunk:
        """Wait up to the timeout for a byte, then take what is buffered (<= 4096 B)."""
        try:
            data = self._serial.read(1)
            if data and (waiting := self._serial.in_waiting):
                data += self._serial.read(min(waiting, CHUNK_SIZE - 1))
        except (serial.SerialException, OSError) as exc:
            raise PortLostError(self.path, f"read failed: {exc}", HINT_LOST) from exc
        return Chunk(data, time.monotonic_ns())

    def reset_input(self) -> None:
        """Drop the bytes buffered before now (stale frames)."""
        try:
            self._serial.reset_input_buffer()
        except (serial.SerialException, OSError) as exc:
            raise PortLostError(self.path, f"flush failed: {exc}", HINT_LOST) from exc

    def close(self) -> None:
        if self._serial.is_open:
            try:
                fcntl.ioctl(self._serial.fileno(), termios.TIOCNXCL)
            except OSError:
                pass  # the port is gone (unplugged): nothing left to unlock
        self._serial.close()

    def __enter__(self) -> "SerialPort":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class ReplayFile:
    """A raw capture (.bin), read in chunks without host stamps."""

    def __init__(self, path: str | Path, chunk_size: int = CHUNK_SIZE) -> None:
        self.path = Path(path)
        self._chunk_size = chunk_size
        if not self.path.is_file():
            raise UsageError(f"{self.path}: no such capture file")

    def chunks(self) -> Iterator[Chunk]:
        with self.path.open("rb") as f:
            while data := f.read(self._chunk_size):
                yield Chunk(data, None)


class ThreadedReader:
    """Reads a SerialPort in a daemon thread into a bounded queue (drop and count)."""

    def __init__(self, port: SerialPort, maxsize: int = QUEUE_CHUNKS) -> None:
        self._port = port
        self._queue: queue.Queue[Chunk] = queue.Queue(maxsize)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._dropped = (0, 0)
        self.error: PortError | None = None
        self._thread = threading.Thread(target=self._run, name="adecwatts-reader", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 1.0) -> None:
        self._stop.set()
        self._thread.join(timeout)

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    def get(self, timeout: float) -> Chunk | None:
        """The next chunk, None when none came within the timeout."""
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def drain(self) -> list[Chunk]:
        """Every chunk still queued (after stop)."""
        out = []
        while True:
            try:
                out.append(self._queue.get_nowait())
            except queue.Empty:
                return out

    def take_dropped(self) -> tuple[int, int]:
        """(chunks, bytes) dropped since the last call."""
        with self._lock:
            dropped, self._dropped = self._dropped, (0, 0)
        return dropped

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                chunk = self._port.read()
            except PortError as exc:
                self.error = exc
                return
            try:
                self._queue.put_nowait(chunk)
            except queue.Full:
                with self._lock:
                    chunks, nbytes = self._dropped
                    self._dropped = (chunks + 1, nbytes + len(chunk.data))
