"""Rich format v1: one self-describing JSON object per line (docs/output-formats.md).

Records: ``run`` (first line), ``measurement``, ``event``, ``summary`` (last
line). ``t`` is always the first key, then ``v`` (the schema version) and
``record``. The constant part of each series' measurement line is built once;
values use ``%.7g`` (float32 sums carry about 7 digits) and always read as JSON
floats. Every line stays under 64 KiB.
"""

import json
from typing import Any

from ..measure import Event, Measurement, Selection, Series
from .legacy import format_time

SCHEMA_VERSION = 1
MAX_LINE_BYTES = 65_535
TIMESTAMP_METHOD = "host-monotonic-device-clock-envelope"


def _s(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def format_value(value: float) -> str:
    """``%.7g`` that always reads as a float: 230 -> ``230.0``, 1e-05 stays."""
    text = f"{value:.7g}"
    return text if any(c in text for c in ".en") else f"{text}.0"


def _head(t_ns: int, record: str) -> str:
    return f'{{"t":{format_time(t_ns)},"v":{SCHEMA_VERSION},"record":"{record}"'


class RichFormatter:
    def __init__(self, selection: Selection, driver_version: str, rows_per_s: int | None) -> None:
        self._sel = selection
        self._version = driver_version
        self._rows_per_s = rows_per_s
        self._device = _s(selection.device.name)
        self._parts = {s.id: self._series_part(s) for s in selection.series}

    def _series_part(self, s: Series) -> str:
        channel = "null" if s.channel is None else str(s.channel.index)
        return (
            f'"series":{_s(s.id)},"device":{self._device},"module":{s.module.id},'
            f'"kind":{_s(s.module.kind)},"module_sn":{_s(s.module.serial_number)},'
            f'"channel":{channel},"name":{_s(s.name)},"phase":{s.phase},'
            f'"quantity":"{s.quantity}","unit":"{s.unit}"'
        )

    def measurement(self, m: Measurement) -> str:
        flags = ",".join(f'"{f}"' for f in m.flags)
        return (
            f"{_head(m.t_ns, 'measurement')},{self._parts[m.series.id]},"
            f'"value":{format_value(m.value)},"n":{m.n},"seq":{m.seq},'
            f'"segment":{m.segment},"flags":[{flags}]}}'
        )

    def event(self, e: Event) -> str:
        fields = "".join(f",{_s(k)}:{json.dumps(v, ensure_ascii=False)}" for k, v in e.spec.fields)
        return (
            f'{_head(e.t_ns, "event")},"event":"{e.spec.kind}","device":{self._device},'
            f'"segment":{e.segment}{fields},"detail":{_s(e.spec.detail)}}}'
        )

    def run(self, t_ns: int) -> str:
        device = self._sel.device
        body: dict[str, Any] = {
            "driver": "adecwatts",
            "driver_version": self._version,
            "format": "rich",
            "device": device.name,
            "device_sn": device.serial_number,
            "mains_hz": device.mains_hz,
            "rows_per_s": self._rows_per_s,
            "timestamp": {"method": TIMESTAMP_METHOD, "clock": "host", "pps_ptp": False},
            "modules": [
                {"module": m.id, "kind": m.kind, "module_sn": m.serial_number, "block": m.block}
                for m in device.modules
            ],
            "channels": [
                {
                    "channel_id": ref.id,
                    "module": ref.module.id,
                    "channel": ref.channel.index,
                    "name": ref.channel.name,
                    "phase": ref.channel.phase,
                    "group": ref.channel.group,
                    "tags": list(ref.channel.tags),
                }
                for ref in self._sel.channels
            ],
            "series": [
                {
                    "series": s.id,
                    "quantity": s.quantity,
                    "unit": s.unit,
                    "channel_id": s.channel_id,
                    "phase": s.phase,
                }
                for s in self._sel.series
            ],
        }
        return self._line(t_ns, "run", body)

    def summary(self, t_ns: int, body: dict[str, Any]) -> str:
        return self._line(t_ns, "summary", {"device": self._sel.device.name, **body})

    def _line(self, t_ns: int, record: str, body: dict[str, Any]) -> str:
        rest = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        line = f"{_head(t_ns, record)},{rest[1:]}"
        if len(line.encode()) > MAX_LINE_BYTES:
            raise ValueError(f"{record} record over {MAX_LINE_BYTES} bytes")
        return line
