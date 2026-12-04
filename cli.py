"""``adecwatts`` command line (docs/architecture.md, "CLI").

Exit codes: 0 ok; 1 runtime failure (port, device, topology, lost port, web
mismatch); 2 usage or configuration error.
"""

import argparse
import logging
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import BinaryIO

from . import __version__
from .averaging import ROWS_PER_S_MAX, check_rows_per_s
from .config import load_config
from .config.model import Device
from .errors import AdecwattsError, ConfigError, UsageError, WebError
from .measure import FORMATS, Selection, parse_channel_ids, select
from .pipeline import Pipeline
from .probe import PROBE_FRAMES, PROBE_SECONDS, check_probe, probe
from .protocol.framing import Framer
from .transport import ReplayFile, SerialPort, ThreadedReader
from .web import web_check

log = logging.getLogger("adecwatts")
GET_TIMEOUT_S = 0.1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.DEBUG if args.verbose else logging.INFO,
        format="adecwatts: %(levelname)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        return int(args.func(args))
    except (ConfigError, UsageError) as exc:
        print(f"adecwatts: error: {exc}", file=sys.stderr)
        return 2
    except AdecwattsError as exc:
        print(f"adecwatts: error: {exc}", file=sys.stderr)
        return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="adecwatts", description=__doc__.splitlines()[0])
    parser.add_argument("--version", action="version", version=f"adecwatts {__version__}")
    parser.add_argument("-q", "--quiet", action="store_true", help="warnings and errors only")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(required=True, metavar="COMMAND")

    def command(
        name: str, func: Callable[[argparse.Namespace], int], text: str
    ) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, description=text)
        p.set_defaults(func=func)
        if name != "replay":
            p.add_argument("--config", required=True, type=Path, help="TOML configuration")
        p.add_argument("--device", metavar="SN", help="serial number of the device to use")
        return p

    p = command("check", _check, "probe the port and compare the frames with the config")
    p.add_argument("--seconds", type=float, default=PROBE_SECONDS, help="read duration")
    p.add_argument("--web", action="store_true", help="also check the web UI (read-only)")
    p = command("read", _read, "acquire from the port")
    _output_options(p)
    p.add_argument("--seconds", type=float, help="stop after this many seconds")
    p = command("replay", _replay, "decode a raw capture")
    p.add_argument("capture", type=Path, help="capture file (.bin)")
    p.add_argument("--config", required=True, type=Path, help="TOML configuration")
    _output_options(p)
    p.add_argument("--start", type=_epoch, default=Decimal(0), help="epoch time of the start")
    p = command("capture", _capture, "record the raw bytes of the port")
    p.add_argument("--seconds", type=float, required=True, help="duration")
    p.add_argument("-o", "--output", type=Path, required=True, help="capture file to create")
    command("channels", _channels, "list the declared channels")
    return parser


def _output_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--format", choices=FORMATS, default="rich", help="output format")
    p.add_argument("--channels", metavar="IDS", help="channels to emit, e.g. m0.ch1,m1.ch2")
    p.add_argument(
        "-s",
        "--rows-per-s",
        type=int,
        metavar="N",
        help=f"average on a 1/N s epoch grid, N in 1..{ROWS_PER_S_MAX}",
    )
    p.add_argument("-o", "--output", type=Path, help="file to create (default: stdout)")


def _epoch(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not value.is_finite() or value < 0:
        raise argparse.ArgumentTypeError(f"not a non-negative epoch time: {text!r}")
    return value


def _device(args: argparse.Namespace) -> Device:
    return load_config(args.config).device(args.device)


def _selection(args: argparse.Namespace, device: Device) -> Selection:
    ids = parse_channel_ids(args.channels) if args.channels is not None else None
    if args.rows_per_s is not None:
        check_rows_per_s(args.rows_per_s)
    return select(device, args.format, ids)


def _check_output(path: Path | None) -> None:
    """Refuse an existing output file before touching the port."""
    if path is not None and path.exists():
        raise UsageError(f"{path} exists: give a new file")


def _open_output(path: Path | None) -> BinaryIO:
    """Create the output once the run can start: a failed open leaves no file."""
    if path is None:
        return sys.stdout.buffer
    try:
        return path.open("xb")
    except FileExistsError:
        raise UsageError(f"{path} exists: give a new file") from None
    except OSError as exc:
        raise UsageError(f"{path}: cannot create: {exc}") from exc


def _close(out: BinaryIO) -> None:
    if out is not sys.stdout.buffer:
        out.close()


def _write(out: BinaryIO, lines: Iterable[str]) -> None:
    text = "".join(f"{line}\n" for line in lines)
    if text:
        out.write(text.encode("utf-8"))
        out.flush()


def _stop_on_signals() -> threading.Event:
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    return stop


def _channels(args: argparse.Namespace) -> int:
    device = _device(args)
    print(f"# device {device.name} {device.serial_number} port {device.port}")
    for m in device.modules:
        print(f"# module {m.id} {m.kind} {m.serial_number} block {m.block}")
    for ref in device.channels():
        ch = ref.channel
        state = "enabled" if ch.enabled else "disabled"
        extra = "".join(
            [
                f"\tgroup={ch.group}" if ch.group else "",
                f"\ttags={','.join(ch.tags)}" if ch.tags else "",
            ]
        )
        print(f"{ref.id}\tU{ch.phase}\t{state}\t{ch.name}{extra}")
    return 0


def _check(args: argparse.Namespace) -> int:
    device = _device(args)
    if args.web and not device.web_url:
        raise UsageError(f"device {device.name} has no web_url in the config")
    with SerialPort(device.port) as port:
        result = probe(port, args.seconds)
    blocks = ", ".join(map(str, result.blocks_seen)) or "none"
    print(
        f"port {result.port}: {result.frames} frames in {result.seconds:.1f} s "
        f"({result.frames_per_s:.1f}/s), {result.rejected} rejected, blocks seen {blocks}, "
        f"config {device.n_blocks}"
    )
    check_probe(result, device)
    if args.web:
        lines, problems = web_check(device)
        print("\n".join(lines))
        if problems:
            raise WebError(f"{len(problems)} mismatches between the web UI and the config")
    print("check: ok")
    return 0


def _read(args: argparse.Namespace) -> int:
    device = _device(args)
    selection = _selection(args, device)
    if args.seconds is not None and args.seconds <= 0:
        raise UsageError("--seconds must be positive")
    _check_output(args.output)
    with SerialPort(device.port) as port:
        check_probe(probe(port, PROBE_SECONDS, PROBE_FRAMES), device)
        out = _open_output(args.output)
        try:
            pipeline = Pipeline(selection, args.rows_per_s)
            reader = ThreadedReader(port)
            with _error_summary(out, pipeline):
                reason = _read_reader(pipeline, reader, args.seconds, out)
                _write(out, pipeline.finish(reason))
        finally:
            _close(out)
    if reason == "port_lost":
        print(f"adecwatts: error: {reader.error}", file=sys.stderr)
        return 1
    return 0


@contextmanager
def _error_summary(out: BinaryIO, pipeline: Pipeline) -> Iterator[None]:
    """On an exception, end the output with the ``error`` summary, then re-raise.

    Best effort: if the pipeline cannot give its last lines, or they cannot be
    written (a broken pipe), the original exception still propagates.
    """
    try:
        yield
    except BaseException:
        try:
            _write(out, pipeline.finish("error"))
        except Exception:
            log.debug("the error summary could not be written", exc_info=True)
        raise


def _read_reader(
    pipeline: Pipeline, reader: ThreadedReader, seconds: float | None, out: BinaryIO
) -> str:
    """Feed the reader's chunks until a signal, the deadline or a lost port; the end reason.

    The reader is stopped however the loop ends, then what it still held is fed.
    """
    stop = _stop_on_signals()
    deadline = None if seconds is None else time.monotonic() + seconds
    reader.start()
    try:
        reason = _read_loop(pipeline, reader, stop, deadline, out)
    finally:
        reader.stop()
    for chunk in reader.drain():
        _write(out, pipeline.feed(chunk.data, chunk.t_mono_ns))
    return reason


def _read_loop(
    pipeline: Pipeline,
    reader: ThreadedReader,
    stop: threading.Event,
    deadline: float | None,
    out: BinaryIO,
) -> str:
    while True:
        if stop.is_set():
            return "signal"
        if deadline is not None and time.monotonic() >= deadline:
            return "seconds"
        chunk = reader.get(GET_TIMEOUT_S)
        if chunk is None:
            if reader.error is not None and not reader.alive:
                return "port_lost"
            continue
        chunks, nbytes = reader.take_dropped()
        if chunks:
            pipeline.note_dropped(chunks, nbytes)
        _write(out, pipeline.feed(chunk.data, chunk.t_mono_ns))


def _replay(args: argparse.Namespace) -> int:
    device = _device(args)
    selection = _selection(args, device)
    source = ReplayFile(args.capture)
    out = _open_output(args.output)
    try:
        pipeline = Pipeline(selection, args.rows_per_s, replay_start_ns=int(args.start * 10**9))
        with _error_summary(out, pipeline):
            for chunk in source.chunks():
                _write(out, pipeline.feed(chunk.data, chunk.t_mono_ns))
            _write(out, pipeline.finish("eof"))
    finally:
        _close(out)
    return 0


def _capture(args: argparse.Namespace) -> int:
    device = _device(args)
    if args.seconds <= 0:
        raise UsageError("--seconds must be positive")
    _check_output(args.output)
    framer = Framer()
    total = 0
    status = 0
    stop = _stop_on_signals()
    with SerialPort(device.port) as port, _open_output(args.output) as out:
        deadline = time.monotonic() + args.seconds
        while not stop.is_set() and time.monotonic() < deadline:
            try:
                chunk = port.read()
            except AdecwattsError as exc:
                print(f"adecwatts: error: {exc}", file=sys.stderr)
                status = 1
                break
            out.write(chunk.data)
            total += len(chunk.data)
            framer.feed(chunk.data)
    log.info("captured %d bytes, %d frames to %s", total, framer.counters.frames, args.output)
    return status
