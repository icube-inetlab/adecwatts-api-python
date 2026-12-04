"""Frame bytes <-> RawFrame, and the XOR checksum."""

import struct
from dataclasses import dataclass

from .constants import (
    CHANNELS_PER_BLOCK,
    LEN_SIZE,
    MAX_BLOCKS,
    MIN_BLOCKS,
    PHASES,
    SYNC,
    blocks_for_len,
    frame_size,
    payload_len,
)

_HEAD = "<HHII"  # len, id, delta, sampleCount
# One precompiled struct per block count, from the len field to the end of the payload.
_STRUCTS = {
    m: struct.Struct(f"{_HEAD}{PHASES + 2 * CHANNELS_PER_BLOCK * m}f")
    for m in range(MIN_BLOCKS, MAX_BLOCKS + 1)
}
_BODY = len(SYNC)  # decoding starts at the len field


@dataclass(frozen=True, slots=True)
class RawFrame:
    """One decoded frame: the header fields and the raw payload sums.

    ``i_sums`` and ``p_sums`` are block-major: channel k (0-based) of block m is
    index 6 m + k. ``delta`` is kept for audits only; its meaning is unknown.
    """

    frame_id: int
    delta: int
    sample_count: int
    u_sums: tuple[float, ...]
    i_sums: tuple[float, ...]
    p_sums: tuple[float, ...]

    @property
    def n_blocks(self) -> int:
        return len(self.i_sums) // CHANNELS_PER_BLOCK

    @property
    def length(self) -> int:
        return payload_len(self.n_blocks)

    def master_payload(self) -> tuple[float, ...]:
        """U sums and block 0 sums: the part the master refreshes every 4th frame."""
        n = CHANNELS_PER_BLOCK
        return self.u_sums + self.i_sums[:n] + self.p_sums[:n]


def xor_checksum(data: bytes | bytearray | memoryview) -> int:
    """XOR of every byte, folded on a big integer (much faster than a byte loop)."""
    n = int.from_bytes(data, "little")
    size = len(data)
    while size > 1:
        half = (size + 1) // 2
        n = (n & ((1 << (8 * half)) - 1)) ^ (n >> (8 * half))
        size = half
    return n


def len_field(frame: bytes | bytearray | memoryview) -> int:
    """The len field of a frame that starts with its sync."""
    (length,) = struct.unpack_from("<H", frame, _BODY)
    return int(length)


def decode(frame: bytes | bytearray | memoryview) -> RawFrame:
    """Decode one complete frame, sync to CRC. The framer checks the CRC, not this."""
    if len(frame) < _BODY + LEN_SIZE:
        raise ValueError(f"bad frame: {len(frame)} bytes")
    length = len_field(frame)
    n_blocks = blocks_for_len(length)
    if n_blocks is None or len(frame) != frame_size(n_blocks):
        raise ValueError(f"bad frame: len field {length}, {len(frame)} bytes")
    _, frame_id, delta, sample_count, *values = _STRUCTS[n_blocks].unpack_from(frame, _BODY)
    i_sums: list[float] = []
    p_sums: list[float] = []
    for m in range(n_blocks):
        start = PHASES + 2 * CHANNELS_PER_BLOCK * m
        i_sums += values[start : start + CHANNELS_PER_BLOCK]
        p_sums += values[start + CHANNELS_PER_BLOCK : start + 2 * CHANNELS_PER_BLOCK]
    return RawFrame(
        frame_id=frame_id,
        delta=delta,
        sample_count=sample_count,
        u_sums=tuple(values[:PHASES]),
        i_sums=tuple(i_sums),
        p_sums=tuple(p_sums),
    )


def encode(frame: RawFrame) -> bytes:
    """Build a CRC-valid frame (tests and tools)."""
    if len(frame.u_sums) != PHASES or len(frame.p_sums) != len(frame.i_sums):
        raise ValueError("u_sums needs 3 values and p_sums as many values as i_sums")
    n_blocks = frame.n_blocks
    if n_blocks not in _STRUCTS or len(frame.i_sums) % CHANNELS_PER_BLOCK:
        raise ValueError(f"channel count {len(frame.i_sums)} is not 6 x 1..9 blocks")
    values: list[float] = list(frame.u_sums)
    for m in range(n_blocks):
        block = slice(CHANNELS_PER_BLOCK * m, CHANNELS_PER_BLOCK * (m + 1))
        values += frame.i_sums[block] + frame.p_sums[block]
    body = _STRUCTS[n_blocks].pack(
        frame.length, frame.frame_id, frame.delta, frame.sample_count, *values
    )
    return SYNC + body + bytes([xor_checksum(body)])
