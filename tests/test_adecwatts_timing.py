"""Timestamps (docs/output-formats.md, "Timestamps").

Live: within a segment a frame's time is the device clock (sum of sampleCount x
64 us) plus the 2 s sliding minimum of (stamp - device time), turned into epoch
time by one realtime anchor per segment: monotonic, free of USB jitter, immune
to a realtime step inside a segment. A new segment (id gap, silence, restart)
re-anchors; one that would start before the last time emitted is shifted
forward to it, and counted. Replay: start + device clock.

The fake clock answers ``anchor()`` with (mono + offset, mono): a frame delivered
at its undelayed arrival A (the end of its half-cycle on the host) must get the
time A + offset of the anchor of its segment.
"""

import random

import pytest
from adecwatts.device.timing import Timing
from adecwatts.pipeline import Pipeline
from adecwatts_streams import (
    MONO0_NS,
    NS_PER_SAMPLE,
    REAL0_NS,
    START_NS,
    FakeClock,
    LiveRun,
    audit_reference,
    bench,
    expected_t,
    fixture,
    records,
    replay,
    selection,
    steady,
    summary_of,
    t_us,
)


def varied(n: int, **kw) -> list:
    """sampleCount 155..157 like the bench: a device clock that is not uniform."""
    frames = steady(n, **kw)
    rng = random.Random(n)
    for f in frames:
        f.sample_count = rng.choice((155, 156, 156, 157))
    return frames


def t_by_seq(lines) -> dict[int, str]:
    """seq -> the t text of its lines (one t per half-cycle)."""
    out: dict[int, str] = {}
    for line, rec in zip(lines, records(lines)):
        if rec["record"] == "measurement":
            t = line.split(",", 1)[0].removeprefix('{"t":')
            assert out.setdefault(rec["seq"], t) == t
    return out


def stamps_t(arrivals: dict[int, int], offset: int) -> dict[int, str]:
    return {k: expected_t(a + offset) for k, a in arrivals.items()}


def live(sel, frames, delays=None, *, clock=None):
    run = LiveRun(sel, clock=clock)
    arrivals = {}
    for k, f in enumerate(frames):
        run.frame(f, (delays or {}).get(k, 0))
        arrivals[k] = run.arrival
    return run, arrivals


def test_undelayed_frames_get_their_arrival_time(tmp_path):
    sel = selection(tmp_path, bench(1))
    run, arrivals = live(sel, varied(120))
    lines = run.finish()
    offset = run.clock.offset
    got = t_by_seq(lines)
    assert got == {k: v for k, v in stamps_t(arrivals, offset).items() if k in got}
    assert len(got) == 118  # 6I seqs 0..117; 118 and 119 are stale master half-cycles
    recs = records(lines)
    assert recs[0]["record"] == "run" and lines[0].startswith(f'{{"t":{expected_t(REAL0_NS)},')
    assert summary_of(recs)["timing"]["device_s"] == pytest.approx(
        sum(f.sample_count for f in varied(120)) * NS_PER_SAMPLE / 1e9, abs=1e-9
    )


def test_usb_jitter_is_removed(tmp_path):
    """Random delays of 0-20 ms; one frame in 25 arrives undelayed (well within the
    2 s window): every time is the undelayed arrival."""
    sel = selection(tmp_path, bench(1))
    rng = random.Random(3)
    delays = {k: 0 if k % 25 == 0 else rng.randrange(20_000_000) for k in range(400)}
    run, arrivals = live(sel, varied(400), delays)
    got = t_by_seq(run.finish())
    assert got == {k: v for k, v in stamps_t(arrivals, run.clock.offset).items() if k in got}


def test_frames_batched_in_one_chunk_take_the_envelope_time(tmp_path):
    """A chunk carrying several frames is stamped when the read returns: the
    earlier frames in it look late. Every 10th chunk holds one undelayed frame."""
    sel = selection(tmp_path, bench(1))
    frames = varied(300)
    run = LiveRun(sel)
    arrivals = {}
    k = 0
    n_chunk = 0
    while k < len(frames):
        size = 1 if n_chunk % 10 == 0 else 3
        batch = frames[k : k + size]
        for j, f in enumerate(batch):
            run.arrival += f.sample_count * NS_PER_SAMPLE
            arrivals[k + j] = run.arrival
        run.chunk(b"".join(f.bytes() for f in batch), run.arrival)
        k += size
        n_chunk += 1
    got = t_by_seq(run.finish())
    assert got == {k: v for k, v in stamps_t(arrivals, run.clock.offset).items() if k in got}


@pytest.mark.parametrize("seed", range(4))
def test_times_never_decrease_whatever_the_delays(tmp_path, seed):
    sel = selection(tmp_path, bench(1))
    rng = random.Random(seed)
    delays = {
        k: rng.choice((0, 1, 5, 30, 90)) * 1_000_000 + rng.randrange(1000) for k in range(500)
    }
    delays[250] = 400_000_000  # a stall, then a burst
    run, _ = live(sel, varied(500), delays)
    lines = run.finish()
    stamps = [line.split(",", 1)[0] for line in lines]
    values = [int(s.removeprefix('{"t":').replace(".", "")) for s in stamps]
    assert values == sorted(values)
    assert summary_of(records(lines))["frames"]["segments"] == 1


def test_a_realtime_step_inside_a_segment_changes_nothing(tmp_path):
    sel = selection(tmp_path, bench(1))
    frames = varied(200)
    run = LiveRun(sel)
    offset = run.clock.offset
    arrivals = {}
    for k, f in enumerate(frames):
        if k == 60:
            run.clock.offset += 3600 * 10**9  # NTP steps the clock forward
        if k == 130:
            run.clock.offset -= 7200 * 10**9  # and back
        run.frame(f)
        arrivals[k] = run.arrival
    got = t_by_seq(run.finish())
    assert got == {k: v for k, v in stamps_t(arrivals, offset).items() if k in got}
    timing = run.pipe.summary["timing"]
    assert (timing["shifted_segments"], timing["shifted_ns"]) == (0, 0)


def two_segments(sel, frames, split: int, how: str, step_ns: int):
    """Segment 0 = frames[:split] at the first offset; the clock steps by step_ns;
    segment 1 starts with frames[split] (id gap, port silence or restart)."""
    run = LiveRun(sel)
    off0 = run.clock.offset
    arrivals = {}
    for k, f in enumerate(frames):
        if k == split:
            run.clock.offset += step_ns
            if how == "gap":
                for g in frames[split:]:
                    g.frame_id += 7
            elif how == "silence":
                run.silence()
            elif how == "restart":
                f.sample_count = 0
        run.frame(f)
        arrivals[k] = run.arrival
    return run, arrivals, off0, off0 + step_ns


@pytest.mark.parametrize("how", ["gap", "silence", "restart"])
def test_a_new_segment_takes_a_new_anchor(tmp_path, how):
    sel = selection(tmp_path, bench(1))
    frames = varied(320)
    run, arrivals, off0, off1 = two_segments(sel, frames, 60, how, 5 * 10**9)
    got = t_by_seq(run.finish())
    expected = {k: expected_t(a + (off0 if k < 60 else off1)) for k, a in arrivals.items()}
    assert got == {k: expected[k] for k in got}
    assert max(got) > 300 and min(k for k in got if k >= 60) < 300  # both segments emit
    summary = run.pipe.summary
    assert summary["frames"]["segments"] == 2
    assert (summary["timing"]["shifted_segments"], summary["timing"]["shifted_ns"]) == (0, 0)


def test_a_segment_after_a_backward_step_is_shifted_to_the_last_time(tmp_path):
    """The clock steps back 10 s between segments: segment 1 would start before
    the last time emitted (frame 59, a fresh master half-cycle): it is shifted
    forward to it, as a whole, and the shift is counted."""
    sel = selection(tmp_path, bench(1))
    frames = varied(140, phase=1)  # master fresh at 3, 7, ..., 59
    run, arrivals, off0, off1 = two_segments(sel, frames, 60, "gap", -10 * 10**9)
    lines = run.finish()
    floor = arrivals[59] + off0
    shift = floor - (arrivals[60] + off1)
    assert shift > 9 * 10**9
    got = t_by_seq(lines)
    assert got[59] == expected_t(floor)
    expected = {k: expected_t(a + (off0 if k < 60 else off1 + shift)) for k, a in arrivals.items()}
    assert got == {k: expected[k] for k in got}
    assert got[60] == got[59]
    timing = run.pipe.summary["timing"]
    assert (timing["shifted_segments"], timing["shifted_ns"]) == (1, shift)
    texts = [int(line.split(",", 1)[0].removeprefix('{"t":').replace(".", "")) for line in lines]
    assert texts == sorted(texts)


def test_each_backward_step_is_counted(tmp_path):
    sel = selection(tmp_path, bench(1))
    frames = varied(200, phase=1)
    run = LiveRun(sel)
    for k, f in enumerate(frames):
        if k in (60, 120):
            run.clock.offset -= 20 * 10**9
            for g in frames[k:]:
                g.frame_id += 3
        run.frame(f)
    lines = run.finish()
    assert run.pipe.summary["timing"]["shifted_segments"] == 2
    texts = [int(line.split(",", 1)[0].removeprefix('{"t":').replace(".", "")) for line in lines]
    assert texts == sorted(texts)


# --------------------------------------------------------------------------- replay


def cumulative(counts: list[int]) -> list[int]:
    out, total = [], 0
    for c in counts:
        total += c * NS_PER_SAMPLE
        out.append(total)
    return out


@pytest.mark.parametrize("start_ns", [START_NS, 1_791_273_445_123_456_789, 0])
def test_replay_time_is_start_plus_device_clock(tmp_path, start_ns):
    """t2.1: frame k ends at start + 64 us x (sampleCount 0 + ... + sampleCount k);
    sampleCounts from the audit decoder."""
    counts = audit_reference()["t2.1_head40.bin"]["sample_counts"]
    sel = selection(tmp_path, bench(1, indices=(1, 2)))
    lines, pipe = replay(sel, fixture("t2.1_head40.bin"), start_ns=start_ns)
    ends = cumulative(counts)
    got = t_by_seq(lines)
    assert got == {k: expected_t(start_ns + ends[k]) for k in got}
    assert len(got) >= 38
    # 6I half-cycles 0..37; 38 is a stale master half-cycle; 39 a fresh one (audit
    # master_changes end at 39), master only
    assert sorted(got) == list(range(38)) + [39]
    assert lines[0].startswith(f'{{"t":{expected_t(start_ns)},"v":1,"record":"run"')
    summary = summary_of(records(lines))
    assert summary["timing"]["device_s"] == pytest.approx(ends[-1] / 1e9, abs=1e-9)
    assert t_us(lines[-1]) >= max(t_us(line) for line in lines[:-1])


def test_replay_does_not_depend_on_the_host_clock(tmp_path):
    sel = selection(tmp_path, bench(1))
    data = b"".join(f.bytes() for f in varied(100))
    out = []
    for offset in (0, 10**15, -(10**12)):
        clock = FakeClock(REAL0_NS + offset)
        pipe = Pipeline(sel, None, clock=clock, replay_start_ns=START_NS)
        out.append(pipe.feed(data) + pipe.finish("eof"))
    assert out[0] == out[1] == out[2]


# --------------------------------------------------------------------------- run dating
# docs/output-formats.md ("Timestamps"), ADR 0021 s5. A live Pipeline reads clock.anchor()
# exactly once when built, (rt, mono). That reading dates the run: the `run`
# record's t is start_mono_ns + (rt - mono) when start_mono_ns is given and
# <= mono, rt otherwise. It also anchors the first segment (Timing(first_anchor=)),
# with or without start_mono_ns: the first segment's frames read no clock, each
# later segment reads it once, finish once (the summary's time). A replay never
# reads the clock.


class DatedRun(LiveRun):
    """A LiveRun whose pipeline is built when the clock reads ``build_mono``, with
    the given Pipeline keywords (``start_mono_ns``)."""

    def __init__(
        self,
        sel,
        clock: FakeClock,
        *,
        build_mono: int = MONO0_NS,
        first_arrival_ns: int = MONO0_NS + 1_000_000_000,
        **pipeline_kw,
    ) -> None:
        clock.mono = build_mono
        self.clock = clock
        self.pipe = Pipeline(sel, clock=clock, **pipeline_kw)
        self.arrival = first_arrival_ns
        self.lines = []


def selection_of(tmp_path, fmt: str):
    if fmt == "legacy":
        return selection(tmp_path, bench(1), "legacy", ["m1.ch1"])
    return selection(tmp_path, bench(1))


def legacy_t(lines: list[str]) -> list[str]:
    return [line.split(" ; ")[0] for line in lines]


def run_line_t(lines: list[str]) -> str:
    assert lines[0].startswith('{"t":') and '"record":"run"' in lines[0], lines[0][:80]
    return lines[0].split(",", 1)[0].removeprefix('{"t":')


@pytest.mark.parametrize("fmt", ["rich", "legacy"])
def test_the_first_segment_reads_no_clock(tmp_path, fmt):
    sel = selection_of(tmp_path, fmt)
    clock = FakeClock()
    run = DatedRun(sel, clock)
    assert clock.anchors == [(REAL0_NS, MONO0_NS)]  # read once, when built
    run.frames(varied(120))
    assert clock.anchors == [(REAL0_NS, MONO0_NS)]  # none for the first segment
    run.finish()
    if fmt == "rich":
        assert len(clock.anchors) == 2  # the summary's time


def test_each_later_segment_and_the_end_read_the_clock_once(tmp_path):
    """Segments 1 (id gap), 2 (after a port silence) and 3 (restart): one reading
    each; none for the frames inside a segment nor for the port_silent event. (The
    framer releases a frame when the next sync arrives: frame 80 is processed with
    frame 81's chunk; the silence flushes frame 159.)"""
    sel = selection(tmp_path, bench(1))
    clock = FakeClock()
    run = DatedRun(sel, clock)
    counts = [len(clock.anchors)]
    frames = varied(400)
    for g in frames[80:]:
        g.frame_id += 7
    frames[240].sample_count = 0

    def feed(part) -> None:
        run.frames(part)
        counts.append(len(clock.anchors))

    feed(frames[:80])  # segment 0
    feed(frames[80:160])  # segment 1
    run.silence()
    counts.append(len(clock.anchors))
    feed(frames[160:240])  # segment 2
    feed(frames[240:])  # segment 3 (restart)
    run.finish()
    counts.append(len(clock.anchors))
    assert counts == [1, 1, 2, 2, 3, 4, 5]
    assert run.pipe.summary["frames"]["segments"] == 4
    assert run.pipe.summary["port_silences"] == 1


@pytest.mark.parametrize("fmt", ["rich", "legacy"])
def test_a_step_back_before_the_first_frame_neither_moves_nor_shifts_it(tmp_path, fmt):
    """NTP steps the clock back 5 s between the build and the first frame: the first
    segment keeps the build's offset (each frame at its arrival + that offset), so it
    never falls before the run record and is not counted as shifted."""
    sel = selection_of(tmp_path, fmt)
    clock = FakeClock()
    off0 = clock.offset
    run = DatedRun(sel, clock)
    clock.offset -= 5 * 10**9
    arrivals = {k: run.frame(f) for k, f in enumerate(varied(120))}
    lines = run.finish()
    timing = run.pipe.summary["timing"]
    assert (timing["shifted_segments"], timing["shifted_ns"]) == (0, 0)
    if fmt == "rich":
        got = t_by_seq(lines)
        assert sorted(got) == list(range(118))
        assert got == {k: expected_t(arrivals[k] + off0) for k in got}
        assert run_line_t(lines) == expected_t(REAL0_NS)
    else:
        assert legacy_t(lines) == [expected_t(arrivals[k] + off0) for k in range(118)]


def test_a_step_before_the_first_frame_is_taken_by_the_next_segment(tmp_path):
    """The clock steps forward 5 s between the build and the first frame: segment 0
    keeps the build's offset, segment 1 (an id gap) reads the stepped clock."""
    sel = selection(tmp_path, bench(1))
    clock = FakeClock()
    off0 = clock.offset
    run = DatedRun(sel, clock)
    clock.offset += 5 * 10**9
    frames = varied(240)
    for g in frames[120:]:
        g.frame_id += 7
    arrivals = {k: run.frame(f) for k, f in enumerate(frames)}
    lines = run.finish()
    got = t_by_seq(lines)
    off1 = off0 + 5 * 10**9
    expected = {k: expected_t(a + (off0 if k < 120 else off1)) for k, a in arrivals.items()}
    assert got == {k: expected[k] for k in got}
    assert min(got) == 0 and min(k for k in got if k >= 120) < 200 and max(got) > 200
    summary = run.pipe.summary
    assert summary["frames"]["segments"] == 2
    assert (summary["timing"]["shifted_segments"], summary["timing"]["shifted_ns"]) == (0, 0)
    assert len(clock.anchors) == 3  # built, segment 1, finish


AT_BUILD = MONO0_NS + 2_000_000_000  # the monotonic time of the reading made at build


@pytest.mark.parametrize(
    ("real_ns", "start_mono_ns", "run_t_ns"),
    [
        (REAL0_NS, AT_BUILD - 123_456_789, REAL0_NS - 123_456_789),
        (REAL0_NS, AT_BUILD - 1, REAL0_NS - 1),  # a whole second - 1 ns: the previous us
        (REAL0_NS, AT_BUILD, REAL0_NS),
        (REAL0_NS + 999, AT_BUILD + 1, REAL0_NS + 999),  # rt + 1 ns would be the next us
        (REAL0_NS, AT_BUILD + 1_000_000_000, REAL0_NS),
        (REAL0_NS, None, REAL0_NS),
    ],
    ids=["earlier", "1ns-earlier", "same", "1ns-later", "1s-later", "none"],
)
def test_the_run_is_dated_by_the_reading_made_at_build(tmp_path, real_ns, start_mono_ns, run_t_ns):
    """start_mono_ns <= mono: start_mono_ns + (rt - mono), i.e. earlier than rt by
    exactly mono - start_mono_ns; later than mono, or None: rt."""
    sel = selection(tmp_path, bench(1))
    clock = FakeClock(real_ns, AT_BUILD)
    kw = {} if start_mono_ns is None else {"start_mono_ns": start_mono_ns}
    pipe = Pipeline(sel, clock=clock, **kw)
    assert clock.anchors == [(real_ns, AT_BUILD)]
    lines = pipe.finish("eof")
    assert run_line_t(lines) == expected_t(run_t_ns)


@pytest.mark.parametrize(
    "latency_ns", [0, 40_000_000, 3_000_000_000], ids=["no-latency", "40ms", "3s"]
)
def test_dated_from_its_first_chunk_the_first_segment_is_not_shifted(tmp_path, latency_ns):
    """monitoring's adapter builds the pipeline at its first chunk, after the queue's
    latency, with start_mono_ns = that chunk's stamp. Undelayed frames: the run's t
    is that stamp in epoch time (the build reading's realtime minus the latency),
    the first frame's t equals it, every frame keeps arrival + offset, nothing is
    shifted and t never decreases."""
    sel = selection(tmp_path, bench(1))
    frames = varied(200)
    before_first = MONO0_NS + 1_000_000_000
    first_stamp = before_first + frames[0].sample_count * NS_PER_SAMPLE
    clock = FakeClock()
    off = clock.offset
    build = first_stamp + latency_ns
    run = DatedRun(
        sel, clock, build_mono=build, first_arrival_ns=before_first, start_mono_ns=first_stamp
    )
    assert clock.anchors == [(build + off, build)]
    arrivals = {k: run.frame(f) for k, f in enumerate(frames)}
    assert arrivals[0] == first_stamp
    assert len(clock.anchors) == 1
    lines = run.finish()
    run_t = first_stamp + off
    assert run_t == clock.anchors[0][0] - latency_ns
    assert run_line_t(lines) == expected_t(run_t)
    got = t_by_seq(lines)
    assert got[0] == expected_t(run_t)
    assert got == {k: expected_t(arrivals[k] + off) for k in got}
    stamps = [t_us(line) for line in lines]
    assert stamps == sorted(stamps)
    timing = summary_of(records(lines))["timing"]
    assert (timing["shifted_segments"], timing["shifted_ns"]) == (0, 0)


@pytest.mark.parametrize("start_mono_ns", [None, 0, MONO0_NS, 10**18])
@pytest.mark.parametrize("replay_start_ns", [START_NS, 0])
def test_a_replay_never_reads_the_clock(tmp_path, replay_start_ns, start_mono_ns):
    """Whatever start_mono_ns, a replay (replay_start_ns given, 0 included) reads no
    clock and writes what it always wrote."""
    sel = selection(tmp_path, bench(1, indices=(1, 2)))
    data = fixture("t2.1_head40.bin")
    reference, _ = replay(sel, data, start_ns=replay_start_ns)
    clock = FakeClock()
    kw = {} if start_mono_ns is None else {"start_mono_ns": start_mono_ns}
    pipe = Pipeline(sel, clock=clock, replay_start_ns=replay_start_ns, **kw)
    lines: list[str] = []
    for n in range(0, len(data), 4096):
        lines += pipe.feed(data[n : n + 4096])
    lines += pipe.finish("eof")
    assert clock.anchors == []
    assert lines == reference


def test_timing_anchors_its_first_segment_with_the_given_reading():
    """Timing(first_anchor=(rt, mono)): the first segment is converted by that pair
    (an undelayed first frame stamped S gets rt + S - mono) without reading the
    clock; the next segment reads it once."""
    clock = FakeClock()
    clock.offset += 7 * 10**9  # a reading now would give another offset
    timing = Timing(clock=clock, first_anchor=(REAL0_NS, MONO0_NS))
    step = 156 * NS_PER_SAMPLE
    s0 = MONO0_NS + 1_000_000_000
    t0 = timing.stamp(156, s0, True, None)
    assert t0 == REAL0_NS + s0 - MONO0_NS
    t1 = timing.stamp(156, s0 + step, False, t0)
    assert t1 == t0 + step
    assert clock.anchors == []
    s2 = s0 + 1_000_000_000
    clock.mono = s2
    t2 = timing.stamp(156, s2, True, t1)
    assert clock.anchors == [(s2 + clock.offset, s2)]
    assert t2 == s2 + clock.offset


def test_timing_dates_a_stamp_before_its_first_frame_by_the_given_reading():
    """realtime_of() before any frame: the given pair converts the stamp (rt + t - mono)
    without reading the clock, and it is not used up: the first segment still takes it
    (the Pipeline gives no such stamp before its first frame today)."""
    clock = FakeClock()
    clock.offset += 7 * 10**9  # a reading now would give another offset
    timing = Timing(clock=clock, first_anchor=(REAL0_NS, MONO0_NS))
    assert timing.realtime_of(MONO0_NS + 500_000_000, None) == REAL0_NS + 500_000_000
    assert timing.realtime_of(MONO0_NS + 500_000_000, REAL0_NS + 600_000_000) == (
        REAL0_NS + 600_000_000
    )
    assert clock.anchors == []
    s0 = MONO0_NS + 1_000_000_000
    assert timing.stamp(156, s0, True, None) == REAL0_NS + 1_000_000_000
    assert clock.anchors == []


def test_timing_without_a_first_anchor_reads_the_clock_for_its_first_segment():
    clock = FakeClock()
    s0 = MONO0_NS + 1_000_000_000
    clock.mono = s0
    timing = Timing(clock=clock, replay_start_ns=0, first_anchor=None)
    assert timing.stamp(156, s0, True, None) == s0 + clock.offset
    assert clock.anchors == [(s0 + clock.offset, s0)]
