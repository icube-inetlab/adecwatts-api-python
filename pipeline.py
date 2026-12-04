"""Bytes in, output lines out: framer -> decode -> validation -> timing -> alignment
-> (averaging) -> format (docs/architecture.md).

``feed(data, t_mono_ns)`` takes one chunk as read and returns the complete lines
it produced (no terminator); ``feed(b"", t)`` reports a read timeout, i.e. the
port was silent for the read timeout. ``finish(reason)`` releases what is held
and returns the last lines: in rich format the ``run`` record comes first (even
with no data) and the ``summary`` record last. The pipeline never raises on bad
data: it counts it and reports it as events. After ``finish`` it ignores input.
"""

import logging

from . import __version__
from .accounting import Accounting
from .averaging import Averager
from .device.alignment import Aligner, Slot
from .device.decode import Decoded, decode_values
from .device.timing import HostClock, SystemClock, Timing
from .device.validation import Cause, FrameCheck, Validator
from .measure import (
    FLAG_PHYSICS,
    FLAG_UNCONFIRMED,
    Event,
    EventKind,
    EventSpec,
    Measurement,
    Selection,
    Series,
)
from .output.legacy import format_legacy
from .output.rich import RichFormatter
from .protocol.codec import decode
from .protocol.framing import FramedBytes, Framer

log = logging.getLogger("adecwatts")

PHYSICS_MARGIN = 1.05  # |P| <= U x I x margin
PHYSICS_EPSILON_W = 1e-6  # float32 rounding on idle inputs

Item = Measurement | Event


class Pipeline:
    def __init__(
        self,
        selection: Selection,
        rows_per_s: int | None = None,
        clock: HostClock | None = None,
        replay_start_ns: int | None = None,
        start_mono_ns: int | None = None,
    ) -> None:
        """``replay_start_ns``: a replay without host stamps, timed by the device clock
        from that epoch time; None for a live run (host stamps).

        A live pipeline reads ``clock`` once, here: that reading dates the run
        (its ``run`` record) and anchors the first segment, so the two share one
        offset between the clocks. ``start_mono_ns``: the host monotonic stamp of
        the run's first read, for a pipeline built after it (monitoring builds it
        at the first chunk): the run is dated from that read, not from the build,
        else the queue's latency would shift the whole first segment forward."""
        self._sel = selection
        self._clock = clock or SystemClock()
        self._live = replay_start_ns is None
        self._rich = selection.fmt == "rich"
        self._framer = Framer()
        self._validator = Validator(selection.device)
        anchor = self._clock.anchor() if self._live else None
        self._timing = Timing(self._clock, replay_start_ns or 0, anchor)
        self._aligner = Aligner()
        self._averager = None if rows_per_s is None else Averager(rows_per_s)
        self._formatter = RichFormatter(selection, __version__, rows_per_s)
        self._run_t = (replay_start_ns or 0) if anchor is None else _run_time(anchor, start_mono_ns)
        self._floor_ns = self._run_t  # the latest time stamped or emitted
        self._started = False
        self._finished = False
        self._seq = 0
        self._silent = False
        self._gap_pending = False
        self._pending_events: list[EventSpec] = []
        self.accounting = Accounting()
        self.summary: dict[str, object] | None = None

    def feed(self, data: bytes, t_mono_ns: int | None = None) -> list[str]:
        if self._finished:  # the summary was the last line
            return []
        out = self._start()
        if not data:
            if t_mono_ns is not None:
                out += self._silence(t_mono_ns)
            return out
        self._silent = False
        for framed in self._framer.feed(data, t_mono_ns):
            out += self._frame(framed)
        return out

    def note_dropped(self, chunks: int, nbytes: int) -> None:
        """The reader dropped chunks (its queue was full): one event, at the next frame."""
        if self._finished:
            return
        self.accounting.dropped_chunks += chunks
        self.accounting.dropped_bytes += nbytes
        self._pending_events.append(
            EventSpec(
                EventKind.QUEUE_OVERFLOW,
                f"reader queue full: {chunks} chunks ({nbytes} bytes) dropped",
                (("chunks", chunks), ("bytes", nbytes)),
            )
        )

    def finish(self, reason: str) -> list[str]:
        """End of run (``seconds``, ``signal``, ``eof``, ``port_lost``, ``error``)."""
        if self._finished:
            return []
        out = self._start()
        for framed in self._framer.close():
            out += self._frame(framed)
        out += self._emit_slots(self._aligner.flush())
        if self._averager is not None:
            out += self._write(self._averager.close())
        if self._seq == 0:  # no frame at all: every reject was before the first frame
            self.accounting.open_garbage = self._framer.counters.rejected_total
        self._finished = True
        v = self._validator
        body = self.accounting.body(
            reason,
            self._framer.counters,
            self._framer.pending,
            v.segments,
            v.missing,
            v.duplicates,
            self._timing.device_ns / 1e9,
            self._timing.shifted_segments,
            self._timing.shifted_ns,
        )
        self.summary = body
        log.info("%s: %s", self._sel.device.name, self.accounting.report(body))
        if self._rich:
            t_ns = self._floor_ns
            if self._live:
                t_ns = max(t_ns, self._clock.anchor()[0])
            out.append(self._formatter.summary(t_ns, body))
        return out

    def _start(self) -> list[str]:
        if self._started:
            return []
        self._started = True
        return [self._formatter.run(self._run_t)] if self._rich else []

    def _silence(self, t_mono_ns: int) -> list[str]:
        if self._silent or self._seq == 0:
            return []
        self._silent = True
        self.accounting.silences += 1
        out: list[str] = []
        for framed in self._framer.flush():  # the frame waiting for the next sync
            out += self._frame(framed)
        self._gap_pending = True  # the next frame starts a new segment
        out += self._emit_slots(self._aligner.flush())
        t_ns = self._timing.realtime_of(t_mono_ns, self._floor_ns)
        spec = EventSpec(EventKind.PORT_SILENT, "no byte from the device for the read timeout")
        out += self._format([Event(t_ns, max(self._validator.segments - 1, 0), spec)])
        return out

    def _frame(self, framed: FramedBytes) -> list[str]:
        seq = self._seq
        self._seq += 1
        raw = decode(framed.data)
        dec = decode_values(raw)
        events = self._rejected_events(framed, seq)
        events += self._pending_events
        self._pending_events = []
        check = self._validator.check(raw, dec, seq, framed.confirmed, self._gap_pending)
        self._gap_pending = False
        events += check.events
        t_ns = self._timing.stamp(
            raw.sample_count, framed.t_mono_ns, check.new_segment, self._floor_ns
        )
        self._floor_ns = max(self._floor_ns, t_ns)
        slot = Slot(check, t_ns, dec)
        completed = self._aligner.push(slot, events)
        self._account(slot)
        return self._emit_slots(completed)

    def _rejected_events(self, framed: FramedBytes, seq: int) -> list[EventSpec]:
        if not framed.rejected_before:
            return []
        count = sum(n for _, n in framed.rejected_before)
        if seq == 0:  # the first frame after an open often fails its CRC: expected
            self.accounting.open_garbage += count
            return []
        reasons = {str(reason): n for reason, n in framed.rejected_before}
        return [
            EventSpec(
                EventKind.FRAMES_REJECTED,
                f"{count} frame candidates rejected, {framed.skipped_before} bytes skipped",
                (("count", count), ("reasons", reasons), ("bytes_skipped", framed.skipped_before)),
            )
        ]

    def _account(self, slot: Slot) -> None:
        """Count this frame's values for every selected series (docs: "Accounting")."""
        acc, check = self.accounting, slot.check
        acc.frames += 1
        if check.frame_cause is not None:
            acc.frames_invalid[str(check.frame_cause)] += 1
        stale = check.master_repeat
        if check.frame_cause is None and check.module_cause[0] is None:
            acc.master_stale += stale
            acc.master_fresh += check.master_fresh
        for series in self._sel.series:
            cause = self._cause(series, check, slot.orphan)
            if cause is not None:
                acc.values_suppressed[str(cause)] += 1
            elif series.from_master and stale:
                acc.values_stale += 1

    @staticmethod
    def _cause(series: Series, check: FrameCheck, orphan: bool) -> Cause | None:
        if check.frame_cause is not None:
            return check.frame_cause
        block_cause = check.module_cause[series.module.block]
        if block_cause is not None:
            return block_cause
        if series.from_master:
            return Cause.SEGMENT_START if check.new_segment and not check.master_repeat else None
        return Cause.SEGMENT_START if orphan else None

    def _emit_slots(self, slots: list[Slot]) -> list[str]:
        out: list[str] = []
        for slot in slots:
            items: list[Item] = [Event(slot.t_ns, slot.check.segment, e) for e in slot.events]
            items += self._measurements(slot)
            out += self._format(items)
        return out

    def _measurements(self, slot: Slot) -> list[Item]:
        check, dec = slot.check, slot.decoded
        master_ok = (
            check.frame_cause is None and check.module_cause[0] is None and check.master_fresh
        )
        u_ok = check.frame_cause is None and check.module_cause[0] is None
        ext = slot.ext
        out: list[Item] = []
        for series in self._sel.series:
            if series.from_master:
                if not master_ok:
                    continue
                source, values = check, dec
            else:
                if ext is None or self._cause(series, ext.check, False) is not None:
                    continue
                source, values = ext.check, ext.decoded
            value = self._value(series, values)
            flags: list[str] = []
            if series.channel is not None and u_ok and _violates_physics(series, values, dec):
                flags.append(FLAG_PHYSICS)
            if not source.confirmed:
                flags.append(FLAG_UNCONFIRMED)
            for flag in flags:
                self.accounting.values_flagged[flag] += 1
            self.accounting.values_emitted += 1
            out.append(
                Measurement(slot.t_ns, check.seq, check.segment, series, value, 1, tuple(flags))
            )
        return out

    @staticmethod
    def _value(series: Series, values: Decoded) -> float:
        if series.quantity == "voltage":
            return values.u[series.column]
        if series.quantity == "current":
            return values.i[series.column]
        return values.p[series.column]

    def _format(self, items: list[Item]) -> list[str]:
        """Through the averager when -s is set, then to lines."""
        if self._averager is None:
            return self._write(items)
        final: list[Item] = []
        for item in items:
            final += self._averager.push(item)
        return self._write(final)

    def _write(self, items: list[Item]) -> list[str]:
        """Final items (values or -s rows, events) to lines; counts them."""
        out: list[str] = []
        for item in items:
            self._floor_ns = max(self._floor_ns, item.t_ns)
            if isinstance(item, Event):
                self.accounting.events[str(item.spec.kind)] += 1
                if self._rich:
                    out.append(self._formatter.event(item))
                else:
                    name = self._sel.device.name
                    log.warning("%s: %s: %s", name, item.spec.kind, item.spec.detail)
            else:
                self.accounting.rows += 1
                out.append(self._formatter.measurement(item) if self._rich else format_legacy(item))
        return out


def _run_time(anchor: tuple[int, int], start_mono_ns: int | None) -> int:
    """Epoch ns of the run's start: ``start_mono_ns`` through ``anchor``, else the anchor's time.

    A stamp later than the anchor's reading (never, for a read made before the
    build) is not used: the run cannot start after its pipeline was built.
    """
    realtime, monotonic = anchor
    if start_mono_ns is None or start_mono_ns > monotonic:
        return realtime
    return realtime + start_mono_ns - monotonic


def _violates_physics(series: Series, values: Decoded, u_source: Decoded) -> bool:
    """|P| > U x I x 1.05: U of the half-cycle's master frame (frame k - 2 for a 6I)."""
    u = u_source.u[series.phase - 1]
    i = values.i[series.column]
    p = values.p[series.column]
    return abs(p) > u * i * PHYSICS_MARGIN + PHYSICS_EPSILON_W
