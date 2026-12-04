"""TOML -> Config, validated; every error names its location (docs/configuration.md).

Example message: ``bench.toml: device[0].module[2].channels[1].index: 7 is out of
range 1..6 for a 6I module``. Unknown keys are refused, so a typo never passes
silently.
"""

import re
import tomllib
from pathlib import Path
from typing import Any, cast

from ..errors import ConfigError
from ..protocol.constants import MAX_BLOCKS, PHASES
from .model import (
    CHANNELS_OF_KIND,
    EXTENSION,
    MASTER_TRI,
    Channel,
    Config,
    Device,
    Module,
    ModuleKind,
)

NAME_RE = re.compile(r"[A-Za-z0-9._-]+")
# Serial numbers and module ids are bounded for the run record's sake too
# (below); real serial numbers have 8 digits.
MAX_SERIAL_DIGITS = 16
MAX_MODULE_ID = 999
SERIAL_RE = re.compile(rf"[0-9]{{1,{MAX_SERIAL_DIGITS}}}")
# Text limits count UTF-8 bytes, not characters: so the largest valid
# configuration keeps its rich `run` record under 64 KiB (output/rich.py), even
# with text JSON escapes to two bytes per byte.
MAX_TEXT = 64  # device, channel and group names
MAX_TAG = 32
MAX_TAGS = 8
SUPPORTED_MAINS_HZ = 50
# Refused with its own reason: the divisor and the sampleCount band are unknown there.
UNVALIDATED_MAINS_HZ = 60

_TOP_KEYS = {"device"}
_DEVICE_KEYS = {"name", "serial_number", "port", "mains_hz", "web_url", "module"}
_MODULE_KEYS = {"id", "serial_number", "kind", "channels"}
_CHANNEL_KEYS = {"index", "name", "phase", "enabled", "group", "tags"}


class _Located(Exception):
    def __init__(self, where: str, message: str) -> None:
        super().__init__(f"{where}: {message}")


def load_config(path: str | Path) -> Config:
    """Read and validate a configuration file; ConfigError on any problem."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path}: cannot read: {exc}") from exc
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: TOML syntax error: {exc}") from exc
    try:
        return Config(str(path), _devices(data))
    except _Located as exc:
        raise ConfigError(f"{path}: {exc}") from None


def _devices(data: dict[str, Any]) -> tuple[Device, ...]:
    _check_keys(data, _TOP_KEYS, "(top level)")
    raw = data.get("device")
    if not isinstance(raw, list) or not raw:
        raise _Located("device", "at least one [[device]] table is required")
    devices = tuple(_device(d, f"device[{k}]") for k, d in enumerate(raw))
    _unique([d.name for d in devices], "device[{}].name", "device name")
    _unique([d.serial_number for d in devices], "device[{}].serial_number", "serial number")
    return devices


def _device(d: Any, where: str) -> Device:
    _check_table(d, where)
    _check_keys(d, _DEVICE_KEYS, where)
    name = _required_text(d, "name", where)
    if not NAME_RE.fullmatch(name):
        raise _Located(f"{where}.name", f"{name!r} must match [A-Za-z0-9._-]+")
    serial = _serial(d, where)
    port = _required_text(d, "port", where, limit=4096)
    mains_hz = d.get("mains_hz", SUPPORTED_MAINS_HZ)
    if type(mains_hz) is not int:
        raise _Located(f"{where}.mains_hz", "must be an integer")
    if mains_hz == UNVALIDATED_MAINS_HZ:
        raise _Located(
            f"{where}.mains_hz",
            f"{UNVALIDATED_MAINS_HZ} Hz is not validated: the divisor and the sampleCount band "
            f"at {UNVALIDATED_MAINS_HZ} Hz are unknown",
        )
    if mains_hz != SUPPORTED_MAINS_HZ:
        raise _Located(f"{where}.mains_hz", f"{mains_hz} is not supported; only 50")
    web_url = _text(d, "web_url", where, limit=4096)
    if web_url is not None and not web_url.startswith(("http://", "https://")):
        raise _Located(f"{where}.web_url", "must start with http:// or https://")
    modules = _modules(d.get("module"), f"{where}.module")
    if modules[0].serial_number != serial:
        raise _Located(
            f"{where}.serial_number",
            f"{serial} is not the master module's serial number ({modules[0].serial_number})",
        )
    names = [c.name for m in modules for c in m.channels]
    where_names = [
        f"{where}.module[{b}].channels[{k}].name"
        for b, m in enumerate(modules)
        for k in range(len(m.channels))
    ]
    seen: dict[str, str] = {}
    for name_, at in zip(names, where_names, strict=True):
        if name_ in seen:
            raise _Located(at, f"channel name {name_!r} is already used at {seen[name_]}")
        seen[name_] = at
    return Device(name, serial, port, mains_hz, web_url, modules)


def _modules(raw: Any, where: str) -> tuple[Module, ...]:
    if not isinstance(raw, list) or not raw:
        raise _Located(where, "at least one [[device.module]] table (the master) is required")
    if len(raw) > MAX_BLOCKS:
        raise _Located(where, f"{len(raw)} modules; at most {MAX_BLOCKS} (master + 8 6I)")
    modules = tuple(_module(m, f"{where}[{b}]", b) for b, m in enumerate(raw))
    _unique([m.id for m in modules], where + "[{}].id", "module id")
    _unique([m.serial_number for m in modules], where + "[{}].serial_number", "serial number")
    for b in range(2, len(modules)):
        prev, cur = modules[b - 1], modules[b]
        if int(cur.serial_number) <= int(prev.serial_number):
            raise _Located(
                f"{where}[{b}].serial_number",
                f"{cur.serial_number} follows {prev.serial_number}: list the 6I modules in "
                "ascending serial number, the order of their blocks in the frame",
            )
    return modules


def _module(m: Any, where: str, block: int) -> Module:
    _check_table(m, where)
    _check_keys(m, _MODULE_KEYS, where)
    kind = _required_text(m, "kind", where)
    if kind == "master-mono":
        raise _Located(f"{where}.kind", "the mono master is not validated (block 0 layout unknown)")
    if kind not in CHANNELS_OF_KIND:
        raise _Located(f"{where}.kind", f"{kind!r} must be 'master-tri' or '6I'")
    if block == 0 and kind != MASTER_TRI:
        raise _Located(f"{where}.kind", "the first module is the master: 'master-tri'")
    if block > 0 and kind != EXTENSION:
        raise _Located(f"{where}.kind", "only the first module is a master; the others are '6I'")
    ident = m.get("id")
    if type(ident) is not int:
        raise _Located(
            f"{where}.id", f"is required: an integer (master 0, 6I 1 to {MAX_MODULE_ID})"
        )
    if block == 0 and ident != 0:
        raise _Located(f"{where}.id", f"{ident}: the master's id is 0")
    if block > 0 and not 1 <= ident <= MAX_MODULE_ID:
        raise _Located(f"{where}.id", f"{ident}: a 6I module's id is 1 to {MAX_MODULE_ID}")
    serial = _serial(m, where)
    raw = m.get("channels", [])
    if not isinstance(raw, list):
        raise _Located(f"{where}.channels", "must be an array of inline tables")
    limit = CHANNELS_OF_KIND[kind]
    channels = tuple(_channel(c, f"{where}.channels[{k}]", kind, limit) for k, c in enumerate(raw))
    _unique([c.index for c in channels], where + ".channels[{}].index", "channel index")
    return Module(ident, serial, cast(ModuleKind, kind), block, channels)  # kind checked above


def _channel(c: Any, where: str, kind: str, limit: int) -> Channel:
    _check_table(c, where)
    _check_keys(c, _CHANNEL_KEYS, where)
    index = c.get("index")
    if type(index) is not int:
        raise _Located(f"{where}.index", "is required: an integer")
    if not 1 <= index <= limit:
        raise _Located(f"{where}.index", f"{index} is out of range 1..{limit} for a {kind} module")
    name = _required_text(c, "name", where)
    phase = c.get("phase", 1)
    if type(phase) is not int or not 1 <= phase <= PHASES:
        raise _Located(f"{where}.phase", f"{phase!r} must be 1, 2 or 3")
    enabled = c.get("enabled", True)
    if not isinstance(enabled, bool):
        raise _Located(f"{where}.enabled", "must be true or false")
    group = _text(c, "group", where)
    tags = c.get("tags", [])
    if not isinstance(tags, list) or len(tags) > MAX_TAGS:
        raise _Located(f"{where}.tags", f"must be an array of at most {MAX_TAGS} strings")
    for k, tag in enumerate(tags):
        if not _printable_within(tag, MAX_TAG):
            raise _Located(f"{where}.tags[{k}]", _text_rule(MAX_TAG))
    _unique(tags, where + ".tags[{}]", "tag")
    return Channel(index, name, phase, enabled, group, tuple(tags))


def _serial(d: dict[str, Any], where: str) -> str:
    serial = d.get("serial_number")
    if not isinstance(serial, str) or not SERIAL_RE.fullmatch(serial):
        raise _Located(
            f"{where}.serial_number",
            f'is required: a string of 1 to {MAX_SERIAL_DIGITS} digits, e.g. "02001109"',
        )
    return serial


def _required_text(d: dict[str, Any], key: str, where: str, limit: int = MAX_TEXT) -> str:
    value = _text(d, key, where, limit)
    if value is None:
        raise _Located(f"{where}.{key}", "is required")
    return value


def _text(d: dict[str, Any], key: str, where: str, limit: int = MAX_TEXT) -> str | None:
    value = d.get(key)
    if value is None:
        return None
    if not _printable_within(value, limit):
        raise _Located(f"{where}.{key}", _text_rule(limit))
    return value


def _printable_within(value: Any, limit: int) -> bool:
    """A non-empty printable string of at most ``limit`` bytes in UTF-8."""
    return (
        isinstance(value, str)
        and bool(value)
        and value.isprintable()
        and len(value.encode()) <= limit
    )


def _text_rule(limit: int) -> str:
    return f"must be printable text of 1 to {limit} bytes in UTF-8"


def _check_table(d: Any, where: str) -> None:
    if not isinstance(d, dict):
        raise _Located(where, "must be a table")


def _check_keys(d: dict[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(d) - allowed)
    if unknown:
        raise _Located(where, f"unknown key {unknown[0]!r} (allowed: {', '.join(sorted(allowed))})")


def _unique(values: list[Any], where: str, what: str) -> None:
    seen: dict[Any, int] = {}
    for k, v in enumerate(values):
        if v in seen:
            raise _Located(where.format(k), f"{what} {v!r} is already used at index {seen[v]}")
        seen[v] = k
