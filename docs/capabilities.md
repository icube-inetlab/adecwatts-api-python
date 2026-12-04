# Capabilities

Status: final, measured on an x86_64 dev PC only: the driver CLI on the host
(P2, 60 s runs), then 5-min runs through monitoring on the host and in the
container, a 30-min soak and replay throughput (P5). The run labels (P2, P5,
H1-H19) are those of [docs/hardware-testing.md](hardware-testing.md), which
holds each run's method and outcome. A number without a run named is the
specification's or pywatt's (an earlier, unpublished reader for this device),
as stated.

## Hardware

- Adecwatts MV2 tri master (3 U + 3 I) with 0..8 6I extensions (6 I each) on
  the RJ chain, read over its CP2102 USB-UART bridge at 921600 baud. The driver
  only reads the port.
- Mains 50 Hz only: 60 Hz is refused (its divisor and sampleCount band are
  unknown). The mono master is refused (untested).
- Validated on one host, an x86-64 laptop (i7-1370P, Linux, Python 3.12), on
  the host and in Docker.

## Topology limits

- Frame size 29 + 48 M bytes, M = 1 master + 0..8 6I, so M <= 9. Validated:
  M = 4 (master + 3 6I on one chain). M = 9 is decoded only from a synthetic
  stream ("Decoding headroom"); a split over the master's two RJ ports is
  untested.
- The topology is declared in the TOML, never detected: the 6I are listed in
  ascending serial number, the master's block order (the modules it found at
  boot).
- The stream carries no serial number, so a run checks the block count only:
  a count that differs from the config refuses the start (H13); in mid-run it
  suppresses the 6I values with a `module_count_mismatch` event and keeps the
  master's (H14).
- A 6I that does not answer at the master's boot moves the later modules up a
  block (H17: 04001121 absent, 04001122 and 04001123 in blocks 1 and 2). A
  config with that module left out passes the block count and labels the
  channels wrongly; only `check --web` sees it (docs/troubleshooting.md).
- A 6I cut off in mid-run sends a NaN block: `module_invalid`, its values
  suppressed until `module_restored` (H14).
- The tri master's block 0 channels 4-6 read exactly 0.0; any other value
  suppresses the frame (`pad_nonzero`).
- One device per run, chosen by its master's serial number; several devices
  need several processes.

## Rates

| Series | Values/s | Note |
|---|---|---|
| 6I channel (current, power) | about 100 (2 x mains frequency) | every half-cycle |
| Master channel, voltage | about 25 | the master refreshes 1 half-cycle in 4 |
| `-s N` | N rows/s per series (1..100) | a master series has at most 25 values/s |

The rate is the half-cycle rate whatever the number of active channels. Link
load per M blocks: (29 + 48 M) B x 100/s.

### Measured on the host (P2)

The x86_64 dev PC (docs/hardware-testing.md, "First rate runs": method and
run outcomes): CLI `read`, 60 s per run, i7-1370P.

| Run | Rows/s per series | Lines/s | Output B/s | CPU (1 core) |
|---|---|---|---|---|
| legacy m0.ch1 | 24.998 | 25 | 726 | 4.4 % |
| legacy m1.ch1 | 100.013 | 100 | 2,901 | 4.9 % |
| rich m0.ch1 (U1, I, P) | 25.004 | 75 | 21,716 | 4.5 % |
| rich m1.ch1 (I, P; U1) | 100.037 (I, P), 25.009 (U1) | 225 | 63,892 | 5.6 % |
| rich, 8 channels (17 series) | 100.032 (6I), 25.008 (master, U1) | 1,325 | 377,456 | 5.7 % |

- Device: 100.017-100.037 frames/s by the device clock (mains 50.01-50.02 Hz);
  input 22.1 kB/s = 221 B/frame (29 + 48 x 4).
- 0 frames missing, 0 rejected, 0 queue drops in 5 x 60 s.
- Line size: legacy 29 B; rich about 285 B per measurement line.
- Reader process: max RSS 24 MB. CPU barely depends on the selection (4.4 %
  for one master channel, 5.7 % for 17 series): reading and framing dominate.

### Measured through monitoring (P5)

The x86_64 dev PC (docs/hardware-testing.md, "Rate runs (5 min)" and "H7":
method and run outcomes): 300 s per run; host = monitor.py from monitoring's
checkout, its stdout piped; container = the service in
`monitoring-adecwatts-dev`, read by a TCP client. CPU of one core, collector /
reader process (monitor.py's main process idle in every run).

| Selection | Where | Rows/s per series | Lines/s | Output B/s | CPU collector / reader | Latency median / p99 |
|---|---|---|---|---|---|---|
| legacy m0.ch1 | host | 25.004 | 25 | 725 | 3.1 / 3.0 % | 5430 / 10908 ms (*) |
| legacy m0.ch1 | container | 25.001 | 25 | 700 | 3.5 / 3.2 % | 31.6 / 33.4 ms |
| legacy m1.ch1 | host | 100.027 | 100 | 2,901 | 3.4 / 2.9 % | 1399 / 2749 ms (*) |
| legacy m1.ch1 | container | 99.964 | 100 | 2,799 | 3.9 / 3.1 % | 31.6 / 33.3 ms |
| rich m0.ch1 (U1, I, P) | host | 24.987 | 75 | 21,736 | 3.2 / 2.9 % | 231 / 432 ms (*) |
| rich m0.ch1 (U1, I, P) | container | 25.000 | 75 | 21,772 | 3.6 / 3.2 % | 31.7 / 33.6 ms |
| rich m1.ch1 (I, P; U1) | host | 100.020 (I, P), 25.005 (U1) | 225 | 64,060 | 3.7 / 3.0 % | 101 / 162 ms (*) |
| rich m1.ch1 (I, P; U1) | container | 100.001 (I, P), 25.000 (U1) | 225 | 64,150 | 4.2 / 3.2 % | 32.6 / 63.6 ms |
| rich, 8 channels (17 series) | host | 99.945 (6I), 24.986 (master, U1) | 1,324 | 378,324 | 5.0 / 3.2 % | 41.6 / 61.4 ms (*) |
| rich, 8 channels (17 series) | container | 100.006 (6I), 25.002 (master, U1) | 1,325 | 378,807 | 5.2 / 3.0 % | 32.2 / 63.7 ms |
| rich, 8 channels, 30 min (H7) | container | 99.985 (6I), 24.996 (master, U1) | 1,325 | 379,441 | 5.0 / 2.8 % | 32.0 / 63.5 ms |

- Device: 99.945-100.021 frames/s by the device clock over the hour (mains
  49.97-50.01 Hz); input 22.10 kB/s (39,774,254 B in the 30 min), the
  221 B/frame of M = 4.
- 0 frames missing, 0 rejected, 0 queue drops in 10 x 5 min and 30 min.
- The rates and the CPU are the same on the host and in the container; the
  30-min averages stay at the 5-min level (5.0 / 2.8 % against 5.2 / 3.0 %).
  Reader plus collector: 6.1-8.3 % of one core.
- (*) monitor.py's stdout, when it is a pipe, is block-buffered (8 KiB, its
  historical stdout sink): rows reach a piped consumer when the buffer fills,
  so the latency is the time to fill 8 KiB (max 11.0 s at 725 B/s, 2.8 s at
  2.9 kB/s). The service's TCP output and the driver's own CLI (P2) do not
  wait: 31-33 ms median.
- Through the service, p99 is about 33 ms for legacy and master-only
  selections and about 64 ms for a rich selection mixing master values (U1
  included) with 6I series; the driver CLI alone (P2) gave p99 <= 32.3 ms in
  every case. Not investigated.
- Line size: legacy 28 B through the service, 29 B on monitor.py's stdout (its
  historical `\r`).

### Decoding headroom (replay)

`replay` of a capture to `/dev/null`, process time including start-up
(docs/hardware-testing.md, "Replay throughput"): frames decoded per second.

| Stream | Format | Host | Container |
|---|---|---|---|
| H19 capture, M = 4, 36357 frames | rich, 8 channels | 13,318 | 11,194 |
| H19 capture, M = 4 | legacy m1.ch1 | 32,843 | 29,415 |
| synthetic, M = 9 | rich, 18 channels | 6,528 | 5,425 |
| synthetic, M = 9 | legacy m1.ch1 | 22,374 | 20,575 |

The live stream is 100 frames/s: the container decodes the worst case (M = 9,
rich, every channel) 54 times faster than the device sends it.

### Link load

(29 + 48 M) B x 100/s against 92,160 B/s (921600 baud, 8N1): M = 4, 22.1 kB/s
(24 %, measured 22.10 kB/s); M = 9, 46.1 kB/s (50 %).

## Timestamps

- Source: the host clock, smoothed by the device clock
  (docs/output-formats.md, "Timestamps"): within a segment, the device clock
  (sampleCount x 64 us) plus the 2 s sliding minimum of (host monotonic
  stamp minus device time), converted to epoch time by one realtime anchor per
  segment.
  NTP steps do not reach the times within a segment.
- **PTP-PPS is not supported**: the device has no time input and no device
  time in the stream; the run record says `"pps_ptp": false` and monitoring
  refuses `pps_ptp: true` for this driver.
- Relative precision, the `t` steps against the device clock:
  - P2 (host, 60 s, 6000 steps): 156 or 157 samples x 64 us = 9984 or
    10048 us for 98 % of the 6I steps, the rest being envelope adjustments;
    range 9.76-10.20 ms, standard deviation 0.027 ms (6I) and 0.03 ms (master,
    40 ms steps).
  - H7 soak (container, 30 min, 179971 steps per 6I series): 98.77 % of the 6I
    steps a whole number of 64 us samples; every step within 0.29 ms of a 156-
    or 157-sample step (range 9.695-10.286 ms); standard deviation 0.030 ms.
    Master: 95.39 % whole, 39.686-40.300 ms, 0.037 ms.
  - pywatt, the same scheme over 1 h: steps within 0.34 ms of the device's.
- Host against device clock: over the soak the host clock gained 12.73 ppm on
  the device clock (22.9 ms in 30 min; pywatt 10.3 ppm over 1 h). The envelope
  absorbs it in the adjustments above; times from the device clock alone would
  drift about 46 ms per hour.
- Absolute precision: the host clock's quality (on the bench,
  systemd-timesyncd NTP) plus an unknown constant latency from the
  half-cycle's end to the frame's arrival (documented, neither measured nor
  corrected).
- Latency to the consumer (P2, host, receipt time - `t`, steady state): median
  31.0 ms, p99 <= 32.3 ms, range 30.0-37.9 ms, the same in both formats. That is
  consistent with the output held 2 frames for the alignment plus the
  next-sync confirmation of the newest frame (3 half-cycles). At the end of a
  run the held frames are flushed sooner. Through monitoring's service (P5):
  median 31.6-32.6 ms, flat over 30 min ("Measured through monitoring").

## Limitations

- One reader per port (exclusive open plus TIOCEXCL). Root or a privileged
  container bypasses TIOCEXCL, and two readers then lose or split the bytes
  (H16). One acquisition per monitoring node.
- The stream carries no module serial number, no status and no device time: a
  wrong serial number in the config cannot be detected by acquisition, only by
  `check --web` (H12).
- Master values: refreshed 1 half-cycle in 4 (25/s), of one half-cycle
  polarity only (polarity bias on asymmetric loads, docs/protocol.md).
- Delivery: a value leaves about 31 ms after its half-cycle (2 frames held for
  the alignment, plus the next-sync confirmation); with `-s N`, when its
  bucket closes (136-138 ms at `-s 10`, H8). monitor.py's stdout to a pipe is
  block-buffered ("Measured through monitoring").
- A power cut or a silent port keeps the run going (a new segment); a lost
  port ends it (exit 1, `port_lost`). Unplugging USB with the master powered
  can wedge the CP2102 (recovery: master off, replug, master on).

## Unverified assumptions

- The divisor 156 and the sampleCount band 153..159 outside the bench's mains
  (49.97-50.02 Hz seen).
- More than 3 extensions (M up to 9) on real hardware, and the master's second
  RJ port.
- Runs longer than 30 min with this driver (pywatt: 1 h); no 24 h soak.
- Accuracy against a reference meter: only the agreement between modules was
  checked (H7: monitor A within 0.59 % on I and 0.17 % on P across the 4
  modules); the full scale of the specification's 0.02 % FS term is unknown.
- Hosts other than the bench laptop, a Raspberry Pi included: the CPU figures
  above are an i7-1370P's.
