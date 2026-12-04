"""Errors of the Adecwatts driver.

The CLI maps them to exit codes: ConfigError and UsageError give 2, every other
AdecwattsError gives 1. The pipeline itself never raises on bad data: it counts
it and reports it as events (docs/output-formats.md).
"""


class AdecwattsError(Exception):
    """Base class of every error the driver raises on purpose."""


class ConfigError(AdecwattsError):
    """The TOML configuration is invalid; the message names the location."""


class UsageError(AdecwattsError):
    """A refused combination of options (for example legacy with two channels)."""


class PortError(AdecwattsError):
    """The serial port cannot be opened or read.

    ``kind`` is one of ``not_found``, ``permission``, ``busy``, ``lost`` or
    ``other``; ``hint`` says what usually fixes it.
    """

    kind = "other"

    def __init__(self, port: str, detail: str, hint: str = "") -> None:
        self.port = port
        self.detail = detail
        self.hint = hint
        message = f"{port}: {detail}"
        super().__init__(f"{message} ({hint})" if hint else message)


class PortNotFoundError(PortError):
    kind = "not_found"


class PortPermissionError(PortError):
    kind = "permission"


class PortBusyError(PortError):
    kind = "busy"


class PortLostError(PortError):
    """The port failed while reading: unplugged, or the device went away."""

    kind = "lost"


class ProbeError(AdecwattsError):
    """The device does not stream what the configuration declares."""


class NoFramesError(ProbeError):
    """No valid frame arrived while probing the port."""


class TopologyMismatchError(ProbeError):
    """The frames carry another block count than the configuration declares."""

    def __init__(self, seen: int, declared: int) -> None:
        self.seen = seen
        self.declared = declared
        super().__init__(
            f"the device sends {seen} blocks ({_blocks(seen)}), "
            f"the config declares {declared} ({_blocks(declared)}); "
            "check the RJ chain, then power-cycle the master with USB connected"
        )


class WebError(AdecwattsError):
    """A web UI request failed or answered something unexpected."""


def _blocks(n: int) -> str:
    extensions = n - 1
    return f"master + {extensions} 6I" if extensions else "master only"
