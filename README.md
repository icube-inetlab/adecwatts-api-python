# adecwatts-api-python

Read-only Python driver for the **Adecwatts MV2** mains wattmeter (tri master
plus up to eight **6I** extensions) over its USB stream. It frames, validates,
decodes, time-aligns and timestamps the stream, and writes either one legacy
`<t> ; <mA>` line per value of one channel or a self-describing NDJSON record
per measurement. It never writes to the device.

Use it as a standalone package or through the [monitoring](https://github.com/icube-inetlab/monitoring)
project (`--driver adecwatts`), which includes it as a submodule.

## What it measures

Only what the hardware sends, per mains half-cycle:

- voltage (V rms) per phase, from the master: about 25 values/s;
- current (A rms) and active power (W) per channel: about 100 values/s on a 6I,
  25 on the master.

Timestamps come from the host clock, smoothed by the device clock. PTP-PPS is
not supported: the device has no time input. See
[docs/capabilities.md](docs/capabilities.md).

## Install

```sh
uv sync                          # Python 3.12, pyserial
uv run adecwatts --help
```

Without uv: `pip install .` from the repository root. The user needs read
access to the port (group `dialout`).

## Use

```sh
cp examples/adecwatts.example.toml site.toml    # declare the topology
uv run adecwatts channels --config site.toml     # ids m<module>.ch<index>
uv run adecwatts check --config site.toml --web  # frames, block count, web UI
uv run adecwatts read --config site.toml --seconds 60 -o run.ndjson
uv run adecwatts read --config site.toml --format legacy --channels m1.ch2
uv run adecwatts read --config site.toml -s 10   # 10 rows/s per series
uv run adecwatts capture --config site.toml --seconds 30 -o raw.bin
uv run adecwatts replay raw.bin --config site.toml
```

Exit codes: 0 ok, 1 runtime failure, 2 usage or configuration error.

## Documentation

| Document | Contents |
|---|---|
| [docs/configuration.md](docs/configuration.md) | TOML format, rules, channel selection |
| [docs/output-formats.md](docs/output-formats.md) | legacy and rich v1 formats, timestamps, validity, events |
| [docs/protocol.md](docs/protocol.md) | the USB frame, stream behaviour, sources and deviations |
| [docs/architecture.md](docs/architecture.md) | modules, data path, CLI |
| [docs/capabilities.md](docs/capabilities.md) | hardware, rates, precision, limits |
| [docs/troubleshooting.md](docs/troubleshooting.md) | errors and fixes |
| [docs/hardware-testing.md](docs/hardware-testing.md), [docs/docker.md](docs/docker.md) | bench procedures, container |

## Development

```sh
uv run pytest            # default tier, no hardware
uv run ruff check .
python -m adecwatts.tools.pty_replay CAPTURE.bin --link /tmp/mv2   # a fake port
```

The opt-in `--run-adecwatts` tier needs a real MV2.

## License

BSD-3-Clause (see [LICENSE](LICENSE)).
