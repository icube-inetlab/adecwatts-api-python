"""Events: every kind, its fields, exactly once per burst (docs/output-formats.md,
"event"); none for the rejects before the first frame (``open_garbage``).

The kinds raised by a validity cause (frames_invalid, power_loss,
device_restart, module_*) are pinned in test_adecwatts_validity.py; this file
covers continuity (frames_lost), the framer (frames_rejected), the port
(port_silent), the reader (queue_overflow), and the legacy stream (no event).
"""

import functools
import operator
import re
import struct

import pytest
from adecwatts_streams import (
    NS_PER_SAMPLE,
    START_NS,
    SYNC,
    LiveRun,
    assert_event,
    assert_sits_with,
    bench,
    event_counts,
    events,
    expected_t,
    fixture,
    flip,
    measurements,
    records,
    replay,
    selection,
    six_power,
    steady,
    stream,
    summary_of,
    values,
)

M1_P = "bench/m1.ch1/power"
M0_P = "bench/m0.ch1/power"


def rich(tmp_path, data: bytes):
    lines, pipe = replay(selection(tmp_path, bench(1)), data)
    return records(lines), pipe


def replay_t(accepted, k: int) -> str:
    """Replay time of the k-th accepted frame: start + its device clock."""
    return expected_t(START_NS + NS_PER_SAMPLE * sum(f.sample_count for f in accepted[: k + 1]))


def renumbered(frames, start: int, ids) -> list:
    for f, i in zip(frames[start:], ids):
        f.frame_id = i
    return frames


@pytest.mark.parametrize(
    ("ids_from_20", "missing", "id_to", "duplicates"),
    [
        (range(123, 143), 3, 123, 0),
        (range(119, 139), 0, 119, 1),
        (range(110, 130), 0, 110, 0),
    ],
    ids=["gap", "duplicate", "back"],
)
def test_an_id_discontinuity_starts_a_segment(tmp_path, ids_from_20, missing, id_to, duplicates):
    frames = renumbered(steady(40), 20, ids_from_20)
    recs, _ = rich(tmp_path, stream(frames))
    (lost,) = events(recs, "frames_lost")
    assert_event(lost, "frames_lost", missing=missing, id_from=119, id_to=id_to, segment=1)
    # frame 20 completes no half-cycle (it opens segment 1): with its own, the first
    assert_sits_with(recs, lost, replay_t(frames, 20), 20, 1)
    assert len(events(recs)) == 1
    # segment 0's last two half-cycles (18, 19) are master only; frames 20 and 21
    # have no half-cycle in segment 1; frame 20 cannot tell fresh from stale
    assert set(values(recs, M1_P)) == set(range(0, 18)) | set(range(20, 38))
    assert set(values(recs, M0_P)) == {4, 8, 12, 16, 24, 28, 32, 36}
    assert {r["segment"] for r in measurements(recs) if r["seq"] >= 20} == {1}
    assert {r["segment"] for r in measurements(recs) if r["seq"] < 20} == {0}
    frames_ = summary_of(recs)["frames"]
    assert (frames_["missing"], frames_["duplicates"], frames_["segments"]) == (
        missing,
        duplicates,
        2,
    )


def test_ids_wrap_cleanly(tmp_path):
    frames = steady(30, first_id=65530)
    recs, _ = rich(tmp_path, stream(frames))
    assert events(recs) == []
    assert summary_of(recs)["frames"]["segments"] == 1
    assert set(values(recs, M1_P)) == set(range(0, 28))


def test_a_gap_across_the_wrap_counts_the_lost_frames(tmp_path):
    frames = renumbered(steady(30, first_id=65530), 6, range(65538, 65562))  # ids 2, 3, ...
    recs, _ = rich(tmp_path, stream(frames))
    (lost,) = events(recs)
    assert_event(lost, "frames_lost", missing=2, id_from=65535, id_to=2)
    assert summary_of(recs)["frames"]["missing"] == 2


def test_each_gap_is_its_own_event(tmp_path):
    ids = list(range(100, 110)) + list(range(111, 121)) + list(range(125, 145))
    frames = renumbered(steady(40), 0, ids)
    recs, _ = rich(tmp_path, stream(frames))
    found = events(recs, "frames_lost")
    assert [(e["missing"], e["id_from"], e["id_to"], e["segment"]) for e in found] == [
        (1, 109, 111, 1),
        (4, 120, 125, 2),
    ]
    summary = summary_of(recs)
    assert summary["frames"]["missing"] == 5 and summary["frames"]["segments"] == 3


def reasons(e: dict) -> dict:
    r = e["reasons"]
    return dict(r) if isinstance(r, dict) else {k: r.count(k) for k in r}


def test_a_rejected_frame_mid_run(tmp_path):
    frames = steady(40)
    parts = [f.bytes() for f in frames]
    parts[20] = flip(parts[20], 30)
    recs, _ = rich(tmp_path, b"".join(parts))
    (rejected,) = events(recs, "frames_rejected")
    assert_event(rejected, "frames_rejected", count=1, bytes_skipped=len(parts[20]))
    assert reasons(rejected) == {"crc": 1}
    (lost,) = events(recs, "frames_lost")
    assert_event(lost, "frames_lost", missing=1, id_from=119, id_to=121)
    # both raised at frame 21 (accepted frame 20), which opens segment 1
    accepted = frames[:20] + frames[21:]
    for e in (rejected, lost):
        assert_sits_with(recs, e, replay_t(accepted, 20), 20, 1)
    summary = summary_of(recs)
    assert summary["rejected"]["crc"] == 1 and summary["rejected"]["open_garbage"] == 0
    assert summary["events"] == {"frames_rejected": 1, "frames_lost": 1}


def test_a_reject_inside_a_segment_goes_with_the_half_cycle_of_frame_k_minus_2(tmp_path):
    """A false candidate (sync + len 70, too short) between frames 20 and 21: frame
    20 is still followed by a sync and the ids go on. frames_rejected is raised at
    the next accepted frame (21), so it goes with half-cycle 19, before its values."""
    frames = steady(40)
    parts = [f.bytes() for f in frames]
    fake = SYNC + struct.pack("<H", 70) + bytes(10)
    cand = fake + parts[21]  # its XOR (len .. 70 bytes) misses the byte at 76
    assert functools.reduce(operator.xor, cand[4:76], 0) != cand[76]
    recs, _ = rich(tmp_path, b"".join(parts[:21]) + fake + b"".join(parts[21:]))
    (rejected,) = events(recs)
    assert_event(rejected, "frames_rejected", count=1, bytes_skipped=len(fake), segment=0)
    assert reasons(rejected) == {"crc": 1}
    assert_sits_with(recs, rejected, replay_t(frames, 19), 19, 0)
    summary = summary_of(recs)
    assert (summary["frames"]["accepted"], summary["frames"]["segments"]) == (40, 1)
    assert set(values(recs, M1_P)) == set(range(38))


@pytest.mark.parametrize("first", [0, 20], ids=["run-start", "after-a-gap"])
def test_events_of_a_segments_second_frame_go_with_its_first_half_cycle(tmp_path, first):
    """docs/output-formats.md, "Where an event sits": the first two frames of a
    segment complete no half-cycle, so their events go with the segment's first.
    Frame first + 1 has sampleCount 150; after a gap, frame 20 also raises
    frames_lost."""
    frames = steady(40)
    for f in frames[first:] if first else []:
        f.frame_id += 5
    frames[first + 1].sample_count = 150
    recs, _ = rich(tmp_path, stream(frames))
    (invalid,) = events(recs, "frames_invalid")
    assert_event(invalid, "frames_invalid", cause="sample_count", id=frames[first + 1].frame_id)
    segment = 1 if first else 0
    assert_sits_with(recs, invalid, replay_t(frames, first), first, segment)
    assert sorted(e["event"] for e in events(recs)) == (
        ["frames_invalid", "frames_lost"] if first else ["frames_invalid"]
    )
    for e in events(recs):
        assert_sits_with(recs, e, replay_t(frames, first), first, segment)


def test_several_rejects_before_one_frame_make_one_event(tmp_path):
    frames = steady(40)
    parts = [f.bytes() for f in frames]
    parts[20] = flip(parts[20], 30)
    parts[21] = parts[21][:-1] + bytes([parts[21][-1] ^ 0x80])
    parts[22] = b"\x00" * 7 + parts[22]  # garbage after frame 21: no_next_sync on it too
    recs, _ = rich(tmp_path, b"".join(parts))
    (rejected,) = events(recs, "frames_rejected")
    assert rejected["count"] == 2
    assert reasons(rejected) == {"crc": 2}
    assert rejected["bytes_skipped"] == len(parts[20]) + len(parts[21]) + 7
    (lost,) = events(recs, "frames_lost")
    assert (lost["missing"], lost["id_from"], lost["id_to"]) == (2, 119, 122)


def test_rejects_before_the_first_frame_are_only_counted(tmp_path):
    """t1.6: the first frame after an open fails its CRC (docs/protocol.md)."""
    sel = selection(tmp_path, bench(0, indices=(1,)))
    lines, _ = replay(sel, fixture("t1.6_cap0_head.bin"))
    recs = records(lines)
    assert events(recs) == []
    summary = summary_of(recs)
    assert summary["rejected"]["open_garbage"] == 1
    assert summary["frames"]["accepted"] == 10
    assert summary["bytes"]["skipped"] == 64


def test_open_garbage_then_a_later_reject(tmp_path):
    frames = steady(40)
    parts = [f.bytes() for f in frames]
    head = b"\x01\x02" + flip(parts[0], 40)  # garbage and a bad frame before any frame
    parts[30] = flip(parts[30], 50)
    recs, _ = rich(tmp_path, head + b"".join(parts[1:]))
    (rejected,) = events(recs, "frames_rejected")
    assert rejected["count"] == 1 and reasons(rejected) == {"crc": 1}
    summary = summary_of(recs)
    assert summary["rejected"]["open_garbage"] == 1


def test_a_silent_port_is_one_event_per_silence(tmp_path):
    sel = selection(tmp_path, bench(1))
    frames = steady(60)
    run = LiveRun(sel)
    run.frames(frames[:20])
    run.silence()
    first = run.arrival  # stamp of the read that detected the silence
    run.silence()
    run.silence()  # the same silence goes on: one event
    run.frames(frames[20:40])
    run.silence()
    second = run.arrival
    run.frames(frames[40:])
    recs = records(run.finish())
    found = events(recs, "port_silent")
    assert [e["segment"] for e in found] == [0, 1]
    for e in found:
        assert_event(e, "port_silent")
    # after the half-cycles each silence completed, at the host time of its detection
    offset = run.clock.offset
    assert_sits_with(recs, found[0], expected_t(first + offset), 20, 0)
    assert_sits_with(recs, found[1], expected_t(second + offset), 40, 1)
    assert events(recs, "frames_lost") == []
    summary = summary_of(recs)
    assert summary["frames"]["segments"] == 3
    assert summary["events"] == {"port_silent": 2}
    assert summary["port_silences"] >= 2
    assert summary["port_silences"] == 2  # a silence that goes on is one silence
    assert values(recs, M1_P)[20] == six_power(22, 1)  # frame 22, first half-cycle of segment 1 + 2


def test_a_queue_overflow_is_reported_at_the_next_frame(tmp_path):
    sel = selection(tmp_path, bench(1))
    frames = steady(30)
    run = LiveRun(sel)
    stamps = run.frames(frames[:10])
    run.pipe.note_dropped(3, 1200)
    stamps += run.frames(frames[10:])
    recs = records(run.finish())
    (e,) = events(recs, "queue_overflow")
    assert_event(e, "queue_overflow", chunks=3, bytes=1200)
    # raised at the next accepted frame: frame 9, which waited for the next sync and
    # is accepted with frame 10's bytes. It goes with half-cycle 7 (frame 7's t, the
    # stamp of the chunk holding its CRC), before that half-cycle's values
    assert_sits_with(recs, e, expected_t(stamps[7] + run.clock.offset), 7, 0)
    summary = summary_of(recs)
    assert summary["bytes"]["dropped"] == 1200
    assert summary["events"] == {"queue_overflow": 1}


def test_input_after_finish_is_ignored(tmp_path):
    sel = selection(tmp_path, bench(1))
    run = LiveRun(sel)
    run.frames(steady(20))
    run.finish()
    before = dict(run.pipe.summary)
    run.pipe.note_dropped(5, 500)
    assert run.pipe.feed(steady(4, first_id=500)[0].bytes(), run.arrival + 10**7) == []
    assert run.pipe.feed(b"", run.arrival + 2 * 10**8) == []
    assert run.pipe.finish("signal") == []
    assert run.pipe.summary == before


def test_events_are_counted_by_kind(tmp_path):
    frames = renumbered(steady(80), 30, range(140, 190))
    frames[50].sample_count = 140
    recs, _ = rich(tmp_path, stream(frames))
    assert summary_of(recs)["events"] == dict(event_counts(recs))
    assert event_counts(recs) == {"frames_lost": 1, "frames_invalid": 1}


LEGACY = re.compile(r"\d+\.\d{6} ; -?\d+\.\d{4}")


def test_the_legacy_stream_carries_no_event(tmp_path):
    """Every event kind but the reader's happens here; legacy writes values only."""
    frames = renumbered(steady(300), 40, range(150, 410))
    frames[60].sample_count = 140
    for f in frames[80:84]:
        f.i[3] = 1.0
    parts = [f.bytes() for f in frames]
    parts[100] = flip(parts[100], 30)
    sel = selection(tmp_path, bench(1), "legacy", ["m1.ch1"])
    run = LiveRun(sel)
    for n, part in enumerate(parts):
        run.arrival += 156 * 64_000
        run.chunk(part, run.arrival)
        if n == 150:
            run.silence()
            run.pipe.note_dropped(1, 10)
    lines = run.finish()
    assert lines and all(LEGACY.fullmatch(line) for line in lines)
    assert run.pipe.summary["events"]["frames_lost"] >= 1
    assert len(run.pipe.summary["events"]) >= 5
    assert run.pipe.summary["rows"] == len(lines)
