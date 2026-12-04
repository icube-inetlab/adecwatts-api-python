"""Optional read-only check of the master's web UI (``adecwatts check --web``).

The stream carries no module serial number and no channel settings; the web UI
does. Only two endpoints are ever requested, one at a time: ``crit_err`` (the
error banner, ``NONE`` when clear) and ``v1/infos_status`` (modules, channel
phases and inversion). Any other path is refused here, before any connection: a
plain GET of ``v1/clr_wh`` clears the energy counters and ``v1/set/*`` writes
settings. The web UI is never needed to acquire.
"""

import gzip
import http.client
import json
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .config.model import Device, channel_id
from .errors import WebError

CRIT_ERR = "crit_err"
INFOS_STATUS = "v1/infos_status"
ALLOWED_PATHS = frozenset({CRIT_ERR, INFOS_STATUS})
NO_ERROR = "NONE"
TIMEOUT_S = 30.0  # infos_status took 10 s on the bench, up to 20 s seen
PHASE_ID_BASE = 10  # ChannelPhaseID 11/12/13 = U1/U2/U3

Fetch = Callable[[str, str], str]  # (base url, path) -> body text


@dataclass(frozen=True, slots=True)
class WebModule:
    device_id: int  # the block the master gives this module
    serial_number: str
    kind: str  # "master" or "slave" (a 6I)
    version: str


@dataclass(frozen=True, slots=True)
class WebChannel:
    serial_number: str  # of its module
    index: int  # 1-based within its module, as in the config
    name: str
    phase: int | None  # 1..3, None when ChannelPhaseID is not 11..13
    inverted: bool  # applied inside the device: the streamed P already includes it


@dataclass(frozen=True, slots=True)
class WebInfo:
    modules: tuple[WebModule, ...]
    channels: tuple[WebChannel, ...]


def fetch(base_url: str, path: str, timeout: float = TIMEOUT_S) -> str:
    """GET one allowed endpoint; WebError on a refused path or a failed request."""
    if path not in ALLOWED_PATHS:
        raise WebError(f"refused: {path!r} is not one of the read-only endpoints")
    url = f"{base_url.rstrip('/')}/{path}"
    request = urllib.request.Request(url, headers={"Accept-Encoding": "gzip"}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body: bytes = response.read()
            gzipped = response.headers.get("Content-Encoding", "") == "gzip"
        if gzipped or body[:2] == b"\x1f\x8b":
            body = gzip.decompress(body)
    except (OSError, http.client.HTTPException, EOFError) as exc:
        raise WebError(f"GET {url}: {exc}") from exc
    return body.decode("utf-8", errors="replace")


def parse_infos_status(text: str) -> WebInfo:
    try:
        data = json.loads(text)
        modules = tuple(
            WebModule(
                int(d["DeviceID"]),
                str(d["DeviceSN32"]),
                str(d["DeviceType"]),
                str(d["DeviceVersion"]),
            )
            for d in data["DeviceListe"]
        )
        channels = tuple(_channel(c) for c in data["ChannelI"])
    except (ValueError, KeyError, TypeError) as exc:
        raise WebError(f"unexpected {INFOS_STATUS} content: {exc!r}") from exc
    return WebInfo(modules, channels)


def _channel(c: Mapping[str, Any]) -> WebChannel:
    phase_id = c.get("ChannelPhaseID")
    phase = phase_id - PHASE_ID_BASE if type(phase_id) is int else None
    return WebChannel(
        serial_number=str(c["ChannelDeviceSN32"]),
        index=int(c["ChannelNumber"]),
        name=str(c["ChannelName"]),
        phase=phase if phase in (1, 2, 3) else None,
        inverted=bool(c.get("ChannelIsInverted", False)),
    )


def compare(device: Device, crit_err: str, info: WebInfo) -> list[str]:
    """What the device reports that differs from the config."""
    problems = [] if crit_err == NO_ERROR else [f"crit_err is {crit_err!r}, not {NO_ERROR}"]
    listed = {m.serial_number for m in info.modules}
    declared = {m.serial_number for m in device.modules}
    problems += [
        f"module {m.id} ({m.serial_number}, block {m.block}) is not listed by the device"
        for m in device.modules
        if m.serial_number not in listed
    ]
    problems += [
        f"the device lists {m.serial_number} (DeviceID {m.device_id}), not in the config"
        for m in info.modules
        if m.serial_number not in declared
    ]
    by_id = {m.device_id: m for m in info.modules}
    for module in device.modules:
        web = by_id.get(module.block)
        if (
            web is not None
            and module.serial_number in listed
            and web.serial_number != (module.serial_number)
        ):
            problems.append(
                f"block {module.block} is {web.serial_number} on the device, "
                f"{module.serial_number} in the config"
            )
    channels = {(c.serial_number, c.index): c for c in info.channels}
    for module in device.modules:
        for ch in module.channels:
            web_ch = channels.get((module.serial_number, ch.index))
            if web_ch is not None and web_ch.phase is not None and web_ch.phase != ch.phase:
                problems.append(
                    f"{channel_id(module.id, ch.index)} ({ch.name}): "
                    f"phase U{ch.phase} in the config, U{web_ch.phase} on the device"
                )
    return problems


def report(device: Device, crit_err: str, info: WebInfo, problems: list[str]) -> list[str]:
    """Lines of ``check --web``: the device's view next to the config."""
    names = {
        (m.serial_number, c.index): channel_id(m.id, c.index)
        for m in device.modules
        for c in m.channels
    }
    lines = [f"web {device.web_url}: crit_err {crit_err}"]
    lines += [
        f"web module DeviceID {m.device_id}: {m.serial_number} {m.kind} v{m.version}"
        for m in sorted(info.modules, key=lambda m: m.device_id)
    ]
    for c in info.channels:
        phase = f"U{c.phase}" if c.phase else "U?"
        inverted = " inverted" if c.inverted else ""
        mine = names.get((c.serial_number, c.index), "not declared")
        lines.append(f"web channel {c.serial_number} ch{c.index} {phase}{inverted}: {mine}")
    lines += [f"MISMATCH: {p}" for p in problems] or ["web: matches the config"]
    return lines


def web_check(device: Device, get: Fetch = fetch) -> tuple[list[str], list[str]]:
    """(report lines, problems); the two requests run one after the other."""
    if not device.web_url:
        raise WebError(f"device {device.name} has no web_url in the config")
    crit_err = get(device.web_url, CRIT_ERR).strip()
    info = parse_infos_status(get(device.web_url, INFOS_STATUS))
    problems = compare(device, crit_err, info)
    return report(device, crit_err, info, problems), problems
