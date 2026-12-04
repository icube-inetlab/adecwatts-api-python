"""Framer: cut the byte stream into validated frames.

A candidate starts at a sync pattern and is accepted when:

1. its len field is a valid length (22 + 48 M, M = 1..9);
2. its XOR checksum matches;
3. the next bytes are a sync pattern (the device sends frames back to back).

Check 3 guards against the weak checksum: a frame that lost or gained bytes still
passes the XOR with probability 1/256, but its computed end is then not followed
by a sync. The last frame before a pause waits for the next bytes; ``flush()``
(read timeout) and ``close()`` release it on checks 1-2 only (``confirmed`` False).

On any failure the scan restarts at the byte after the failed sync, so garbage
loses the frames it overlaps (plus the frame just before it when it hits that
frame's successor). Every byte fed ends in an accepted frame, in ``skipped``, or
in ``pending``: ``bytes_in == bytes_framed + bytes_skipped + pending``.
"""

from collections import Counter, deque
from dataclasses import dataclass, field
from enum import Enum, StrEnum, auto

from .codec import xor_checksum
from .constants import LEN_SIZE, SYNC, blocks_for_len


class Reject(StrEnum):
    BAD_LEN = "bad_len"
    CRC = "crc"
    NO_NEXT_SYNC = "no_next_sync"
    TRUNCATED = "truncated"


@dataclass(frozen=True, slots=True)
class FramedBytes:
    """One accepted frame, sync to CRC included.

    ``rejected_before`` and ``skipped_before`` describe what the framer threw
    away since the previous accepted frame (or since the start).
    """

    data: bytes
    offset: int  # stream offset of the sync pattern
    t_mono_ns: int | None  # stamp of the chunk that delivered the CRC byte
    confirmed: bool
    rejected_before: tuple[tuple[Reject, int], ...]
    skipped_before: int


@dataclass(slots=True)
class FramerCounters:
    bytes_in: int = 0
    bytes_framed: int = 0
    bytes_skipped: int = 0
    frames: int = 0
    unconfirmed: int = 0
    rejected: Counter[Reject] = field(default_factory=Counter)

    @property
    def rejected_total(self) -> int:
        return sum(self.rejected.values())


class _Mode(Enum):
    LIVE = auto()  # wait for missing bytes and for the next sync
    FLUSH = auto()  # pause: accept a complete frame without the next sync
    CLOSE = auto()  # end: also reject incomplete candidates, drop leftovers


class Framer:
    def __init__(self) -> None:
        self._buf = bytearray()
        self._base = 0  # stream offset of _buf[0]
        self._chunks: deque[tuple[int, int | None]] = deque()  # (end offset, stamp)
        self._rejected_since: Counter[Reject] = Counter()
        self._skipped_since = 0
        self.counters = FramerCounters()

    @property
    def pending(self) -> int:
        """Bytes buffered and not accounted for yet."""
        return len(self._buf)

    def feed(self, data: bytes, t_mono_ns: int | None = None) -> list[FramedBytes]:
        """Add a chunk stamped with its arrival time; return the frames it completes."""
        if not data:
            return []
        self._buf += data
        self.counters.bytes_in += len(data)
        self._chunks.append((self._base + len(self._buf), t_mono_ns))
        return self._scan(_Mode.LIVE)

    def flush(self) -> list[FramedBytes]:
        """Read timeout: release a complete frame still waiting for the next sync."""
        return self._scan(_Mode.FLUSH)

    def close(self) -> list[FramedBytes]:
        """End of stream: release what can be, account every byte left."""
        return self._scan(_Mode.CLOSE)

    def _scan(self, mode: _Mode) -> list[FramedBytes]:
        buf = self._buf
        out: list[FramedBytes] = []
        pos = 0  # bytes before pos are consumed
        framed = 0
        while True:
            start = buf.find(SYNC, pos)
            if start < 0:
                keep = 0 if mode is _Mode.CLOSE else len(SYNC) - 1  # a sync cut by the read
                end_pos = max(pos, len(buf) - keep)
                self._skipped_since += end_pos - pos
                pos = end_pos
                break
            self._skipped_since += start - pos
            pos = start
            reason, end = self._check(start, mode)
            if reason is None and end < 0:
                break  # wait for more bytes
            if reason is not None:
                self.counters.rejected[reason] += 1
                self._rejected_since[reason] += 1
                self._skipped_since += 1
                pos = start + 1
                continue
            confirmed = buf[end + 1 : end + 1 + len(SYNC)] == SYNC
            out.append(
                FramedBytes(
                    data=bytes(buf[start : end + 1]),
                    offset=self._base + start,
                    t_mono_ns=self._stamp_at(self._base + end),
                    confirmed=confirmed,
                    rejected_before=tuple(sorted(self._rejected_since.items())),
                    skipped_before=self._skipped_since,
                )
            )
            self._rejected_since.clear()
            self._skipped_since = 0
            self.counters.unconfirmed += not confirmed
            framed += end + 1 - start
            pos = end + 1
        self.counters.frames += len(out)
        self.counters.bytes_framed += framed
        self.counters.bytes_skipped += pos - framed
        del buf[:pos]
        self._base += pos
        while self._chunks and self._chunks[0][0] <= self._base:
            self._chunks.popleft()
        return out

    def _check(self, start: int, mode: _Mode) -> tuple[Reject | None, int]:
        """(reason, -1) rejected, (None, -1) incomplete, (None, crc_index) accepted."""
        buf = self._buf
        body = start + len(SYNC)
        if len(buf) < body + LEN_SIZE:
            return (Reject.TRUNCATED if mode is _Mode.CLOSE else None), -1
        length = buf[body] | buf[body + 1] << 8
        if blocks_for_len(length) is None:
            return Reject.BAD_LEN, -1
        end = body + LEN_SIZE + length  # index of the CRC byte
        if len(buf) <= end:
            return (Reject.TRUNCATED if mode is _Mode.CLOSE else None), -1
        if xor_checksum(buf[body:end]) != buf[end]:
            return Reject.CRC, -1
        after = bytes(buf[end + 1 : end + 1 + len(SYNC)])
        if after == SYNC:
            return None, end
        if not SYNC.startswith(after):
            return Reject.NO_NEXT_SYNC, -1
        return None, (-1 if mode is _Mode.LIVE else end)

    def _stamp_at(self, offset: int) -> int | None:
        for chunk_end, stamp in self._chunks:
            if chunk_end > offset:
                return stamp
        raise AssertionError(f"no chunk holds stream offset {offset}")
