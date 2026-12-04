"""Read-only web UI check (docs/architecture.md, ``check --web``, allowlist).

Only ``crit_err`` and ``v1/infos_status`` are ever requested; any other path
(``v1/clr_wh`` clears the energy counters, ``v1/set/*`` writes settings) is
refused before any connection. The check compares serial numbers, the block
order (DeviceID) and the channel phases with the config, and reports inverted
channels. The web UI here is a fake on 127.0.0.1.
"""

import copy
import gzip
import json
import socket

import pytest
from adecwatts.errors import WebError
from adecwatts.web import compare, fetch, parse_infos_status, web_check
from adecwatts_streams import (
    DATA,
    MASTER_SN,
    SIX_I_SNS,
    FakeWebUI,
    channel,
    device,
    load_device,
    master,
    six_i,
)

SIX_I_JSON = (DATA / "web_infos_status_6i.json").read_text()
MASTER_ONLY_JSON = (DATA / "web_infos_status_master_only.json").read_text()


def routes(info: str = SIX_I_JSON, crit: bytes = b"NONE", gz: bool = False) -> dict:
    body = info.encode()
    headers = {"Content-Type": "application/json"}
    if gz:
        body = gzip.compress(body)
        headers["Content-Encoding"] = "gzip"
    return {
        "/crit_err": (200, {"Content-Type": "text/plain"}, crit),
        "/v1/infos_status": (200, headers, body),
        "/v1/clr_wh": (200, {}, b"cleared"),
    }


@pytest.mark.parametrize(
    "path",
    [
        "v1/clr_wh",
        "v1/set/x",
        "v1/set/clear",
        "/crit_err",
        "crit_err/",
        "crit_err?x=1",
        "v1/infos_status/../clr_wh",
        "v1/infos_status#x",
        "CRIT_ERR",
        "",
    ],
)
def test_any_other_path_is_refused_before_connecting(path):
    with FakeWebUI(routes()) as ui:
        with pytest.raises(WebError) as info:
            fetch(ui.url, path)
        assert "refused" in str(info.value)
        assert ui.connections == 0 and ui.requests == []


@pytest.mark.parametrize("trailing", ["", "/"])
def test_an_allowed_path_is_one_get(trailing):
    with FakeWebUI(routes(crit=b"NONE")) as ui:
        assert fetch(ui.url + trailing, "crit_err").strip() == "NONE"
        assert ui.requests == [("GET", "/crit_err")]


def test_a_gzip_body_is_decoded():
    with FakeWebUI(routes(gz=True)) as ui:
        text = fetch(ui.url, "v1/infos_status")
    assert json.loads(text) == json.loads(SIX_I_JSON)


@pytest.mark.parametrize("status", [404, 500])
def test_an_http_error_is_a_web_error(status):
    with FakeWebUI({"/crit_err": (status, {}, b"no")}) as ui:
        with pytest.raises(WebError):
            fetch(ui.url, "crit_err")


def test_no_server_is_a_web_error():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(WebError):
        fetch(f"http://127.0.0.1:{port}", "crit_err", timeout=5)


def test_parse_the_bench_answer():
    info = parse_infos_status(SIX_I_JSON)
    assert [(m.device_id, m.serial_number, m.kind) for m in info.modules] == [
        (0, MASTER_SN, "master"),
        (1, SIX_I_SNS[0], "slave"),
    ]
    assert [(c.serial_number, c.index, c.phase, c.inverted) for c in info.channels] == [
        (MASTER_SN, 1, 1, False),
        (MASTER_SN, 2, 1, False),
        (MASTER_SN, 3, 1, False),
    ] + [(SIX_I_SNS[0], i, 1, False) for i in range(1, 7)]


@pytest.mark.parametrize("text", ["not json", "{}", '{"DeviceListe": 3, "ChannelI": []}', "[]"])
def test_an_unexpected_answer_is_a_web_error(text):
    with pytest.raises(WebError):
        parse_infos_status(text)


# --------------------------------------------------------------------------- compare


def bench_device(tmp_path, *, extra_6i: bool = False, phase: int = 1):
    mods = [
        master([channel(1, "A b0"), channel(2, "B b0")]),
        six_i(1, SIX_I_SNS[0], [channel(1, "A b1", phase=phase), channel(2, "B b1")]),
    ]
    if extra_6i:
        mods.append(six_i(2, SIX_I_SNS[1], [channel(1, "A b2")]))
    return load_device(tmp_path, device(mods, web_url="http://127.0.0.1:1"))


def edited_info(edit) -> str:
    data = json.loads(SIX_I_JSON)
    edit(data)
    return json.dumps(data)


def test_a_matching_device_has_no_problem(tmp_path):
    assert compare(bench_device(tmp_path), "NONE", parse_infos_status(SIX_I_JSON)) == []


def test_master_only_matches_a_master_only_config(tmp_path):
    dev = load_device(tmp_path, device([master([channel(1, "A")])]))
    assert compare(dev, "NONE", parse_infos_status(MASTER_ONLY_JSON)) == []


def test_a_critical_error_is_a_problem(tmp_path):
    problems = compare(bench_device(tmp_path), "ERR_SD", parse_infos_status(SIX_I_JSON))
    assert len(problems) == 1 and "ERR_SD" in problems[0]


def test_a_declared_module_the_device_does_not_list(tmp_path):
    dev = bench_device(tmp_path, extra_6i=True)
    problems = compare(dev, "NONE", parse_infos_status(SIX_I_JSON))
    assert len(problems) == 1 and SIX_I_SNS[1] in problems[0]


def test_a_listed_module_the_config_does_not_declare(tmp_path):
    dev = load_device(tmp_path, device([master([channel(1, "A")])]))
    problems = compare(dev, "NONE", parse_infos_status(SIX_I_JSON))
    assert len(problems) == 1 and SIX_I_SNS[0] in problems[0]


def test_the_block_order_follows_the_device_id(tmp_path):
    """The device numbers 04001122 as block 1 and 04001121 as block 2; the config
    (ascending serial numbers) says the opposite."""

    def swap(data):
        master_entry, six = data["DeviceListe"]
        data["DeviceListe"] = [
            master_entry,
            {**six, "DeviceID": 1, "DeviceSN32": SIX_I_SNS[1]},
            {**six, "DeviceID": 2, "DeviceSN32": SIX_I_SNS[0]},
        ]

    info = parse_infos_status(edited_info(swap))
    assert [(m.device_id, m.serial_number) for m in info.modules] == [
        (0, MASTER_SN),
        (1, SIX_I_SNS[1]),
        (2, SIX_I_SNS[0]),
    ]
    problems = compare(bench_device(tmp_path, extra_6i=True), "NONE", info)
    assert problems
    assert any(SIX_I_SNS[0] in p and SIX_I_SNS[1] in p for p in problems)


def test_a_phase_mismatch_names_the_channel(tmp_path):
    problems = compare(bench_device(tmp_path, phase=2), "NONE", parse_infos_status(SIX_I_JSON))
    assert len(problems) == 1 and "m1.ch1" in problems[0]


def test_web_check_asks_crit_err_then_infos_status(tmp_path):
    dev = bench_device(tmp_path)
    calls = []

    def get(base, path):
        calls.append((base, path))
        return {"crit_err": "NONE\n", "v1/infos_status": SIX_I_JSON}[path]

    lines, problems = web_check(dev, get=get)
    assert calls == [("http://127.0.0.1:1", "crit_err"), ("http://127.0.0.1:1", "v1/infos_status")]
    assert problems == [] and lines


def test_web_check_reports_inverted_channels(tmp_path):
    def invert(data):
        data["ChannelI"][4]["ChannelIsInverted"] = True  # 04001121 ch2

    info = edited_info(invert)
    lines, problems = web_check(
        bench_device(tmp_path), get=lambda b, p: "NONE" if p == "crit_err" else info
    )
    assert problems == []
    assert any("invert" in line.lower() and SIX_I_SNS[0] in line for line in lines)
    assert not any("invert" in line.lower() and MASTER_SN in line for line in lines)


def test_web_check_needs_a_web_url(tmp_path):
    dev = load_device(tmp_path, device([master()]))
    calls = []
    with pytest.raises(WebError):
        web_check(dev, get=lambda b, p: calls.append(p) or "")
    assert calls == []


def test_web_check_over_http_makes_two_gets(tmp_path):
    with FakeWebUI(routes(gz=True)) as ui:
        mods = [
            master([channel(1, "A b0"), channel(2, "B b0")]),
            six_i(1, SIX_I_SNS[0], [channel(1, "A b1")]),
        ]
        dev = load_device(tmp_path, device(mods, web_url=ui.url))
        lines, problems = web_check(dev)
        assert problems == []
        assert ui.requests == [("GET", "/crit_err"), ("GET", "/v1/infos_status")]


def test_the_fixture_is_not_modified():
    before = copy.deepcopy(json.loads(SIX_I_JSON))
    edited_info(lambda d: d["DeviceListe"].clear())
    assert json.loads(SIX_I_JSON) == before
