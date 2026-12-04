# MV2 USB stream protocol

The vendor publishes no protocol document. This one is reconstructed from three
sources, read-only: the vendor's C reader v19, a desk audit of it with its own
hardware runs, and pywatt (an earlier, unreviewed and unpublished port); none
of them is published here. Tags: [V] verified on hardware or in the vendor
code, [H] hypothesis.

## Link [V]

- 921600 baud, 8N1, no flow control, through a CP2102 USB-UART bridge
  (`10c4:ea60`, factory USB serial `0001`).
- Strictly device to host: the device streams all the time, also while the
  port is closed. The vendor tool never writes to the port, and neither does
  this driver. Opening the port does not reset the master.
- The host side buffers about 4.7 kB (4 kB tty + CP2102/URB): about 210 ms at
  4 blocks, 100 ms at 9. A reader stalled longer loses bytes.

## Frame [V]

M = number of blocks = 1 (master) + number of 6I modules, 1..9. Little-endian.

| Offset | Size | Field | Meaning |
|---|---|---|---|
| 0 | 4 | sync | `FE FD FC FB` |
| 4 | 2 | `len` | u16 = 22 + 48 M: the bytes after `len`, CRC excluded |
| 6 | 2 | `id` | u16 counter, +1 per frame, clean wrap 65535 -> 0 |
| 8 | 4 | `delta` | u32, meaning unknown; not used |
| 12 | 4 | `sampleCount` | u32, samples of the half-cycle at 15,625 Hz: 153..159 in steady state at 50 Hz |
| 16 | 12 | U1..U3 | 3 x f32 sum of squares |
| 28 + 48 m | 24 | I[6] of block m | 6 x f32 sum of squares |
| 52 + 48 m | 24 | P[6] of block m | 6 x f32 sum of instantaneous power |
| 6 + len | 1 | CRC | XOR of every byte from `len` to the end of the payload |

Frame size 29 + 48 M bytes: 77 (M = 1), 221 (M = 4), 461 (M = 9). At 100
frames/s: 7.7 to 46 kB/s, at most half of the link.

The stream carries no module serial number, no module count, no status and no
device time. The XOR checksum misses reordered bytes and accepts random
garbage 1 time in 256.

## Decoding [V]

- `Urms = sqrt(Usum / 156)`, `Irms = sqrt(Isum / 156)`, `P = Psum / 156` at 50 Hz.
- The divisor is fixed: the header `sampleCount` is NOT the count behind the
  sums. The same sums arrive with counts 0/0/24/147/156 at boot and 59/200/70
  around a power cut; only 156 gives sensible values, matches the web UI and
  gives the lowest frame-to-frame scatter.
- [H] At 60 Hz the divisor would differ (about 130): untested, so 60 Hz is refused.

## Blocks and channels [V]

- Block 0 is the master, block b >= 1 the 6I with web `DeviceID` b; the master
  numbers the modules it found at boot in serial number order, whatever the
  chain position. A module missing at boot gives a shorter frame and the later
  modules move up a block, with no placeholder. A module lost in mid-run keeps
  its block, all NaN.
- Tri master block 0: ch1-3 = I1-I3; ch4-6 read exactly 0.0 (I and P). The mono
  master (1 U + 5 I) is untested and refused.
- The web settings Inv (sensor direction) and phase (U1/U2/U3 per channel) are
  applied inside the device: the streamed P already includes them, with no
  marker in the stream.

## Freshness and lag [V]

- The master payload (U and block 0) is refreshed every 4th frame (25/s); the
  same sums repeat in between. 6I blocks are fresh in every frame.
- The master payload of frame j describes the half-cycle of the 6I blocks of
  frame j + 2: exact on every load edge measured, for every block and chain
  position, and across restarts.
- Polarity bias: 4 is even, so the master always reports the same half-cycle
  polarity; on asymmetric loads its P is biased (+0.45 % measured).

## Stream behaviour [V]

| Case | Signature | Driver handling |
|---|---|---|
| First frame after an open | bad CRC about 1 time in 3 | rejected, counted as `open_garbage`, no event |
| Master repeat | U + block 0 identical for 4 frames | not emitted |
| Boot | `id` from 0; sampleCount 0, 0, 24, 147 with full-size sums | `restart`, then 200 `settling` frames |
| Power cut | 1 frame with a short count (59, 116), then about 53 frames with count 200 and U about 0.5 V, then silence; `id` may continue | `sample_count`, `power_loss` until the restart; `port_silent` |
| Return of the mains | short frames (`len` 70, 118, ...) then 6I blocks NaN, twice about 2 s apart | `power_loss` until a refreshed payload with U1 >= 10 V, then `restart` and `settling` |
| Settling | decaying DC offset on every input for about 1.8 s | 200 frames suppressed |
| Rare short count | 1 frame with count 147 and normal sums (1 in 240k) | `sample_count` |
| 6I missing at boot | every frame one block short | the run refuses to start; in mid-run `module_count` |
| 6I lost in mid-run | its block all NaN, `len` unchanged | `invalid_sums` on that module |
| Two readers | bytes split between them | exclusive open (flock + TIOCEXCL) |
| USB replugged with the master powered | the CP2102 may stay stuck until master off, USB replug, master on | `PortLostError`, exit 1 |

## Comparison of the sources and deviations

| Topic | Vendor C v19 | pywatt | This driver |
|---|---|---|---|
| Divisor | header sampleCount | fixed 156 | fixed 156 |
| Channel count | autodetected from the first frame, before its CRC check | declared | declared; a mismatch refuses the start, then suppresses 6I values |
| Resync | loses an extra frame; a stray `FE` drops one | rescan from start + 1, next-sync check | same as pywatt |
| `id` | ignored | gaps and duplicates flagged | gaps, duplicates and backward jumps start a segment, with an event |
| Timestamps | CLOCK_REALTIME at processing; `delta` back-dating bug | device clock + envelope + segment anchor; master labelled +20 ms forward | same scheme; the half-cycle takes the master frame's time, the 6I values of frame k take frame k - 2's |
| Master repeats | written as fresh rows | flagged `MASTER_STALE` | never emitted |
| Invalid data | NaN and spikes written as valid | flags per frame; a NaN drops the whole frame | suppressed per value and counted by cause; flags only `PHYSICS`, `UNCONFIRMED` |
| Exclusive open | none | flock + TIOCEXCL | flock + TIOCEXCL |
| Port writes | none | none | none |
| Web UI | none | read-only poll | read-only check (`crit_err`, `v1/infos_status` only) |
