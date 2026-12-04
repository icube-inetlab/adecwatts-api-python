"""Payload sums -> volts, amperes and watts, with validity per module.

Urms = sqrt(Usum / 156), Irms = sqrt(Isum / 156), P = Psum / 156 at 50 Hz: a
fixed divisor, never the header sampleCount (docs/protocol.md). A sum that is
NaN or infinite, or a negative sum of squares, makes its whole module invalid:
the master module is U plus block 0, a 6I module is its block.
"""

import math
from dataclasses import dataclass

from ..protocol.codec import RawFrame
from ..protocol.constants import CHANNELS_PER_BLOCK, DIVISOR_50HZ, TRI_MASTER_CHANNELS


@dataclass(frozen=True, slots=True)
class Decoded:
    u: tuple[float, ...]  # V rms per phase
    i: tuple[float, ...]  # A rms, block-major like the sums
    p: tuple[float, ...]  # W
    module_ok: tuple[bool, ...]  # per block of the frame
    pads_zero: bool  # tri master block 0 ch4-6 exactly 0.0 (I and P)


def rms(sum_sq: float, divisor: int = DIVISOR_50HZ) -> float:
    """RMS from a sum of squares; NaN for a negative or NaN sum."""
    return math.sqrt(sum_sq / divisor) if sum_sq >= 0 else math.nan


def mean(total: float, divisor: int = DIVISOR_50HZ) -> float:
    return total / divisor


def decode_values(raw: RawFrame, divisor: int = DIVISOR_50HZ) -> Decoded:
    n = CHANNELS_PER_BLOCK
    module_ok = []
    for m in range(raw.n_blocks):
        sums_sq = raw.i_sums[n * m : n * (m + 1)]
        sums_p = raw.p_sums[n * m : n * (m + 1)]
        if m == 0:
            sums_sq = raw.u_sums + sums_sq
        module_ok.append(_sane(sums_sq, sums_p))
    pads = range(TRI_MASTER_CHANNELS, n)
    pads_zero = all(raw.i_sums[k] == 0.0 and raw.p_sums[k] == 0.0 for k in pads)
    return Decoded(
        u=tuple(rms(s, divisor) for s in raw.u_sums),
        i=tuple(rms(s, divisor) for s in raw.i_sums),
        p=tuple(mean(s, divisor) for s in raw.p_sums),
        module_ok=tuple(module_ok),
        pads_zero=pads_zero,
    )


def _sane(sums_sq: tuple[float, ...], sums: tuple[float, ...]) -> bool:
    return all(math.isfinite(s) and s >= 0 for s in sums_sq) and all(map(math.isfinite, sums))
