"""The ``adecwatts`` command (docs/architecture.md, "CLI"), end to end.

Exit codes: 0 ok, 1 runtime failure (port, device, topology, lost port, web
mismatch), 2 usage or configuration error. Output files are created, never
overwritten (an existing file: exit 2, nothing written); a refused combination
writes nothing. ``read``/``check``/``capture`` run against
``python -m adecwatts.tools.pty_replay`` (a pty playing a capture at 10 ms per
frame); every child process is bounded.
"""

import errno
import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from adecwatts.cli import main
from adecwatts.errors import AdecwattsError
from adecwatts.pipeline import Pipeline
from adecwatts.protocol.codec import decode
from adecwatts.protocol.framing import Framer
from adecwatts.transport import ReplayFile, SerialPort
from adecwatts_streams import (
    DATA,
    MASTER_SN,
    MISSING_PORT,
    SIX_I_SNS,
    FakeWebUI,
    PtyReplay,
    bench,
    channel,
    child_env,
    device,
    master,
    run_cli,
    six_i,
    steady,
    stream,
    t_us,
    write_config,
)

T21 = DATA / "t2.1_head40.bin"


def two_block_config(tmp_path: Path, port: str = MISSING_PORT, **device_kw) -> Path:
    d = bench(1, indices=(1, 2), port=port, **device_kw)
    d["module"][1]["channels"][1]["enabled"] = False  # m1.ch2 disabled
    return write_config(tmp_path, d)


@contextmanager
def fake_port(tmp_path: Path, capture: Path = T21, *, loop: bool = True, then: str = "hold", **kw):
    link = tmp_path / "mv2-port"
    with PtyReplay(capture, link, loop=loop, then=then) as player:
        yield two_block_config(tmp_path, str(link), **kw), player


def lines_of(path: Path) -> list[str]:
    return path.read_text().splitlines()


def recs_of(lines: list[str]) -> list[dict]:
    return [json.loads(line) for line in lines]


def assert_rich_run(lines: list[str], end_reason: str) -> list[dict]:
    recs = recs_of(lines)
    assert recs[0]["record"] == "run" and recs[-1]["record"] == "summary"
    assert recs[-1]["end_reason"] == end_reason
    stamps = [t_us(line) for line in lines]
    assert stamps == sorted(stamps)
    return recs


# --------------------------------------------------------------------------- basics


def test_version():
    out = run_cli("--version")
    assert out.returncode == 0 and b"adecwatts 0.1.0" in out.stdout


def test_no_command_is_a_usage_error():
    assert run_cli().returncode == 2


def test_channels_lists_ids_phases_states_and_names(tmp_path):
    d = bench(1, indices=(1, 2))
    d["module"][1]["channels"][0].update(phase=3, group="desk", tags=["screen"])
    d["module"][1]["channels"][1]["enabled"] = False
    out = run_cli("channels", "--config", str(write_config(tmp_path, d)))
    assert out.returncode == 0, out.stderr
    listed = out.stdout.decode().splitlines()
    rows = {line.split("\t")[0]: line for line in listed if line.startswith("m")}
    assert set(rows) == {"m0.ch1", "m0.ch2", "m1.ch1", "m1.ch2"}
    assert "U3" in rows["m1.ch1"] and "enabled" in rows["m1.ch1"] and "A b1" in rows["m1.ch1"]
    assert "disabled" in rows["m1.ch2"] and "U1" in rows["m0.ch1"]


def test_channels_of_one_of_several_devices(tmp_path):
    other = bench(1, name="other", sn="02001110")
    other["module"][0]["serial_number"] = "02001110"
    other["module"][1]["channels"] = [channel(4, "X on other")]
    cfg = write_config(tmp_path, [bench(1), other])
    assert run_cli("channels", "--config", str(cfg)).returncode == 2
    out = run_cli("channels", "--config", str(cfg), "--device", "02001110")
    assert out.returncode == 0 and b"m1.ch4" in out.stdout and b"m1.ch1\t" not in out.stdout
    assert b"other" in out.stdout and b"bench" not in out.stdout
    assert run_cli("channels", "--config", str(cfg), "--device", "02009999").returncode == 2


def test_an_invalid_config_exits_2_with_its_location(tmp_path):
    d = bench(2)
    d["module"][2]["channels"][0]["index"] = 7
    out = run_cli("channels", "--config", str(write_config(tmp_path, d)))
    assert out.returncode == 2
    assert b"device[0].module[2].channels[0].index" in out.stderr


def test_a_missing_config_exits_2(tmp_path):
    assert run_cli("channels", "--config", str(tmp_path / "none.toml")).returncode == 2


def _set_sn(b: int, value: str):
    def mutate(d: dict) -> None:
        d["module"][b]["serial_number"] = value

    return mutate


def _set_id(b: int, value: int):
    def mutate(d: dict) -> None:
        d["module"][b]["id"] = value

    return mutate


def _set_device_sn(d: dict) -> None:
    d["serial_number"] = "1" * 17


SN_LIMIT = (b"16", b"digit")
ID_LIMIT = (b"999",)
OUT_OF_RANGE = [
    # (id, mutation of bench(2), location in the message, what the rest must name)
    ("6I-sn-5000", _set_sn(2, "9" * 5000), "device[0].module[2].serial_number", SN_LIMIT),
    ("6I-sn-5000-block-1", _set_sn(1, "9" * 5000), "device[0].module[1].serial_number", SN_LIMIT),
    ("6I-sn-17", _set_sn(1, "1" * 17), "device[0].module[1].serial_number", SN_LIMIT),
    ("master-sn-17", _set_sn(0, "1" * 17), "device[0].module[0].serial_number", SN_LIMIT),
    ("device-sn-17", _set_device_sn, "device[0].serial_number", SN_LIMIT),
    ("6I-id-1000", _set_id(2, 1000), "device[0].module[2].id", ID_LIMIT),
    ("6I-id-max", _set_id(1, 2**63 - 1), "device[0].module[1].id", ID_LIMIT),
]


@pytest.mark.parametrize(
    ("mutate", "where", "limit"),
    [c[1:] for c in OUT_OF_RANGE],
    ids=[c[0] for c in OUT_OF_RANGE],
)
def test_an_out_of_range_serial_or_id_exits_2_without_a_traceback(tmp_path, mutate, where, limit):
    """A serial number over 16 digits or a 6I id over 999: the CLI's configuration
    error (exit 2, the located message naming the limit on stderr), never a
    traceback; `replay` writes nothing."""
    d = bench(2)
    mutate(d)
    cfg = str(write_config(tmp_path, d))
    out = run_cli("channels", "--config", cfg)
    assert out.returncode == 2, out.stderr[-2000:]
    assert out.stdout == b""
    assert out.stderr.startswith(b"adecwatts: error: "), out.stderr[-2000:]
    assert f": {where}: ".encode() in out.stderr, out.stderr[-2000:]
    rest = out.stderr.split(f": {where}: ".encode(), 1)[1]
    assert all(word in rest for word in limit), rest[-2000:]
    assert b"Traceback" not in out.stderr
    target = tmp_path / "out.ndjson"
    again = run_cli("replay", str(T21), "--config", cfg, "-o", str(target))
    assert again.returncode == 2 and b"Traceback" not in again.stderr
    assert again.stdout == b"" and not target.exists()


# --------------------------------------------------------------------------- replay


def test_replay_to_stdout_and_to_a_file(tmp_path):
    cfg = two_block_config(tmp_path)
    out = run_cli("replay", str(T21), "--config", str(cfg))
    assert out.returncode == 0, out.stderr
    lines = out.stdout.decode().splitlines()
    recs = assert_rich_run(lines, "eof")
    assert {r["series"] for r in recs if r["record"] == "measurement"} == {
        "bench/m0.u1/voltage",
        "bench/m0.ch1/current",
        "bench/m0.ch1/power",
        "bench/m0.ch2/current",
        "bench/m0.ch2/power",
        "bench/m1.ch1/current",
        "bench/m1.ch1/power",
    }
    target = tmp_path / "out.ndjson"
    again = run_cli("replay", str(T21), "--config", str(cfg), "-o", str(target))
    assert again.returncode == 0 and again.stdout == b""
    assert target.read_bytes() == out.stdout
    assert out.stdout.endswith(b"\n") and b"\r" not in out.stdout


def test_replay_legacy_and_start(tmp_path):
    cfg = two_block_config(tmp_path)
    legacy = ("--format", "legacy", "--channels", "m1.ch1")
    out = run_cli("replay", str(T21), "--config", str(cfg), *legacy, "--start", "1791273445.5")
    assert out.returncode == 0, out.stderr
    lines = out.stdout.decode().splitlines()
    assert len(lines) == 38
    assert all(" ; " in line and not line.startswith("{") for line in lines)
    assert lines[0].startswith("1791273445.509984 ; ")  # start + 156 x 64 us
    rich = run_cli("replay", str(T21), "--config", str(cfg), "--start", "1791273445.5")
    assert rich.stdout.decode().splitlines()[0].startswith('{"t":1791273445.500000,')


def test_replay_start_is_exact_to_the_nanosecond(tmp_path):
    """--start is an epoch time: 1791273445.000000999 + 156 x 64 us (t2.1's first
    sampleCount) ends at .009984999, printed truncated: .009984. A start carried
    as a float (about 0.24 us steps at this epoch) would print .009985."""
    cfg = two_block_config(tmp_path)
    legacy = ("--format", "legacy", "--channels", "m1.ch1")
    start = ("--start", "1791273445.000000999")
    out = run_cli("replay", str(T21), "--config", str(cfg), *legacy, *start)
    assert out.returncode == 0, out.stderr
    assert out.stdout.decode().splitlines()[0].startswith("1791273445.009984 ; ")
    rich = run_cli("replay", str(T21), "--config", str(cfg), *start)
    assert rich.stdout.decode().splitlines()[0].startswith('{"t":1791273445.000000,')


@pytest.mark.parametrize("n", ["1", "100"])
def test_replay_accepts_the_rate_bounds(tmp_path, n):
    out = run_cli("replay", str(T21), "--config", str(two_block_config(tmp_path)), "-s", n)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.splitlines()[0])["rows_per_s"] == int(n)


REFUSED = [
    ["--format", "legacy"],  # three enabled channels
    ["--format", "legacy", "--channels", "m0.ch1,m1.ch1"],
    ["--format", "csv"],
    ["--channels", "m9.ch1"],
    ["--channels", "m1.ch3"],
    ["--channels", "m1.ch2"],  # disabled
    ["--channels", "m0.ch1,m0.ch1"],
    ["--channels", "bad"],
    ["--channels", "m0.ch1,"],
    ["-s", "0"],
    ["-s", "101"],
    ["-s", "-3"],
    ["-s", "x"],
    ["--start", "-1"],
    ["--start", "nan"],
    ["--start", "inf"],
    ["--start", "x"],
    ["--device", "02009999"],
]


@pytest.mark.parametrize("extra", REFUSED, ids=[" ".join(r) for r in REFUSED])
def test_replay_refusals_write_nothing(tmp_path, extra):
    target = tmp_path / "out.ndjson"
    cfg = str(two_block_config(tmp_path))
    out = run_cli("replay", str(T21), "--config", cfg, "-o", str(target), *extra)
    assert out.returncode == 2, out.stderr
    assert out.stdout == b"" and not target.exists()


def test_replay_of_a_missing_capture_writes_nothing(tmp_path):
    target = tmp_path / "out.ndjson"
    cfg = str(two_block_config(tmp_path))
    out = run_cli("replay", str(tmp_path / "none.bin"), "--config", cfg, "-o", str(target))
    assert out.returncode == 2 and not target.exists()


def test_replay_with_an_invalid_config_writes_nothing(tmp_path):
    cfg = tmp_path / "bad.toml"
    cfg.write_text("[[device]]\nname = 3\n")
    target = tmp_path / "out.ndjson"
    out = run_cli("replay", str(T21), "--config", str(cfg), "-o", str(target))
    assert out.returncode == 2 and not target.exists() and out.stdout == b""


def test_replay_never_overwrites(tmp_path):
    target = tmp_path / "out.ndjson"
    target.write_text("keep me\n")
    cfg = str(two_block_config(tmp_path))
    out = run_cli("replay", str(T21), "--config", cfg, "-o", str(target))
    assert out.returncode == 2 and out.stdout == b""
    assert target.read_text() == "keep me\n"


# --------------------------------------------------------------------------- check


def test_check_over_a_pty(tmp_path):
    with fake_port(tmp_path) as (cfg, _):
        out = run_cli("check", "--config", str(cfg), "--seconds", "0.5")
    assert out.returncode == 0, out.stderr
    assert b"check: ok" in out.stdout


def test_check_refuses_another_block_count(tmp_path):
    with PtyReplay(T21, tmp_path / "mv2-port") as _:
        cfg = write_config(tmp_path, bench(2, port=str(tmp_path / "mv2-port")))
        out = run_cli("check", "--config", str(cfg), "--seconds", "0.5")
    assert out.returncode == 1
    assert b"2 blocks" in out.stderr and b"declares 3" in out.stderr


def test_check_of_a_missing_port(tmp_path):
    out = run_cli("check", "--config", str(two_block_config(tmp_path)), "--seconds", "0.3")
    assert out.returncode == 1 and MISSING_PORT.encode() in out.stderr


def test_check_without_frames(tmp_path):
    garbage = tmp_path / "garbage.bin"
    garbage.write_bytes(bytes(range(200)) * 5)
    with fake_port(tmp_path, garbage) as (cfg, _):
        out = run_cli("check", "--config", str(cfg), "--seconds", "0.5")
    assert out.returncode == 1 and b"no valid frame" in out.stderr


def test_check_web_needs_a_web_url_and_is_refused_before_the_port(tmp_path):
    out = run_cli("check", "--config", str(two_block_config(tmp_path)), "--web", "--seconds", "0.3")
    assert out.returncode == 2


def web_routes(phase_6i: int = 11) -> dict:
    data = json.loads((DATA / "web_infos_status_6i.json").read_text())
    for c in data["ChannelI"]:
        if c["ChannelDeviceSN32"] == SIX_I_SNS[0] and c["ChannelNumber"] == 1:
            c["ChannelPhaseID"] = phase_6i
    return {
        "/crit_err": (200, {}, b"NONE"),
        "/v1/infos_status": (200, {"Content-Type": "application/json"}, json.dumps(data).encode()),
    }


@pytest.mark.parametrize(("phase_id", "code"), [(11, 0), (12, 1)], ids=["match", "phase-mismatch"])
def test_check_web(tmp_path, phase_id, code):
    with FakeWebUI(web_routes(phase_id)) as ui:
        with fake_port(tmp_path, web_url=ui.url) as (cfg, _):
            out = run_cli("check", "--config", str(cfg), "--web", "--seconds", "0.5")
        assert ui.requests == [("GET", "/crit_err"), ("GET", "/v1/infos_status")]
    assert out.returncode == code, out.stderr
    if code:
        assert b"m1.ch1" in out.stdout + out.stderr


# --------------------------------------------------------------------------- read


def test_read_for_some_seconds(tmp_path):
    target = tmp_path / "run.ndjson"
    with fake_port(tmp_path) as (cfg, _):
        out = run_cli("read", "--config", str(cfg), "--seconds", "1.5", "-o", str(target))
    assert out.returncode == 0, out.stderr
    recs = assert_rich_run(lines_of(target), "seconds")
    meas = [r for r in recs if r["record"] == "measurement"]
    assert len(meas) > 50
    assert recs[-1]["frames"]["accepted"] > 100


def test_read_legacy(tmp_path):
    target = tmp_path / "run.txt"
    with fake_port(tmp_path) as (cfg, _):
        legacy = ("--format", "legacy", "--channels", "m1.ch1")
        out = run_cli("read", "--config", str(cfg), "--seconds", "1", *legacy, "-o", str(target))
    assert out.returncode == 0, out.stderr
    lines = lines_of(target)
    assert len(lines) > 40 and all(" ; " in line and not line.startswith("{") for line in lines)


READ_REFUSED = [
    ["--format", "legacy"],
    ["--channels", "m1.ch2"],
    ["--channels", "x"],
    ["-s", "0"],
    ["-s", "101"],
    ["--seconds", "0"],
    ["--seconds", "-1"],
]


@pytest.mark.parametrize("extra", READ_REFUSED, ids=[" ".join(r) for r in READ_REFUSED])
def test_read_refusals_write_nothing(tmp_path, extra):
    target = tmp_path / "run.ndjson"
    with fake_port(tmp_path) as (cfg, _):
        out = run_cli("read", "--config", str(cfg), "-o", str(target), *extra)
    assert out.returncode == 2, out.stderr
    assert not target.exists() and out.stdout == b""


def test_read_never_overwrites(tmp_path):
    target = tmp_path / "run.ndjson"
    target.write_text("keep me\n")
    with fake_port(tmp_path) as (cfg, _):
        out = run_cli("read", "--config", str(cfg), "--seconds", "0.5", "-o", str(target))
    assert out.returncode == 2 and target.read_text() == "keep me\n"


def test_read_refuses_another_block_count(tmp_path):
    with PtyReplay(T21, tmp_path / "mv2-port"):
        cfg = write_config(tmp_path, bench(2, port=str(tmp_path / "mv2-port")))
        out = run_cli("read", "--config", str(cfg), "--seconds", "1")
    assert out.returncode == 1
    assert b"2 blocks" in out.stderr and b"declares 3" in out.stderr
    assert b'"record":"measurement"' not in out.stdout


def test_read_of_a_missing_port(tmp_path):
    out = run_cli("read", "--config", str(two_block_config(tmp_path)), "--seconds", "1")
    assert out.returncode == 1 and MISSING_PORT.encode() in out.stderr


@pytest.mark.parametrize("case", ["missing-port", "no-frames", "block-count"])
def test_a_read_that_fails_to_start_leaves_no_file(tmp_path, case):
    """docs/architecture.md: `read` creates its file once the port is open and the
    probe passed; a run that fails to start leaves no file (exit 1)."""
    target = tmp_path / "run.ndjson"
    link = tmp_path / "mv2-port"
    if case == "missing-port":
        cfg = two_block_config(tmp_path)
        out = run_cli("read", "--config", str(cfg), "--seconds", "1", "-o", str(target))
        expected = MISSING_PORT.encode()
    elif case == "no-frames":
        garbage = tmp_path / "garbage.bin"
        garbage.write_bytes(bytes(range(200)) * 5)
        with fake_port(tmp_path, garbage) as (cfg, _):
            out = run_cli("read", "--config", str(cfg), "--seconds", "1", "-o", str(target))
        expected = b"no valid frame"
    else:
        with PtyReplay(T21, link):
            cfg = write_config(tmp_path, bench(2, port=str(link)))
            out = run_cli("read", "--config", str(cfg), "--seconds", "1", "-o", str(target))
        expected = b"declares 3"
    assert out.returncode == 1, out.stderr
    assert expected in out.stderr
    assert not target.exists() and out.stdout == b""


@pytest.mark.parametrize("command", ["read", "capture"])
def test_an_existing_output_is_refused_before_the_port_is_opened(tmp_path, command):
    """docs/architecture.md: an existing output file is exit 2, checked before the
    port is opened: with a missing port the answer is still that usage error, and
    the port is never tried (its not_found error names the path, see
    test_read_of_a_missing_port)."""
    target = tmp_path / "out.bin"
    target.write_bytes(b"keep")
    cfg = str(two_block_config(tmp_path))  # the port is MISSING_PORT
    out = run_cli(command, "--config", cfg, "--seconds", "0.3", "-o", str(target))
    assert out.returncode == 2, out.stderr
    assert target.read_bytes() == b"keep" and out.stdout == b""
    assert str(target).encode() in out.stderr
    assert MISSING_PORT.encode() not in out.stderr


def test_read_without_frames(tmp_path):
    garbage = tmp_path / "garbage.bin"
    garbage.write_bytes(bytes(range(200)) * 5)
    with fake_port(tmp_path, garbage) as (cfg, _):
        out = run_cli("read", "--config", str(cfg), "--seconds", "1", timeout=60)
    assert out.returncode == 1 and b"no valid frame" in out.stderr


def wait_for(cond, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.05)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_a_signal_ends_read_with_its_summary(tmp_path, sig):
    target = tmp_path / "run.ndjson"
    with fake_port(tmp_path) as (cfg, _):
        proc = subprocess.Popen(
            [sys.executable, "-m", "adecwatts", "read", "--config", str(cfg), "-o", str(target)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env(),
        )
        try:
            wait_for(
                lambda: target.exists() and target.read_text().count('"measurement"') > 5,
                20,
                "measurements",
            )
            proc.send_signal(sig)
            code = proc.wait(15)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(10)
            proc.stdout.close()
            proc.stderr.close()
    assert code == 0
    assert_rich_run(lines_of(target), "signal")


def test_a_lost_port_ends_read_with_exit_1(tmp_path):
    """The device side goes away (the pty tool exits): end_reason port_lost, exit 1."""
    capture = tmp_path / "five_seconds.bin"
    capture.write_bytes(b"".join(f.bytes() for f in steady(400)))
    target = tmp_path / "run.ndjson"
    with fake_port(tmp_path, capture, loop=False, then="exit") as (cfg, player):
        out = run_cli("read", "--config", str(cfg), "-o", str(target), timeout=60)
        player.wait(30)
    assert out.returncode == 1, out.stderr
    assert b"error" in out.stderr
    recs = assert_rich_run(lines_of(target), "port_lost")
    assert recs[-1]["frames"]["accepted"] > 100


# --------------------------------------------------------------------------- capture


def test_capture_records_the_raw_bytes(tmp_path):
    target = tmp_path / "raw.bin"
    with fake_port(tmp_path) as (cfg, _):
        out = run_cli("capture", "--config", str(cfg), "--seconds", "0.8", "-o", str(target))
    assert out.returncode == 0, out.stderr
    data = target.read_bytes()
    source = T21.read_bytes()
    framer = Framer()
    frames = framer.feed(data) + framer.close()
    assert len(frames) > 30
    for f in frames:
        assert f.data in source
    ids = [decode(f.data).frame_id for f in frames]
    assert all(b == a + 1 or (a, b) == (2169, 2130) for a, b in zip(ids, ids[1:]))


@pytest.mark.parametrize("extra", [["--seconds", "0"], ["--seconds", "-1"]])
def test_capture_refusals_write_nothing(tmp_path, extra):
    target = tmp_path / "raw.bin"
    out = run_cli("capture", "--config", str(two_block_config(tmp_path)), "-o", str(target), *extra)
    assert out.returncode == 2 and not target.exists()


def test_capture_needs_seconds_and_output(tmp_path):
    cfg = str(two_block_config(tmp_path))
    assert run_cli("capture", "--config", cfg, "-o", str(tmp_path / "x.bin")).returncode == 2
    assert run_cli("capture", "--config", cfg, "--seconds", "1").returncode == 2
    assert not (tmp_path / "x.bin").exists()


def test_capture_never_overwrites(tmp_path):
    target = tmp_path / "raw.bin"
    target.write_bytes(b"keep")
    with fake_port(tmp_path) as (cfg, _):
        out = run_cli("capture", "--config", str(cfg), "--seconds", "0.3", "-o", str(target))
    assert out.returncode == 2 and target.read_bytes() == b"keep"


def test_capture_of_a_missing_port(tmp_path):
    cfg = str(two_block_config(tmp_path))
    out = run_cli("capture", "--config", cfg, "--seconds", "0.3", "-o", str(tmp_path / "raw.bin"))
    assert out.returncode == 1
    # `capture` creates its file once the port is open: a failed start leaves none
    assert MISSING_PORT.encode() in out.stderr
    assert not (tmp_path / "raw.bin").exists()


# --------------------------------------------------------------------------- pty tool


def test_the_pty_tool_plays_frames_and_removes_its_link(tmp_path):
    link = tmp_path / "mv2-port"
    with PtyReplay(T21, link, loop=False, then="exit") as player:
        assert os.path.realpath(link) == player.path
        assert player.wait(20) == 0
    assert not link.exists() and not link.is_symlink()
    assert "sent " in player.stderr and "dropped" in player.stderr


def test_main_in_process(tmp_path, capsys):
    from adecwatts.cli import main

    cfg = write_config(tmp_path, device([master([channel(1, "A")]), six_i(1, SIX_I_SNS[0])]))
    assert main(["channels", "--config", str(cfg)]) == 0
    printed = capsys.readouterr().out
    assert "m0.ch1" in printed and "m1.ch1" in printed and MASTER_SN in printed


# --------------------------------------------------------------------------- errors mid-run
# docs/output-formats.md (`summary`, end_reason
# `error`), docs/architecture.md (exit codes): an exception raised once `read` or
# `replay` opened its output (from the pipeline, the capture, a write) keeps the
# lines already written; then, best effort, the pipeline's final lines go out with
# end_reason "error" (rich: the summary last); if producing or writing them fails
# too, they are skipped silently and the original exception goes on. The output is
# closed; `read` stops its reader thread and releases the port. An AdecwattsError
# gives exit 1 and its message on stderr; any other exception leaves `main`.
#
# In-process runs keep a reference to the injected exception: its traceback keeps
# the command's frames (and their output file object) alive, so an output found
# closed was closed by the command, not by garbage collection.

INJECTED = "injected failure"


class PipelineSpy:
    """Wraps Pipeline.feed and Pipeline.finish class-wide (monkeypatch), recording the
    lines each call returned, in order. Feed call ``fail_at`` (1-based) raises
    ``error`` instead; with ``finish_error``, finish raises it instead."""

    def __init__(self, monkeypatch, *, fail_at=None, error=None, finish_error=None):
        self.fed: list[str] = []
        self.finished: list[tuple[str, list[str] | None]] = []
        self.feeds = 0
        feed, finish = Pipeline.feed, Pipeline.finish
        spy = self

        def spy_feed(pipe, data, t_mono_ns=None):
            spy.feeds += 1
            if spy.feeds == fail_at:
                raise error
            out = feed(pipe, data, t_mono_ns)
            spy.fed += out
            return out

        def spy_finish(pipe, reason):
            if finish_error is not None:
                spy.finished.append((reason, None))
                raise finish_error
            out = finish(pipe, reason)
            spy.finished.append((reason, out))
            return out

        monkeypatch.setattr(Pipeline, "feed", spy_feed)
        monkeypatch.setattr(Pipeline, "finish", spy_finish)

    @property
    def final(self) -> list[str]:
        """Every line the finish calls returned."""
        return [line for _, out in self.finished if out for line in out]


def fds_open_on(path: Path) -> list[int]:
    """This process's file descriptors open on ``path`` (Linux /proc/self/fd)."""
    real = os.path.realpath(path)
    found = []
    for name in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{name}") == real:
                found.append(int(name))
        except OSError:
            continue  # the descriptor listdir itself used, already closed
    return found


def long_capture(tmp_path: Path) -> Path:
    """400 synthetic frames (master + one 6I, as two_block_config): many 4096 B chunks."""
    path = tmp_path / "steady400.bin"
    path.write_bytes(stream(steady(400)))
    assert path.stat().st_size > 10 * 4096
    return path


def replay_argv(tmp_path: Path, target: Path | None, *extra: str) -> list[str]:
    argv = ["replay", str(long_capture(tmp_path)), "--config", str(two_block_config(tmp_path))]
    return argv + (["-o", str(target)] if target is not None else []) + list(extra)


def summaries(recs: list[dict]) -> int:
    return sum(r["record"] == "summary" for r in recs)


def assert_one_error_summary(lines: list[str], *, all_written: bool = True) -> list[dict]:
    """A rich run ended by an error: run first, one summary, last, end_reason error.
    ``all_written``: its rows (the measurement lines the pipeline gave) are the
    measurement lines in the output (none lost, none twice)."""
    recs = assert_rich_run(lines, "error")
    assert summaries(recs) == 1
    if all_written:
        assert recs[-1]["rows"] == sum(r["record"] == "measurement" for r in recs)
    return recs


@pytest.fixture
def own_signal_handlers():
    """`read` installs SIGINT/SIGTERM handlers; an in-process run puts pytest's back."""
    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    yield
    for s, handler in saved.items():
        signal.signal(s, handler)


def test_the_open_file_probe_sees_an_open_file(tmp_path):
    """Positive control of fds_open_on."""
    path = tmp_path / "probe.txt"
    with path.open("xb"):
        assert len(fds_open_on(path)) == 1
    assert fds_open_on(path) == []


@pytest.mark.parametrize(
    ("fmt", "fail_at"),
    # legacy on m0.ch1, failing at feed 4: the held half-cycle of frame 96 carries a
    # fresh master value, so the final lines are not empty (no summary in legacy)
    [("rich", 6), ("legacy", 4)],
    ids=["rich", "legacy"],
)
def test_replay_ends_with_an_error_summary_when_the_pipeline_fails(
    tmp_path, monkeypatch, capsys, fmt, fail_at
):
    error = AdecwattsError(f"{INJECTED} at feed {fail_at}")
    spy = PipelineSpy(monkeypatch, fail_at=fail_at, error=error)
    target = tmp_path / "out.ndjson"
    legacy = ("--format", "legacy", "--channels", "m0.ch1") if fmt == "legacy" else ()
    assert main(replay_argv(tmp_path, target, *legacy)) == 1
    assert f"adecwatts: error: {INJECTED} at feed {fail_at}" in capsys.readouterr().err
    assert fds_open_on(target) == [], "the output was left open"
    assert spy.finished and spy.finished[0][0] == "error"
    lines = lines_of(target)
    assert spy.fed and lines == spy.fed + spy.final  # nothing lost, nothing twice
    if fmt == "rich":
        assert_one_error_summary(lines)
    else:
        assert spy.final and all(" ; " in line for line in lines)


def test_replay_lets_any_other_exception_out_of_main_after_its_error_summary(tmp_path, monkeypatch):
    error = RuntimeError(f"{INJECTED}: a bug in the pipeline")
    spy = PipelineSpy(monkeypatch, fail_at=6, error=error)
    target = tmp_path / "out.ndjson"
    with pytest.raises(RuntimeError) as info:
        main(replay_argv(tmp_path, target))
    assert info.value is error
    assert fds_open_on(target) == [], "the output was left open"
    lines = lines_of(target)
    assert spy.fed and lines == spy.fed + spy.final
    assert_one_error_summary(lines)


def test_replay_ends_with_an_error_summary_when_the_capture_cannot_be_read(tmp_path, monkeypatch):
    """The capture fails after 3 chunks (an I/O error): the error summary is written,
    the OSError leaves main."""
    error = OSError(errno.EIO, f"{INJECTED}: the capture cannot be read")
    chunks = ReplayFile.chunks

    def failing_chunks(self):
        for n, chunk in enumerate(chunks(self)):
            if n == 3:
                raise error
            yield chunk

    monkeypatch.setattr(ReplayFile, "chunks", failing_chunks)
    spy = PipelineSpy(monkeypatch)
    target = tmp_path / "out.ndjson"
    with pytest.raises(OSError) as info:
        main(replay_argv(tmp_path, target))
    assert info.value is error
    assert spy.feeds == 3
    assert fds_open_on(target) == [], "the output was left open"
    lines = lines_of(target)
    assert spy.fed and lines == spy.fed + spy.final
    assert_one_error_summary(lines)


def test_replay_interrupted_by_ctrl_c_ends_with_an_error_summary(tmp_path, monkeypatch):
    """A KeyboardInterrupt (Ctrl-C on a long replay to a file) is an exception too: the
    error summary is written once, the output closed, the interrupt itself goes on."""
    error = KeyboardInterrupt()
    spy = PipelineSpy(monkeypatch, fail_at=6, error=error)
    target = tmp_path / "out.ndjson"
    with pytest.raises(KeyboardInterrupt) as info:
        main(replay_argv(tmp_path, target))
    assert info.value is error
    assert fds_open_on(target) == [], "the output was left open"
    assert [reason for reason, _ in spy.finished] == ["error"]
    lines = lines_of(target)
    assert spy.fed and lines == spy.fed + spy.final
    assert_one_error_summary(lines)


@pytest.mark.parametrize("first", ["adecwatts", "other"])
def test_a_failing_error_summary_is_skipped_and_the_first_error_goes_on(
    tmp_path, monkeypatch, capsys, first
):
    """finish("error") raises too: nothing more is written, silently; the first
    exception is the one that reaches main (exit 1 with its message) or leaves it."""
    kind = AdecwattsError if first == "adecwatts" else RuntimeError
    error = kind(f"{INJECTED}: the first one")
    second = ValueError("the summary failed as well")
    spy = PipelineSpy(monkeypatch, fail_at=6, error=error, finish_error=second)
    target = tmp_path / "out.ndjson"
    if first == "adecwatts":
        assert main(replay_argv(tmp_path, target)) == 1
    else:
        with pytest.raises(RuntimeError) as info:
            main(replay_argv(tmp_path, target))
        assert info.value is error
    err = capsys.readouterr().err
    if first == "adecwatts":
        assert f"adecwatts: error: {INJECTED}: the first one" in err
    assert "the summary failed as well" not in err
    assert spy.finished and spy.finished[0][0] == "error"  # it was tried
    assert fds_open_on(target) == [], "the output was left open"
    assert spy.fed and lines_of(target) == spy.fed


class BreakingBuffer:
    """sys.stdout.buffer of a stand-in stdout: write number n (1-based) raises a
    BrokenPipeError of its own when ``breaks(n)``; the others are accepted."""

    def __init__(self, breaks) -> None:
        self.breaks = breaks
        self.writes = 0
        self.accepted = b""
        self.raised: list[BrokenPipeError] = []

    def write(self, data: bytes) -> int:
        self.writes += 1
        if self.breaks(self.writes):
            error = BrokenPipeError(errno.EPIPE, f"broken write {self.writes}")
            self.raised.append(error)
            raise error
        self.accepted += bytes(data)
        return len(data)

    def flush(self) -> None:
        pass


class BreakingStdout:
    def __init__(self, breaks) -> None:
        self.buffer = BreakingBuffer(breaks)
        self.text = ""

    def write(self, text: str) -> int:
        self.text += text
        return len(text)

    def flush(self) -> None:
        pass


def is_subsequence(part: list[str], whole: list[str]) -> bool:
    it = iter(whole)
    return all(line in it for line in part)


def test_an_output_that_fails_once_still_gets_the_error_summary(tmp_path, monkeypatch):
    """The 4th write to stdout fails (its lines are lost); the error summary is still
    written after it, then the write's exception leaves main."""
    spy = PipelineSpy(monkeypatch)
    out = BreakingStdout(lambda n: n == 4)
    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", out)
        with pytest.raises(BrokenPipeError) as info:
            main(replay_argv(tmp_path, None))
    assert out.buffer.raised and info.value is out.buffer.raised[0]
    assert spy.finished and spy.finished[0][0] == "error"
    lines = out.buffer.accepted.decode().splitlines()
    final = spy.final
    assert final and lines[-len(final) :] == final
    assert is_subsequence(lines[: -len(final)], spy.fed)
    assert len(lines) < len(spy.fed) + len(final)  # the failed write's lines are gone
    assert_one_error_summary(lines, all_written=False)


def test_an_output_that_stays_broken_lets_the_first_error_out(tmp_path, monkeypatch, capsys):
    """Every write from the 4th on fails: the summary cannot be written either; the
    exception leaving main is the first write's, the later one unseen."""
    spy = PipelineSpy(monkeypatch)
    out = BreakingStdout(lambda n: n >= 4)
    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", out)
        with pytest.raises(BrokenPipeError) as info:
            main(replay_argv(tmp_path, None))
    assert out.buffer.raised and info.value is out.buffer.raised[0]
    assert str(info.value) == f"[Errno {errno.EPIPE}] broken write 4"
    assert spy.finished and spy.finished[0][0] == "error"
    lines = out.buffer.accepted.decode().splitlines()
    assert lines and is_subsequence(lines, spy.fed)
    assert summaries(recs_of(lines)) == 0
    assert "broken write 5" not in capsys.readouterr().err + out.text


@pytest.mark.parametrize("kind", ["adecwatts", "other"])
def test_read_ends_with_an_error_summary_and_releases_the_port(
    tmp_path, monkeypatch, capsys, own_signal_handlers, kind
):
    """In-process `read` over the pty: feed 20 fails. The reader thread is gone when
    main returns, the port opens again, the output is closed and ends with the error
    summary."""
    error = (AdecwattsError if kind == "adecwatts" else RuntimeError)(f"{INJECTED} at feed 20")
    spy = PipelineSpy(monkeypatch, fail_at=20, error=error)
    target = tmp_path / "run.ndjson"
    with fake_port(tmp_path) as (cfg, _):
        before = set(threading.enumerate())
        argv = ["read", "--config", str(cfg), "--seconds", "20", "-o", str(target)]
        if kind == "adecwatts":
            assert main(argv) == 1
            assert f"adecwatts: error: {INJECTED} at feed 20" in capsys.readouterr().err
        else:
            with pytest.raises(RuntimeError) as info:
                main(argv)
            assert info.value is error
        assert [t.name for t in threading.enumerate() if t not in before] == []
        SerialPort(str(tmp_path / "mv2-port")).close()  # released: a second open succeeds
        assert fds_open_on(target) == [], "the output was left open"
    assert spy.feeds >= 20 and spy.finished and spy.finished[0][0] == "error"
    lines = lines_of(target)
    assert lines == spy.fed + spy.final
    recs = assert_one_error_summary(lines)
    assert any(r["record"] == "measurement" for r in recs)  # written before the failure


FAILING_FEED_CHILD = """
import os
import sys

from adecwatts.cli import main
from adecwatts.errors import AdecwattsError
from adecwatts.pipeline import Pipeline

FAIL_AT = int(os.environ["ADECWATTS_TEST_FAIL_AT"])
KIND = AdecwattsError if os.environ["ADECWATTS_TEST_FAIL_KIND"] == "adecwatts" else RuntimeError
feed = Pipeline.feed
calls = 0


def failing_feed(self, data, t_mono_ns=None):
    global calls
    calls += 1
    if calls == FAIL_AT:
        raise KIND(f"injected failure at feed {calls}")
    return feed(self, data, t_mono_ns)


def failing_finish(self, reason):
    raise ValueError(f"injected finish failure ({reason})")


Pipeline.feed = failing_feed
if os.environ.get("ADECWATTS_TEST_FINISH_FAILS") == "1":
    Pipeline.finish = failing_finish
sys.exit(main(sys.argv[1:]))
"""


def run_failing_cli(
    *args: str, kind: str, fail_at: int, finish_fails: bool = False
) -> subprocess.CompletedProcess:
    """``adecwatts ARGS`` in a child whose Pipeline.feed call ``fail_at`` raises (and,
    with ``finish_fails``, every Pipeline.finish call raises a ValueError); bounded."""
    return subprocess.run(
        [sys.executable, "-c", FAILING_FEED_CHILD, *args],
        capture_output=True,
        timeout=60,
        env=child_env(
            ADECWATTS_TEST_FAIL_AT=str(fail_at),
            ADECWATTS_TEST_FAIL_KIND=kind,
            ADECWATTS_TEST_FINISH_FAILS="1" if finish_fails else "0",
        ),
    )


@pytest.mark.parametrize("kind", ["adecwatts", "other"])
def test_read_in_a_child_exits_1_with_its_error_summary(tmp_path, kind):
    target = tmp_path / "run.ndjson"
    with fake_port(tmp_path) as (cfg, _):
        args = ("read", "--config", str(cfg), "--seconds", "20", "-o", str(target))
        out = run_failing_cli(*args, kind=kind, fail_at=20)
    assert out.returncode == 1, out.stderr
    if kind == "adecwatts":
        assert b"adecwatts: error: injected failure at feed 20" in out.stderr
    else:
        assert b"RuntimeError: injected failure at feed 20" in out.stderr
    assert out.stdout == b""
    recs = assert_one_error_summary(lines_of(target))
    assert any(r["record"] == "measurement" for r in recs)


def test_replay_to_stdout_in_a_child_ends_with_its_error_summary(tmp_path):
    out = run_failing_cli(*replay_argv(tmp_path, None), kind="adecwatts", fail_at=6)
    assert out.returncode == 1, out.stderr
    assert b"adecwatts: error: injected failure at feed 6" in out.stderr
    recs = assert_one_error_summary(out.stdout.decode().splitlines())
    assert any(r["record"] == "measurement" for r in recs)


@pytest.mark.parametrize("kind", ["adecwatts", "other"])
def test_a_failing_error_summary_is_skipped_silently_in_a_child(tmp_path, kind):
    """Feed 6 fails, then finish("error") fails too (a ValueError): at the default log
    level stderr holds the first error alone (its message, or its traceback), never the
    second failure nor a word about it; the output keeps the lines written before, run
    record first, and no summary."""
    target = tmp_path / "out.ndjson"
    argv = replay_argv(tmp_path, target)
    out = run_failing_cli(*argv, kind=kind, fail_at=6, finish_fails=True)
    assert out.returncode == 1, out.stderr
    if kind == "adecwatts":
        assert out.stderr == b"adecwatts: error: injected failure at feed 6\n"
    else:
        assert out.stderr.startswith(b"Traceback (most recent call last):\n"), out.stderr
        assert out.stderr.endswith(b"\nRuntimeError: injected failure at feed 6\n"), out.stderr
        assert out.stderr.count(b"Traceback") == 1, out.stderr
        assert b"injected finish failure" not in out.stderr
        assert not any(line.startswith(b"adecwatts:") for line in out.stderr.splitlines())
    assert out.stdout == b""
    recs = recs_of(lines_of(target))
    assert recs[0]["record"] == "run" and summaries(recs) == 0
    assert any(r["record"] == "measurement" for r in recs)


def test_a_normal_replay_writes_one_summary_and_closes_its_file(tmp_path, monkeypatch):
    spy = PipelineSpy(monkeypatch)
    target = tmp_path / "out.ndjson"
    assert main(replay_argv(tmp_path, target)) == 0
    assert fds_open_on(target) == []
    assert spy.finished and spy.finished[0][0] == "eof"
    lines = lines_of(target)
    assert lines == spy.fed + spy.final
    assert summaries(assert_rich_run(lines, "eof")) == 1


def test_a_normal_read_writes_one_summary_and_stops_its_reader(
    tmp_path, monkeypatch, own_signal_handlers
):
    spy = PipelineSpy(monkeypatch)
    target = tmp_path / "run.ndjson"
    with fake_port(tmp_path) as (cfg, _):
        before = set(threading.enumerate())
        assert main(["read", "--config", str(cfg), "--seconds", "1", "-o", str(target)]) == 0
        assert [t.name for t in threading.enumerate() if t not in before] == []
        SerialPort(str(tmp_path / "mv2-port")).close()
        assert fds_open_on(target) == []
    assert spy.finished and spy.finished[0][0] == "seconds"
    lines = lines_of(target)
    assert lines == spy.fed + spy.final
    assert summaries(assert_rich_run(lines, "seconds")) == 1
