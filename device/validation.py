"""Frame validity, segments and the events of each frame (docs/output-formats.md).

Rules, calibrated on the hardware captures (docs/protocol.md, "Stream behaviour"):

- sampleCount 0 is seen only in boot frames -> restart;
- a power cut gives frames with sampleCount above the band (no zero crossing) and
  U1 near 0 V -> power loss; every frame is suppressed until the first refreshed
  master payload with U1 back above 10 V, which is a restart;
- every input carries a decaying DC offset for about 1.8 s after a restart, so the
  200 frames after it (2 s) are suppressed too (settling);
- the id survives a power cut, so id continuity does not prove continuous data:
  the pipeline also reports port silence, which starts a new segment.

A segment is a run of frames with consecutive ids, no silence and no restart.
Within a segment the master payload of frame j is fresh when it differs from
frame j - 1's; the first frame of a segment cannot tell, so its master values are
suppressed (cause ``segment_start``).
"""

from dataclasses import dataclass
from enum import StrEnum

from ..config.model import Device
from ..measure import EventKind, EventSpec
from ..protocol.codec import RawFrame
from ..protocol.constants import FRAMES_PER_S, ID_MODULO, SAMPLE_COUNT_BAND_50HZ
from .decode import Decoded

POWER_LOSS_U_V = 10.0  # U1 below this with no zero crossing: mains lost (0.5 V seen)
SETTLING_FRAMES = 2 * FRAMES_PER_S


class Cause(StrEnum):
    """Why values were not emitted; every cause is counted in the summary."""

    RESTART = "restart"
    POWER_LOSS = "power_loss"
    SETTLING = "settling"
    SAMPLE_COUNT = "sample_count"
    PAD_NONZERO = "pad_nonzero"
    MODULE_COUNT = "module_count"
    INVALID_SUMS = "invalid_sums"
    SEGMENT_START = "segment_start"


@dataclass(frozen=True, slots=True)
class FrameCheck:
    seq: int
    frame_id: int
    segment: int
    new_segment: bool
    frame_cause: Cause | None  # the whole frame is suppressed
    module_cause: tuple[Cause | None, ...]  # per declared block, when frame_cause is None
    master_fresh: bool
    master_repeat: bool  # payload equal to the previous frame's (any segment): stale
    confirmed: bool
    missing: int  # frames lost just before this one (forward id gap)
    events: tuple[EventSpec, ...]


def missing_for_step(step: int) -> int:
    """Frames lost behind an id step (mod 65536): a forward gap of 2..32767 loses
    step - 1 frames; a larger step is a backward jump, nothing to count."""
    return step - 1 if 1 < step < ID_MODULO // 2 else 0


class Validator:
    def __init__(self, device: Device) -> None:
        self._device = device
        self._band = SAMPLE_COUNT_BAND_50HZ
        self._prev_id: int | None = None
        self._prev_payload: tuple[float, ...] | None = None
        self._prev_restart = False
        self._power_lost = False
        self._settle_left = 0
        self._segment = -1
        self._frame_burst: Cause | None = None
        self._count_mismatch = False
        self._invalid_modules: set[int] = set()
        self.segments = 0
        self.missing = 0
        self.duplicates = 0

    def check(
        self, raw: RawFrame, dec: Decoded, seq: int, confirmed: bool, gap_before: bool
    ) -> FrameCheck:
        """Classify one frame; ``gap_before``: the port fell silent since the last frame."""
        events: list[EventSpec] = []
        sc = raw.sample_count
        low, high = self._band
        payload = raw.master_payload()
        repeat = payload == self._prev_payload
        changed = self._prev_payload is not None and not repeat
        u1 = dec.u[0]
        restart = False
        if sc > high and u1 < POWER_LOSS_U_V:
            self._power_lost = True
        elif sc == 0 or (self._power_lost and changed and u1 >= POWER_LOSS_U_V):
            restart = True
            self._power_lost = False
            self._settle_left = SETTLING_FRAMES + 1  # the restart frame, then 200
        new_segment, missing = self._continuity(raw.frame_id, restart, gap_before, events)
        cause = self._frame_cause(restart, sc, low, high, dec)
        if self._settle_left:
            self._settle_left -= 1
        self._frame_events(cause, raw, events)
        module_cause = self._modules(raw, dec, cause, events)
        if new_segment:
            self._segment += 1
            self.segments += 1
        self._prev_id = raw.frame_id
        self._prev_payload = payload
        self._prev_restart = restart
        return FrameCheck(
            seq=seq,
            frame_id=raw.frame_id,
            segment=self._segment,
            new_segment=new_segment,
            frame_cause=cause,
            module_cause=module_cause,
            master_fresh=not repeat and not new_segment,
            master_repeat=repeat,
            confirmed=confirmed,
            missing=missing,
            events=tuple(events),
        )

    def _continuity(
        self, frame_id: int, restart: bool, gap_before: bool, events: list[EventSpec]
    ) -> tuple[bool, int]:
        if self._prev_id is None:
            return True, 0
        if restart:  # the id may restart at 0: not a gap
            return gap_before or not self._prev_restart, 0
        step = (frame_id - self._prev_id) % ID_MODULO
        if step == 1:
            return gap_before, 0
        missing = missing_for_step(step)
        if step == 0:
            self.duplicates += 1
            detail = f"duplicate id {frame_id}"
        elif missing:
            self.missing += missing
            detail = f"{missing} frames lost between ids {self._prev_id} and {frame_id}"
        else:
            detail = f"id jumped back from {self._prev_id} to {frame_id}"
        fields = (("missing", missing), ("id_from", self._prev_id), ("id_to", frame_id))
        events.append(EventSpec(EventKind.FRAMES_LOST, detail, fields))
        return True, missing

    def _frame_cause(
        self, restart: bool, sc: int, low: int, high: int, dec: Decoded
    ) -> Cause | None:
        if restart:
            return Cause.RESTART
        if self._power_lost:
            return Cause.POWER_LOSS
        if self._settle_left:
            return Cause.SETTLING
        if not low <= sc <= high:
            return Cause.SAMPLE_COUNT
        if not dec.pads_zero:
            return Cause.PAD_NONZERO
        return None

    def _frame_events(self, cause: Cause | None, raw: RawFrame, events: list[EventSpec]) -> None:
        """One event per restart, and one at the start of each burst of another cause.

        Settling is part of its restart: it raises no event of its own.
        """
        previous, self._frame_burst = self._frame_burst, cause
        ident = ("id", raw.frame_id)
        if cause is Cause.RESTART:
            if not self._prev_restart:
                events.append(
                    EventSpec(
                        EventKind.DEVICE_RESTART,
                        f"device restart at id {raw.frame_id}: values suppressed for "
                        f"{SETTLING_FRAMES} settling frames",
                        (ident, ("settling_frames", SETTLING_FRAMES)),
                    )
                )
        elif cause is Cause.POWER_LOSS and previous is not cause:
            events.append(
                EventSpec(
                    EventKind.POWER_LOSS,
                    f"mains lost (sampleCount {raw.sample_count}, U1 near 0 V)",
                    (ident, ("sample_count", raw.sample_count)),
                )
            )
        elif cause in (Cause.SAMPLE_COUNT, Cause.PAD_NONZERO) and previous is not cause:
            events.append(
                EventSpec(
                    EventKind.FRAMES_INVALID,
                    f"frames suppressed: {cause} (id {raw.frame_id}, "
                    f"sampleCount {raw.sample_count})",
                    (("cause", str(cause)), ident, ("sample_count", raw.sample_count)),
                )
            )

    def _modules(
        self, raw: RawFrame, dec: Decoded, cause: Cause | None, events: list[EventSpec]
    ) -> tuple[Cause | None, ...]:
        modules = self._device.modules
        if cause is not None:  # module states are judged on otherwise valid frames only
            return tuple(cause for _ in modules)
        declared = len(modules)
        match = raw.n_blocks == declared
        if not match and not self._count_mismatch:
            events.append(
                EventSpec(
                    EventKind.MODULE_COUNT_MISMATCH,
                    f"the frame carries {raw.n_blocks} blocks, the config declares {declared}: "
                    "6I values suppressed",
                    (("blocks", raw.n_blocks), ("expected", declared)),
                )
            )
        elif match and self._count_mismatch:
            events.append(
                EventSpec(
                    EventKind.MODULE_COUNT_RESTORED,
                    f"the frame carries the {declared} declared blocks again",
                    (("blocks", raw.n_blocks), ("expected", declared)),
                )
            )
        self._count_mismatch = not match
        out: list[Cause | None] = []
        for module in modules:
            if module.block > 0 and not match:
                out.append(Cause.MODULE_COUNT)
                continue
            ok = dec.module_ok[module.block]
            out.append(None if ok else Cause.INVALID_SUMS)
            was_invalid = module.id in self._invalid_modules
            if ok == was_invalid:  # state change
                kind = EventKind.MODULE_RESTORED if ok else EventKind.MODULE_INVALID
                what = "valid again" if ok else "NaN or negative sums: values suppressed"
                events.append(
                    EventSpec(
                        kind,
                        f"module {module.id} ({module.serial_number}) {what}",
                        (("module", module.id), ("module_sn", module.serial_number)),
                    )
                )
                (self._invalid_modules.discard if ok else self._invalid_modules.add)(module.id)
        return tuple(out)
