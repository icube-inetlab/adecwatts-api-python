# Architecture

The repository root is the Python package `adecwatts`. A standalone install
maps the package to the root (`package-dir = {"adecwatts" = "."}`). The
monitoring project imports it from its `adecwatts/` submodule. The only runtime
dependency is pyserial. The driver uses `tomllib` and `json` to read TOML and
write JSON.

## Data path

```
SerialPort.read() -> Chunk(data, t_mono_ns)        transport.py (ThreadedReader: bounded queue)
  -> Framer.feed()      sync, len gate, XOR, next-sync check, rescan    protocol/framing.py
  -> decode()           one struct per block count                       protocol/codec.py
  -> decode_values()    sums -> V, A, W; validity per module             device/decode.py
  -> Validator.check()  causes, segments, freshness, events              device/validation.py
  -> Timing.stamp()     device clock + envelope + segment anchor         device/timing.py
  -> Aligner.push()     +2 lag: one half-cycle = master j + 6I j+2       device/alignment.py
  -> measurements       selected series, PHYSICS / UNCONFIRMED flags     pipeline.py, measure.py
  -> Averager           -s N epoch grid                                  averaging.py
  -> legacy / rich      lines                                            output/
```

`Pipeline.feed(bytes, t_mono_ns) -> list[str]` and `Pipeline.finish(reason) ->
list[str]` are the whole interface: the CLI and monitoring's adapter only move
bytes in and lines out. The pipeline never raises on bad data; it counts it
(`accounting.py`) and reports it as events. `feed(b"", t)` reports a read
timeout (port silence).

## Modules

| Module | Role |
|---|---|
| `errors.py` | exceptions; the CLI maps ConfigError and UsageError to exit 2, the rest to 1 |
| `config/model.py`, `config/loader.py` | declared topology, validated, located errors |
| `protocol/` | constants, codec, framer (byte accounting) |
| `device/` | decoding, validation, alignment, timing |
| `measure.py` | series, measurements, events, channel selection |
| `averaging.py` | `-s N` buckets |
| `output/legacy.py`, `output/rich.py` | formats (docs/output-formats.md) |
| `pipeline.py`, `accounting.py` | the chain above and its summary |
| `transport.py` | `SerialPort` (921600, timeout 0.1 s, exclusive + TIOCEXCL, read-only), `ReplayFile`, `ThreadedReader` |
| `probe.py` | open check: frames seen and block count against the config (the last frame's count decides when it changed during the probe, e.g. a module found late at boot) |
| `web.py` | read-only web UI check (allowlist) |
| `cli.py` | the `adecwatts` command |
| `tools/pty_replay.py` | plays a capture into a pty at the device's pace |

## CLI

`adecwatts` or `python -m adecwatts`. Exit codes: 0 ok, 1 runtime failure, 2 usage
or configuration error.

| Command | Purpose |
|---|---|
| `check --config C [--device SN] [--seconds 2] [--web]` | probe the port: frames, rate, rejects, block count against the config; `--web` compares serial numbers, block order and phases with the web UI and lists inverted channels |
| `read --config C [--device SN] [--format legacy\|rich] [--channels IDS] [-s N] [--seconds T] [-o FILE]` | acquire; probes first and refuses to start without frames or with another block count; SIGINT/SIGTERM end the run with its summary |
| `replay FILE.bin --config C [...] [--start EPOCH]` | the same pipeline over a capture |
| `capture --config C [--device SN] --seconds T -o FILE.bin` | raw bytes, no decoding |
| `channels --config C [--device SN]` | ids, phases, states, names |

Output files are created, never overwritten (exit 2 if the file exists, checked
before the port is opened). `read` creates its file once the port is open and
the probe passed, `capture` once the port is open: a run that fails to start
leaves no file. Logs and errors go to stderr.

## Concurrency

The read loop runs in a thread and puts chunks in a bounded queue (512 chunks,
about 5 s); a full queue drops the chunk and counts it (`queue_overflow`), so
the port is never left unread. The consumer formats and writes. A read error
(unplug) ends the run with `end_reason` `port_lost` and exit 1. Any other
exception once the output is open (the pipeline, the capture, a write) ends
`read` or `replay` with the `summary` (`end_reason` `error`; none if it
cannot be written either, or if the failed write was the last one, which
carried the summary), closes the output, stops the reader, and exits 1.

## Limits

One process per port (exclusive open). Several devices need several
processes. A privileged container or root on the host bypasses TIOCEXCL.
