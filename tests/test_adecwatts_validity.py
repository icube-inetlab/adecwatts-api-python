"""Validity per value: each cause suppresses exactly its values and is counted.

docs/output-formats.md, "Validity": restart, settling (200 frames), power_loss
(until the restart), sample_count (outside 153..159), pad_nonzero (frame scope);
module_count (6I values), invalid_sums (per module, master = U + block 0);
segment_start (value). Priority: restart, power_loss, settling, sample_count,
pad_nonzero, then the module causes, then segment_start. PHYSICS and UNCONFIRMED keep the value and
flag it. Values: a 6I value of frame k is emitted at frame k - 2's ``seq``, a
master value at its own frame's, only when fresh (docs/output-formats.md,
"Half-cycles").

The streams are synthetic (adecwatts_streams: exact values, master refreshed at
k % 4 == 0) fed in replay, plus the captures for the real signatures.
"""

import math

import pytest
from adecwatts_streams import (
    MASTER_SN,
    NS_PER_SAMPLE,
    SIX_I_SNS,
    START_NS,
    LiveRun,
    assert_event,
    assert_sits_with,
    audit_reference,
    bench,
    channel,
    device,
    events,
    expected_t,
    fixture,
    group_of,
    master,
    master_power,
    measurements,
    records,
    replay,
    selection,
    six_i,
    six_power,
    steady,
    stream,
    summary_of,
    suppressed,
    values,
)

U1 = "bench/m0.u1/voltage"
M0_I, M0_P = "bench/m0.ch1/current", "bench/m0.ch1/power"
M1_I, M1_P = "bench/m1.ch1/current", "bench/m1.ch1/power"
M2_I = "bench/m2.ch1/current"
MASTER_SERIES = (U1, M0_I, M0_P)
SIX_SERIES = (M1_I, M1_P)


def run(tmp_path, frames, devices=None, fmt="rich", ids=None):
    sel = selection(tmp_path, devices or bench(1), fmt, ids)
    lines, pipe = replay(sel, stream(frames))
    return (records(lines) if fmt == "rich" else lines), pipe


def frame_t(frames, k: int) -> str:
    """Replay time of frame k (every frame accepted): start + device clock at the
    end of its half-cycle."""
    return expected_t(START_NS + NS_PER_SAMPLE * sum(f.sample_count for f in frames[: k + 1]))


def assert_with_half_cycle(recs, e: dict, frames, j: int, segment: int = 0) -> None:
    """docs/output-formats.md, "Where an event sits": an event raised by frame k goes
    with the half-cycle frame k completes, frame k - 2's (j = k - 2: its t, seq and
    segment); when frame k completes none (the first two frames of a segment, e.g.
    at a restart), with the segment's first half-cycle (j = that frame)."""
    assert_sits_with(recs, e, frame_t(frames, j), j, segment)


def capture_t(name: str, j: int) -> str:
    """Replay time of frame j of a capture (sampleCounts from the audit decoder)."""
    counts = audit_reference()[name]["sample_counts"]
    return expected_t(START_NS + NS_PER_SAMPLE * sum(counts[: j + 1]))


def master_seqs(n: int, *, excluded=(), first: int = 4) -> set[int]:
    return {k for k in range(first, n) if k % 4 == 0} - set(excluded)


def six_seqs(n: int, *, excluded_frames=()) -> set[int]:
    return {k - 2 for k in range(2, n) if k not in set(excluded_frames)}


# --------------------------------------------------------------------------- baseline


def test_a_clean_stream(tmp_path):
    frames = steady(40)
    recs, pipe = run(tmp_path, frames)
    for s in MASTER_SERIES:
        assert set(values(recs, s)) == master_seqs(40)
    for s in SIX_SERIES:
        assert set(values(recs, s)) == six_seqs(40)
    assert values(recs, M0_P) == {j: master_power(j // 4) for j in master_seqs(40)}
    assert values(recs, M1_P) == {s: six_power(s + 2, 1) for s in six_seqs(40)}
    assert set(values(recs, U1).values()) == {230.0}
    assert set(values(recs, M0_I).values()) == set(values(recs, M1_I).values()) == {2.0}
    summary = summary_of(recs)
    assert summary["frames"]["accepted"] == 40
    v = summary["values"]
    assert v["emitted"] == 9 * 3 + 38 * 2 == summary["rows"]
    assert v["emitted"] + v["stale"] + sum(v["suppressed"].values()) == 40 * 5
    assert suppressed(summary) == {"segment_start": v["suppressed"]["segment_start"]}
    assert v["stale"] + v["suppressed"]["segment_start"] == 31 * 3 + 2 * 2
    # frame 0 opens the segment (3 master values, segment_start), frames 0-1 have no
    # 6I half-cycle (2 x 2); the 30 repeats (1-3, 5-7, ..., 37-39) are stale
    assert (v["stale"], v["suppressed"]["segment_start"]) == (30 * 3, 3 + 2 * 2)
    # among the valid frames: 9 refreshed payloads (4..36), 30 repeats; frame 0 can
    # tell neither
    assert (summary["frames"]["master_fresh"], summary["frames"]["master_stale"]) == (9, 30)
    assert events(recs) == []
    assert summary["frames"]["invalid"] in ({}, {k: 0 for k in summary["frames"]["invalid"]})


def test_a_segment_that_starts_on_a_repeat_counts_it_stale(tmp_path):
    """docs/output-formats.md, "Half-cycles": a master payload equal to the previous
    frame's, whatever the segment, is a repeat: never emitted, counted stale, not
    segment_start. Frame 21 opens segment 1 (an id gap) with group 5's payload,
    which frame 20 already carried."""
    frames = steady(40)
    for f in frames[21:]:
        f.frame_id += 5
    recs, _ = run(tmp_path, frames)
    for s in MASTER_SERIES:
        assert set(values(recs, s)) == {4, 8, 12, 16, 20, 24, 28, 32, 36}
    # segment 0 = frames 0..20 (6I of 2..20), segment 1 = 21..39 (6I of 23..39)
    assert set(values(recs, M1_P)) == set(range(0, 19)) | set(range(21, 38))
    # seq 20, the fresh last half-cycle of segment 0: master values only
    assert [r["series"] for r in measurements(recs) if r["seq"] == 20] == list(MASTER_SERIES)
    summary = summary_of(recs)
    v = summary["values"]
    # master (3 series): emitted at 9 frames, stale at 30 (frame 21 included),
    # segment_start at frame 0 only; 6I (2 series): 36 emitted, frames 0, 1, 21, 22
    # have no half-cycle in their segment
    assert (v["emitted"], v["stale"]) == (9 * 3 + 36 * 2, 30 * 3)
    assert suppressed(summary) == {"segment_start": 1 * 3 + 4 * 2}
    assert (summary["frames"]["master_fresh"], summary["frames"]["master_stale"]) == (9, 30)
    assert summary["frames"]["segments"] == 2


# --------------------------------------------------------------------------- sample_count


def test_sample_count_outside_the_band(tmp_path):
    frames = steady(40)
    for k, sc in {12: 153, 16: 159, 20: 152, 24: 160, 30: 150, 31: 150, 32: 150}.items():
        frames[k].sample_count = sc
    bad = (20, 24, 30, 31, 32)
    recs, pipe = run(tmp_path, frames)
    for s in MASTER_SERIES:
        assert set(values(recs, s)) == master_seqs(40, excluded=(20, 24, 32))
    for s in SIX_SERIES:
        assert set(values(recs, s)) == six_seqs(40, excluded_frames=bad)
    found = events(recs, "frames_invalid")
    assert len(found) == 3 == len(events(recs))
    for e, (k, sc) in zip(found, [(20, 152), (24, 160), (30, 150)]):
        assert_event(e, "frames_invalid", cause="sample_count", id=100 + k, sample_count=sc)
        assert_with_half_cycle(recs, e, frames, k - 2)
    summary = summary_of(recs)
    assert summary["frames"]["invalid"] == {"sample_count": 5}
    assert summary["events"] == {"frames_invalid": 3}
    # master_fresh / master_stale count among the frames whose master values are
    # valid: 35 (frame 0 neither); refreshed 4, 8, 12, 16, 28, 36 (20, 24, 32 invalid)
    assert (summary["frames"]["master_fresh"], summary["frames"]["master_stale"]) == (6, 28)
    _, pipe = run(tmp_path, frames, fmt="legacy", ids=["m1.ch1"])
    assert suppressed(pipe.summary) == {"segment_start": 2, "sample_count": 5}


# --------------------------------------------------------------------------- power loss, restart


def power_cut(n: int = 260, *, cut: int = 20, back: int = 40) -> list:
    """Frames cut..back-1: sampleCount 200 with U1 0.5 V (a few in the band:
    still lost); frame back: a refreshed payload with U1 230 V (the restart)."""
    frames = steady(n)
    for k in range(cut, back):
        frames[k].sample_count = 156 if 30 <= k < 34 else 200
        frames[k].set_u(1, 0.5)
    return frames


def test_power_loss_lasts_until_the_restart_then_settling(tmp_path):
    frames = power_cut()
    recs, pipe = run(tmp_path, frames)
    for s in MASTER_SERIES:
        assert set(values(recs, s)) == {4, 8, 12, 16, 244, 248, 252, 256}
    for s in SIX_SERIES:
        assert set(values(recs, s)) == set(range(0, 18)) | set(range(239, 258))
    assert {r["segment"] for r in measurements(recs) if r["seq"] < 20} == {0}
    assert {r["segment"] for r in measurements(recs) if r["seq"] > 200} == {1}
    (loss,) = events(recs, "power_loss")
    assert_event(loss, "power_loss", id=120, sample_count=200, segment=0)
    assert_with_half_cycle(recs, loss, frames, 18)
    (restart,) = events(recs, "device_restart")
    assert_event(restart, "device_restart", id=140, settling_frames=200)
    # a restart starts a segment: frame 40 completes no half-cycle, its own is the first
    assert_with_half_cycle(recs, restart, frames, 40, segment=1)
    assert events(recs, "frames_invalid") == []  # sampleCount 200 is the power loss's
    summary = summary_of(recs)
    assert summary["frames"]["invalid"] == {"power_loss": 20, "restart": 1, "settling": 200}
    assert summary["frames"]["segments"] == 2
    # docs/output-formats.md, "Validity": a value counts under the first cause that
    # applies, segment_start last. Frames 40 (restart) and 41 (settling) open segment
    # 1, so they never count segment_start: only frame 0's 3 master values and the 6I
    # values of frames 0-1 (2 x 2) do. Frame 40's payload is a fresh one (U1 back to
    # 230 V): its 5 values all count restart.
    sup = suppressed(summary)
    assert (sup.get("segment_start"), sup.get("restart")) == (3 + 2 * 2, 3 + 2)
    # every value of the 20 cut frames and the 200 settling frames counts its frame
    # cause, the master repeats among them included: "every invalid value is counted
    # by cause", a repeat outranks segment_start only. stale = the 30 repeats of
    # frames 1-19 and 241-259 (4 refreshes in each), x 3 master series
    assert sup == {"segment_start": 7, "restart": 5, "power_loss": 20 * 5, "settling": 200 * 5}
    v = summary["values"]
    assert (v["emitted"], v["stale"]) == (8 * 3 + 37 * 2, 30 * 3)
    _, pipe = run(tmp_path, frames, fmt="legacy", ids=["m1.ch1"])
    s = suppressed(pipe.summary)
    # 260 frames, 37 emitted: 18 before the cut (frames 2..19), 19 after settling
    assert pipe.summary["values"]["emitted"] == 37
    assert s["power_loss"] == 20
    # frames 0-1 segment_start, 40 restart, 41..240 settling: the first two frames of
    # segment 1 count under their frame cause, not segment_start
    assert s.get("restart", 0) + s.get("settling", 0) + s["segment_start"] == 2 + 1 + 200
    assert s.get("settling", 0) >= 199 and sum(s.values()) == 260 - 37
    assert s == {"segment_start": 2, "power_loss": 20, "restart": 1, "settling": 200}
    # a master channel: segment_start for frame 0 only, frame 40's value is restart's
    _, pipe = run(tmp_path, frames, fmt="legacy", ids=["m0.ch1"])
    s = suppressed(pipe.summary)
    assert (s.get("segment_start"), s.get("restart")) == (1, 1)
    # frames 21-23, 25-27, ... repeat their predecessor inside the cut and the
    # settling: they count power_loss and settling like the refreshed ones, not stale
    assert s == {"segment_start": 1, "power_loss": 20, "restart": 1, "settling": 200}
    assert (pipe.summary["values"]["emitted"], pipe.summary["values"]["stale"]) == (8, 30)


def test_the_bench_power_cut(tmp_path):
    """bench_cut_34855: 10 normal frames, sampleCount 116 (frame 10), then 23 frames
    with sampleCount 200 and U1 about 0.57 V (docs/protocol.md, "Power cut")."""
    sel = selection(tmp_path, bench(1, indices=(1, 2)))
    lines, pipe = replay(sel, fixture("bench_cut_34855.bin"))
    recs = records(lines)
    # audit master_changes: 2, 6, 10, 14, ...; frames 10+ are invalid
    for s in ("bench/m0.u1/voltage", "bench/m0.ch1/current", "bench/m0.ch2/power"):
        assert set(values(recs, s)) == {2, 6}
    for s in ("bench/m1.ch1/current", "bench/m1.ch2/power"):
        assert set(values(recs, s)) == set(range(0, 8))  # 6I frames 2..9
    assert all(v > 220 for v in values(recs, "bench/m0.u1/voltage").values())
    invalid, loss = events(recs)
    assert_event(invalid, "frames_invalid", cause="sample_count", id=34865, sample_count=116)
    assert_event(loss, "power_loss", id=34866, sample_count=200)
    name = "bench_cut_34855.bin"
    assert_sits_with(recs, invalid, capture_t(name, 8), 8, 0)  # raised by frame 10
    assert_sits_with(recs, loss, capture_t(name, 9), 9, 0)  # raised by frame 11
    summary = summary_of(recs)
    assert summary["frames"]["invalid"] == {"sample_count": 1, "power_loss": 23}
    assert summary["frames"]["accepted"] == 34
    # audit master_changes 2, 6, 10, ...: among the valid frames 0-9, 2 and 6 are
    # refreshed, 1, 3-5, 7-9 repeated (the refreshes in the cut are invalid frames)
    assert (summary["frames"]["master_fresh"], summary["frames"]["master_stale"]) == (2, 7)
    _, legacy = replay(
        selection(tmp_path, bench(1, indices=(1, 2)), "legacy", ["m1.ch2"]),
        fixture("bench_cut_34855.bin"),
    )
    assert suppressed(legacy.summary) == {"segment_start": 2, "sample_count": 1, "power_loss": 23}


@pytest.mark.parametrize(("u1", "cause"), [(10.0, "sample_count"), (9.9, "power_loss")])
def test_the_power_loss_threshold_is_10_volts(tmp_path, u1, cause):
    """Only frame 20 counts 200 and only its group (20..23) has the low U1; frame
    24 is the first refreshed payload with U1 >= 10 V after the loss: the restart."""
    frames = steady(260)
    for f in group_of(frames, 20):
        f.set_u(1, u1)
    frames[20].sample_count = 200
    recs, _ = run(tmp_path, frames)
    if cause == "power_loss":
        (loss,) = events(recs, "power_loss")
        assert_event(loss, "power_loss", id=120, sample_count=200)
        assert_with_half_cycle(recs, loss, frames, 18)
        assert events(recs, "frames_invalid") == []
        (restart,) = events(recs, "device_restart")
        assert_event(restart, "device_restart", id=124, settling_frames=200)
        assert_with_half_cycle(recs, restart, frames, 24, segment=1)
        assert summary_of(recs)["frames"]["invalid"] == {
            "power_loss": 4,
            "restart": 1,
            "settling": 200,
        }
    else:
        assert events(recs, "power_loss") == []
        (e,) = events(recs, "frames_invalid")
        assert_event(e, "frames_invalid", cause="sample_count", id=120, sample_count=200)
        assert_with_half_cycle(recs, e, frames, 18)
        assert summary_of(recs)["frames"]["invalid"] == {"sample_count": 1}


@pytest.mark.parametrize(("u_back", "restart_frame"), [(10.0, 24), (9.9, 28)])
def test_the_mains_return_at_10_volts(tmp_path, u_back, restart_frame):
    """Power loss from frame 20 (sampleCount 200, U1 0.5 V); group 24 brings U1 =
    u_back. The restart is the first refreshed payload with U1 >= 10 V: frame 24
    at exactly 10 V, else frame 28 (230 V); until then every frame is power_loss."""
    frames = steady(260)
    for f in group_of(frames, 20):
        f.set_u(1, 0.5)
    frames[20].sample_count = 200
    for f in group_of(frames, 24):
        f.set_u(1, u_back)
    recs, _ = run(tmp_path, frames)
    (restart,) = events(recs, "device_restart")
    assert_event(restart, "device_restart", id=100 + restart_frame, settling_frames=200)
    assert summary_of(recs)["frames"]["invalid"] == {
        "power_loss": restart_frame - 20,
        "restart": 1,
        "settling": 200,
    }
    first_valid = restart_frame + 201
    assert set(values(recs, M1_I)) == set(range(0, 18)) | set(range(first_valid - 2, 258))


def test_a_low_voltage_in_the_band_is_no_power_loss(tmp_path):
    frames = steady(40)
    for f in frames[20:]:
        f.set_u(1, 0.5)
        f.set_p(0, 1, 0.0)  # keep the master channel physical
    recs, _ = run(tmp_path, frames)
    assert events(recs) == []
    assert values(recs, U1)[24] == 0.5
    assert set(values(recs, U1)) == master_seqs(40)


@pytest.mark.parametrize(("sc", "lost"), [(153, False), (159, False), (160, True)])
def test_power_loss_needs_a_sample_count_above_the_band(tmp_path, sc, lost):
    """U1 0.5 V from frame 20 on: a power loss only when sampleCount is above
    153..159 (no zero crossing); at the band edges the frames are valid."""
    frames = steady(40)
    for f in frames[20:]:
        f.set_u(1, 0.5)
        f.set_p(0, 1, 0.0)  # keep the master channel physical
        f.sample_count = sc
    recs, _ = run(tmp_path, frames)
    if lost:
        assert [e["event"] for e in events(recs)] == ["power_loss"]
        assert summary_of(recs)["frames"]["invalid"] == {"power_loss": 20}
        assert set(values(recs, M1_I)) == set(range(0, 18))
    else:
        assert events(recs) == []
        assert summary_of(recs)["frames"]["invalid"] == {}
        assert set(values(recs, M1_I)) == six_seqs(40)
        assert values(recs, U1)[24] == 0.5


def test_power_loss_outranks_settling(tmp_path):
    """A restart at frame 20 (sampleCount 0), then a power cut during its settling
    (frames 100-119), then the mains back at frame 120 (a refreshed payload at
    230 V: a second restart and 200 new settling frames). The cut frames count as
    power_loss, not settling (priority restart, power_loss, settling)."""
    frames = steady(340)
    frames[20].sample_count = 0
    for k in range(100, 120):
        frames[k].sample_count = 200
        frames[k].set_u(1, 0.5)
    recs, _ = run(tmp_path, frames)
    assert summary_of(recs)["frames"]["invalid"] == {
        "restart": 2,
        "power_loss": 20,
        "settling": (100 - 21) + 200,
    }
    assert [(e["event"], e.get("id")) for e in events(recs)] == [
        ("device_restart", 120),
        ("power_loss", 200),
        ("device_restart", 220),
    ]
    assert set(values(recs, M1_I)) == set(range(0, 18)) | set(range(319, 338))


def test_a_boot_restart_then_200_settling_frames(tmp_path):
    frames = steady(260)
    frames[30].sample_count = 0
    frames[31].sample_count = 24  # settling outranks sample_count
    frames[32].sample_count = 147
    recs, _ = run(tmp_path, frames)
    for s in SIX_SERIES:
        assert set(values(recs, s)) == set(range(0, 28)) | set(range(229, 258))
    for s in MASTER_SERIES:
        assert set(values(recs, s)) == set(range(4, 29, 4)) | set(range(232, 260, 4))
    (restart,) = events(recs, "device_restart")
    assert_event(restart, "device_restart", id=130, settling_frames=200)
    assert_with_half_cycle(recs, restart, frames, 30, segment=1)  # the restart opens segment 1
    assert events(recs, "frames_invalid") == [] and events(recs, "power_loss") == []
    summary = summary_of(recs)
    assert summary["frames"]["invalid"] == {"restart": 1, "settling": 200}
    assert summary["frames"]["segments"] == 2


def test_the_boot_pattern_gives_one_restart_event(tmp_path):
    """Boot: sampleCount 0, 0, 24, 147 (docs/protocol.md): one burst, one event."""
    frames = steady(260)
    for k, sc in {30: 0, 31: 0, 32: 24, 33: 147}.items():
        frames[k].sample_count = sc
    recs, _ = run(tmp_path, frames)
    assert len(events(recs, "device_restart")) == 1
    assert events(recs, "frames_invalid") == []
    six = set(values(recs, M1_I))
    assert six & {k - 2 for k in range(30, 231)} == set()
    assert {k - 2 for k in range(232, 260)} <= six


# --------------------------------------------------------------------------- pad_nonzero


@pytest.mark.parametrize(("edit", "where"), [("i", 3), ("p", 5)], ids=["i-ch4", "p-ch6"])
def test_a_nonzero_master_pad_suppresses_the_frame(tmp_path, edit, where):
    frames = steady(40)
    for f in group_of(frames, 20):
        (f.i if edit == "i" else f.p)[where] = 1.0
    recs, _ = run(tmp_path, frames)
    for s in MASTER_SERIES:
        assert set(values(recs, s)) == master_seqs(40, excluded=(20,))
    for s in SIX_SERIES:
        assert set(values(recs, s)) == six_seqs(40, excluded_frames=(20, 21, 22, 23))
    (e,) = events(recs)
    assert_event(e, "frames_invalid", cause="pad_nonzero", id=120, sample_count=156)
    assert_with_half_cycle(recs, e, frames, 18)
    assert summary_of(recs)["frames"]["invalid"] == {"pad_nonzero": 4}


# --------------------------------------------------------------------------- module causes


def test_a_block_count_change_mid_run_suppresses_the_6I_values(tmp_path):
    frames = steady(50, blocks=3)
    for f in frames[10:30]:
        f.i, f.p = f.i[:12], f.p[:12]
    recs, _ = run(tmp_path, frames, bench(2))
    for s in MASTER_SERIES:
        assert set(values(recs, s)) == master_seqs(50)
    for s in (M1_I, M2_I):
        assert set(values(recs, s)) == six_seqs(50, excluded_frames=range(10, 30))
    (mismatch,) = events(recs, "module_count_mismatch")
    assert_event(mismatch, "module_count_mismatch", blocks=2, expected=3)
    assert_with_half_cycle(recs, mismatch, frames, 8)  # before half-cycle 8's master values
    assert [r["series"] for r in measurements(recs) if r["seq"] == 8] == list(MASTER_SERIES)
    (restored,) = events(recs, "module_count_restored")
    assert_event(restored, "module_count_restored", blocks=3, expected=3)
    assert_with_half_cycle(recs, restored, frames, 28)
    assert len(events(recs)) == 2
    _, pipe = run(tmp_path, frames, bench(2), fmt="legacy", ids=["m1.ch1"])
    assert suppressed(pipe.summary) == {"segment_start": 2, "module_count": 20}
    _, pipe = run(tmp_path, frames, bench(2), fmt="legacy", ids=["m0.ch1"])
    assert pipe.summary["values"]["emitted"] == len(master_seqs(50))


def k3_device(indices=(1, 2)):
    return bench(3, indices=indices)


def test_missing22_against_the_four_module_config(tmp_path):
    """bench_k3_missing22: 3 blocks where 4 are declared. Master values kept, every
    6I value suppressed, one module_count_mismatch event."""
    sel = selection(tmp_path, k3_device())
    lines, pipe = replay(sel, fixture("bench_k3_missing22_626000.bin"))
    recs = records(lines)
    master_fresh = [3, 7, 11, 15, 19, 23, 27, 31, 35, 39]  # audit: master_changes
    for s in ("bench/m0.u1/voltage", "bench/m0.ch1/current", "bench/m0.ch2/power"):
        assert sorted(values(recs, s)) == master_fresh
    assert {r["module"] for r in measurements(recs)} == {0}
    (e,) = events(recs, "module_count_mismatch")
    assert_event(e, "module_count_mismatch", blocks=3, expected=4)
    # raised by frame 0, which completes no half-cycle: with the segment's first
    assert_sits_with(recs, e, capture_t("bench_k3_missing22_626000.bin", 0), 0, 0)
    assert events(recs) == [e]
    assert events(recs, "module_count_restored") == []
    summary = summary_of(recs)
    v = summary["values"]
    assert v["emitted"] == 10 * 5
    six_series = 12
    sup = v["suppressed"]
    assert sup.get("module_count", 0) + sup.get("segment_start", 0) - 5 == six_series * 40
    assert sup["module_count"] >= six_series * 38
    # docs/output-formats.md, "Validity": module_count outranks segment_start, so
    # the 6I values of frames 0-1 count module_count like every other frame's; only
    # frame 0's 5 master values (module_count keeps master values) are segment_start
    assert summary["frames"]["accepted"] == 40
    assert suppressed(summary) == {"module_count": six_series * 40, "segment_start": 5}
    # frames 1-2 and every frame outside master_changes repeat their predecessor
    assert v["stale"] == (40 - 1 - len(master_fresh)) * 5


def test_a_lost_6I_module_is_suppressed_alone(tmp_path):
    """A 6I lost mid-run: its block all NaN, len unchanged (docs/protocol.md)."""
    frames = steady(40, blocks=3)
    for f in frames[10:20]:
        for c in range(12, 18):
            f.i[c] = f.p[c] = math.nan
    recs, _ = run(tmp_path, frames, bench(2))
    assert set(values(recs, M2_I)) == six_seqs(40, excluded_frames=range(10, 20))
    assert set(values(recs, M1_I)) == six_seqs(40)
    assert set(values(recs, M0_I)) == master_seqs(40)
    (lost,) = events(recs, "module_invalid")
    assert_event(lost, "module_invalid", module=2, module_sn=SIX_I_SNS[1])
    assert_with_half_cycle(recs, lost, frames, 8)
    (back,) = events(recs, "module_restored")
    assert_event(back, "module_restored", module=2, module_sn=SIX_I_SNS[1])
    assert_with_half_cycle(recs, back, frames, 18)
    assert len(events(recs)) == 2
    _, pipe = run(tmp_path, frames, bench(2), fmt="legacy", ids=["m2.ch1"])
    assert suppressed(pipe.summary) == {"segment_start": 2, "invalid_sums": 10}
    _, pipe = run(tmp_path, frames, bench(2), fmt="legacy", ids=["m1.ch1"])
    assert suppressed(pipe.summary) == {"segment_start": 2}


@pytest.mark.parametrize(
    ("which", "value"),
    [("i", -1.0), ("p", math.inf), ("i", math.inf), ("p", -math.inf)],
    ids=["negative-i", "inf-p", "inf-i", "minus-inf-p"],
)
def test_an_unselected_channel_invalidates_its_module(tmp_path, which, value):
    frames = steady(40)
    for f in frames[10:13]:
        (f.i if which == "i" else f.p)[6 + 2] = value  # block 1 ch3, not selected
    recs, _ = run(tmp_path, frames)
    assert set(values(recs, M1_I)) == six_seqs(40, excluded_frames=(10, 11, 12))
    assert len(events(recs, "module_invalid")) == 1
    assert len(events(recs, "module_restored")) == 1
    bad, back = events(recs)
    assert_event(bad, "module_invalid", module=1, module_sn=SIX_I_SNS[0])
    assert_with_half_cycle(recs, bad, frames, 8)
    assert_event(back, "module_restored", module=1, module_sn=SIX_I_SNS[0])
    assert_with_half_cycle(recs, back, frames, 11)


def test_a_negative_power_is_a_valid_value(tmp_path):
    frames = steady(20)
    recs, _ = run(tmp_path, frames, bench(1, indices=(2,)))
    assert values(recs, "bench/m1.ch2/power") == {s: -six_power(s + 2, 1) for s in six_seqs(20)}
    assert values(recs, "bench/m0.ch2/power") == {j: -master_power(j // 4) for j in master_seqs(20)}
    assert events(recs) == []


@pytest.mark.parametrize(
    "edit",
    [("u", 2, math.nan), ("u", 0, -1.0), ("i", 1, -0.5), ("p", 2, math.inf)],
    ids=["u3-nan", "u1-negative", "ch2-negative-i", "ch3-inf-p"],
)
def test_an_invalid_master_suppresses_the_master_values_only(tmp_path, edit):
    which, idx, value = edit
    frames = steady(40)
    for f in group_of(frames, 20):
        getattr(f, which)[idx] = value
    recs, _ = run(tmp_path, frames)
    for s in MASTER_SERIES:
        assert set(values(recs, s)) == master_seqs(40, excluded=(20,))
    for s in SIX_SERIES:
        assert set(values(recs, s)) == six_seqs(40)
    (bad,) = events(recs, "module_invalid")
    assert_event(bad, "module_invalid", module=0, module_sn=MASTER_SN)
    assert_with_half_cycle(recs, bad, frames, 18)
    (back,) = events(recs, "module_restored")
    assert_event(back, "module_restored", module=0, module_sn=MASTER_SN)
    assert_with_half_cycle(recs, back, frames, 22)
    # frames 20-23 have invalid master values: neither fresh nor stale; the 8
    # refreshes 4..16 and 24..36 are fresh, 27 repeats stale (frame 0 neither)
    frames_ = summary_of(recs)["frames"]
    assert (frames_["master_fresh"], frames_["master_stale"]) == (8, 27)


# --------------------------------------------------------------------------- priority


def frames_invalid_causes(recs) -> list[str]:
    return [e["cause"] for e in events(recs, "frames_invalid")]


def test_power_loss_outranks_pad_nonzero(tmp_path):
    frames = power_cut(n=60)
    for f in group_of(frames, 20):
        f.i[3] = 1.0
    recs, _ = run(tmp_path, frames)
    assert summary_of(recs)["frames"]["invalid"]["power_loss"] == 20
    assert "pad_nonzero" not in summary_of(recs)["frames"]["invalid"]
    assert frames_invalid_causes(recs) == []


def test_restart_and_settling_outrank_pad_nonzero(tmp_path):
    frames = steady(260)
    frames[20].sample_count = 0
    for f in group_of(frames, 20):
        f.p[4] = 2.0
    recs, _ = run(tmp_path, frames)
    invalid = summary_of(recs)["frames"]["invalid"]
    assert invalid == {"restart": 1, "settling": 200}
    assert frames_invalid_causes(recs) == []


def test_sample_count_outranks_pad_nonzero(tmp_path):
    frames = steady(40)
    for f in group_of(frames, 20):
        f.i[3] = 1.0
        f.sample_count = 150
    recs, _ = run(tmp_path, frames)
    assert summary_of(recs)["frames"]["invalid"] == {"sample_count": 4}
    assert frames_invalid_causes(recs) == ["sample_count"]


def test_frame_causes_outrank_module_causes(tmp_path):
    frames = steady(40)
    for f in frames[20:24]:
        f.sample_count = 150
        for c in range(6, 12):
            f.i[c] = math.nan
    _, pipe = run(tmp_path, frames, fmt="legacy", ids=["m1.ch1"])
    assert suppressed(pipe.summary) == {"segment_start": 2, "sample_count": 4}


def test_power_loss_outranks_module_count(tmp_path):
    """Return of the mains: short frames during the power loss (docs/protocol.md)."""
    frames = power_cut(n=60)
    for f in frames[25:30]:
        f.i, f.p = f.i[:6], f.p[:6]
    _, pipe = run(tmp_path, frames, fmt="legacy", ids=["m1.ch1"])
    s = suppressed(pipe.summary)
    assert s["power_loss"] == 20 and "module_count" not in s


def opens_with_sample_count(frames):
    for f in frames[20:24]:
        f.sample_count = 150


def opens_with_pad_nonzero(frames):
    for f in group_of(frames, 20):
        f.i[3] = 1.0  # block 0 ch4


def opens_with_power_loss(frames):
    """Group 20 cut (sampleCount 200, U1 0.5 V); frame 24, a fresh payload at
    230 V, is the restart: segment 2, then 200 settling frames (25..224)."""
    for f in group_of(frames, 20):
        f.sample_count = 200
        f.set_u(1, 0.5)


def opens_with_invalid_6i_sums(frames):
    for f in frames[20:24]:
        f.i[6 + 2] = -1.0  # block 1 ch3, not selected


def opens_with_invalid_master_sums(frames):
    for f in group_of(frames, 20):
        f.i[2] = -1.0  # block 0 ch3, not selected


def opens_with_two_blocks(frames):
    for f in frames[20:24]:
        f.i, f.p = f.i[:12], f.p[:12]


def opens_with_three_blocks(frames):
    """One block more than the two declared: the count differs too."""
    for f in frames[20:24]:
        f.i, f.p = f.i + f.i[6:12], f.p + f.p[6:12]


def opens_with_two_blocks_and_invalid_6i_sums(frames):
    """Block 1, which the short frames still carry, has invalid sums as well."""
    for f in frames[20:24]:
        f.i, f.p = f.i[:12], f.p[:12]
        f.i[6 + 2] = -1.0  # block 1 ch3, not selected


@pytest.mark.parametrize(
    ("edit", "n", "n_6i", "six", "master", "master_emitted", "segments"),
    [
        (
            opens_with_sample_count,
            40,
            1,
            {"segment_start": 2, "sample_count": 4},
            {"segment_start": 1, "sample_count": 4},
            8,
            2,
        ),
        (
            opens_with_pad_nonzero,
            40,
            1,
            {"segment_start": 2, "pad_nonzero": 4},
            {"segment_start": 1, "pad_nonzero": 4},
            8,
            2,
        ),
        (
            opens_with_power_loss,
            260,
            1,
            {"segment_start": 2, "power_loss": 4, "restart": 1, "settling": 200},
            {"segment_start": 1, "power_loss": 4, "restart": 1, "settling": 200},
            12,
            3,
        ),
        (
            opens_with_invalid_6i_sums,
            40,
            1,
            {"segment_start": 2, "invalid_sums": 4},
            {"segment_start": 2},
            8,
            2,
        ),
        (
            opens_with_invalid_master_sums,
            40,
            1,
            {"segment_start": 4},
            {"segment_start": 1, "invalid_sums": 4},
            8,
            2,
        ),
        (
            opens_with_two_blocks,
            40,
            2,
            {"segment_start": 2, "module_count": 4},
            {"segment_start": 2},
            8,
            2,
        ),
        (
            opens_with_three_blocks,
            40,
            1,
            {"segment_start": 2, "module_count": 4},
            {"segment_start": 2},
            8,
            2,
        ),
        (
            opens_with_two_blocks_and_invalid_6i_sums,
            40,
            2,
            {"segment_start": 2, "module_count": 4},
            {"segment_start": 2},
            8,
            2,
        ),
    ],
    ids=[
        "sample_count",
        "pad_nonzero",
        "power_loss",
        "6I-invalid_sums",
        "master-invalid_sums",
        "module_count",
        "module_count-one-block-too-many",
        "module_count-over-invalid_sums",
    ],
)
def test_a_segment_opening_on_invalid_frames_counts_their_cause(
    tmp_path, edit, n, n_6i, six, master, master_emitted, segments
):
    """docs/output-formats.md, "Validity": a value counts under the first cause that
    applies, segment_start after every frame and module cause. An id gap opens
    segment 1 at frame 20, whose frames 20-23 carry another cause. segment_start
    covers a segment's first frame's master values and its first two frames' 6I
    values ("Half-cycles"): here frames 0 (master) and 0-1 (6I) only, unless the
    cause does not apply to that value. A cause on the 6I module spares the master
    values (frame 20's master value is segment_start), a master cause spares the 6I
    values (frames 20-21 are segment_start), and module_count keeps the master
    values (segment_start at frame 20). module_count applies whichever way the
    count differs, and outranks invalid_sums (the module causes in that order).
    The master repeats of frames 21-23 count the cause of their frame or of the
    master module when one applies, else stale: "every invalid value is counted
    by cause"; a repeat outranks segment_start only."""
    frames = steady(n, blocks=n_6i + 1)
    for f in frames[20:]:
        f.frame_id += 5  # 5 frames lost: segment 1 opens at frame 20
    edit(frames)
    _, pipe = run(tmp_path, frames, bench(n_6i), fmt="legacy", ids=["m1.ch1"])
    assert pipe.summary["frames"]["segments"] == segments
    assert suppressed(pipe.summary) == six
    # a 6I value is never a repeat: every other value is emitted
    assert (pipe.summary["values"]["emitted"], pipe.summary["values"]["stale"]) == (
        n - sum(six.values()),
        0,
    )
    _, pipe = run(tmp_path, frames, bench(n_6i), fmt="legacy", ids=["m0.ch1"])
    assert pipe.summary["frames"]["segments"] == segments
    assert suppressed(pipe.summary).get("segment_start") == master["segment_start"]
    assert suppressed(pipe.summary) == master
    # the master refreshes 4..16 and 24.. (228.. after a settling) are emitted, the
    # other valid master values are repeats (docs: accounting invariant)
    assert (pipe.summary["values"]["emitted"], pipe.summary["values"]["stale"]) == (
        master_emitted,
        n - master_emitted - sum(master.values()),
    )


# --------------------------------------------------------------------------- flags


def flags(recs, series) -> dict[int, list[str]]:
    return {r["seq"]: r["flags"] for r in measurements(recs, series)}


def test_physics_on_a_6I_value_uses_the_voltage_of_frame_k_minus_2(tmp_path):
    frames = steady(40)
    for k in (16, 24):
        for f in group_of(frames, k):
            f.set_u(1, 100.0)
    for f in frames:
        f.set_i(1, 1, 1.0)
    for k in range(18, 28):
        frames[k].set_p(1, 1, 150.0)  # > 100 V x 1 A x 1.05, < 230 V x 1 A x 1.05
    recs, _ = run(tmp_path, frames)
    flagged = {s for s, f in flags(recs, M1_P).items() if "PHYSICS" in f}
    # 6I frames 18-21 and 26-27 meet U1 = 100 V at frame k - 2; frames 22-25 meet 230 V
    assert flagged == {16, 17, 18, 19, 24, 25}
    assert flags(recs, M1_I) == flags(recs, M1_P)  # current and power both carry it
    assert values(recs, M1_P)[20] == 150.0  # kept, not suppressed
    for s in range(20, 24):
        assert flags(recs, M1_P)[s] == []


def test_physics_on_a_master_value_uses_its_own_voltage(tmp_path):
    frames = steady(40)
    for k in (16, 20):
        for f in group_of(frames, k):
            f.set_p(0, 1, 300.0)  # > 100 V x 2 A x 1.05, < 230 V x 2 A x 1.05
    for f in group_of(frames, 16):
        f.set_u(1, 100.0)
    recs, _ = run(tmp_path, frames)
    assert flags(recs, M0_P)[16] == ["PHYSICS"] and flags(recs, M0_I)[16] == ["PHYSICS"]
    assert flags(recs, M0_P)[20] == [] and flags(recs, M0_I)[20] == []
    assert flags(recs, U1)[16] == []  # a voltage never carries it
    summary = summary_of(recs)
    assert summary["values"]["flagged"]["PHYSICS"] == 2 + 2 * sum(
        "PHYSICS" in f for f in flags(recs, M1_P).values()
    )


def test_physics_uses_the_channel_phase(tmp_path):
    """A channel measured against U2 (1 V) or U3 (2 V) is checked against it."""
    d = device(
        [
            master([channel(1, "A b0", phase=2)]),
            six_i(1, SIX_I_SNS[0], [channel(1, "A b1", phase=3)]),
        ]
    )
    frames = steady(40)
    recs, _ = run(tmp_path, frames, d)
    assert {r["series"] for r in measurements(recs) if r["quantity"] == "voltage"} == {
        "bench/m0.u2/voltage",
        "bench/m0.u3/voltage",
    }
    # master P = g + 1 W against 1 V x 2 A x 1.05 = 2.1 W: flagged from group 2 on
    assert {j for j, f in flags(recs, M0_P).items() if "PHYSICS" in f} == {
        j for j in master_seqs(40) if master_power(j // 4) > 2.1
    }
    # 6I P = k + 1.25 W against 2 V x 2 A x 1.05 = 4.2 W
    assert {s for s, f in flags(recs, M1_P).items() if "PHYSICS" in f} == {
        s for s in six_seqs(40) if six_power(s + 2, 1) > 4.2
    }


def test_physics_has_a_microwatt_margin(tmp_path):
    """|P| > U x I x 1.05 + 1e-6 W: an idle channel (I = 0) with 0.5 uW is fine,
    with 2 uW it is flagged."""
    frames = steady(30, blocks=3)
    for f in frames:
        f.set_i(1, 1, 0.0)
        f.set_p(1, 1, 5e-7)
        f.set_i(2, 1, 0.0)
        f.set_p(2, 1, 2e-6)
    recs, _ = run(tmp_path, frames, bench(2))
    assert not any("PHYSICS" in f for f in flags(recs, M1_P).values())
    assert all(f[:1] == ["PHYSICS"] for f in flags(recs, "bench/m2.ch1/power").values())
    assert len(flags(recs, "bench/m2.ch1/power")) == len(six_seqs(30))


@pytest.mark.parametrize(
    ("watts", "flagged"), [(241.0, False), (-241.0, False), (242.0, True), (-242.0, True)]
)
def test_physics_has_a_5_percent_margin(tmp_path, watts, flagged):
    """|P| > U x I x 1.05 + 1e-6 W: 230 V x 1 A x 1.05 = 241.5 W on block 1 ch1."""
    frames = steady(30)
    for f in frames:
        f.set_i(1, 1, 1.0)
        f.set_p(1, 1, watts)
    recs, _ = run(tmp_path, frames)
    got = flags(recs, M1_P)
    assert set(got) == six_seqs(30)
    assert {s for s, f in got.items() if "PHYSICS" in f} == (six_seqs(30) if flagged else set())
    assert flags(recs, M1_I) == got
    assert set(values(recs, M1_P).values()) == {watts}


def test_unconfirmed_marks_the_last_frame_of_a_capture(tmp_path):
    """t2.1: the last frame ends the file, released without the next sync. Its
    master values (fresh, seq 39) and its 6I values (seq 37) are flagged."""
    sel = selection(tmp_path, bench(1, indices=(1, 2)))
    lines, _ = replay(sel, fixture("t2.1_head40.bin"))
    recs = records(lines)
    unconfirmed = {
        (r["series"], r["seq"]) for r in measurements(recs) if "UNCONFIRMED" in r["flags"]
    }
    master_series = ["bench/m0.u1/voltage"] + [
        f"bench/m0.ch{c}/{q}" for c in (1, 2) for q in ("current", "power")
    ]
    six = [f"bench/m1.ch{c}/{q}" for c in (1, 2) for q in ("current", "power")]
    assert unconfirmed == {(s, 39) for s in master_series} | {(s, 37) for s in six}
    summary = summary_of(recs)
    assert summary["frames"]["unconfirmed"] == 1
    assert summary["values"]["flagged"]["UNCONFIRMED"] == 9
    for r in measurements(recs):
        assert r["flags"] == sorted(r["flags"])


def test_flags_are_sorted_when_both_apply(tmp_path):
    frames = steady(24)
    frames[-1].set_i(1, 1, 0.0)
    frames[-1].set_p(1, 1, 50.0)
    recs, _ = run(tmp_path, frames)
    assert flags(recs, M1_P)[21] == ["PHYSICS", "UNCONFIRMED"]
    assert flags(recs, M1_I)[21] == ["PHYSICS", "UNCONFIRMED"]


def test_a_read_timeout_releases_the_frame_unconfirmed(tmp_path):
    sel = selection(tmp_path, bench(1))
    frames = steady(30)
    run_ = LiveRun(sel)
    run_.frames(frames[:10])
    run_.silence()
    detected = run_.arrival  # the stamp of the read that timed out
    run_.frames(frames[10:])
    recs = records(run_.finish())
    assert flags(recs, M1_P)[7] == ["UNCONFIRMED"]  # frame 9, released by the timeout
    assert flags(recs, M0_P)[8] == []  # frame 8 was confirmed by frame 9's sync
    (silent,) = events(recs, "port_silent")
    assert_event(silent, "port_silent", segment=0)
    # after the half-cycles the silence completed (7: frame 9's 6I; 8, 9), at the
    # host time of the detection, before segment 1
    assert_sits_with(recs, silent, expected_t(detected + run_.clock.offset), 10, 0)
    assert events(recs, "frames_lost") == []
    # the last two half-cycles of segment 0 are master only; segment 1 starts at frame 10
    assert set(values(recs, M1_P)) == set(range(0, 8)) | {k - 2 for k in range(12, 30)}
    assert {r["segment"] for r in measurements(recs) if r["seq"] >= 10} == {1}
    assert values(recs, M1_P)[10] == six_power(12, 1)
    assert summary_of(recs)["frames"]["segments"] == 2
