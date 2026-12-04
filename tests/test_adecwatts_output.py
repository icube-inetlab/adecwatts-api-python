"""Output formats (docs/output-formats.md): legacy strings, rich schema v1, the run
and summary records, ordering and the accounting invariants.
"""

import json
import math
import re

import adecwatts
import pytest
from adecwatts.config import load_config
from adecwatts.errors import ConfigError
from adecwatts.output.legacy import format_time
from adecwatts.output.rich import format_value
from adecwatts.pipeline import Pipeline
from adecwatts.protocol.codec import decode
from adecwatts.protocol.framing import Framer
from adecwatts_streams import (
    MASTER_SN,
    NS_PER_SAMPLE,
    START_NS,
    FakeClock,
    audit_reference,
    bench,
    channel,
    device,
    event_counts,
    expected_t,
    fixture,
    flip,
    master,
    measurements,
    records,
    replay,
    run_cli,
    selection,
    six_i,
    steady,
    stream,
    summary_of,
    t_us,
    write_config,
)

KEYS = [
    "t", "v", "record", "series", "device", "module", "kind", "module_sn", "channel", "name",
    "phase", "quantity", "unit", "value", "n", "seq", "segment", "flags",
]  # fmt: skip
RUN_KEYS = {
    "driver", "driver_version", "format", "device", "device_sn", "mains_hz", "rows_per_s",
    "timestamp", "modules", "channels", "series",
}  # fmt: skip
UNITS = {"voltage": "V", "current": "A", "power": "W"}
NON_JSON_NUMBER = re.compile(r"[:\[,]\s*-?(NaN|Infinity)\b")  # as a value, not inside a text
CAPTURES = {
    "t1.4_head40.bin": device([master([channel(1, "A b0"), channel(2, "B b0")])]),
    "t1.6_cap0_head.bin": device([master([channel(1, "A b0"), channel(2, "B b0")])]),
    "t2.1_head40.bin": bench(1, indices=(1, 2)),
    "bench_cut_34855.bin": bench(1, indices=(1, 2)),
    "bench_k3_lag_20690.bin": bench(3, indices=(1, 2)),
    "bench_k3_missing22_626000.bin": bench(3, indices=(1, 2)),
}


# --------------------------------------------------------------------------- numbers


@pytest.mark.parametrize(
    ("t_ns", "text"),
    [
        (0, "0.000000"),
        (999, "0.000000"),
        (1_000, "0.000001"),
        (1_791_273_445_216_231_999, "1791273445.216231"),
        (1_791_273_445_999_999_999, "1791273445.999999"),
        (1_791_273_446_000_000_000, "1791273446.000000"),
        (1_791_273_445_000_000_500, "1791273445.000000"),
    ],
)
def test_time_is_truncated_to_the_microsecond(t_ns, text):
    assert format_time(t_ns) == text


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (230.0, "230.0"),
        (1e-05, "1e-05"),
        (0.182702, "0.182702"),
        (0.0, "0.0"),
        (-2.5, "-2.5"),
        (1.0, "1.0"),
        (1234567.8, "1234568.0"),
        (12345678.0, "1.234568e+07"),
        (1e16, "1e+16"),
        (230.21729, "230.2173"),
        (-0.000123456789, "-0.0001234568"),
    ],
)
def test_values_use_7_significant_digits_and_read_as_floats(value, text):
    out = format_value(value)
    assert out == text
    parsed = json.loads(out)
    assert isinstance(parsed, float) and parsed == float(f"{value:.7g}")


# --------------------------------------------------------------------------- legacy

LEGACY = re.compile(r"(\d+)\.(\d{6}) ; (-?\d+\.\d{4})")


def test_legacy_lines_of_a_capture(tmp_path):
    """t2.1, legacy m1.ch2: one line per 6I value, `<t> ; <Irms mA, 4 decimals>`,
    t = start + device clock, Irms = sqrt(I / 156) of frame seq + 2."""
    ref = audit_reference()["t2.1_head40.bin"]
    sel = selection(tmp_path, bench(1, indices=(1, 2)), "legacy", ["m1.ch2"])
    start = START_NS + 999_999  # a sub-microsecond start: truncation shows
    lines, pipe = replay(sel, fixture("t2.1_head40.bin"), start_ns=start)
    framer = Framer()
    raws = [decode(f.data) for f in framer.feed(fixture("t2.1_head40.bin")) + framer.close()]
    ends, total = [], 0
    for c in ref["sample_counts"]:
        total += c * NS_PER_SAMPLE
        ends.append(total)
    expected = [
        f"{expected_t(start + ends[seq])} ; {math.sqrt(raws[seq + 2].i_sums[7] / 156) * 1000:.4f}"
        for seq in range(38)
    ]
    assert lines == expected
    assert lines[0].startswith("1791273445.010983 ; ")  # .010983999 truncated, not rounded
    assert pipe.summary["rows"] == 38 and pipe.summary["end_reason"] == "eof"


def test_legacy_master_channel_has_fresh_values_only(tmp_path):
    dev = device([master([channel(1, "A"), channel(2, "B")])])
    sel = selection(tmp_path, dev, "legacy", ["m0.ch2"])
    lines, _ = replay(sel, fixture("t1.4_head40.bin"))
    assert len(lines) == 10  # audit master_changes: 3, 7, ..., 39
    assert all(LEGACY.fullmatch(line) for line in lines)


def test_legacy_writes_nothing_without_data(tmp_path):
    sel = selection(tmp_path, bench(1), "legacy", ["m1.ch1"])
    pipe = Pipeline(sel, replay_start_ns=START_NS)
    assert pipe.feed(b"\x00\x01\x02") == []
    assert pipe.finish("eof") == []
    assert pipe.summary["frames"]["accepted"] == 0 and pipe.summary["rows"] == 0


def test_legacy_current_in_milliamps(tmp_path):
    frames = steady(20)
    for f in frames:
        f.i[6] = 156 * 0.182702**2
    sel = selection(tmp_path, bench(1), "legacy", ["m1.ch1"])
    lines, _ = replay(sel, stream(frames))
    expected_ma = math.sqrt(struct_f32(156 * 0.182702**2) / 156) * 1000
    assert {line.split(" ; ")[1] for line in lines} == {f"{expected_ma:.4f}"} == {"182.7020"}


def struct_f32(x: float) -> float:
    import struct

    return struct.unpack("<f", struct.pack("<f", x))[0]


# --------------------------------------------------------------------------- rich


@pytest.fixture(scope="module", params=sorted(CAPTURES))
def capture_run(request, tmp_path_factory):
    name = request.param
    sel = selection(tmp_path_factory.mktemp("cap"), CAPTURES[name])
    lines, pipe = replay(sel, fixture(name))
    return name, sel, lines, records(lines), pipe


def test_every_line_is_json_shorter_than_64_kib_with_t_first(capture_run):
    _, _, lines, recs, _ = capture_run
    for line in lines:
        assert len(line.encode()) < 65536
        assert "\n" not in line and not NON_JSON_NUMBER.search(line)
        t_us(line)  # t first, 6 decimals, then v and record
    assert recs[0]["record"] == "run" and recs[-1]["record"] == "summary"
    assert [r["record"] for r in recs[1:-1]] == [
        r for r in (x["record"] for x in recs[1:-1]) if r in ("measurement", "event")
    ]


def test_t_never_decreases(capture_run):
    _, _, lines, _, _ = capture_run
    stamps = [t_us(line) for line in lines]
    assert stamps == sorted(stamps)


def test_measurement_keys_types_and_units(capture_run):
    _, sel, lines, recs, _ = capture_run
    for line, r in zip(lines, recs):
        if r["record"] != "measurement":
            continue
        assert list(r) == KEYS
        assert (r["v"], r["device"]) == (1, "bench")
        assert isinstance(r["value"], float) and math.isfinite(r["value"])
        assert re.search(r'"value":-?[0-9.e+-]*[.e][0-9e+-]*,"n"', line), line
        for key in ("module", "phase", "n", "seq", "segment"):
            assert type(r[key]) is int
        assert r["n"] == 1
        assert r["unit"] == UNITS[r["quantity"]]
        assert r["flags"] == sorted(r["flags"]) and set(r["flags"]) <= {"PHYSICS", "UNCONFIRMED"}
        module = next(m for m in sel.device.modules if m.id == r["module"])
        assert (r["kind"], r["module_sn"]) == (module.kind, module.serial_number)
        if r["quantity"] == "voltage":
            assert r["channel"] is None and r["module"] == 0
            assert r["name"] == f"U{r['phase']}"
            assert r["series"] == f"bench/m0.u{r['phase']}/voltage"
        else:
            ch = next(c for c in module.channels if c.index == r["channel"])
            assert (r["name"], r["phase"]) == (ch.name, ch.phase)
            assert r["series"] == f"bench/m{r['module']}.ch{r['channel']}/{r['quantity']}"


def test_the_run_record(capture_run):
    _, sel, lines, recs, _ = capture_run
    run = recs[0]
    assert list(run)[:3] == ["t", "v", "record"] and set(run) - {"t", "v", "record"} == RUN_KEYS
    assert (run["driver"], run["driver_version"], run["format"]) == (
        "adecwatts",
        adecwatts.__version__,
        "rich",
    )
    assert (run["device"], run["device_sn"], run["mains_hz"], run["rows_per_s"]) == (
        "bench",
        MASTER_SN,
        50,
        None,
    )
    ts = run["timestamp"]
    assert set(ts) == {"method", "clock", "pps_ptp"}
    assert ts["clock"] == "host" and ts["pps_ptp"] is False and isinstance(ts["method"], str)
    assert run["modules"] == [
        {"module": m.id, "kind": m.kind, "module_sn": m.serial_number, "block": m.block}
        for m in sel.device.modules
    ]
    assert [c["channel_id"] for c in run["channels"]] == [ref.id for ref in sel.channels]
    for c, ref in zip(run["channels"], sel.channels):
        assert set(c) == {"channel_id", "module", "channel", "name", "phase", "group", "tags"}
        assert (c["module"], c["channel"], c["name"], c["phase"]) == (
            ref.module.id,
            ref.channel.index,
            ref.channel.name,
            ref.channel.phase,
        )
    assert [s["series"] for s in run["series"]] == [s.id for s in sel.series]
    for s in run["series"]:
        assert set(s) == {"series", "quantity", "unit", "channel_id", "phase"}
        assert s["unit"] == UNITS[s["quantity"]]
        assert (s["channel_id"] is None) == (s["quantity"] == "voltage")


def test_the_run_record_carries_the_configured_channels_and_series(tmp_path):
    """docs/output-formats.md, "run": the selected channels with their phase, group
    and tags, and the series in output order with their channel and phase."""
    d = device(
        [
            master([channel(1, "A b0", phase=2, group="desk", tags=["screen", "pc"])]),
            six_i(1, "04001121", [channel(3, "C b1", phase=3)]),
        ]
    )
    sel = selection(tmp_path, d)
    run = records(Pipeline(sel, 10, clock=FakeClock()).finish("eof"))[0]
    assert run["rows_per_s"] == 10
    assert run["modules"] == [
        {"module": 0, "kind": "master-tri", "module_sn": MASTER_SN, "block": 0},
        {"module": 1, "kind": "6I", "module_sn": "04001121", "block": 1},
    ]
    assert run["channels"] == [
        {
            "channel_id": "m0.ch1",
            "module": 0,
            "channel": 1,
            "name": "A b0",
            "phase": 2,
            "group": "desk",
            "tags": ["screen", "pc"],
        },
        {
            "channel_id": "m1.ch3",
            "module": 1,
            "channel": 3,
            "name": "C b1",
            "phase": 3,
            "group": None,
            "tags": [],
        },
    ]
    keys = ("series", "quantity", "unit", "channel_id", "phase")
    assert run["series"] == [
        dict(zip(keys, row))
        for row in [
            ("bench/m0.u2/voltage", "voltage", "V", None, 2),
            ("bench/m0.u3/voltage", "voltage", "V", None, 3),
            ("bench/m0.ch1/current", "current", "A", "m0.ch1", 2),
            ("bench/m0.ch1/power", "power", "W", "m0.ch1", 2),
            ("bench/m1.ch3/current", "current", "A", "m1.ch3", 3),
            ("bench/m1.ch3/power", "power", "W", "m1.ch3", 3),
        ]
    ]


def test_the_summary_and_its_invariants(capture_run):
    name, sel, lines, recs, pipe = capture_run
    summary = summary_of(recs)
    assert list(summary)[:3] == ["t", "v", "record"]
    body = {k: v for k, v in summary.items() if k not in ("t", "v", "record", "device")}
    accounting = json.loads(json.dumps(pipe.summary))
    accounting.pop("device", None)
    assert body == accounting
    for key in (
        "device", "end_reason", "frames", "bytes", "rejected", "values", "rows", "events",
        "queue", "port_silences", "timing",
    ):  # fmt: skip
        assert key in summary, key
    assert set(summary["frames"]) >= {
        "accepted", "unconfirmed", "missing", "duplicates", "segments", "master_fresh",
        "master_stale", "invalid",
    }  # fmt: skip
    assert set(summary["bytes"]) >= {"in", "framed", "skipped", "pending", "dropped"}
    assert set(summary["values"]) >= {"emitted", "stale", "suppressed", "flagged"}
    assert set(summary["timing"]) >= {"device_s", "shifted_segments", "shifted_ns"}
    assert "open_garbage" in summary["rejected"]
    assert summary["end_reason"] == "eof" and summary["device"] == "bench"
    b = summary["bytes"]
    assert b["in"] == len(fixture(name)) == b["framed"] + b["skipped"] + b["pending"]
    assert b["pending"] == 0
    ref = audit_reference()[name]
    assert summary["frames"]["accepted"] == ref["frames"]
    v = summary["values"]
    accounted = v["emitted"] + v["stale"] + sum(v["suppressed"].values())
    assert accounted == ref["frames"] * len(sel.series)
    assert summary["rows"] == v["emitted"] == len(measurements(recs))
    assert summary["events"] == dict(event_counts(recs))
    if not any(summary["frames"]["invalid"].values()):  # bench_cut: refreshes in the cut
        assert summary["frames"]["master_fresh"] == len(ref["master_changes"])
        # every other frame repeats the previous payload, but frame 0 (one segment:
        # it can tell neither)
        assert summary["frames"]["segments"] == 1
        assert summary["frames"]["master_stale"] == ref["frames"] - 1 - len(ref["master_changes"])


def test_the_values_of_a_capture(tmp_path):
    """t2.1 rich: the 6I values at seq s are frame s + 2's, the master's frame s's,
    decoded with 156 (sums verified against the audit in test_adecwatts_decode)."""
    sel = selection(tmp_path, bench(1, indices=(1, 2)))
    recs = records(replay(sel, fixture("t2.1_head40.bin"))[0])
    framer = Framer()
    raws = [decode(f.data) for f in framer.feed(fixture("t2.1_head40.bin")) + framer.close()]
    for r in measurements(recs):
        k = r["seq"] + (2 if r["module"] == 1 else 0)
        raw = raws[k]
        if r["quantity"] == "voltage":
            want = math.sqrt(raw.u_sums[r["phase"] - 1] / 156)
        else:
            col = 6 * r["module"] + r["channel"] - 1
            if r["quantity"] == "current":
                want = math.sqrt(raw.i_sums[col] / 156)
            else:
                want = raw.p_sums[col] / 156
        assert r["value"] == pytest.approx(want, rel=6e-7, abs=1e-12)
        assert r["value"] == float(f"{want:.7g}")


# --------------------------------------------------------------------------- edge cases


def test_a_run_with_no_byte_writes_run_and_summary(tmp_path):
    sel = selection(tmp_path, bench(1))
    pipe = Pipeline(sel, clock=FakeClock())
    lines = pipe.finish("eof")
    run, summary = records(lines)
    assert (run["record"], summary["record"]) == ("run", "summary")
    assert summary["frames"]["accepted"] == 0 and summary["rows"] == 0
    assert summary["bytes"]["in"] == 0 and summary["events"] == {}
    assert t_us(lines[0]) <= t_us(lines[1])
    assert pipe.finish("eof") == []


def test_garbage_only_writes_no_event(tmp_path):
    sel = selection(tmp_path, bench(1))
    bad = flip(steady(1)[0].bytes(), 30)
    lines, pipe = replay(sel, b"\x00" * 100 + bad + b"\x11" * 50)
    recs = records(lines)
    assert [r["record"] for r in recs] == ["run", "summary"]
    s = summary_of(recs)
    assert s["bytes"]["in"] == 100 + len(bad) + 50 == s["bytes"]["skipped"]
    assert s["rejected"].get("crc", 0) + s["rejected"]["open_garbage"] >= 1
    # no frame came: every reject is open garbage (docs/output-formats.md, "summary")
    assert (s["rejected"]["crc"], s["rejected"]["open_garbage"]) == (1, 1)
    assert sum(n for k, n in s["rejected"].items() if k != "open_garbage") == 1
    assert s["frames"]["accepted"] == 0 and s["events"] == {}


def test_open_garbage_without_any_frame_counts_every_reject(tmp_path):
    """No frame at all: a bad CRC, a false sync with a bad len (0) and a frame cut
    at the end (truncated) are all rejects before the first frame: open_garbage 3,
    no event."""
    sel = selection(tmp_path, bench(1))
    whole = steady(2)
    bad = flip(whole[0].bytes(), 30)
    false_sync = b"\xfe\xfd\xfc\xfb\x00\x00" + b"\x11" * 10
    cut = whole[1].bytes()[:60]
    lines, pipe = replay(sel, bad + false_sync + cut)
    recs = records(lines)
    assert [r["record"] for r in recs] == ["run", "summary"]
    s = summary_of(recs)
    rejected = {k: n for k, n in s["rejected"].items() if n}
    assert rejected == {"bad_len": 1, "crc": 1, "truncated": 1, "open_garbage": 3}
    assert s["bytes"]["skipped"] == len(bad) + len(false_sync) + len(cut) == s["bytes"]["in"]
    assert pipe.summary["rejected"]["open_garbage"] == 3


@pytest.mark.parametrize("reason", ["seconds", "signal", "eof", "port_lost", "error"])
def test_the_end_reason_is_reported(tmp_path, reason):
    sel = selection(tmp_path, bench(1))
    pipe = Pipeline(sel, clock=FakeClock())
    lines = pipe.finish(reason)
    assert summary_of(records(lines))["end_reason"] == reason == pipe.summary["end_reason"]


def test_nan_sums_never_reach_the_output(tmp_path):
    frames = steady(40, blocks=3)
    for f in frames[10:20]:
        f.i[12:18] = [math.nan] * 6
        f.p[12:18] = [math.inf] * 6
    for f in frames[24:28]:
        f.u[0] = math.nan
    lines, _ = replay(selection(tmp_path, bench(2)), stream(frames))
    for line in lines:
        assert not NON_JSON_NUMBER.search(line), line
    records(lines)  # parse_constant refuses NaN / Infinity


def test_the_largest_run_record_stays_under_64_kib(tmp_path):
    sns = [f"040011{n}" for n in range(21, 29)]
    tags = [f"{n}" * 32 for n in range(8)]

    def chans(m: int, indices, fill: str) -> list[dict]:
        return [
            channel(i, f"m{m}-{i}".ljust(64, fill), phase=1 + i % 3, group=fill * 64, tags=tags)
            for i in indices
        ]

    mods = [master(chans(0, (1, 2, 3), "x"))]
    mods += [six_i(b + 1, sn, chans(b + 1, range(1, 7), "y")) for b, sn in enumerate(sns)]
    sel = selection(tmp_path, device(mods, name="n" * 64))
    pipe = Pipeline(sel, clock=FakeClock())
    lines = pipe.finish("eof")
    assert len(sel.series) == 3 + 51 * 2
    for line in lines:
        assert len(line.encode()) < 65536
    assert len(records(lines)[0]["channels"]) == 51


# --------------------------------------------------------------------------- byte limits
# configuration.md limits names and groups to 64 UTF-8 bytes and tags to 32, so that
# any configuration the loader accepts gives a run record under 64 KiB ("Every line
# is shorter than 64 KiB"). The worst cases: a full chain (master-tri + 8 6I = 51
# channels), 8 tags each, every text at its byte maximum, filled with what JSON
# writes longest per byte (`\` and `"`, escaped to 2 bytes) or with multi-byte
# characters (written as UTF-8, not escaped).

FULL_CHAIN_SNS = tuple(f"040011{n}" for n in range(21, 29))
FOUR = "\U0001f600"  # 4 bytes in UTF-8
THREE = "€"
TWO = "é"
ESCAPED = ("\\", '"')


def escaped_id(n: int, width: int) -> str:
    """A text of ``width`` characters, each escaped in JSON, unique for each n."""
    return "".join(ESCAPED[(n >> b) & 1] for b in range(width))


def full_chain(
    name_of,
    group: str,
    tags_of,
    *,
    ids: tuple[int, ...] = tuple(range(1, 9)),
    sns: tuple[str, ...] = FULL_CHAIN_SNS,
    master_sn: str = MASTER_SN,
) -> dict:
    """master-tri (ch1..3) + 8 6I (ch1..6): channel k (0..50, config order) gets
    ``name_of(k)``, ``group`` and ``tags_of(k)``; device name and port at their limits;
    the 6I ids and serial numbers, and the master's, as given."""
    mods: list[dict] = []
    k = 0
    for b in range(9):
        chans = []
        for i in (1, 2, 3) if b == 0 else range(1, 7):
            chans.append(channel(i, name_of(k), phase=1 + i % 3, group=group, tags=tags_of(k)))
            k += 1
        mods.append(master(chans, sn=master_sn) if b == 0 else six_i(ids[b - 1], sns[b - 1], chans))
    return device(mods, name="n" * 64, sn=master_sn, port="/" + "p" * 4095)


# fill -> (name of channel k: 64 B, group: 64 B, tags of channel k: 8 x 32 B)
AT_THE_BYTE_LIMITS = {
    "backslash": (
        lambda k: escaped_id(k, 6) + "\\" * 58,
        "\\" * 64,
        lambda k: [escaped_id(j, 3) + "\\" * 29 for j in range(8)],
    ),
    "quote": (
        lambda k: escaped_id(k, 6) + '"' * 58,
        '"' * 64,
        lambda k: [escaped_id(j, 3) + '"' * 29 for j in range(8)],
    ),
    "4-byte": (
        lambda k: chr(0x1F600 + k) + FOUR * 15,
        FOUR * 16,
        lambda k: [chr(0x1F600 + j) + FOUR * 7 for j in range(8)],
    ),
    "3-byte": (
        lambda k: chr(0x4E00 + k) + THREE * 20 + "x",
        THREE * 21 + "x",
        lambda k: [chr(0x4E00 + j) + THREE * 9 + "xx" for j in range(8)],
    ),
    "2-byte": (
        lambda k: chr(0x100 + k) + TWO * 31,
        TWO * 32,
        lambda k: [chr(0x100 + j) + TWO * 15 for j in range(8)],
    ),
}


def assert_at_the_byte_limits(fill: str) -> None:
    """The premise of the worst case: every text printable and exactly at its limit."""
    name_of, group, tags_of = AT_THE_BYTE_LIMITS[fill]
    texts = [group] + [name_of(k) for k in range(51)]
    assert all(t.isprintable() and len(t.encode()) == 64 for t in texts)
    assert len({name_of(k) for k in range(51)}) == 51
    for k in range(51):
        tags = tags_of(k)
        assert len(set(tags)) == 8
        assert all(t.isprintable() and len(t.encode()) == 32 for t in tags)


@pytest.mark.parametrize("fill", list(AT_THE_BYTE_LIMITS))
def test_any_accepted_config_keeps_the_run_record_under_64_kib(tmp_path, fill):
    assert_at_the_byte_limits(fill)
    name_of, group, tags_of = AT_THE_BYTE_LIMITS[fill]
    sel = selection(tmp_path, full_chain(name_of, group, tags_of))  # accepted at load
    assert len(sel.series) == 3 + 51 * 2
    pipe = Pipeline(sel, clock=FakeClock())
    lines = pipe.finish("eof")  # the run record is built here: no ValueError
    assert [len(line.encode("utf-8")) < 65536 for line in lines] == [True, True]
    run = records(lines)[0]
    assert run["record"] == "run"
    assert [(c["name"], c["group"], c["tags"]) for c in run["channels"]] == [
        (name_of(k), group, tags_of(k)) for k in range(51)
    ]


@pytest.mark.parametrize("fill", ["backslash", "4-byte"])
def test_replay_writes_the_largest_run_record(tmp_path, fill):
    """The same through the command: an empty capture gives the run and summary
    records, exit 0, every line (with its newline) within 64 KiB."""
    cfg = write_config(tmp_path, full_chain(*AT_THE_BYTE_LIMITS[fill]))
    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    target = tmp_path / "out.ndjson"
    out = run_cli("replay", str(empty), "--config", str(cfg), "-o", str(target))
    assert out.returncode == 0, out.stderr
    raw = target.read_bytes()
    assert raw.endswith(b"\n")
    lines = raw[:-1].split(b"\n")
    assert [len(line) + 1 <= 65536 for line in lines] == [True, True]
    recs = records([line.decode("utf-8") for line in lines])
    assert [r["record"] for r in recs] == ["run", "summary"]
    assert len(recs[0]["channels"]) == 51


def test_the_config_that_overflowed_the_run_record_is_refused_at_load(tmp_path):
    """64 four-byte characters per name and group and 32 per tag (4 x the byte
    limits) were accepted when the limits counted characters; the run record then
    went over 65535 bytes (ValueError at the first line). It is refused at load."""
    d = full_chain(
        lambda k: chr(0x1F600 + k) + FOUR * 63,
        FOUR * 64,
        lambda k: [chr(0x1F600 + j) + FOUR * 31 for j in range(8)],
    )
    path = write_config(tmp_path, d)
    with pytest.raises(ConfigError) as info:
        load_config(path)
    message = str(info.value)
    at_a_text = re.compile(
        rf"{re.escape(str(path))}: device\[0\]\.module\[\d\]\.channels\[\d\]\."
        r"(name|group|tags(\[\d\])?): "
    )
    assert at_a_text.match(message), message
    assert "bytes" in message, message


def _over(d: dict, b: int, k: int, key: str, value) -> None:
    d["module"][b]["channels"][k][key] = value


ONE_TEXT_OVER = [
    # (id, module, channel, key, value, location, limit)
    ("name", 5, 3, "name", chr(0x1F680) + FOUR * 16, "module[5].channels[3].name", "64 bytes"),
    ("group", 8, 5, "group", FOUR * 17, "module[8].channels[5].group", "64 bytes"),
    ("tag", 3, 0, "tags", [chr(0x1F600 + j) + FOUR * 7 for j in range(7)] + [FOUR * 9], None, None),
]


@pytest.mark.parametrize(
    ("b", "k", "key", "value", "where", "limit"),
    [c[1:] for c in ONE_TEXT_OVER],
    ids=[c[0] for c in ONE_TEXT_OVER],
)
def test_one_text_over_its_byte_limit_in_a_full_chain_is_refused_where_it_is(
    tmp_path, b, k, key, value, where, limit
):
    """Every other text at its 4-byte maximum: only the one over its limit is refused,
    at its own location."""
    d = full_chain(*AT_THE_BYTE_LIMITS["4-byte"])
    _over(d, b, k, key, value)
    path = write_config(tmp_path, d)
    with pytest.raises(ConfigError) as info:
        load_config(path)
    message = str(info.value)
    if key == "tags":
        tags = "device[0].module[3].channels[0].tags"
        assert message.startswith((f"{path}: {tags}[7]: ", f"{path}: {tags}: ")), message
        assert "32 bytes" in message, message
    else:
        assert message.startswith(f"{path}: device[0].{where}: "), message
        assert limit in message, message


# Every other key at its maximum too (maintainer): 6I ids up to 999, serial
# numbers of 16 digits (the 6I ascending).

MAX_IDS = tuple(range(992, 1000))  # 999 included
MAX_SNS = tuple(f"{'9' * 14}{n}" for n in range(91, 99))  # 16 digits, ascending
MAX_MASTER_SN = "9" * 16


def every_key_at_its_maximum(fill: str) -> dict:
    return full_chain(*AT_THE_BYTE_LIMITS[fill], ids=MAX_IDS, sns=MAX_SNS, master_sn=MAX_MASTER_SN)


@pytest.mark.parametrize("fill", ["backslash", "quote", "4-byte"])
def test_the_largest_accepted_config_keeps_the_run_record_under_64_kib(tmp_path, fill):
    assert all(len(sn) == 16 for sn in (MAX_MASTER_SN, *MAX_SNS)) and max(MAX_IDS) == 999
    sel = selection(tmp_path, every_key_at_its_maximum(fill))  # accepted at load
    pipe = Pipeline(sel, clock=FakeClock())
    lines = pipe.finish("eof")
    assert [len(line.encode("utf-8")) < 65536 for line in lines] == [True, True]
    run = records(lines)[0]
    assert run["device_sn"] == MAX_MASTER_SN
    assert [(m["module"], m["module_sn"]) for m in run["modules"]] == [
        (0, MAX_MASTER_SN),
        *zip(MAX_IDS, MAX_SNS),
    ]
    assert [c["channel_id"] for c in run["channels"]] == [f"m0.ch{i}" for i in (1, 2, 3)] + [
        f"m{ident}.ch{i}" for ident in MAX_IDS for i in range(1, 7)
    ]


def test_replay_writes_the_largest_accepted_run_record(tmp_path):
    cfg = write_config(tmp_path, every_key_at_its_maximum("backslash"))
    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    target = tmp_path / "out.ndjson"
    out = run_cli("replay", str(empty), "--config", str(cfg), "-o", str(target))
    assert out.returncode == 0, out.stderr
    raw = target.read_bytes()
    assert raw.endswith(b"\n")
    lines = raw[:-1].split(b"\n")
    assert [len(line) + 1 <= 65536 for line in lines] == [True, True]
    recs = records([line.decode("utf-8") for line in lines])
    assert [r["record"] for r in recs] == ["run", "summary"]
    assert recs[0]["device_sn"] == MAX_MASTER_SN and len(recs[0]["channels"]) == 51


OVERFLOWING_KEYS = {
    # ids at the top of TOML's integers: with `\` texts the run record was 67 319 B
    "ids": (dict(ids=tuple(2**63 - 8 + j for j in range(8))), r"module\[[1-8]\]\.id"),
    # a 70 000-digit device and master serial number
    "serials": (
        dict(master_sn="1" * 70_000),
        r"(serial_number|module\[0\]\.serial_number)",
    ),
}


@pytest.mark.parametrize("key", list(OVERFLOWING_KEYS))
def test_ids_and_serials_that_overflowed_the_run_record_are_refused_at_load(tmp_path, key):
    """Accepted before the 0..999 id range and the 16-digit serial limit, these gave a
    run record over 65535 bytes (ValueError at the first line). Refused at load."""
    extra, where = OVERFLOWING_KEYS[key]
    d = full_chain(*AT_THE_BYTE_LIMITS["backslash"], **extra)
    path = write_config(tmp_path, d)
    with pytest.raises(ConfigError) as info:
        load_config(path)
    message = str(info.value)
    assert re.match(rf"{re.escape(str(path))}: device\[0\]\.{where}: ", message), message[:200]


def test_messy_synthetic_streams_keep_the_invariants(tmp_path):
    import random

    sel = selection(tmp_path, bench(2, indices=(1, 2)))
    for seed in range(5):
        rng = random.Random(seed)
        frames = steady(300, blocks=3)
        parts = []
        for k, f in enumerate(frames):
            if rng.random() < 0.05:
                f.sample_count = rng.choice((0, 140, 200))
            if rng.random() < 0.03:
                f.i[12] = math.nan
            data = f.bytes()
            roll = rng.random()
            if roll < 0.05:
                continue  # lost
            if roll < 0.1:
                data = flip(data, rng.randrange(8, len(data)))
            parts.append(data)
            if rng.random() < 0.03:
                parts.append(bytes(rng.randrange(0xF0) for _ in range(rng.randrange(1, 30))))
        data = b"".join(parts)
        lines, pipe = replay(sel, data, chunk=rng.choice((1, 7, 300, 4096)))
        recs = records(lines)
        s = summary_of(recs)
        b = s["bytes"]
        assert b["in"] == len(data) == b["framed"] + b["skipped"] and b["pending"] == 0
        v = s["values"]
        accounted = v["emitted"] + v["stale"] + sum(v["suppressed"].values())
        assert accounted == s["frames"]["accepted"] * len(sel.series)
        assert s["rows"] == v["emitted"] == len(measurements(recs))
        assert s["events"] == dict(event_counts(recs))
        stamps = [t_us(line) for line in lines]
        assert stamps == sorted(stamps)
        for r in measurements(recs):
            assert math.isfinite(r["value"])
