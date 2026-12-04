"""Byte sources and the open check: SerialPort, ReplayFile, ThreadedReader, probe.

docs/architecture.md: SerialPort is read-only (never writes), opened
exclusively (flock + TIOCEXCL), times out after 0.1 s, raises a PortError with
a ``kind`` (not_found / permission / busy / lost) and a hint. No real serial
device is opened here: a pty stands in for the CP2102.
"""

import errno
import os
import threading
import time

import pytest
from adecwatts.errors import (
    NoFramesError,
    PortBusyError,
    PortError,
    PortLostError,
    PortNotFoundError,
    PortPermissionError,
    TopologyMismatchError,
    UsageError,
)
from adecwatts.probe import check_probe, probe
from adecwatts.transport import Chunk, ReplayFile, SerialPort, ThreadedReader
from adecwatts_streams import DATA, MISSING_PORT, bench, fixture, load_device, steady, stream

ROOT = os.geteuid() == 0


@pytest.fixture
def pty():
    """A pty pair: the test plays the device on ``master``; ``path`` is the port."""
    master, slave = os.openpty()
    path = os.ttyname(slave)
    os.close(slave)
    os.set_blocking(master, False)
    yield master, path
    try:
        os.close(master)
    except OSError:
        pass


def assert_port_error(exc: PortError, kind: str, path: str) -> None:
    assert exc.kind == kind
    assert exc.port == path and path in str(exc)
    assert exc.hint and exc.hint in str(exc)


def test_a_missing_path_is_not_found():
    with pytest.raises(PortNotFoundError) as info:
        SerialPort(MISSING_PORT)
    assert_port_error(info.value, "not_found", MISSING_PORT)


def test_a_dangling_symlink_is_not_found(tmp_path):
    link = tmp_path / "usb-mv2"
    link.symlink_to(tmp_path / "gone")
    with pytest.raises(PortNotFoundError) as info:
        SerialPort(str(link))
    assert_port_error(info.value, "not_found", str(link))


@pytest.mark.skipif(ROOT, reason="root opens a mode-000 file (CI may run as root)")
def test_a_mode_000_file_is_a_permission_error(tmp_path):
    port = tmp_path / "ttyUSB9"
    port.write_bytes(b"")
    port.chmod(0)
    try:
        with pytest.raises(PortPermissionError) as info:
            SerialPort(str(port))
    finally:
        port.chmod(0o600)
    assert_port_error(info.value, "permission", str(port))


@pytest.mark.skipif(ROOT, reason="root opens a mode-000 node (CI may run as root)")
def test_a_mode_000_pty_is_a_permission_error(pty):
    _, path = pty
    mode = os.stat(path).st_mode
    os.chmod(path, 0)
    try:
        with pytest.raises(PortPermissionError) as info:
            SerialPort(path)
    finally:
        os.chmod(path, mode)
    assert_port_error(info.value, "permission", path)


def test_a_held_port_is_busy_until_released(pty):
    _, path = pty
    first = SerialPort(path)
    try:
        with pytest.raises(PortBusyError) as info:
            SerialPort(path)
        assert_port_error(info.value, "busy", path)
    finally:
        first.close()
    again = SerialPort(path)  # released: opens again
    again.close()


@pytest.mark.skipif(ROOT, reason="root (CAP_SYS_ADMIN) bypasses TIOCEXCL")
def test_a_plain_open_is_refused_while_held(pty):
    """flock alone does not stop ``cat``: the tty is also in exclusive mode."""
    _, path = pty
    with SerialPort(path):
        with pytest.raises(OSError) as info:
            fd = os.open(path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
            os.close(fd)
        assert info.value.errno == errno.EBUSY
    fd = os.open(path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)  # released
    os.close(fd)


def test_reads_are_stamped_and_never_write(pty):
    master, path = pty
    with SerialPort(path) as port:
        os.write(master, b"\xfe\xfd\xfc\xfb" + b"x" * 60)
        time.sleep(0.05)
        before = time.monotonic_ns()
        chunk = port.read()
        after = time.monotonic_ns()
        assert isinstance(chunk, Chunk)
        assert chunk.data == b"\xfe\xfd\xfc\xfb" + b"x" * 60
        assert before <= chunk.t_mono_ns <= after
        start = time.monotonic()
        silent = port.read()
        waited = time.monotonic() - start
        assert silent.data == b"" and silent.t_mono_ns is not None
        assert 0.05 <= waited < 1.0  # the 0.1 s read timeout
        port.reset_input()
        with pytest.raises(BlockingIOError):
            os.read(master, 100)  # the device side received nothing (no write, no echo)


def test_the_read_timeout_is_a_tenth_of_a_second(pty):
    """docs/architecture.md: SerialPort times out after 0.1 s. The shortest of three
    silent reads bounds it (one slow scheduling cannot fail the test)."""
    _, path = pty
    with SerialPort(path) as port:
        waits = []
        for _ in range(3):
            start = time.monotonic()
            assert port.read().data == b""
            waits.append(time.monotonic() - start)
    assert 0.08 <= min(waits) < 0.25, waits


def test_a_read_takes_at_most_4096_bytes(pty):
    master, path = pty
    with SerialPort(path) as port:
        sent = os.write(master, bytes(range(256)) * 16 + b"tail")
        time.sleep(0.05)
        got = b""
        while len(got) < sent:
            chunk = port.read()
            assert len(chunk.data) <= 4096
            got += chunk.data
    assert got == (bytes(range(256)) * 16 + b"tail")[:sent]


def test_a_vanished_device_is_a_lost_port(pty):
    master, path = pty
    port = SerialPort(path)
    os.write(master, b"abc")
    assert port.read().data == b"abc"
    os.close(master)
    with pytest.raises(PortLostError) as info:
        port.read()
    assert_port_error(info.value, "lost", path)
    port.close()  # closing a lost port does not raise


# --------------------------------------------------------------------------- replay file


def test_a_replay_file_yields_its_bytes_unstamped():
    data = fixture("bench_k3_lag_20690.bin")
    chunks = list(ReplayFile(DATA / "bench_k3_lag_20690.bin").chunks())
    assert b"".join(c.data for c in chunks) == data
    assert all(c.t_mono_ns is None for c in chunks)
    assert all(0 < len(c.data) <= 4096 for c in chunks)


def test_a_replay_file_with_a_chunk_size(tmp_path):
    path = tmp_path / "raw.bin"
    path.write_bytes(bytes(range(250)))
    sizes = [len(c.data) for c in ReplayFile(path, chunk_size=100).chunks()]
    assert sizes == [100, 100, 50]


@pytest.mark.parametrize("kind", ["missing", "directory"])
def test_a_missing_capture_is_a_usage_error(tmp_path, kind):
    path = tmp_path / "raw.bin"
    if kind == "directory":
        path.mkdir()
    with pytest.raises(UsageError):
        ReplayFile(path)


# --------------------------------------------------------------------------- reader thread


class FakePort:
    """SerialPort's read contract: a chunk when bytes are there, else an empty chunk
    after the read timeout (shortened here); ``error`` raised once the chunks ran out."""

    path = "/dev/fake-mv2"

    def __init__(self, chunks: list[bytes], error: PortError | None = None, timeout: float = 0.01):
        self.chunks = list(chunks)
        self.error = error
        self.timeout = timeout
        self.reads = 0
        self.lock = threading.Lock()

    def read(self) -> Chunk:
        with self.lock:
            self.reads += 1
            if self.chunks:
                return Chunk(self.chunks.pop(0), time.monotonic_ns())
        if self.error is not None:
            raise self.error
        time.sleep(self.timeout)
        return Chunk(b"", time.monotonic_ns())


def wait_until(cond, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.005)


def test_the_reader_queues_chunks_in_order():
    port = FakePort([b"a", b"bb", b"ccc"])
    reader = ThreadedReader(port, maxsize=16)
    reader.start()
    got = []
    while len(got) < 3:
        chunk = reader.get(1.0)
        assert chunk is not None
        if chunk.data:
            got.append(chunk.data)
    reader.stop()
    assert got == [b"a", b"bb", b"ccc"] and not reader.alive
    assert reader.take_dropped() == (0, 0)


def test_a_full_queue_drops_and_counts_and_never_blocks_the_read():
    port = FakePort([b"x" * n for n in (10, 20, 30, 40, 50)])
    reader = ThreadedReader(port, maxsize=2)
    reader.start()
    wait_until(lambda: port.reads >= 7)  # kept reading although nobody consumed
    reader.stop()
    queued = reader.drain()
    assert [c.data for c in queued] == [b"x" * 10, b"x" * 20]
    chunks, nbytes = reader.take_dropped()
    assert chunks >= 3 and nbytes >= 120  # 30 + 40 + 50 (+ empty timeout chunks)
    assert reader.take_dropped() == (0, 0)


def test_the_default_queue_holds_512_chunks():
    """docs/architecture.md: a bounded queue of 512 chunks; nobody consumes, so the
    first 512 chunks stay queued and the next 88 (3 bytes each) are dropped."""
    sent = [bytes([n % 256]) * 3 for n in range(600)]
    port = FakePort(sent)
    reader = ThreadedReader(port)
    reader.start()
    wait_until(lambda: port.reads >= 602)  # every chunk read, then empty timeouts
    reader.stop()
    assert [c.data for c in reader.drain()] == sent[:512]
    chunks, nbytes = reader.take_dropped()
    assert nbytes == 88 * 3 and chunks >= 88  # plus empty timeout chunks, 0 bytes


def test_a_read_error_ends_the_reader_with_the_error():
    lost = PortLostError("/dev/fake-mv2", "read failed", "replug")
    reader = ThreadedReader(FakePort([b"abc"], error=lost), maxsize=4)
    reader.start()
    wait_until(lambda: not reader.alive)
    assert reader.error is lost
    assert reader.get(0.05).data == b"abc"
    assert reader.get(0.05) is None


# --------------------------------------------------------------------------- probe


class ScriptedPort(FakePort):
    def __init__(self, data: bytes, piece: int = 125):
        super().__init__([data[i : i + piece] for i in range(0, len(data), piece)])


def test_probe_counts_frames_and_blocks():
    data = fixture("t2.1_head40.bin")
    result = probe(ScriptedPort(data), seconds=0.5)
    assert result.port == "/dev/fake-mv2"
    assert result.bytes == len(data)
    assert result.frames in (39, 40)  # the last one may wait for a next sync
    assert result.rejected == 0
    assert result.blocks_seen == (2,) and result.last_blocks == 2
    assert result.seconds >= 0.5
    assert result.frames_per_s == pytest.approx(result.frames / result.seconds)


def test_probe_stops_at_min_frames():
    result = probe(ScriptedPort(fixture("t2.1_head40.bin")), seconds=5.0, min_frames=5)
    assert 5 <= result.frames < 39 and result.seconds < 2.0


def test_probe_counts_the_open_garbage():
    result = probe(ScriptedPort(fixture("t1.6_cap0_head.bin"), piece=77), seconds=0.3)
    assert result.rejected == 1 and result.frames >= 9


def test_check_probe_accepts_the_declared_topology(tmp_path):
    result = probe(ScriptedPort(fixture("t2.1_head40.bin")), seconds=0.3)
    check_probe(result, load_device(tmp_path, bench(1)))


@pytest.mark.parametrize(
    ("name", "declared", "seen"),
    [("t2.1_head40.bin", 3, 2), ("bench_k3_missing22_626000.bin", 4, 3)],
)
def test_check_probe_refuses_another_block_count(tmp_path, name, declared, seen):
    result = probe(ScriptedPort(fixture(name)), seconds=0.3)
    with pytest.raises(TopologyMismatchError) as info:
        check_probe(result, load_device(tmp_path, bench(declared - 1)))
    assert (info.value.seen, info.value.declared) == (seen, declared)
    text = str(info.value)
    assert f"{seen} blocks" in text and f"declares {declared}" in text


def test_check_probe_refuses_no_frame(tmp_path):
    garbage = bytes(range(200)) * 3
    result = probe(ScriptedPort(garbage), seconds=0.2)
    assert result.frames == 0 and result.last_blocks is None
    with pytest.raises(NoFramesError) as info:
        check_probe(result, load_device(tmp_path, bench(1)))
    assert "/dev/fake-mv2" in str(info.value)


def changing_blocks(*runs: tuple[int, int]) -> bytes:
    """Frames with consecutive ids, ``(count, blocks)`` runs in order: the block
    count changes while the port is read. The last frame of the stream waits for a
    next sync that never comes, so each run is several frames long."""
    frames, first_id = [], 100
    for count, blocks in runs:
        frames += steady(count, blocks=blocks, first_id=first_id)
        first_id += count
    return stream(frames)


# docs/architecture.md, probe.py: the last frame's block count decides when it
# changed during the probe (e.g. a module found late at boot), even when most of
# the frames read carry the other count ("near-the-end": 12 frames, then 3)
LATE_MODULE = [
    # (runs, declared blocks, distinct counts in order of appearance)
    pytest.param(((6, 1), (12, 2)), 2, (1, 2), id="6I-found-late"),
    pytest.param(((6, 2), (12, 3)), 3, (2, 3), id="second-6I-found-late"),
    pytest.param(((6, 3), (6, 2), (12, 3)), 3, (3, 2), id="lost-then-back"),
    pytest.param(((12, 2), (4, 3)), 3, (2, 3), id="found-near-the-end"),
]
CHANGED_AWAY = [
    pytest.param(((6, 3), (12, 2)), 3, 2, (3, 2), id="6I-lost"),
    pytest.param(((6, 2), (12, 1)), 2, 1, (2, 1), id="only-6I-lost"),
    pytest.param(((6, 2), (6, 3), (12, 2)), 3, 2, (2, 3), id="found-then-lost"),
    pytest.param(((6, 2), (12, 4)), 3, 4, (2, 4), id="one-too-many"),
    pytest.param(((12, 3), (4, 2)), 3, 2, (3, 2), id="lost-near-the-end"),
]


@pytest.mark.parametrize(("runs", "declared", "seen"), LATE_MODULE)
def test_check_probe_accepts_a_change_to_the_declared_count(tmp_path, runs, declared, seen):
    result = probe(ScriptedPort(changing_blocks(*runs)), seconds=0.3)
    assert result.frames >= sum(count for count, _ in runs) - 1
    assert result.blocks_seen == seen and result.last_blocks == declared
    check_probe(result, load_device(tmp_path, bench(declared - 1)))


@pytest.mark.parametrize(("runs", "declared", "last", "seen"), CHANGED_AWAY)
def test_check_probe_refuses_a_change_away_from_the_declared_count(
    tmp_path, runs, declared, last, seen
):
    result = probe(ScriptedPort(changing_blocks(*runs)), seconds=0.3)
    assert result.blocks_seen == seen and result.last_blocks == last
    with pytest.raises(TopologyMismatchError) as info:
        check_probe(result, load_device(tmp_path, bench(declared - 1)))
    assert (info.value.seen, info.value.declared) == (last, declared)
    text = str(info.value)
    assert f"sends {last} blocks" in text and f"declares {declared}" in text


@pytest.mark.parametrize(
    ("runs", "declared", "last"),
    [
        (((3, 2), (12, 3)), 3, 3),
        (((3, 3), (12, 2)), 3, 2),
        (((4, 2), (12, 3)), 3, 3),
        (((4, 3), (12, 2)), 3, 2),
    ],
    ids=["found-late", "lost", "found-on-the-5th-frame", "lost-on-the-5th-frame"],
)
def test_the_run_start_probe_decides_on_its_last_frame(tmp_path, runs, declared, last):
    """``read`` probes until PROBE_FRAMES (5) frames: the change at frame 3 is among
    them, and the last frame read decides. A change at frame 4 is on the 5th frame,
    the last one this port's 125-byte reads release before the probe stops: the
    frame that reaches the count decides too."""
    result = probe(ScriptedPort(changing_blocks(*runs)), seconds=5.0, min_frames=5)
    assert 5 <= result.frames < 14 and result.seconds < 2.0
    assert result.last_blocks == last
    device = load_device(tmp_path, bench(declared - 1))
    if last == declared:
        check_probe(result, device)
    else:
        with pytest.raises(TopologyMismatchError) as info:
            check_probe(result, device)
        assert (info.value.seen, info.value.declared) == (last, declared)


def test_probe_reads_a_pty(pty):
    master, path = pty
    data = b"".join(f.bytes() for f in steady(30))
    with SerialPort(path) as port:
        os.write(master, data)
        result = probe(port, seconds=0.3)
    assert result.frames >= 29 and result.last_blocks == 2 and result.bytes == len(data)
