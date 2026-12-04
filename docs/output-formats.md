# Output formats

Two formats: `legacy` (one channel, the line shape of monitoring's PPK2 runs) and
`rich` (schema v1, NDJSON, every series and record self-describing). Lines end
with `\n` in the driver's own output; the pipeline returns them without a
terminator. The driver emits only what the hardware sends: voltage (V rms) per
phase, current (A rms) and active power (W) per channel. Apparent power, power
factor, non-active power, frequency and energy are consumer-side derivations
(see "Derived quantities"); they are never emitted.

## Timestamps

- Host clock only, never PPS/PTP (`"pps_ptp": false` in the run record).
- Live: each chunk is stamped with the host monotonic clock when the read
  returns. Within a segment a frame's time is the device clock (sum of
  sampleCount x 64 us) plus the 2 s sliding minimum of (stamp - device time),
  converted to epoch time by one realtime anchor taken at the segment start.
  Times never decrease within a segment and are immune to NTP steps there.
- Each anchor reads the realtime clock between two monotonic reads (the
  tightest of 5 attempts), so a preemption between the two clocks' reads
  cannot skew it.
- The `run` record's time is the run's start, from one anchor taken when the
  pipeline is built: its realtime, or, when the caller gives the monotonic
  stamp of the run's first read (monitoring builds the pipeline at its first
  chunk), the realtime of that stamp. The same anchor serves the first
  segment, so the run record and the first segment share one offset between
  the clocks.
- A segment whose first time would fall before the last time emitted (host
  clock stepped back between segments) is shifted forward to it; the summary
  counts these shifts (`timing.shifted_segments`, `timing.shifted_ns`).
- Replay: no host stamps; time = `--start` (default 0) + device clock.
- A time is the end of the half-cycle as seen by the host, plus an unknown
  constant USB latency. `t` is epoch seconds with 6 decimals, truncated to the
  microsecond.

## Half-cycles, `seq` and segments

- One frame per mains half-cycle (about 100/s at 50 Hz). `seq` counts the frames
  accepted since the run started, from 0.
- The master payload (U and the master channels) is refreshed every 4th frame;
  a repeat is never emitted, so master series have about 25 values/s and 6I
  series about 100/s.
- The master payload of frame j and the 6I values of frame j + 2 describe the
  same half-cycle. Both are emitted with frame j's `t` and `seq`: one half-cycle,
  one `t`, one `seq`. Output is held 2 frames for this.
- A segment is a run of frames with consecutive ids, no port silence and no
  device restart. `segment` counts from 0. A new segment starts on an id gap,
  a duplicate id, an id jumping back, a restart, or after the port was silent
  for the read timeout (0.1 s). The first frame of a segment cannot tell a fresh
  master payload from a repeat, so its master values are suppressed; the 6I
  values of the first two frames of a segment have no half-cycle in it and are
  suppressed too (cause `segment_start`). The last two half-cycles of a segment
  carry master values only.
- A master payload equal to the previous frame's, whatever the segment, is a
  repeat: never emitted, counted as `stale` (not `segment_start`).

## Ordering

- `t` never decreases from one line to the next (run and summary included),
  with one exception: with `-s N`, the first bucket's rows carry the bucket's
  start, which can precede the `run` record's `t` by less than 1/N s.
- The lines of one half-cycle are contiguous: its events first, then the
  voltages by phase, then the selected channels in configuration order, current
  before power.
- With `-s N`, the rows of a bucket come before the events raised in it.

Where an event sits: the events raised while frame k is processed (including
`frames_rejected` and `queue_overflow`, raised at the next accepted frame) go
with the half-cycle completed by frame k, i.e. frame k - 2's (its `t`, `seq` and
`segment`). When frame k completes no half-cycle (the first two frames of a
segment, e.g. after an id gap or at a restart), they go with the segment's
first half-cycle. `port_silent` is not tied to a frame: it follows the
half-cycles the silence completed, with the host time of the detection.

## Legacy

```
1791273445.216231 ; 182.7020
```

`<t> ; <current mA, 4 decimals>`: the RMS current of the single selected channel
in milliamperes, one line per value (or per `-s` bucket). Exactly one channel
(docs/configuration.md, "Selection"). No run, event or summary record enters the
stream: events and the end report go to the log (stderr). An MV2 legacy run
plots in tools made for the PPK2, but the value is an AC RMS current, not DC.

## Rich (schema v1)

Every line is one JSON object; `t` is always the first key, then `v` (schema
version, 1) and `record`. Within v1 changes are additive only (new keys, new
record or event kinds). Numbers: `t` has 6 decimals; `value` uses 7 significant
digits and always reads as a JSON float (`230.0`, `1e-05`); NaN and infinity are
never written. Every line is shorter than 64 KiB.

### `measurement`

```json
{"t":1791273445.216231,"v":1,"record":"measurement","series":"site-a/m1.ch2/current","device":"site-a","module":1,"kind":"6I","module_sn":"04001121","channel":2,"name":"monitor B (6I)","phase":1,"quantity":"current","unit":"A","value":0.182702,"n":1,"seq":4185,"segment":0,"flags":[]}
```

| Key | Type | Meaning |
|---|---|---|
| `series` | string | `<device>/m<id>.ch<index>/<quantity>`, or `<device>/m0.u<phase>/voltage` |
| `device` | string | device name from the config |
| `module` | int | module id (master 0) |
| `kind` | string | `master-tri` or `6I` |
| `module_sn` | string | module serial number from the config |
| `channel` | int or null | channel index; null for a voltage |
| `name` | string | channel name, or `U1`..`U3` for a voltage |
| `phase` | int | 1..3 |
| `quantity`, `unit` | string | `voltage` V, `current` A, `power` W |
| `value` | float | Urms, Irms or P (mean over the bucket with `-s`) |
| `n` | int | values averaged: 1 without `-s` |
| `seq`, `segment` | int | half-cycle and segment (first value's with `-s`) |
| `flags` | array of strings | sorted; empty, or `PHYSICS`, `UNCONFIRMED` (below) |

Key order is exactly the order above, after `t`, `v`, `record`.

### `run` (first line)

`driver` ("adecwatts"), `driver_version`, `format` ("rich"), `device`,
`device_sn`, `mains_hz`, `rows_per_s` (N or null), `timestamp`
(`{"method","clock":"host","pps_ptp":false}`), `modules` (`module`, `kind`,
`module_sn`, `block`), `channels` (the selected ones: `channel_id`, `module`,
`channel`, `name`, `phase`, `group`, `tags`) and `series` (`series`,
`quantity`, `unit`, `channel_id`, `phase`) in output order. A run that receives
no byte still writes its run and summary records.

### `event`

`{"t":..,"v":1,"record":"event","event":"<kind>","device":..,"segment":..,
<kind fields>,"detail":"<human text>"}`. One event per burst: a cause that lasts
several frames gives one event at its start.

| `event` | Fields | When |
|---|---|---|
| `frames_lost` | `missing`, `id_from`, `id_to` | id gap (`missing` = frames lost), duplicate id (0), id jumping back (0) |
| `frames_rejected` | `count`, `reasons` (`bad_len`, `crc`, `no_next_sync`, `truncated`), `bytes_skipped` | framer rejects before an accepted frame. Rejects before the first frame of the run (the first frame after an open often fails its CRC) are only counted (`open_garbage`) |
| `frames_invalid` | `cause` (`sample_count` or `pad_nonzero`), `id`, `sample_count` | a burst of frames suppressed for that cause |
| `power_loss` | `id`, `sample_count` | a power cut starts |
| `device_restart` | `id`, `settling_frames` | a restart (boot or return of the mains) |
| `module_count_mismatch` | `blocks`, `expected` | frames carry another block count than declared |
| `module_count_restored` | `blocks`, `expected` | back to the declared count |
| `module_invalid` | `module`, `module_sn` | a module's sums are NaN or negative |
| `module_restored` | `module`, `module_sn` | that module is valid again |
| `port_silent` | none | no byte for the read timeout; the next frame starts a new segment |
| `queue_overflow` | `chunks`, `bytes` | the reader's queue was full and chunks were dropped |

### `summary` (last line)

`device`, `end_reason` (`seconds`, `signal`, `eof`, `port_lost`, `error`: an
exception stopped the run, best effort),
`frames` (`accepted`, `unconfirmed`, `missing`, `duplicates`, `segments`,
`master_fresh`, `master_stale`: refreshed and repeated master payloads among the
frames whose master values are valid; `invalid` by cause), `bytes` (`in`, `framed`,
`skipped`, `pending`, `dropped`), `rejected` (by reason, plus `open_garbage`: the
rejects before the first accepted frame, all of them when no frame came),
`values` (`emitted`, `stale`, `suppressed` by cause, `flagged` by flag), `rows`
(measurement lines written), `events` (by kind), `queue`, `port_silences`,
`timing` (`device_s`, `shifted_segments`, `shifted_ns`).

Accounting invariants at the end of a run: `bytes.in = framed + skipped + pending`
(pending is 0 after the end); for the selected series, `values.emitted +
values.stale + sum(values.suppressed) = frames.accepted x number of series`.
Without `-s`, `rows = values.emitted`.

## Validity

A value is emitted only when valid; every invalid value is counted by cause.

| Cause | Scope | Rule |
|---|---|---|
| `restart` | frame | sampleCount 0 (boot), or the first refreshed master payload with U1 >= 10 V after a power loss |
| `settling` | frame | the 200 frames after a restart (decaying DC offsets on every input) |
| `power_loss` | frame | sampleCount above the band and U1 < 10 V, and every frame after it until the restart |
| `sample_count` | frame | sampleCount outside 153..159 |
| `pad_nonzero` | frame | tri master block 0 ch4-6 not exactly 0.0 (a corrupted or swapped block) |
| `module_count` | 6I values | the frame's block count differs from the config (master values kept) |
| `invalid_sums` | module | a NaN or infinite sum, or a negative sum of squares, in that module (master: U and block 0) |
| `segment_start` | value | see "Half-cycles" |

Priority when several apply: `restart`, `power_loss`, `settling`,
`sample_count`, `pad_nonzero`, then the module causes (`module_count` before
`invalid_sums`), then `segment_start`: a value counts under the first cause
that applies. A repeated master payload (`values.stale`) counts as stale only
when no frame or master-module cause applies to its frame; otherwise it counts
under that cause. A repeat outranks `segment_start` alone.

Kept with a flag:

- `PHYSICS`: abs(P) > U x I x 1.05 + 1e-6 W on that channel, with the U of the
  channel's phase from the half-cycle's master frame (frame k - 2 for a 6I
  value from frame k). Both the current and the power value carry it.
- `UNCONFIRMED`: the frame was released without the next sync (read timeout or
  end of stream): length and checksum passed, the confirmation did not happen.

## `-s N`

Epoch time grid: bucket k holds the values with `t` in [k/N, (k+1)/N) s and its
row has `t` = the bucket start (k/N s, rounded up to the ns, printed truncated
to the us). N is 1..100. Voltage and current use the quadratic mean, power the
arithmetic mean; `n` is the number of values averaged, `flags` the union. A
series without a value in a bucket has no row there. A segment break closes the
bucket, so a bucket never mixes segments (the rest of it gets a second row with
the same `t`). The rate is the mains half-cycle rate whatever N: a master series
gets at most 25 values/s, so at N > 25 some buckets have no master row. When
the run starts inside the first bucket, that bucket's rows carry a `t` earlier
than the `run` record's, by less than 1/N s ("Ordering"); every later bucket
starts after it.

## Derived quantities (consumer side)

With values of one channel and its phase voltage at the same `seq`:

| Quantity | Formula |
|---|---|
| S (VA) | Urms(phase) x Irms |
| PF | P / S |
| N (non-active, unsigned) | sqrt(max(S^2 - P^2, 0)) (not reactive power Q) |
| Frequency | 1 / (2 x mean half-cycle period); from `t` of a 6I series over 1-10 s |
| Energy | sum of P x half-cycle duration over 6I values; a master value stands for 4 half-cycles of one polarity |
