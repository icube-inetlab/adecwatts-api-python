"""Records the pipeline emits (measurements, events) and the channel selection.

A series is one quantity of one channel (current or power) or of one phase
(voltage). Output order within a half-cycle: voltages by phase, then the
selected channels in configuration order, current before power.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from .config.model import Channel, ChannelRef, Device, Module, channel_id
from .errors import UsageError

Format = Literal["legacy", "rich"]
FORMATS: tuple[Format, ...] = ("legacy", "rich")
Quantity = Literal["voltage", "current", "power"]
UNITS: dict[str, str] = {"voltage": "V", "current": "A", "power": "W"}

FLAG_PHYSICS = "PHYSICS"  # |P| > U x I x 1.05: kept, flagged
FLAG_UNCONFIRMED = "UNCONFIRMED"  # frame released without the next sync: kept, flagged

_CHANNEL_ID = re.compile(r"m(\d+)\.ch(\d+)")


@dataclass(frozen=True, slots=True)
class Series:
    order: int  # position in the output order of a half-cycle
    id: str  # "bench/m1.ch2/current", "bench/m0.u1/voltage"
    quantity: Quantity
    module: Module
    channel: Channel | None  # None for a voltage
    phase: int
    name: str
    column: int  # voltage: phase - 1; channel: index into the I and P values

    @property
    def unit(self) -> str:
        return UNITS[self.quantity]

    @property
    def channel_id(self) -> str | None:
        return None if self.channel is None else channel_id(self.module.id, self.channel.index)

    @property
    def from_master(self) -> bool:
        """Voltages and master channels: refreshed every 4th frame only."""
        return self.module.is_master


@dataclass(frozen=True, slots=True)
class Selection:
    device: Device
    fmt: Format
    channels: tuple[ChannelRef, ...]  # configuration order
    series: tuple[Series, ...]  # output order


@dataclass(frozen=True, slots=True)
class Measurement:
    t_ns: int
    seq: int
    segment: int
    series: Series
    value: float
    n: int  # values averaged (1 without -s)
    flags: tuple[str, ...]


class EventKind(StrEnum):
    FRAMES_LOST = "frames_lost"
    FRAMES_REJECTED = "frames_rejected"
    FRAMES_INVALID = "frames_invalid"
    MODULE_COUNT_MISMATCH = "module_count_mismatch"
    MODULE_COUNT_RESTORED = "module_count_restored"
    MODULE_INVALID = "module_invalid"
    MODULE_RESTORED = "module_restored"
    DEVICE_RESTART = "device_restart"
    POWER_LOSS = "power_loss"
    PORT_SILENT = "port_silent"
    QUEUE_OVERFLOW = "queue_overflow"


@dataclass(frozen=True, slots=True)
class EventSpec:
    """What happened; the pipeline gives it a time and a segment."""

    kind: EventKind
    detail: str
    fields: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class Event:
    t_ns: int
    segment: int
    spec: EventSpec


def parse_channel_ids(text: str) -> list[str]:
    """``"m0.ch1, m1.ch2"`` -> ``["m0.ch1", "m1.ch2"]``; UsageError on a bad item."""
    ids = [item.strip() for item in text.split(",")]
    for item in ids:
        if not _CHANNEL_ID.fullmatch(item):
            raise UsageError(
                f"bad channel id {item!r}: expected m<module id>.ch<index>, e.g. m1.ch2"
            )
    return ids


def select(device: Device, fmt: Format, ids: Sequence[str] | None = None) -> Selection:
    """The channels and series a run emits (docs/configuration.md, "Selection")."""
    declared = device.channels()
    if ids is None:
        refs = tuple(ref for ref in declared if ref.channel.enabled)
        if fmt == "legacy" and len(refs) != 1:
            raise UsageError(
                f"the config enables {len(refs)} channels and legacy carries exactly one: "
                "choose it with --channels m<id>.ch<index>"
            )
        if not refs:
            raise UsageError("the config enables no channel: enable one or pass --channels")
    else:
        refs = _chosen(device, declared, ids)
        if fmt == "legacy" and len(refs) != 1:
            raise UsageError(f"legacy carries exactly one channel, {len(refs)} given")
    return Selection(device, fmt, refs, _series(device, fmt, refs))


def _chosen(
    device: Device, declared: tuple[ChannelRef, ...], ids: Sequence[str]
) -> tuple[ChannelRef, ...]:
    if not ids:
        raise UsageError("no channel given")
    wanted: set[str] = set()
    for ident in ids:
        if not _CHANNEL_ID.fullmatch(ident):
            raise UsageError(f"bad channel id {ident!r}: expected m<module id>.ch<index>")
        if ident in wanted:
            raise UsageError(f"channel {ident} given twice")
        ref = device.channel(ident)
        if ref is None:
            known = ", ".join(r.id for r in declared) or "none"
            raise UsageError(f"channel {ident} is not declared for {device.name} ({known})")
        if not ref.channel.enabled:
            raise UsageError(f"channel {ident} is disabled in the config")
        wanted.add(ident)
    return tuple(ref for ref in declared if ref.id in wanted)


def _series(device: Device, fmt: Format, refs: tuple[ChannelRef, ...]) -> tuple[Series, ...]:
    out: list[Series] = []
    master = device.master
    if fmt == "rich":
        for phase in sorted({ref.channel.phase for ref in refs}):
            out.append(
                Series(
                    order=len(out),
                    id=f"{device.name}/m{master.id}.u{phase}/voltage",
                    quantity="voltage",
                    module=master,
                    channel=None,
                    phase=phase,
                    name=f"U{phase}",
                    column=phase - 1,
                )
            )
    quantities: tuple[Quantity, ...] = ("current", "power") if fmt == "rich" else ("current",)
    for ref in refs:
        for quantity in quantities:
            out.append(
                Series(
                    order=len(out),
                    id=f"{device.name}/{ref.id}/{quantity}",
                    quantity=quantity,
                    module=ref.module,
                    channel=ref.channel,
                    phase=ref.channel.phase,
                    name=ref.channel.name,
                    column=ref.column,
                )
            )
    return tuple(out)
