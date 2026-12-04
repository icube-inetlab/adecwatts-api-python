"""Half-cycle alignment: the +2 frame lag between the master and the 6I blocks.

The master payload of frame j describes the same mains half-cycle as the 6I
blocks of frame j + 2 (exact on every load edge measured, every block and chain
position). A half-cycle is therefore emitted once frame j + 2 has arrived, at
frame j's time and ``seq``: the master values of frame j and the 6I values of
frame j + 2 share one ``t``.

Within a segment ids are consecutive, so frame j + 2 is the slot pushed two
pushes after frame j. The 6I values of the first two frames of a segment have
no half-cycle in it (``orphan``); a segment that ends emits its last two slots
with their master values only.
"""

from collections import deque
from dataclasses import dataclass, field

from ..measure import EventSpec
from .decode import Decoded
from .validation import FrameCheck


@dataclass(slots=True)
class Slot:
    check: FrameCheck
    t_ns: int
    decoded: Decoded
    events: list[EventSpec] = field(default_factory=list)
    ext: "Slot | None" = None  # the frame two later: its 6I values are this half-cycle's
    orphan: bool = False  # this frame's 6I values have no half-cycle in the segment


class Aligner:
    LAG = 2

    def __init__(self) -> None:
        self._held: deque[Slot] = deque()

    def push(self, slot: Slot, events: list[EventSpec]) -> list[Slot]:
        """Add the next frame's slot; return the half-cycles now complete, in order.

        ``events`` raised by this frame go with the half-cycle emitted now, or with
        the first held slot of the segment when none is complete yet.
        """
        out = self.flush() if slot.check.new_segment else []
        self._held.append(slot)
        if len(self._held) > self.LAG:
            source = self._held.popleft()
            source.ext = slot
            source.events.extend(events)
            out.append(source)
        else:
            slot.orphan = True
            self._held[0].events.extend(events)
        return out

    def flush(self) -> list[Slot]:
        """End of segment: the held half-cycles, without 6I values."""
        out = list(self._held)
        self._held.clear()
        return out
