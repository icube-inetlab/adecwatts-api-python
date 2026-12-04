"""Declared topology: devices, modules (blocks) and channels (docs/configuration.md).

The stream carries no module serial number, so the configuration is the only
source of the channel mapping. Block b of a frame is the b-th module listed:
the master first, then the 6I modules in ascending serial number, the order in
which the master numbers the modules it found at boot.
"""

from dataclasses import dataclass
from typing import Literal

from ..errors import UsageError
from ..protocol.constants import CHANNELS_PER_BLOCK

ModuleKind = Literal["master-tri", "6I"]
MASTER_TRI: ModuleKind = "master-tri"
EXTENSION: ModuleKind = "6I"
CHANNELS_OF_KIND: dict[str, int] = {MASTER_TRI: 3, EXTENSION: 6}


def channel_id(module_id: int, index: int) -> str:
    """Channel identifier used on the command line and in series ids: ``m1.ch2``."""
    return f"m{module_id}.ch{index}"


@dataclass(frozen=True, slots=True)
class Channel:
    index: int  # 1-based input of its module
    name: str
    phase: int = 1  # 1..3: the voltage this current is measured against
    enabled: bool = True
    group: str | None = None
    tags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Module:
    id: int  # master 0, 6I >= 1
    serial_number: str
    kind: ModuleKind
    block: int  # position in the frame
    channels: tuple[Channel, ...]

    @property
    def is_master(self) -> bool:
        return self.kind == MASTER_TRI


@dataclass(frozen=True, slots=True)
class ChannelRef:
    """A channel with the module it belongs to."""

    module: Module
    channel: Channel

    @property
    def id(self) -> str:
        return channel_id(self.module.id, self.channel.index)

    @property
    def column(self) -> int:
        """Index into the block-major I and P sums of a frame."""
        return CHANNELS_PER_BLOCK * self.module.block + self.channel.index - 1


@dataclass(frozen=True, slots=True)
class Device:
    name: str
    serial_number: str  # the master's
    port: str
    mains_hz: int
    web_url: str | None
    modules: tuple[Module, ...]  # in block order, the master first

    @property
    def n_blocks(self) -> int:
        return len(self.modules)

    @property
    def master(self) -> Module:
        return self.modules[0]

    def channels(self) -> tuple[ChannelRef, ...]:
        """Every declared channel, in configuration order."""
        return tuple(ChannelRef(m, c) for m in self.modules for c in m.channels)

    def channel(self, ident: str) -> ChannelRef | None:
        return next((ref for ref in self.channels() if ref.id == ident), None)


@dataclass(frozen=True, slots=True)
class Config:
    path: str
    devices: tuple[Device, ...]

    def device(self, serial_number: str | None = None) -> Device:
        """The device to read: by serial number, or the only one declared."""
        if serial_number is None:
            if len(self.devices) == 1:
                return self.devices[0]
            listed = ", ".join(d.serial_number for d in self.devices)
            raise UsageError(
                f"{self.path} declares {len(self.devices)} devices ({listed}): "
                "choose one with --device SN"
            )
        for device in self.devices:
            if device.serial_number == serial_number:
                return device
        listed = ", ".join(d.serial_number for d in self.devices)
        raise UsageError(f"no device with serial number {serial_number} in {self.path} ({listed})")
