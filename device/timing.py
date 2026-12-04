"""Frame timestamps from the host clock (docs/output-formats.md, "Timestamps").

Live: the reader stamps each chunk with the host monotonic clock when the read
returns. Within a segment a frame's time is the device clock (the sum of
sampleCount at 15,625 Hz) plus the lower envelope of (stamp - device time) over
the last 2 s: USB latency only ever delays a frame, so the envelope is the
arrival of a frame that was not delayed. It is free of USB jitter and of the
processing backlog, and it tracks the drift between the clocks (10 ppm on the
bench). One realtime anchor per segment, (realtime, monotonic) read together,
turns it into epoch time: immune to NTP steps within a segment. Each anchor
reads the realtime between two monotonic reads (:class:`SystemClock`).

The offset falls by at most half a device step per frame, so times never step
back within a segment. A segment whose first time would fall before the last
time already emitted (the host clock was stepped back between segments) is
shifted forward to it, so ``t`` never decreases; the shift is counted.

Replay of a capture: no host stamps, so the device clock from a start time.

A time is the end of the frame's half-cycle as seen by the host, delayed by the
smallest USB latency (unknown, constant).
"""

import time
from collections import deque
from typing import Protocol

from ..protocol.constants import NS_PER_SAMPLE

ENVELOPE_WINDOW_NS = 2_000_000_000


class HostClock(Protocol):
    def anchor(self) -> tuple[int, int]:
        """(realtime ns, monotonic ns) read at the same instant."""
        ...


class SystemClock:
    """The host's clocks, read so that a preemption between the two reads cannot skew a pair."""

    # Bracketed reads per anchor; the tightest is kept.
    READ_ATTEMPTS = 5

    def anchor(self) -> tuple[int, int]:
        """(realtime ns, monotonic ns) of one instant: realtime read between two monotonic reads.

        The attempt whose monotonic reads are closest is kept, its monotonic
        time their midpoint.
        """
        best: tuple[int, int, int] | None = None
        for _ in range(self.READ_ATTEMPTS):
            before = time.monotonic_ns()
            realtime = time.time_ns()
            after = time.monotonic_ns()
            if best is None or after - before < best[0]:
                best = (after - before, realtime, (before + after) // 2)
        assert best is not None
        _, realtime, monotonic = best
        return realtime, monotonic


class Envelope:
    """Lowest (host stamp - device time) over the last window_ns of device time."""

    def __init__(self, window_ns: int = ENVELOPE_WINDOW_NS) -> None:
        self._window_ns = window_ns
        self._points: deque[tuple[int, int]] = deque()  # (device ns, offset), offsets rising
        self._dev_ns = 0
        self.offset: int | None = None

    def reset(self) -> None:
        self._points.clear()
        self.offset = None

    def update(self, dev_ns: int, mono_ns: int) -> int:
        """Add an arrival; return the offset that turns dev_ns into host monotonic time."""
        offset = mono_ns - dev_ns
        points = self._points
        while points and points[-1][1] >= offset:
            points.pop()
        points.append((dev_ns, offset))
        while points[0][0] <= dev_ns - self._window_ns:
            points.popleft()
        low = points[0][1]
        if self.offset is not None:
            low = max(low, self.offset - (dev_ns - self._dev_ns) // 2)
        self.offset, self._dev_ns = low, dev_ns
        return low


class Timing:
    def __init__(
        self,
        clock: HostClock | None = None,
        replay_start_ns: int = 0,
        first_anchor: tuple[int, int] | None = None,
    ) -> None:
        """``first_anchor``: the first segment's anchor when read already (the run's
        own reading, :class:`adecwatts.pipeline.Pipeline`); later segments read
        ``clock``."""
        self._clock = clock or SystemClock()
        self._first_anchor = first_anchor
        self._replay_start_ns = replay_start_ns
        self._envelope = Envelope()
        self._anchor: tuple[int, int] | None = None
        self._shift_ns = 0
        self._dev_ns = 0
        self.shifted_segments = 0
        self.shifted_ns = 0

    @property
    def device_ns(self) -> int:
        """Device clock since the start of the run."""
        return self._dev_ns

    def stamp(
        self, sample_count: int, t_mono_ns: int | None, new_segment: bool, floor_ns: int | None
    ) -> int:
        """Epoch ns of a frame; ``floor_ns`` is the last time already emitted."""
        self._dev_ns += sample_count * NS_PER_SAMPLE
        if t_mono_ns is None:
            return self._replay_start_ns + self._dev_ns
        if new_segment or self._anchor is None:
            self._anchor = self._take_anchor()
            self._envelope.reset()
            self._shift_ns = 0
        realtime, monotonic = self._anchor
        offset = self._envelope.update(self._dev_ns, t_mono_ns)
        t_ns = realtime + self._dev_ns + offset - monotonic + self._shift_ns
        if new_segment and floor_ns is not None and t_ns < floor_ns:
            self._shift_ns = floor_ns - t_ns
            self.shifted_segments += 1
            self.shifted_ns += self._shift_ns
            t_ns = floor_ns
        return t_ns

    def _take_anchor(self) -> tuple[int, int]:
        """The first segment's given anchor, once; else a reading of the clock."""
        anchor, self._first_anchor = self._first_anchor, None
        return self._clock.anchor() if anchor is None else anchor

    def realtime_of(self, t_mono_ns: int, floor_ns: int | None) -> int:
        """Epoch ns of a host monotonic stamp (an event between frames)."""
        if self._anchor is None:
            anchor = self._first_anchor
            realtime, monotonic = self._clock.anchor() if anchor is None else anchor
            t_ns = realtime + t_mono_ns - monotonic
        else:
            realtime, monotonic = self._anchor
            t_ns = realtime + t_mono_ns - monotonic + self._shift_ns
        return t_ns if floor_ns is None else max(t_ns, floor_ns)
