"""``-s N``: an epoch time grid of N rows per second (docs/output-formats.md, "-s N").

Bucket k holds the values with t in [k/N, (k+1)/N) s; its row has t = k/N s
rounded up to the ns (printed truncated to the us), the quadratic mean for
voltage and current, the arithmetic mean for power, n = values averaged, seq =
the first value's, flags = the union. No value, no row. A segment break closes
the bucket (a second row with the same t). Rows of a bucket precede the events
raised in it. N is 1..100.

Expected rows are computed here from the per-value output of the same stream
(exact values: 1 A / 2 A, 220 V / 240 V, so a quadratic and an arithmetic mean
differ), never from the averager.
"""

import math
from collections import defaultdict

import pytest
from adecwatts.averaging import Averager, bucket_start_ns
from adecwatts.errors import UsageError
from adecwatts.pipeline import Pipeline
from adecwatts_streams import (
    START_NS,
    bench,
    events,
    expected_t,
    group_of,
    measurements,
    records,
    replay,
    selection,
    steady,
    stream,
    summary_of,
    t_us,
)

KEYS = [
    "t", "v", "record", "series", "device", "module", "kind", "module_sn", "channel", "name",
    "phase", "quantity", "unit", "value", "n", "seq", "segment", "flags",
]  # fmt: skip
PRINTED = 6e-7  # a value printed with %.7g is within 5e-7 (relative) of the mean


def varying(n: int, *, gap_at: int | None = None) -> list:
    frames = steady(n, phase=1)
    for k, f in enumerate(frames):
        f.set_i(1, 1, 1.0 if k % 2 else 2.0)
    for k in range(0, n, 4):
        group = group_of(frames, k, phase=1)
        g = (k + 1) // 4
        for f in group:
            f.set_u(1, 220.0 if g % 2 else 240.0)
            f.set_i(0, 1, 1.0 if g % 2 else 3.0)
    if gap_at is not None:
        for f in frames[gap_at:]:
            f.frame_id += 2
    return frames


def bucket_of(t_ns: int, n: int) -> int:
    return t_ns * n // 1_000_000_000


def expected_rows(per_value_lines: list[str], n: int) -> list[dict]:
    """Group the per-value measurements by (segment, bucket, series); one row each,
    in output order: buckets in time, then the series in output order (voltages,
    then channels in config order, current before power: the run record's list)."""
    groups: dict[tuple[int, int], dict[str, list[tuple[str, dict]]]] = defaultdict(dict)
    recs = records(per_value_lines)
    order = [s["series"] for s in recs[0]["series"]]
    assert order == [
        "bench/m0.u1/voltage",
        "bench/m0.ch1/current",
        "bench/m0.ch1/power",
        "bench/m1.ch1/current",
        "bench/m1.ch1/power",
    ]
    for line, rec in zip(per_value_lines, recs):
        if rec["record"] != "measurement":
            continue
        t_ns = t_us(line) * 1000  # replay from a whole second: exact microseconds
        key = (rec["segment"], bucket_of(t_ns, n))
        groups[key].setdefault(rec["series"], []).append((line, rec))
    rows = []
    for segment, bucket in sorted(groups, key=lambda sb: (sb[1], sb[0])):
        by_series = groups[(segment, bucket)]
        for series in sorted(by_series, key=order.index):
            vals = [rec["value"] for _, rec in by_series[series]]
            first = by_series[series][0][1]
            if first["quantity"] == "power":
                mean = sum(vals) / len(vals)
            else:
                mean = math.sqrt(sum(v * v for v in vals) / len(vals))
            rows.append(
                {
                    **first,
                    "t": expected_t(bucket_start_ns_ref(bucket, n)),
                    "value": mean,
                    "n": len(vals),
                    "seq": first["seq"],
                    "segment": segment,
                    "flags": sorted({f for _, r in by_series[series] for f in r["flags"]}),
                }
            )
    return rows


def bucket_start_ns_ref(bucket: int, n: int) -> int:
    """k / N s rounded up to the ns, in integers."""
    return -(-bucket * 1_000_000_000 // n)


def averaged(tmp_path, frames, n: int, fmt: str = "rich", ids=None):
    sel = selection(tmp_path, bench(1), fmt, ids)
    data = stream(frames)
    per_value, _ = replay(sel if fmt == "rich" else selection(tmp_path, bench(1)), data)
    rows, pipe = replay(sel, data, rows_per_s=n)
    return per_value, rows, pipe


def compare(rows_lines: list[str], expected: list[dict]) -> None:
    got = [
        (line, rec)
        for line, rec in zip(rows_lines, records(rows_lines))
        if rec["record"] == "measurement"
    ]
    assert len(got) == len(expected)
    for (line, rec), exp in zip(got, expected):
        assert list(rec) == KEYS
        t_text = line.split(",", 1)[0].removeprefix('{"t":')
        assert (rec["series"], t_text, rec["n"], rec["seq"], rec["segment"], rec["flags"]) == (
            exp["series"],
            exp["t"],
            exp["n"],
            exp["seq"],
            exp["segment"],
            exp["flags"],
        )
        assert rec["value"] == pytest.approx(exp["value"], rel=PRINTED)
        assert isinstance(rec["value"], float)


@pytest.mark.parametrize("n", [1, 3, 7, 10, 25, 100])
def test_rows_on_the_epoch_grid(tmp_path, n):
    per_value, rows, pipe = averaged(tmp_path, varying(300), n)
    expected = expected_rows(per_value, n)
    compare(rows, expected)
    recs = records(rows)
    assert recs[0]["record"] == "run" and recs[0]["rows_per_s"] == n
    assert summary_of(recs)["rows"] == len(expected)


@pytest.mark.parametrize("reason", ["eof", "signal", "seconds"])
def test_the_open_bucket_is_written_when_the_run_ends(tmp_path, reason):
    """A run shorter than one bucket still gives one row per series that has
    values: the end of the run closes the bucket like a segment break does."""
    sel = selection(tmp_path, bench(1))
    pipe = Pipeline(sel, 1, replay_start_ns=START_NS)
    lines = pipe.feed(stream(varying(50))) + pipe.finish(reason)
    rows = measurements(records(lines))
    assert [r["series"] for r in rows] == [
        "bench/m0.u1/voltage",
        "bench/m0.ch1/current",
        "bench/m0.ch1/power",
        "bench/m1.ch1/current",
        "bench/m1.ch1/power",
    ]
    assert rows[3]["n"] == 48 and rows[0]["n"] == 12
    assert summary_of(records(lines))["rows"] == 5


def test_the_means_are_quadratic_for_v_and_i_arithmetic_for_p(tmp_path):
    """One bucket of 1 s: I alternates 1 A / 2 A -> sqrt(2.5), not 1.5."""
    frames = varying(80)
    per_value, rows, _ = averaged(tmp_path, frames, 1)
    recs = measurements(records(rows))
    six_i = [r for r in recs if r["series"] == "bench/m1.ch1/current"]
    assert six_i[0]["value"] == pytest.approx(math.sqrt(2.5), rel=PRINTED)
    six_p = [r for r in recs if r["series"] == "bench/m1.ch1/power"]
    raw_p = [r["value"] for r in measurements(records(per_value), "bench/m1.ch1/power")]
    assert six_p[0]["value"] == pytest.approx(sum(raw_p) / len(raw_p), rel=PRINTED)
    assert six_p[0]["n"] == len(raw_p) == 78
    volts = [r for r in recs if r["series"] == "bench/m0.u1/voltage"]
    raw_u = [r["value"] for r in measurements(records(per_value), "bench/m0.u1/voltage")]
    # varying() edits master groups 0..19 (frames 0..78, phase 1); group 0 (frames
    # 0-2) is the segment start and its repeats. Frame 79 opens group 20 with the
    # default 230 V: a refreshed payload, emitted master only as the last
    # half-cycle of the segment (docs/output-formats.md, "Half-cycles").
    assert raw_u == [220.0, 240.0] * 9 + [220.0, 230.0]
    # sqrt((10 x 220^2 + 9 x 240^2 + 230^2) / 20) = sqrt(52765); arithmetic mean 229.5
    assert volts[0]["n"] == 20
    assert volts[0]["value"] == pytest.approx(math.sqrt(52765.0), rel=PRINTED)
    assert volts[0]["value"] == pytest.approx(
        math.sqrt(sum(u * u for u in raw_u) / len(raw_u)), rel=PRINTED
    )
    assert volts[0]["value"] != pytest.approx(sum(raw_u) / len(raw_u), rel=1e-6)
    assert volts[0]["value"] != pytest.approx(229.5, rel=1e-6)


def test_a_segment_break_closes_the_bucket(tmp_path):
    frames = varying(150, gap_at=50)  # the gap falls inside the 1 s bucket
    per_value, rows, _ = averaged(tmp_path, frames, 1)
    expected = expected_rows(per_value, 1)
    compare(rows, expected)
    by_series = defaultdict(list)
    for r in measurements(records(rows)):
        by_series[r["series"]].append((r["t"], r["segment"]))
    six = by_series["bench/m1.ch1/current"]
    assert six[0][0] == six[1][0] and (six[0][1], six[1][1]) == (0, 1)  # same t, two rows


def test_a_value_at_a_bucket_start_belongs_to_that_bucket(tmp_path):
    """Bucket k is [k/N, (k+1)/N). sampleCounts 25 x 157 + 75 x 156 = 15625 put the
    end of frame 99 exactly 1 s after the (whole-second) start: half-cycle 99
    opens bucket 1 at N = 1 and gives its rows their seq."""
    frames = steady(120, phase=1)  # master fresh at 3, 7, ..., 119
    for k, f in enumerate(frames[:100]):
        f.sample_count = 157 if k % 4 == 0 else 156
    per_value, rows, _ = averaged(tmp_path, frames, 1)
    at_1s = [r for r in measurements(records(per_value)) if r["seq"] == 99]
    assert {r["t"] for r in at_1s} == {float(expected_t(START_NS + 10**9))}
    second = [
        r for r in measurements(records(rows)) if r["t"] == float(expected_t(START_NS + 10**9))
    ]
    # master 99, 103, ..., 119 (6 values); 6I half-cycles 99..117 (19)
    assert [(r["series"], r["seq"], r["n"]) for r in second] == [
        ("bench/m0.u1/voltage", 99, 6),
        ("bench/m0.ch1/current", 99, 6),
        ("bench/m0.ch1/power", 99, 6),
        ("bench/m1.ch1/current", 99, 19),
        ("bench/m1.ch1/power", 99, 19),
    ]
    compare(rows, expected_rows(per_value, 1))


def test_no_value_no_row_master_at_100_rows_per_s(tmp_path):
    """At N > 25 a master series has buckets without a value: no row there."""
    per_value, rows, _ = averaged(tmp_path, varying(300), 100)
    master_values = measurements(records(per_value), "bench/m0.ch1/current")
    master_rows = measurements(records(rows), "bench/m0.ch1/current")
    assert len(master_rows) == len(master_values)
    assert {r["n"] for r in master_rows} == {1}
    six_rows = measurements(records(rows), "bench/m1.ch1/current")
    assert len(six_rows) > 2 * len(master_rows)


def test_flags_are_the_union_of_the_bucket(tmp_path):
    frames = varying(120)
    frames[50].set_p(1, 1, 400.0)  # > 230 V x 1 A x 1.05 at frame 48's voltage... flagged
    frames[50].set_i(1, 1, 1.0)
    per_value, rows, _ = averaged(tmp_path, frames, 1)
    flagged_raw = [r for r in measurements(records(per_value), "bench/m1.ch1/power") if r["flags"]]
    assert [r["seq"] for r in flagged_raw if "PHYSICS" in r["flags"]] == [48]
    six_p = measurements(records(rows), "bench/m1.ch1/power")
    assert "PHYSICS" in six_p[0]["flags"]
    assert "UNCONFIRMED" in six_p[-1]["flags"]  # the last frame of the capture
    compare(rows, expected_rows(per_value, 1))


def test_events_come_after_the_rows_of_their_bucket(tmp_path):
    frames = varying(300)
    frames[150].sample_count = 140
    _, rows, _ = averaged(tmp_path, frames, 10)
    recs = records(rows)
    (event,) = events(recs, "frames_invalid")
    at = recs.index(event)
    event_t = t_us(rows[at]) * 1000
    bucket_t = expected_t(bucket_start_ns_ref(bucket_of(event_t, 10), 10))
    rows_of_bucket = [
        n
        for n, line in enumerate(rows)
        if records([line])[0]["record"] == "measurement" and line.startswith(f'{{"t":{bucket_t},')
    ]
    assert rows_of_bucket and max(rows_of_bucket) < at
    stamps = [t_us(line) for line in rows]
    assert stamps == sorted(stamps)


def test_legacy_rows(tmp_path):
    """Legacy -s: one line per bucket, the quadratic mean of the current in mA."""
    frames = varying(300)
    per_value, rows, _ = averaged(tmp_path, frames, 10, fmt="legacy", ids=["m1.ch1"])
    expected = [r for r in expected_rows(per_value, 10) if r["series"] == "bench/m1.ch1/current"]
    assert rows == [f"{r['t']} ; {r['value'] * 1000:.4f}" for r in expected]


def test_the_summary_counts_values_and_rows(tmp_path):
    frames = varying(300)
    per_value, rows, pipe = averaged(tmp_path, frames, 10)
    plain = summary_of(records(per_value))
    summary = summary_of(records(rows))
    assert summary["values"] == plain["values"]
    row_recs = measurements(records(rows))
    assert summary["rows"] == len(row_recs)
    assert sum(r["n"] for r in row_recs) == summary["values"]["emitted"]


# --------------------------------------------------------------------------- limits


@pytest.mark.parametrize("n", [1, 2, 25, 99, 100])
def test_accepted_rates(n):
    Averager(n)


@pytest.mark.parametrize("n", [0, -1, 101, 1000])
def test_refused_rates(n):
    with pytest.raises(UsageError):
        Averager(n)


@pytest.mark.parametrize("n", [0, -1, 101])
def test_the_pipeline_refuses_a_rate_outside_1_to_100(tmp_path, n):
    """N is 1..100; omitted (None) is every value. 0 is not "omitted"."""
    sel = selection(tmp_path, bench(1))
    with pytest.raises(UsageError):
        Pipeline(sel, n, replay_start_ns=START_NS)


@pytest.mark.parametrize(
    ("bucket", "n", "ns"),
    [
        (0, 1, 0),
        (0, 7, 0),
        (1, 3, 333_333_334),
        (2, 3, 666_666_667),
        (3, 3, 1_000_000_000),
        (1, 7, 142_857_143),
        (5, 10, 500_000_000),
        (1, 100, 10_000_000),
        (1_791_273_445 * 3 + 1, 3, 1_791_273_445_333_333_334),
    ],
)
def test_bucket_start_is_rounded_up_to_the_ns(bucket, n, ns):
    assert bucket_start_ns(bucket, n) == ns


def test_row_times_print_truncated(tmp_path):
    """N = 3: bucket starts at x.333333334 s and x.666666667 s print .333333 and .666666."""
    per_value, rows, _ = averaged(tmp_path, varying(300), 3)
    texts = {
        line.split(",", 1)[0].removeprefix('{"t":') for line in rows if '"measurement"' in line
    }
    fractions = {t.split(".")[1] for t in texts}
    assert fractions <= {"000000", "333333", "666666"} and "666666" in fractions
