"""Frame, byte and value accounting of a run: the body of the ``summary`` record.

Per selected series, every frame's value ends emitted, suppressed (by cause) or
stale (a master repeat): ``emitted + suppressed + stale == frames`` per series
once the run is finished.
"""

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .protocol.framing import FramerCounters


@dataclass(slots=True)
class Accounting:
    frames: int = 0
    master_fresh: int = 0
    master_stale: int = 0
    frames_invalid: Counter[str] = field(default_factory=Counter)  # whole-frame causes
    open_garbage: int = 0  # rejects before the first frame of the run
    values_emitted: int = 0
    values_stale: int = 0
    values_suppressed: Counter[str] = field(default_factory=Counter)
    values_flagged: Counter[str] = field(default_factory=Counter)
    rows: int = 0  # measurement records written (one per value, or per -s bucket)
    events: Counter[str] = field(default_factory=Counter)
    dropped_chunks: int = 0
    dropped_bytes: int = 0
    silences: int = 0

    def body(
        self,
        end_reason: str,
        framer: FramerCounters,
        pending: int,
        segments: int,
        missing: int,
        duplicates: int,
        device_s: float,
        shifted_segments: int,
        shifted_ns: int,
    ) -> dict[str, Any]:
        return {
            "end_reason": end_reason,
            "frames": {
                "accepted": self.frames,
                "unconfirmed": framer.unconfirmed,
                "missing": missing,
                "duplicates": duplicates,
                "segments": segments,
                "master_fresh": self.master_fresh,
                "master_stale": self.master_stale,
                "invalid": dict(sorted(self.frames_invalid.items())),
            },
            "bytes": {
                "in": framer.bytes_in,
                "framed": framer.bytes_framed,
                "skipped": framer.bytes_skipped,
                "pending": pending,
                "dropped": self.dropped_bytes,
            },
            "rejected": {
                **{str(k): v for k, v in sorted(framer.rejected.items())},
                "open_garbage": self.open_garbage,
            },
            "values": {
                "emitted": self.values_emitted,
                "stale": self.values_stale,
                "suppressed": dict(sorted(self.values_suppressed.items())),
                "flagged": dict(sorted(self.values_flagged.items())),
            },
            "rows": self.rows,
            "events": dict(sorted(self.events.items())),
            "queue": {"dropped_chunks": self.dropped_chunks, "dropped_bytes": self.dropped_bytes},
            "port_silences": self.silences,
            "timing": {
                "device_s": round(device_s, 6),
                "shifted_segments": shifted_segments,
                "shifted_ns": shifted_ns,
            },
        }

    def report(self, body: dict[str, Any]) -> str:
        """One log line for stderr."""
        f, v = body["frames"], body["values"]
        rejected = sum(n for k, n in body["rejected"].items() if k != "open_garbage")
        return (
            f"end {body['end_reason']}: frames {f['accepted']} (missing {f['missing']}, "
            f"rejected {rejected}, segments {f['segments']}); values emitted {v['emitted']}, "
            f"suppressed {sum(v['suppressed'].values())}; rows {body['rows']}"
        )
