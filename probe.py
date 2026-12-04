"""Open check: read the port briefly and compare the frames with the config.

Used by ``adecwatts check``, by ``adecwatts read`` before a run starts, and by
the monitoring adapter when it opens the device. A run that sees no frame, or
frames with another block count than declared, does not start.
"""

import time
from dataclasses import dataclass

from .config.model import Device
from .errors import NoFramesError, TopologyMismatchError
from .protocol.codec import len_field
from .protocol.constants import blocks_for_len
from .protocol.framing import Framer
from .transport import SerialPort

PROBE_SECONDS = 2.0
PROBE_FRAMES = 5  # enough for a run start; check reads the whole duration


@dataclass(frozen=True, slots=True)
class ProbeResult:
    port: str
    seconds: float  # duration actually read
    bytes: int
    frames: int
    rejected: int
    blocks_seen: tuple[int, ...]  # distinct block counts, in order of appearance
    last_blocks: int | None

    @property
    def frames_per_s(self) -> float:
        return self.frames / self.seconds if self.seconds > 0 else 0.0


def probe(
    port: SerialPort, seconds: float = PROBE_SECONDS, min_frames: int | None = None
) -> ProbeResult:
    """Read for ``seconds``, or until ``min_frames`` frames when given."""
    framer = Framer()
    blocks: list[int] = []
    last: int | None = None
    frames = 0
    start = time.monotonic()
    deadline = start + seconds
    while time.monotonic() < deadline:
        chunk = port.read()
        for framed in framer.feed(chunk.data, chunk.t_mono_ns):
            frames += 1
            n = blocks_for_len(len_field(framed.data))
            if n is not None and n not in blocks:
                blocks.append(n)
            last = n
        if min_frames is not None and frames >= min_frames:
            break
    elapsed = time.monotonic() - start
    counters = framer.counters
    return ProbeResult(
        port=port.path,
        seconds=elapsed,
        bytes=counters.bytes_in,
        frames=frames,
        rejected=counters.rejected_total,
        blocks_seen=tuple(blocks),
        last_blocks=last,
    )


def check_probe(result: ProbeResult, device: Device) -> None:
    """NoFramesError or TopologyMismatchError when the run must not start."""
    if result.frames == 0 or result.last_blocks is None:
        raise NoFramesError(
            f"{result.port}: no valid frame in {result.seconds:.1f} s ({result.bytes} bytes): "
            "is the master powered and is this its port?"
        )
    if result.last_blocks != device.n_blocks:
        raise TopologyMismatchError(result.last_blocks, device.n_blocks)
