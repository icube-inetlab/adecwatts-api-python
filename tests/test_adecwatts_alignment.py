"""Half-cycle alignment: master j + 6I j + 2 share one ``t`` and one ``seq``.

docs/output-formats.md, "Half-cycles": the master payload of frame j and the 6I
values of frame j + 2 describe the same half-cycle and are emitted with frame
j's ``t`` and ``seq``; a master repeat is never emitted; the last two
half-cycles of a segment carry master values only. "Ordering": the lines of a
half-cycle are contiguous, voltages by phase first, then the channels in
configuration order, current before power; ``t`` never decreases.
"""

import pytest
from adecwatts_streams import (
    bench,
    channel,
    device,
    fixture,
    master,
    master_power,
    measurements,
    records,
    replay,
    selection,
    six_power,
    steady,
    stream,
    t_us,
    values,
)

FULL_ORDER = ["bench/m0.u1/voltage"] + [
    f"bench/m{m}.ch{c}/{q}" for m in range(3) for c in (1, 2) for q in ("current", "power")
]


def test_one_half_cycle_one_t_one_seq_contiguous_and_ordered(tmp_path):
    sel = selection(tmp_path, bench(2, indices=(1, 2)))
    lines, _ = replay(sel, stream(steady(60, blocks=3)))
    meas = [
        (n, line, rec)
        for n, (line, rec) in enumerate(zip(lines, records(lines)))
        if rec["record"] == "measurement"
    ]
    by_seq: dict[int, list] = {}
    for n, line, rec in meas:
        by_seq.setdefault(rec["seq"], []).append((n, line, rec))
    for seq, group in by_seq.items():
        positions = [n for n, _, _ in group]
        assert positions == list(range(positions[0], positions[0] + len(group))), (
            f"seq {seq} not contiguous"
        )
        assert len({t_us(line) for _, line, _ in group}) == 1, f"seq {seq}: several t"
        order = [rec["series"] for _, _, rec in group]
        assert order == [s for s in FULL_ORDER if s in order], f"seq {seq}: {order}"
    # fresh master half-cycles carry every series, the others the 6I series only
    assert [rec["series"] for _, _, rec in by_seq[8]] == FULL_ORDER
    assert [rec["series"] for _, _, rec in by_seq[9]] == FULL_ORDER[5:]
    stamps = [t_us(line) for line in lines]
    assert stamps == sorted(stamps)


def test_6I_values_of_frame_k_take_the_seq_of_frame_k_minus_2(tmp_path):
    sel = selection(tmp_path, bench(2))
    recs = records(replay(sel, stream(steady(40, blocks=3)))[0])
    for b in (1, 2):
        assert values(recs, f"bench/m{b}.ch1/power") == {s: six_power(s + 2, b) for s in range(38)}
    assert values(recs, "bench/m0.ch1/power") == {j: master_power(j // 4) for j in range(4, 40, 4)}


def test_master_and_6I_of_one_half_cycle_share_t(tmp_path):
    sel = selection(tmp_path, bench(1))
    lines, _ = replay(sel, stream(steady(40)))
    t_of: dict[tuple[str, int], int] = {}
    for line, rec in zip(lines, records(lines)):
        if rec["record"] == "measurement":
            t_of[(rec["series"], rec["seq"])] = t_us(line)
    for j in range(4, 38, 4):
        assert t_of[("bench/m0.ch1/current", j)] == t_of[("bench/m1.ch1/current", j)]
        assert t_of[("bench/m0.u1/voltage", j)] == t_of[("bench/m1.ch1/power", j)]


def test_master_repeats_are_never_emitted(tmp_path):
    """t1.4 (master only): the payload changes at frames 3, 7, ..., 39 (audit)."""
    sel = selection(tmp_path, device([master([channel(1, "A"), channel(2, "B")])]))
    recs = records(replay(sel, fixture("t1.4_head40.bin"))[0])
    fresh = [3, 7, 11, 15, 19, 23, 27, 31, 35, 39]
    for s in ("bench/m0.u1/voltage", "bench/m0.ch1/current", "bench/m0.ch2/power"):
        assert sorted(values(recs, s)) == fresh
    assert len(measurements(recs)) == 10 * 5


@pytest.mark.parametrize(("n", "phase"), [(41, 0), (42, 3)])  # the last frame is fresh
def test_the_last_two_half_cycles_carry_master_values_only(tmp_path, n, phase):
    sel = selection(tmp_path, bench(1))
    frames = steady(n, phase=phase)
    recs = records(replay(sel, stream(frames))[0])
    fresh = [k for k in range(1, n) if (k + phase) % 4 == 0]
    assert max(values(recs, "bench/m1.ch1/current")) == n - 3
    assert sorted(values(recs, "bench/m0.ch1/current")) == fresh
    last_two = {r["series"] for r in measurements(recs) if r["seq"] >= n - 2}
    assert last_two == {"bench/m0.u1/voltage", "bench/m0.ch1/current", "bench/m0.ch1/power"}


def test_the_last_two_half_cycles_of_a_segment_before_a_gap(tmp_path):
    sel = selection(tmp_path, bench(1))
    frames = steady(40, phase=2)  # master fresh at 2, 6, 10, 14, 18, 22, ...
    for f in frames[20:]:
        f.frame_id += 5
    recs = records(replay(sel, stream(frames))[0])
    # frame 20 opens segment 1 (cannot tell fresh from stale); 22 is the next refresh
    assert set(values(recs, "bench/m0.ch1/current")) == {2, 6, 10, 14, 18, 22, 26, 30, 34, 38}
    six = set(values(recs, "bench/m1.ch1/current"))
    assert {18, 19} & six == set() and 17 in six and 20 in six
    assert [r["series"] for r in measurements(recs) if r["seq"] == 18] == [
        "bench/m0.u1/voltage",
        "bench/m0.ch1/current",
        "bench/m0.ch1/power",
    ]


# --------------------------------------------------------------------------- bench_k3_lag


@pytest.fixture(scope="module")
def k3_lag(tmp_path_factory):
    """bench_k3_lag_20690: monitor A on ch1 of every module, switched on then off."""
    sel = selection(tmp_path_factory.mktemp("k3"), bench(3, indices=(1, 2)))
    lines, _ = replay(sel, fixture("bench_k3_lag_20690.bin"))
    return lines, records(lines)


def currents(recs, m: int, c: int = 1) -> dict[int, float]:
    return values(recs, f"bench/m{m}.ch{c}/current")


def test_monitor_a_agrees_across_the_four_modules_at_each_seq(k3_lag):
    """Master and 6I measure the same load: at one seq they agree within 6 %. A
    lag of 0, 1 or 3 frames instead of 2 puts them up to 38 % apart (on the edges)."""
    _, recs = k3_lag
    master_i = currents(recs, 0)
    assert len(master_i) == 48  # the audit's master_changes: frames 1, 5, ..., 189
    for seq, ref in master_i.items():
        if seq >= 188:  # the last two half-cycles: master only
            continue
        for m in (1, 2, 3):
            got = currents(recs, m)[seq]
            assert abs(got - ref) / ref < 0.06, (seq, m, got, ref)


def test_the_load_edges_land_on_the_same_seq_on_every_module(k3_lag):
    _, recs = k3_lag
    for m in range(4):
        on = sorted(s for s, v in currents(recs, m).items() if v >= 0.11)
        assert on[0] == 21, (m, on[:3])
        assert on[-1] == 165, (m, on[-3:])
        assert all(currents(recs, m)[s] >= 0.11 for s in currents(recs, m) if 21 <= s <= 165)


def test_k3_lag_t_never_decreases_and_one_seq_one_t(k3_lag):
    lines, recs = k3_lag
    stamps = [t_us(line) for line in lines]
    assert stamps == sorted(stamps)
    t_by_seq: dict[int, set[int]] = {}
    for line, rec in zip(lines, recs):
        if rec["record"] == "measurement":
            t_by_seq.setdefault(rec["seq"], set()).add(t_us(line))
    assert all(len(ts) == 1 for ts in t_by_seq.values())
    # seq 188: a stale master and no 6I frame 190; seq 189: the fresh last master
    assert sorted(t_by_seq) == list(range(188)) + [189]
