# Hardware testing

**2026-11-16 migration (monitoring ADR 0023):** current monitoring commands use `--driver-config` and `--channels` in place of `--adecwatts-config` and `--adecwatts-channels`; recorded commands and replies below are preserved.

Procedures and results of the bench tests H1-H19. P2 (2026-10-27) ran H1, short
reads and the first rate runs from the host; P5 (2026-10-28) ran H2-H19 with
the Docker images, the 5-min rate runs and the 30-min soak.

## Rules

- The port is read-only, one reader at a time (`fuser -v <port>` first).
- Never hot-plug a 6I or an RJ cable, and never unplug USB with the master
  powered.
- Start a raw `capture` before carrying out the hands-on steps one at a time.

## Bench

The host was an x86_64 dev PC (Ubuntu 24.04). Replace `<bench.toml>` with the
path to the bench's own TOML made from
[examples/adecwatts.example.toml](../examples/adecwatts.example.toml).

- MV2 tri master 02001109 (fw 1017) -> 6I 04001121 -> 04001122 -> 04001123
  (fw 179) on one RJ chain.
- Loads: monitor A on master I1 and on ch1 of every 6I; monitor B on master I2
  and on ch2; all on phase 1.
- Port: CP2102,
  `/dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0`
  -> ttyUSB0, mode 0666 root:dialout. Use the MV2's web UI address for `web_url`.
- The x86_64 dev PC ran Linux 7.0.0-38, Python 3.12.3 and pyserial 3.5 on an
  Intel Core i7-1370P (20 threads). systemd-timesyncd synchronized its clock
  over NTP.

## Tests

| # | Test | Expected | Result |
|---|---|---|---|
| H1 | Port + topology (host): `check`, `check --web` | 4 blocks; SNs, DeviceID order and phases match | pass (2026-10-27) |
| H2 | Image + container: unprivileged override; H2b privileged + `/dev/serial` mount | service up, `--check` ok in the container, by-id path valid inside | pass (P5): both variants, the service up, `--check` ok, the by-id path a device node inside (unprivileged) or a resolving link (privileged) |
| H3 | One master channel: legacy m0.ch1, 60 s, CLI and service | about 25 rows/s, plausible mA | pass: host CLI (r1); driver image CLI 24.997 rows/s, service in the container 24.996 rows/s, about 157 mA |
| H4 | Several master channels: rich m0.ch1,m0.ch2 | voltage + 2 channels, fresh values only | pass (P5): U1 + 2 x (I, P) at 25.003 values/s, 1 `t` per `seq`, 0 frames missing |
| H5 | One 6I channel: legacy m1.ch1 | about 100 rows/s | pass: host CLI (r2); driver image CLI 100.044 rows/s, service 99.996 rows/s |
| H6 | Across modules: rich m0.ch1,m1.ch1,m2.ch2,m3.ch2 | one `seq` per half-cycle, `t` never decreases | pass (P5): 5997 `seq`, each with one `t`; `t` never decreases; 0 frames missing |
| H7 | Full topology soak: rich, 8 channels, 30 min, container | 0 frames lost; monitor A agrees across the 4 modules within spec (I 1 % + 0.02 % FS) | pass (P5): 179974 frames through the service, 0 missing, 0 duplicates, 0 rejected, 0 queue drops; monitor A within 0.59 % (I) and 0.17 % (P) across the 4 modules; latency flat |
| H8 | `-s 10` in both formats | exactly 10 rows/s per series | pass (P5): 10.000 rows/s per series, legacy and rich (17 series), service in the container |
| H9 | Invalid TOML: syntax and semantic errors | exit 2 / `error[invalid_configuration]`, located message | pass (P5): six bad configs; driver CLI exit 2, monitoring `error[invalid_configuration]` (exit 1), same located message; through the service, in its log |
| H10 | Missing port: config path absent; mapping absent | `device_not_found`; Docker refuses a missing `ADECWATTS_PORT` | pass (P5): compose refuses an unset `ADECWATTS_PORT` (both compose files); absent TOML `invalid_configuration`; absent port path `device_not_found`; port unplugged under a running container `device_not_found` (ENXIO) |
| H11 | Malformed frames: replay of a corrupted capture; garbage at open | rejects counted, `frames_rejected` events, no bad value emitted | pass (P5): 72 defects in 36357 frames, 72 rejects and `frames_rejected` events, 58 `frames_lost`, no value foreign to the clean replay; a torn first frame only counted (`open_garbage`) |
| H12 | Wrong module SN in the config | acquisition cannot tell (documented); `check --web` exits 1 and names it | pass (P5): `--check` ok with a wrong SN (cannot tell); `check --web` exit 1, names both SNs |
| H13 | Module count: config with 5 modules, then 3 | start refused, naming both block counts | pass (P5): 5 and 3 declared against 4 sent: refused, both counts named (driver and monitoring) |
| H14 | Missing extension (hands-on): master off, unplug the 04001123 RJ, master on, check/run, restore the same way | 3 blocks reported, 6I values suppressed with an event; 4 after restore | pass (P5): 3 blocks reported, 6I values suppressed with `module_count_mismatch`, master kept; `module_count_restored` and 4 blocks after the restore |
| H15 | Permission denied: `--device ...:r` (EPERM), mode-000 file | `permission` error with a dialout/device-mapping hint | pass (P5): EPERM with the dialout / read-write mapping hint; mode-000 file and pty in the default tier |
| H16 | Busy port: host reader vs unprivileged container, both directions; privileged case | EBUSY; privileged root bypasses TIOCEXCL (documented) | pass (P5): EBUSY both ways (host vs unprivileged monitoring and driver containers); privileged root opened the port, then failed its first read |
| H17 | Restart/reconnect: `docker restart` mid-run, new start; optional safe USB cycle (master off) | service idle, then runs again; static mapping needs `up -d --force-recreate` after re-enumeration | pass (P5): `docker restart` ends the run cleanly, service idle, next run ok; USB cycle (master off): the same ttyUSB0 came back, the container reached it without a recreate |
| H18 | Opt-in tier: `SELFTEST="--run-adecwatts -m adecwatts"` in the container | pass | pass (P5): 3 passed (the adapter's and the driver's hardware tests) in the monitoring image |
| H19 | Mapping and alignment (hands-on): monitor A, then B, off and on | the edge on exactly the expected channels, same `seq` on all 4 modules | pass (P5): each edge on exactly its monitor's channels; the 3 6I on one `seq`, the master on its next fresh `seq` |

## H1: port and topology (2026-10-27, host)

```
fuser -v /dev/ttyUSB0                  # no holder
uv run adecwatts check --config <bench.toml>
uv run adecwatts check --web --config <bench.toml>
```

`check` (exit 0):

```
port /dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0: 200 frames in 2.0 s (99.9/s), 0 rejected, blocks seen 4, config 4
check: ok
```

`check --web` (exit 0, 2.6 s wall including the 2 s probe; abridged):

```
port ...: 200 frames in 2.0 s (99.5/s), 0 rejected, blocks seen 4, config 4
web <the MV2's web UI address>: crit_err NONE
web module DeviceID 0: 02001109 master v1017
web module DeviceID 1: 04001121 slave v179
web module DeviceID 2: 04001122 slave v179
web module DeviceID 3: 04001123 slave v179
web channel 02001109 ch1 U1: m0.ch1
web channel 02001109 ch2 U1: m0.ch2
web channel 02001109 ch3 U1: not declared
web channel 04001121 ch1 U1: m1.ch1
web channel 04001121 ch2 U1: m1.ch2
web channel 04001121 ch3 U1: not declared
...
web channel 04001123 ch2 U1: m3.ch2
web channel 04001123 ch6 U1: not declared
web: matches the config
check: ok
```

Verdict: pass. 4 blocks, 0 rejected; SNs, DeviceID order (= block order) and
phases (all U1) match the config; no channel inverted; no critical error. Both
GETs answered in about 0.6 s together, well under the 30 s timeout (10-20 s
were seen for `v1/infos_status` before this driver).

## Short reads (2026-10-27, host)

```
adecwatts read --config <bench.toml> --format rich --seconds 5 -o short-rich.ndjson
adecwatts read --config <bench.toml> --format legacy --channels m0.ch1 --seconds 5 -o short-legacy.txt
```

| Run | Frames | Missing / rejected | Rows | Suppressed | Flagged |
|---|---|---|---|---|---|
| rich, 8 channels (17 series) | 502 | 0 / 0 | 6625 | 29 `segment_start` | 12 `UNCONFIRMED` |
| legacy m0.ch1 | 502 | 0 / 0 | 126 (25.2/s) | 1 `segment_start` | - |

- `segment_start` is the designed start of a segment: the master values of
  frame 0 (5 series) and the 6I values of frames 0-1 (2 x 12 series) = 29
  (docs/output-formats.md, "Half-cycles").
- `UNCONFIRMED`: the last frame of the run, released at the end without the
  next sync.
- Master payload fresh 1 frame in 4 (125 fresh, 376 stale of 501).
- Lines as specified: `run` first, `summary` last, `t` first key; legacy lines
  `1793120232.856980 ; 150.2073`.

## First rate runs (2026-10-27, host)

Five runs of 60 s, one after the other, with `fuser` checked before each:

```
adecwatts read --config <bench.toml> --format FORMAT [--channels IDS] --seconds 60 \
  | python3 -c 'import sys, time
for line in sys.stdin.buffer: sys.stdout.buffer.write(b"%d\t" % time.time_ns() + line)' > RUN.stamped
```

- The stamper prefixes every line with its receipt time: latency = receipt -
  `t`, per measurement line.
- `/usr/bin/time` around the reader process gives CPU (user + sys) and max
  RSS; start-up costs 0.07 s CPU (measured with `adecwatts channels`).
- Rows/s per series = (n - 1) / (last `t` - first `t`); device frames/s =
  `frames.accepted / timing.device_s` (summary).

| Run | Format, channels | Frames | Missing / rejected / unconfirmed | Queue drops | Suppressed |
|---|---|---|---|---|---|
| r1 | legacy m0.ch1 | 6001 | 0 / 0 / - | - | 1 |
| r2 | legacy m1.ch1 | 6002 | 0 / 0 / - | - | 2 |
| r3 | rich m0.ch1 | 6002 | 0 / 0 / 1 | 0 | 3 |
| r4 | rich m1.ch1 | 6004 | 0 / 0 / 1 | 0 | 5 |
| r5 | rich, 8 channels | 6003 | 0 / 0 / 1 | 0 | 29 |

- Every run: 1 segment, `t` never decreases, 0 port silences, 0 events; every
  suppressed value is `segment_start`. The legacy figures come from the end
  report on stderr.
- Accounting invariant holds, e.g. r5: 79512 emitted + 22510 stale + 29
  suppressed = 6003 frames x 17 series.
- r5 (host preview of H4/H6): one `t` per `seq` (6001 half-cycles); the 1500
  master half-cycles (`seq` = 0 mod 4) all carry the 6I values of the same
  `seq`.
- Rates, output volume, CPU, latency and timestamp steps:
  docs/capabilities.md, "Measured on the host (P2)" and "Timestamps".

Mean values over r5 (60 s, as a plausibility check, not the H7 verdict):

| Load | Master | 6I 21 | 6I 22 | 6I 23 |
|---|---|---|---|---|
| monitor A, I (A) | 0.150743 | 0.150326 | 0.150317 | 0.150306 |
| monitor A, P (W) | 18.1446 | 18.1683 | 18.1764 | 18.1803 |
| monitor B, I (A) | 0.165625 | 0.165038 | 0.164964 | 0.165019 |
| monitor B, P (W) | 20.3867 | 20.4090 | 20.4111 | 20.4135 |

U1 mean 231.54 V. The three 6I agree within 0.05 % on I; the master reads I
0.28 % (A) and 0.37 % (B) above their mean, within the 1 % spec. The master
samples 1 half-cycle in 4, of one polarity (docs/capabilities.md,
"Limitations").

## P5: Docker validation (2026-10-28)

Both images carried the label `org.icube.adecwatts-dev=1`.

- `adecwatts-dev`, this repository's `docker/Dockerfile` through
  `docker/docker-compose.yml` (project `adecwatts-dev`): one-shot `check`,
  `read`, `replay` containers, run with `--rm`.
- `monitoring-adecwatts-dev`, monitoring's dev compose (`docker/docker-compose.yml`)
  with `DRIVERS=adecwatts`, `GPIO_EXTRA=` (no GPIO extra),
  `MONITORING_PTP_STACK=none`, `INSTALL_DEV=1` (pytest, for H18), plus
  `docker/docker-compose.adecwatts.yml` (unprivileged, the port alone) or
  `docker/docker-compose.adecwatts-privileged.yml` (H2b), and a Compose
  override for the labels, names, TOML path and
  `MONITORING_*_ADDR=127.0.0.1:900x` (the container shares the host network).
  Compose project and container `monitoring-adecwatts-dev`.

The container runs as root: `fuser` on the host does not see its open port, so
each run first checked both the host (`fuser -v`) and the container's
`/proc/*/fd`. The service runs were driven from the host with
`python -m service.client_example --driver adecwatts --format F
[--adecwatts-channels IDS] [--samples N] --time T`, its stdout stamped with the
receipt time as in P2.

### H2, H2b: images and containers

- Unprivileged: `privileged=false`, no added capability, one device
  (`/dev/serial/by-id/...` -> the same path, `rwm`); inside, that path is a
  character device 188:0 and `/dev/ttyUSB0` does not exist. The entrypoint runs
  no PPS/PTP process; the service listens on 127.0.0.1:9000/9001.
- `monitor.py --list-drivers`: `adecwatts: usable` (and `ppk2: usable`: its
  pyserial comes with the adecwatts extra). `--driver adecwatts
  --adecwatts-config /etc/monitoring/adecwatts.toml --format rich --check`:
  `ok: adecwatts/MV2: serial 02001109 at /dev/serial/by-id/...`, exit 0; the
  same with `--adecwatts-channels m1.ch1`. Without either, the 8-channel bench
  TOML is refused (legacy carries exactly one channel). `--device 99999999`:
  `device_not_found`, naming the connected 02001109.
- Privileged (H2b): `/dev/serial` mounted read-only, the by-id link resolves
  to the container's own `/dev/ttyUSB0`; `--check` ok.
- The driver image: `adecwatts --version`, `channels`, `check` (200 frames,
  0 rejected, 4 blocks) as uid 1000 in group dialout; no container left.
- The dev compose's `init: true` plus the image's tini log "Tini is not running
  as PID 1" at each start (docker-init is PID 1 and reaps); harmless, it
  predates this driver.

### H3-H6, H8: runs of 60 s

| Test | Through | Selection | Lines | Rows/s per series | Latency median / p99 | Frames missing |
|---|---|---|---|---|---|---|
| H3 | service | legacy m0.ch1 | 1500 | 24.996 | 31.4 / 33.1 ms | 0 gaps |
| H3 | driver image | legacy m0.ch1 | 1500 | 24.997 | 31.4 / 32.9 ms | 0 |
| H4 | service | rich m0.ch1,m0.ch2 | 7502 | 25.003 (U1, I, P) | 31.5 / 33.5 ms | 0 |
| H5 | service | legacy m1.ch1 | 5999 | 99.996 | 31.4 / 33.1 ms | 0 gaps |
| H5 | driver image | legacy m1.ch1 | 6002 | 100.044 | 31.3 / 32.7 ms | 0 |
| H6 | service | rich m0.ch1,m1.ch1,m2.ch2,m3.ch2 | 40481 | 24.992 (master, U1), 99.971 (6I) | 32.3 / 63.7 ms | 0 |
| H8 | service | legacy m1.ch1, `-s 10` | 601 | 10.000 | 136 / 142 ms | 0 gaps |
| H8 | service | rich, 8 channels, `-s 10` | 10219 | 10.000 (17 series) | 138 / 142 ms | 0 |

- Every run: `t` never decreases, one segment, no event, 0 rejected, 0 queue
  drops; every suppressed value is `segment_start`. The client received every
  row the service counted (rows = lines, `run` and `summary` included).
- H4: master values only on fresh frames (1500 `seq` in 60 s, each with one
  `t`). H6: one `t` per `seq` over 5997 half-cycles.
- With `-s 10` a row leaves when its 100 ms bucket closes: latency about
  136-138 ms instead of 31 ms.
- The service's legacy runs give no frame accounting (monitor.py logs at
  WARNING without `-v`): "gaps" counts the steps over 1.5 times the median.

### H7: full-topology soak (30 min)

The service in the container, rich, the bench TOML's 8 channels (17 series),
`--time 1800`, driven and stamped as above.

- 179974 frames (99.986/s by the device clock), 0 missing, 0 duplicates, 0
  rejected, 0 skipped bytes, 0 queue drops, 0 port silences, 0 events, one
  segment; 1 unconfirmed frame (the last), 29 `segment_start` suppressions.
- 2384629 rows, all received by the client; `t` never decreases, no step over
  1.5 times the median, one `t` per `seq` over 179972 half-cycles.
- Accounting invariant: 2384629 emitted + 134980 x 5 stale master values + 29
  suppressed = 179974 frames x 17 series.
- Latency (receipt - `t`) per 5-min window: median 31.8-32.2 ms, p99
  63.3-63.7 ms, max 66.5-76.6 ms; no drift over the 30 min.
- CPU (one core, over the 30 min): collector 5.02 %, reader 2.78 %, the main
  process idle; the 5-min run of the same selection: 5.18 % and 3.02 %.

Mean values over the 30 min:

| Load | Master | 6I 21 | 6I 22 | 6I 23 | Spread (max / min) |
|---|---|---|---|---|---|
| monitor A, I (A) | 0.155773 | 0.154892 | 0.154869 | 0.154854 | 0.59 % |
| monitor A, P (W) | 17.3365 | 17.3552 | 17.3587 | 17.3652 | 0.17 % |
| monitor B, I (A) | 0.171202 | 0.170078 | 0.169999 | 0.170059 | 0.71 % |
| monitor B, P (W) | 19.5385 | 19.5538 | 19.5548 | 19.5602 | 0.11 % |

U1 mean 230.22 V. The three 6I agree within 0.03 % (A) and 0.05 % (B) on I;
the master reads I 0.58 % (A) and 0.68 % (B) above their mean, within the 1 %
term alone (the full scale of the 0.02 % FS term is unknown, so it is not
counted). Values: 44993 per master series, 179972 per 6I series.

### Rate runs (5 min)

Ten runs of 300 s, one after the other (2026-10-28 15:03-15:53), `fuser` and
the container's `/proc/*/fd` checked before each, then the H7 soak:

- host: `monitor.py --driver adecwatts --adecwatts-config TOML --format F
  [--adecwatts-channels ID] -t 300` from monitoring's checkout, its stdout
  stamped;
- container: the service in `monitoring-adecwatts-dev` through
  `service.client_example` (as above).

CPU: `/proc/<pid>/stat` (utime + stime) of monitor.py's main process, its
collector and its reader (the container's processes by their host pids),
sampled 10 s after the start and 5 s before the end; latency = receipt - `t`
per measurement line; rows/s per series = (n - 1) / (last `t` - first `t`).

| Run | Where | Selection | Lines | Frames | Missing / rejected / unconfirmed | Queue drops | Suppressed |
|---|---|---|---|---|---|---|---|
| r6 | host | legacy m0.ch1 | 7501 | - | 0 gaps | - | - |
| r7 | host | rich m0.ch1 | 22490 | 29986 | 0 / 0 / 1 | 0 | 3 |
| r8 | host | legacy m1.ch1 | 30007 | - | 0 gaps | - | - |
| r9 | host | rich m1.ch1 | 67514 | 30007 | 0 / 0 / 1 | 0 | 5 |
| r10 | host | rich, 8 channels | 397266 | 29984 | 0 / 0 / 1 | 0 | 29 |
| r11 | container | legacy m0.ch1 | 7500 | - | 0 gaps | - | - |
| r12 | container | rich m0.ch1 | 22502 | 30001 | 0 / 0 / 1 | 0 | 3 |
| r13 | container | legacy m1.ch1 | 29988 | - | 0 gaps | - | - |
| r14 | container | rich m1.ch1 | 67500 | 30001 | 0 / 0 / 1 | 0 | 5 |
| r15 | container | rich, 8 channels | 397514 | 30003 | 0 / 0 / 1 | 0 | 29 |

- Every run: `t` never decreases, one segment, 0 port silences, 0 events,
  every suppressed value `segment_start`; the rich runs keep one `t` per `seq`
  and the accounting invariant; the container runs' client received every row.
- Legacy is one channel by definition: an 8-channel legacy run is refused
  (H2), so the grid has no such cell.
- Rates, volume, CPU and latency: docs/capabilities.md, "Measured through
  monitoring (P5)". The host latency includes buffering in monitor.py's stdout pipe.

### Replay throughput

`adecwatts -q replay CAPTURE --config TOML --format F > /dev/null`, timed
around the process (start-up included; in the container, timed inside it, so
without `docker run`), on the H19 capture (36357 frames, M = 4) and on a
synthetic M = 9 stream: the same frames re-encoded with the driver's codec,
blocks 1, 2, 3, 1, 2 appended (TOML with 5 more 6I). Results:
docs/capabilities.md, "Decoding headroom".

### Service commands

After the soak, through the control endpoint (127.0.0.1:9000):

- `start` with `driver: adecwatts, pps_ptp: true`: `invalid_params`, `'pps_ptp'
  does not apply to driver adecwatts: it timestamps its own lines`; with
  `pps_ptp: 1`: `invalid_params`, `'pps_ptp' must be a boolean`. The state
  stayed idle and `last_run` unchanged.
- `stop` mid-run: a rich m1.ch1 run with no `time`, the client's Ctrl-C (its
  `stop`) after 10 s. The run ended with its `summary` (`end_reason: signal`,
  975 frames, 0 missing), 2191 lines all received, `last_run.rows` 2191, the
  service idle and the port free.

### H9, H10, H12, H13: configuration and topology errors

Six bad TOMLs (a syntax error; an unknown channel key `gain`; the 6I out of
serial order; `mains_hz = 60`; `kind = "master-mono"`; index 7 on a 6I): the
driver image's `check` exits 2, monitoring's `--check` gives
`error[invalid_configuration]` (exit 1) with the same message, for instance
`device[0].module[2].channels[1]: unknown key 'gain' (allowed: enabled, group,
index, name, phase, tags)`. The bad TOML in place of the service's
(`MONITORING_ADECWATTS_CONFIG`): `start` is accepted, the run exits 1 and the
service log carries the same error; the client receives 0 rows.

- H10: with `ADECWATTS_PORT` unset, both compose files refuse at interpolation
  (`required variable ADECWATTS_PORT is missing a value: set ADECWATTS_PORT to
  the MV2's serial port`), creating nothing. An absent TOML:
  `invalid_configuration` (`cannot read`); a TOML naming an absent port:
  `device_not_found` (`no unit is connected`).
- H12: 04001123 declared as 04001129: `--check` ok (the stream has no serial
  number); `check --web` exits 1: `module 3 (04001129, block 3) is not listed
  by the device`, `the device lists 04001123 (DeviceID 3), not in the config`.
- H13: a fifth 6I declared, then 04001123 left out: refused by the driver and
  by monitoring, `the device sends 4 blocks (master + 3 6I), the config
  declares 5 (master + 4 6I)` (resp. 3), with the RJ / power-cycle hint.

### H11: malformed frames

- A copy of the H19 capture (36357 frames) with a defect every 500 frames from
  frame 100: 14 flipped payload bytes, 15 flipped length bytes, 15 runs of 37
  garbage bytes, 14 false syncs, 14 frames cut by 50 bytes. Replay: 72 rejects
  (`bad_len` 29, `crc` 28, `no_next_sync` 15), 72 `frames_rejected` and 58
  `frames_lost` events, 59 segments, 12855 bytes skipped, no queue drop. Every
  value emitted is one the clean replay emitted for the same series; none is
  non-finite.
- Garbage at open: 200 random bytes and the first 150 bytes of a frame ahead
  of a clean stream. Replay: `open_garbage` 1 (`crc` 1, 350 bytes skipped), no
  event, no value from it. Through a pty (tools/pty_replay.py) the open's
  input flush drops it first: `check` and a monitoring run counted nothing.

### H14: missing extension (hands-on)

A raw `capture` ran across every step; the replays use the bench TOML (4
modules).

1. Master off (USB in): the stream stops at once. Replay: `frames_invalid`
   (`sample_count` 21), then `power_loss` (sampleCount 200, U1 near 0 V) for 39
   frames: the master keeps sending while its supply decays.
2. The RJ cable into 04001123 unplugged, master on. At boot the block count
   ramps 1 -> 2 -> 3 (2 frames each), runs 199 frames at 3, ramps 1 -> 2 -> 3
   again (ids contiguous), then stays at 3: 166-byte frames (29 + 48 x 3).
   Replay: `device_restart` (200 settling frames), then `module_count_mismatch`
   (`blocks` 1, `expected` 4: the block count of the frame that opened the
   burst, the second ramp's first) and every later 6I value suppressed
   (`module_count` 47640), the master's values kept.
3. Live with 3 blocks: `check` exit 1 and monitoring `--check`
   `device_init_failed`, both naming `3 blocks (master + 2 6I)` and `4 (master
   + 3 6I)`; through the service, `start` accepted, the run exits 1 with that
   error in the service log, 0 rows. With a 3-module TOML: `check` ok, a 10 s
   read 0 missing.
4. Restore the same way (master off, RJ in, master on): the ramp ends at 4;
   `module_count_restored`. The second ramp's 3 frames carried NaN 6I blocks
   (`module_invalid`, then `module_restored`, 30 ms); 34 s later 04001123 gave
   2 more NaN frames (`module_invalid`, `module_restored`). `check`: 4 blocks.

### H15, H16: permission and exclusive access

- H15: the driver image with `--device <port>:<port>:r`: `cannot open:
  Operation not permitted (add the user to the dialout group and log in again;
  in Docker, add group_add: [dialout] and map the device read-write)`, exit 1.
- H16, unprivileged: a host `read` holding the port, then monitoring's
  `--check` in the container and the driver image's `check`: both `cannot
  open: Device or resource busy`, with the `fuser` hint. A service run holding
  it, then the host `check` and the driver image's: the same. The holder lost
  no frame (801 and 1001 frames, 0 missing).
- H16, privileged (H2b): a host `read` holding the port, then monitoring's
  `--check` in the container: root opened the port (TIOCEXCL bypassed, and its
  own device node shares no flock), then failed at its first read: `device
  reports readiness to read but returned no data (device disconnected or
  multiple access on port?)`, `device_init_failed`, with the unplugged hint.
  The host reader kept every frame (1001, 0 missing) in this run; two readers
  could also split the bytes between them.

### H17: restart and reconnect

- `docker restart` 10 s into a 60 s service run: the service stopped the run
  (exit 0) and was ready again within 1 s; the client got 977 rows, then could
  not get the count (the service had restarted) and said "the node gives no
  count (older than ADR 0018)". Status: idle, no last run; a new run: 999 rows,
  all received.
- USB cycle (consented; master off, USB out, USB in, master on): the capture
  ended at the unplug with the lost-port error (exit 1). With USB out, the
  container's node stayed (188:0) and `--check` gave `device_not_found`
  (`No such device or address`). The CP2102 came back as ttyUSB0 (188:0, 0666
  dialout), so the container reached it without a recreate (`--check` ok, a
  run 999 rows); `up -d --force-recreate` worked as well. A recreate is needed
  when the port comes back under another tty number.
- That boot found 3 blocks: the web UI listed 02001109, 04001122, 04001123, so
  04001121, the first 6I, had not answered, and the two others had moved up a
  block. A 3-module TOML would have passed the block count and labelled
  04001122's channels as 04001121's: only `check --web` saw it (3
  mismatches). A master power cycle (USB in, no cable touched) brought back
  4 blocks, and `check --web` matched.

### H18: opt-in tier in the container

```
docker compose ... run --rm -T -e SELFTEST="--run-adecwatts -m adecwatts -p no:cacheprovider -rs" \
  -e SELFTEST_PTP_WAIT=0 -e ADECWATTS_TEST_CONFIG=/etc/monitoring/adecwatts.toml monitoring
```

3 passed (`tests/test_adecwatts_adapter.py`'s tier, the driver's 2 hardware
tests), 2 skipped (numpy tests outside the tier), 3450 deselected, 11 s.

### H19: mapping and alignment (hands-on)

A raw capture of 363 s (36357 frames, 0 missing) while monitor A was switched
off and on, then monitor B. Replay (rich, 8 channels); an edge is a crossing of
75 mA:

| Step | 6I `seq` (m1, m2, m3) | Master `seq` | Series that crossed |
|---|---|---|---|
| A off | 25620 | 25622 | m0.ch1, m1.ch1, m2.ch1, m3.ch1 |
| A on | 28537 | 28538 | the ch1 series |
| B off | 30812 | 30814 | m0.ch2, m1.ch2, m2.ch2, m3.ch2 |
| B on | 33277 | 33278 | the ch2 series |

- No ch2 series crossed on an A step, no ch1 series on a B step.
- The three 6I cross on the same `seq` at every sharp edge; while a monitor's
  current lingers near the threshold (its own transients after power-on) they
  can differ by one half-cycle.
- The master crosses on the first fresh master `seq` (here `seq` = 2 mod 4) at
  or after the 6I's, 0 to 3 half-cycles later, as its 1-in-4 refresh implies;
  a +2 misalignment would break that pattern.
