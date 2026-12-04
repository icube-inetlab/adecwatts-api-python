"""Shared helpers of the adecwatts suite: configs, synthetic streams, runs.

Synthetic frames carry exact values. Every sum is an integer (or a multiple of
1/4) far below 2**24, so float32 holds it exactly and the spec's decoding
(Urms = sqrt(U / 156), Irms = sqrt(I / 156), P = P / 156, docs/protocol.md)
gives round volts, amperes and watts that print exactly with %.7g:

* U1 230 V, U2 1 V, U3 2 V;
* master (block 0): ch1 2 A and P = g % 200 + 1 W, ch2 1 A and -(g % 200 + 1) W,
  where g is the master group: the master payload is refreshed every 4th frame
  (docs/protocol.md, "Freshness and lag"), frames (k + phase) // 4 == g share it;
* 6I block b >= 1: ch1 2 A and P = k % 200 + 1 + b / 4 W, ch2 1 A and the
  opposite power, k being the frame's index in the stream.

So a 6I power value names the frame it came from and a master power value its
group; |P| stays below U1 x I x 1.05 (no PHYSICS flag) unless a test edits it.
"""

import json
import math
import os
import re
import select
import signal
import struct
import subprocess
import sys
import threading
from collections import Counter
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from adecwatts.config import load_config
from adecwatts.config.model import Device
from adecwatts.measure import Selection
from adecwatts.measure import select as select_channels
from adecwatts.pipeline import Pipeline
from adecwatts.protocol.codec import RawFrame, encode

TESTS = Path(__file__).resolve().parent
DATA = TESTS / "data"
PACKAGE_DIR = TESTS.parent
PACKAGE_PARENT = PACKAGE_DIR.parent

DIVISOR = 156  # docs/protocol.md: fixed at 50 Hz, never the header sampleCount
NS_PER_SAMPLE = 64_000  # one sample at 15,625 Hz
SYNC = b"\xfe\xfd\xfc\xfb"
MASTER_SN = "02001109"
SIX_I_SNS = tuple(f"040011{n}" for n in range(21, 29))  # ascending: block order
MISSING_PORT = "/nonexistent/adecwatts-test-port"

# A fake host clock: realtime about 2026-10-27, monotonic about 5 s after boot.
REAL0_NS = 1_791_273_445_000_000_000
MONO0_NS = 5_000_000_000
START_NS = 1_791_273_445_000_000_000  # replay start (a whole second: exact us times)

U_SUMS = (float(DIVISOR * 230**2), float(DIVISOR * 1**2), float(DIVISOR * 2**2))
U1_V = 230.0


# --------------------------------------------------------------------------- config


def _toml_char(c: str) -> str:
    """One character of a TOML basic string: json.dumps's escapes for the BMP
    (\\uXXXX is valid TOML), \\UXXXXXXXX above it (json.dumps would write a
    surrogate pair, which TOML refuses: not a Unicode scalar value)."""
    return f"\\U{ord(c):08X}" if ord(c) > 0xFFFF else json.dumps(c)[1:-1]


def toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return '"' + "".join(_toml_char(c) for c in value) + '"'  # a TOML basic string
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{k} = {toml_value(v)}" for k, v in value.items()) + " }"
    raise TypeError(value)


def toml_text(devices: list[dict]) -> str:
    """``[[device]]`` / ``[[device.module]]`` tables from plain dicts."""
    out: list[str] = []
    for d in devices:
        out.append("[[device]]")
        out += [f"{k} = {toml_value(v)}" for k, v in d.items() if k != "module"]
        for m in d.get("module", []):
            out.append("[[device.module]]")
            out += [f"{k} = {toml_value(v)}" for k, v in m.items()]
    return "\n".join(out) + "\n"


def channel(index: int, name: str, **extra: Any) -> dict:
    return {"index": index, "name": name, **extra}


def master(channels: list[dict] | None = None, *, sn: str = MASTER_SN, **extra: Any) -> dict:
    if channels is None:
        channels = [channel(1, "A b0")]
    return {"id": 0, "serial_number": sn, "kind": "master-tri", "channels": channels, **extra}


def six_i(module_id: int, sn: str, channels: list[dict] | None = None, **extra: Any) -> dict:
    if channels is None:
        channels = [channel(1, f"A b{module_id}")]
    return {"id": module_id, "serial_number": sn, "kind": "6I", "channels": channels, **extra}


def device(
    modules: list[dict] | None = None,
    *,
    name: str = "bench",
    sn: str = MASTER_SN,
    port: str = MISSING_PORT,
    **extra: Any,
) -> dict:
    if modules is None:
        modules = [master()]
    return {"name": name, "serial_number": sn, "port": port, **extra, "module": modules}


def bench(n_6i: int = 1, *, indices: tuple[int, ...] = (1,), **device_kw: Any) -> dict:
    """Master + n_6i 6I (SNs ascending), channels ``indices`` on each, phase 1, enabled."""
    mods = [master([channel(i, f"{'AB'[i - 1] if i <= 2 else i} b0") for i in indices])]
    for b in range(1, n_6i + 1):
        chans = [channel(i, f"{'AB'[i - 1] if i <= 2 else i} b{b}") for i in indices]
        mods.append(six_i(b, SIX_I_SNS[b - 1], chans))
    return device(mods, **device_kw)


def write_config(directory: Path, devices: list[dict] | dict, name: str = "mv2.toml") -> Path:
    if isinstance(devices, dict):
        devices = [devices]
    path = directory / name
    path.write_text(toml_text(devices), encoding="utf-8")
    return path


def load_device(directory: Path, devices: list[dict] | dict, sn: str | None = None) -> Device:
    return load_config(write_config(directory, devices)).device(sn)


def selection(
    directory: Path, devices: list[dict] | dict, fmt: str = "rich", ids: list[str] | None = None
) -> Selection:
    return select_channels(load_device(directory, devices), fmt, ids)


# --------------------------------------------------------------------------- frames


def f32(x: float) -> float:
    return struct.unpack("<f", struct.pack("<f", x))[0]


def rms(sum_sq: float) -> float:
    return math.sqrt(sum_sq / DIVISOR)


@dataclass
class F:
    """One synthetic frame, sums (not volts/amperes); block-major I and P like RawFrame."""

    frame_id: int
    sample_count: int
    u: list[float]
    i: list[float]
    p: list[float]

    @property
    def blocks(self) -> int:
        return len(self.i) // 6

    def raw(self) -> RawFrame:
        return RawFrame(
            self.frame_id % 65536, 0, self.sample_count, tuple(self.u), tuple(self.i), tuple(self.p)
        )

    def bytes(self) -> bytes:
        return encode(self.raw())

    def set_i(self, block: int, ch: int, amps: float) -> None:
        self.i[6 * block + ch - 1] = DIVISOR * amps * amps

    def set_p(self, block: int, ch: int, watts: float) -> None:
        self.p[6 * block + ch - 1] = DIVISOR * watts

    def set_u(self, phase: int, volts: float) -> None:
        self.u[phase - 1] = DIVISOR * volts * volts


def master_group(k: int, phase: int = 0) -> int:
    return (k + phase) // 4


def master_power(group: int) -> float:
    return float(group % 200 + 1)


def six_power(k: int, block: int) -> float:
    return k % 200 + 1 + block / 4


def steady(
    n: int, *, blocks: int = 2, first_id: int = 100, phase: int = 0, sc: int = 156
) -> list[F]:
    """n frames with consecutive ids; master refreshed when (k + phase) % 4 == 0."""
    frames = []
    for k in range(n):
        g = master_group(k, phase)
        i = [0.0] * (6 * blocks)
        p = [0.0] * (6 * blocks)
        i[0], p[0] = DIVISOR * 4.0, DIVISOR * master_power(g)
        i[1], p[1] = DIVISOR * 1.0, -DIVISOR * master_power(g)
        for b in range(1, blocks):
            i[6 * b], p[6 * b] = DIVISOR * 4.0, DIVISOR * six_power(k, b)
            i[6 * b + 1], p[6 * b + 1] = DIVISOR * 1.0, -DIVISOR * six_power(k, b)
        frames.append(F(first_id + k, sc, list(U_SUMS), i, p))
    return frames


def group_of(frames: list[F], k: int, phase: int = 0) -> list[F]:
    """Every frame sharing frame k's master payload (edit the master part of all of them)."""
    g = master_group(k, phase)
    return [f for j, f in enumerate(frames) if master_group(j, phase) == g]


def stream(frames: list[F]) -> bytes:
    return b"".join(f.bytes() for f in frames)


def fixture(name: str) -> bytes:
    return (DATA / name).read_bytes()


def audit_reference() -> dict:
    return json.loads((DATA / "audit_decode_reference.json").read_text())


# --------------------------------------------------------------------------- runs


class FakeClock:
    """``anchor() -> (realtime_ns, monotonic_ns)`` read at one instant.

    ``mono`` is the current monotonic time (tests set it to each chunk's stamp);
    ``offset`` is realtime - monotonic, stepped by a test to model an NTP step.
    """

    def __init__(self, realtime_ns: int = REAL0_NS, monotonic_ns: int = MONO0_NS) -> None:
        self.mono = monotonic_ns
        self.offset = realtime_ns - monotonic_ns
        self.anchors: list[tuple[int, int]] = []

    def anchor(self) -> tuple[int, int]:
        pair = (self.mono + self.offset, self.mono)
        self.anchors.append(pair)
        return pair


class LiveRun:
    """A live pipeline fed one chunk at a time with host stamps from a fake clock.

    ``frame()`` delivers a frame at its device-consistent arrival (the end of its
    half-cycle, sampleCount x 64 us after the previous one) plus ``delay_ns``.
    """

    def __init__(
        self,
        sel: Selection,
        *,
        rows_per_s: int | None = None,
        clock: FakeClock | None = None,
        first_arrival_ns: int = MONO0_NS + 1_000_000_000,
    ) -> None:
        self.clock = clock or FakeClock()
        self.pipe = Pipeline(sel, rows_per_s, clock=self.clock)
        self.arrival = first_arrival_ns  # undelayed arrival of the last frame
        self.lines: list[str] = []

    def chunk(self, data: bytes, stamp: int) -> list[str]:
        self.clock.mono = stamp
        out = self.pipe.feed(data, stamp)
        self.lines += out
        return out

    def frame(self, f: F, delay_ns: int = 0, *, advance: bool = True) -> int:
        if advance:
            self.arrival += f.sample_count * NS_PER_SAMPLE
        stamp = self.arrival + delay_ns
        self.chunk(f.bytes(), stamp)
        return stamp

    def frames(self, frames: list[F]) -> list[int]:
        return [self.frame(f) for f in frames]

    def silence(self, seconds: float = 0.1) -> None:
        """The port was silent for the read timeout: ``feed(b"", t)``."""
        self.arrival += int(seconds * 1e9)
        self.chunk(b"", self.arrival)

    def finish(self, reason: str = "eof") -> list[str]:
        self.clock.mono = self.arrival
        self.lines += self.pipe.finish(reason)
        return self.lines


def replay(
    sel: Selection,
    data: bytes,
    *,
    start_ns: int = START_NS,
    rows_per_s: int | None = None,
    chunk: int = 4096,
) -> tuple[list[str], Pipeline]:
    pipe = Pipeline(sel, rows_per_s, replay_start_ns=start_ns)
    lines: list[str] = []
    for n in range(0, len(data), chunk):
        lines += pipe.feed(data[n : n + chunk])
    lines += pipe.finish("eof")
    return lines, pipe


# --------------------------------------------------------------------------- output


def _no_constant(name: str) -> float:
    raise AssertionError(f"non-JSON constant {name} written")


_T = re.compile(r'^\{"t":(\d+)\.(\d{6}),"v":1,"record":"(run|measurement|event|summary)"')


def t_us(line: str) -> int:
    """The ``t`` of a rich line as integer microseconds, from its text (6 decimals)."""
    m = _T.match(line)
    assert m, f"line does not start with t (6 decimals), v, record: {line[:80]}"
    return int(m.group(1)) * 1_000_000 + int(m.group(2))


def expected_t(t_ns: int) -> str:
    """docs/output-formats.md: epoch seconds, 6 decimals, truncated to the microsecond."""
    return f"{t_ns // 1_000_000_000}.{t_ns // 1000 % 1_000_000:06d}"


def us(t_ns: int) -> int:
    return t_ns // 1000


def records(lines: list[str]) -> list[dict]:
    return [json.loads(line, parse_constant=_no_constant) for line in lines]


def measurements(recs: list[dict], series: str | None = None) -> list[dict]:
    return [
        r
        for r in recs
        if r["record"] == "measurement" and (series is None or r["series"] == series)
    ]


def events(recs: list[dict], kind: str | None = None) -> list[dict]:
    return [r for r in recs if r["record"] == "event" and (kind is None or r["event"] == kind)]


def event_counts(recs: list[dict]) -> Counter:
    return Counter(r["event"] for r in events(recs))


def values(recs: list[dict], series: str) -> dict[int, float]:
    """seq -> value of one series (asserting one value per seq)."""
    out: dict[int, float] = {}
    for r in measurements(recs, series):
        assert r["seq"] not in out, f"two values of {series} at seq {r['seq']}"
        out[r["seq"]] = r["value"]
    return out


EVENT_FIELDS = {
    "frames_lost": ("missing", "id_from", "id_to"),
    "frames_rejected": ("count", "reasons", "bytes_skipped"),
    "frames_invalid": ("cause", "id", "sample_count"),
    "power_loss": ("id", "sample_count"),
    "device_restart": ("id", "settling_frames"),
    "module_count_mismatch": ("blocks", "expected"),
    "module_count_restored": ("blocks", "expected"),
    "module_invalid": ("module", "module_sn"),
    "module_restored": ("module", "module_sn"),
    "port_silent": (),
    "queue_overflow": ("chunks", "bytes"),
}


def assert_event(e: dict, kind: str, **fields: Any) -> None:
    """Key order of docs/output-formats.md: t, v, record, event, device, segment,
    the kind's fields, detail; then the given field values."""
    keys = ["t", "v", "record", "event", "device", "segment", *EVENT_FIELDS[kind], "detail"]
    assert list(e) == keys
    assert (e["v"], e["record"], e["event"], e["device"]) == (1, "event", kind, "bench")
    assert isinstance(e["detail"], str) and e["detail"]
    for k, v in fields.items():
        assert e[k] == v, (kind, k, e[k], v)


def assert_sits_with(recs: list[dict], e: dict, t_text: str, seq: int, segment: int) -> None:
    """docs/output-formats.md, "Where an event sits" and "Ordering": the event goes
    with half-cycle ``seq`` (its t and segment), before that half-cycle's values and
    after every value of an earlier half-cycle. ``t_text`` is the expected t (6
    decimals); a half-cycle without values still pins the position between seqs."""
    n = next(i for i, r in enumerate(recs) if r is e)
    assert (e["t"], e["segment"]) == (float(t_text), segment), (e, t_text, segment)
    before = [r["seq"] for r in measurements(recs[:n])]
    after = [r["seq"] for r in measurements(recs[n + 1 :])]
    assert not before or before[-1] < seq, (e["event"], "after a value of seq", before[-1], seq)
    assert not after or after[0] >= seq, (e["event"], "before a value of seq", after[0], seq)


def flip(frame: bytes, pos: int) -> bytes:
    """One bit flipped at ``pos``: the XOR checksum fails."""
    b = bytearray(frame)
    b[pos] ^= 0x01
    return bytes(b)


def summary_of(recs: list[dict]) -> dict:
    assert recs[-1]["record"] == "summary", recs[-1]
    return recs[-1]


def suppressed(summary: dict) -> dict:
    return {k: v for k, v in summary["values"]["suppressed"].items() if v}


# --------------------------------------------------------------------------- processes


def child_env(**extra: str) -> dict[str, str]:
    """The environment of a child Python: the package importable as ``adecwatts``."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(PACKAGE_PARENT), env.get("PYTHONPATH", "")) if p
    )
    env.pop("PYTHONSTARTUP", None)
    env.update(extra)
    return env


def run_cli(
    *args: str, timeout: float = 60, cwd: Path | None = None
) -> subprocess.CompletedProcess:
    """``python -m adecwatts ARGS`` in a child, bounded."""
    return subprocess.run(
        [sys.executable, "-m", "adecwatts", *args],
        capture_output=True,
        timeout=timeout,
        env=child_env(),
        cwd=cwd,
    )


class PtyReplay:
    """``python -m adecwatts.tools.pty_replay`` as a fake port behind ``link``.

    Bounded: the pty path must be printed within 10 s, and the tool is ended
    (SIGTERM, then SIGKILL) when the block exits.
    """

    def __init__(self, capture: Path, link: Path, *, loop: bool = True, then: str = "hold") -> None:
        self.args = [str(capture), "--link", str(link), "--then", then]
        if loop:
            self.args.append("--loop")
        self.link = link
        self.proc: subprocess.Popen | None = None
        self.path = ""
        self.stderr = ""

    def __enter__(self) -> "PtyReplay":
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "adecwatts.tools.pty_replay", *self.args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env(),
        )
        ready, _, _ = select.select([self.proc.stdout], [], [], 10)
        if not ready:
            self.__exit__(None, None, None)
            raise AssertionError("pty_replay printed no pty path within 10 s")
        self.path = self.proc.stdout.readline().decode().strip()
        assert self.path.startswith("/dev/pts/"), self.path
        assert self.link.is_symlink(), "pty_replay created no --link"
        return self

    def wait(self, timeout: float) -> int:
        assert self.proc is not None
        return self.proc.wait(timeout)

    def __exit__(self, *exc: object) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)
        self.stderr = self.proc.stderr.read().decode(errors="replace")
        self.proc.stdout.close()
        self.proc.stderr.close()


# --------------------------------------------------------------------------- web


class FakeWebUI:
    """A stand-in for the master's web UI on 127.0.0.1 (never any other host).

    ``routes`` maps a request path (``/crit_err``) to (status, headers, body).
    Every TCP connection accepted and every request line is recorded, so a test
    can prove that a refused path never reached the server.
    """

    def __init__(self, routes: dict[str, tuple[int, dict[str, str], bytes]]) -> None:
        self.routes = routes
        self.requests: list[tuple[str, str]] = []
        self.connections = 0
        ui = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                ui.requests.append((self.command, self.path))
                status, headers, body = ui.routes.get(self.path, (404, {}, b"not found"))
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = _answer
            do_POST = _answer

            def log_message(self, *args: object) -> None:
                pass

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def get_request(self):  # type: ignore[override]
                ui.connections += 1
                return super().get_request()

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )

    def __enter__(self) -> "FakeWebUI":
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(10)
