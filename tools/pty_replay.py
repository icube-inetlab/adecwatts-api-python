"""Play a capture into a pty at the device's pace (end-to-end runs without hardware).

    python -m adecwatts.tools.pty_replay CAPTURE.bin [--link PATH] [--loop]
        [--interval-ms 10] [--then hold|exit]

Prints the pty path on stdout (one line, flushed), then writes the capture one
piece per interval, a piece running from one sync pattern to the next (one frame
in a clean capture; garbage stays where it was). Writes never block: a piece that
does not fit in the pty buffer is dropped and counted, as the CP2102 drops bytes
when its reader stalls. At the end of the capture: ``--loop`` starts again,
``--then hold`` (default) keeps the pty open and silent until SIGINT/SIGTERM,
``--then exit`` exits. The last line on stderr is ``sent N pieces, dropped M``.
"""

import argparse
import os
import signal
import sys
import threading
import tty
from collections.abc import Iterator
from pathlib import Path

from ..protocol.constants import SYNC


def pieces(data: bytes) -> Iterator[bytes]:
    """Cut a capture before every sync pattern (the first piece may be garbage)."""
    start = 0
    while start < len(data):
        nxt = data.find(SYNC, start + 1)
        end = len(data) if nxt < 0 else nxt
        yield data[start:end]
        start = end


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pty_replay", description=__doc__.splitlines()[0])
    parser.add_argument("capture", type=Path)
    parser.add_argument("--link", type=Path, help="symlink to create to the pty (removed at exit)")
    parser.add_argument("--loop", action="store_true", help="replay the capture again and again")
    parser.add_argument("--interval-ms", type=float, default=10.0, help="delay between pieces")
    parser.add_argument("--then", choices=("hold", "exit"), default="hold")
    args = parser.parse_args(argv)
    data = args.capture.read_bytes()
    master, slave = os.openpty()
    tty.setraw(slave)  # bytes pass unchanged before the reader configures the port
    os.set_blocking(master, False)
    path = os.ttyname(slave)
    if args.link:
        args.link.symlink_to(path)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    print(path, flush=True)
    sent = dropped = 0
    try:
        while not stop.is_set():
            for piece in pieces(data):
                if stop.wait(args.interval_ms / 1000):
                    break
                try:
                    os.write(master, piece)
                    sent += 1
                except BlockingIOError:
                    dropped += 1
            if not args.loop:
                break
        if args.then == "hold":
            stop.wait()
    finally:
        if args.link:
            args.link.unlink(missing_ok=True)
        os.close(master)
        os.close(slave)
    print(f"sent {sent} pieces, dropped {dropped}", file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
