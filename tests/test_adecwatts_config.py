"""TOML configuration, device selection and channel selection (docs/configuration.md).

Every rule of the "Rules" table is refused with a message located as
``<file>: device[i].module[b].channels[k].<key>: ...``; the boundaries of each
limit are accepted.
"""

import re
from pathlib import Path

import pytest
from adecwatts.config import load_config
from adecwatts.errors import ConfigError, UsageError
from adecwatts.measure import parse_channel_ids, select
from adecwatts_streams import (
    MASTER_SN,
    PACKAGE_DIR,
    SIX_I_SNS,
    bench,
    channel,
    device,
    load_device,
    master,
    six_i,
    toml_text,
    write_config,
)

DEVICE_KEYS = ("name", "serial_number", "port", "mains_hz", "web_url", "module")
MODULE_KEYS = ("id", "serial_number", "kind", "channels")
CHANNEL_KEYS = ("index", "name", "phase", "enabled", "group", "tags")


def base() -> dict:
    """Master (ch1, ch2) + two 6I (ch1, ch2), the shape of the bench."""
    d = bench(2, indices=(1, 2), web_url="http://192.0.2.10")
    return d


def refused(tmp_path: Path, devices: list[dict] | dict | str) -> tuple[Path, str]:
    if isinstance(devices, str):
        path = tmp_path / "mv2.toml"
        path.write_text(devices, encoding="utf-8")
    else:
        path = write_config(tmp_path, devices)
    with pytest.raises(ConfigError) as info:
        load_config(path)
    return path, str(info.value)


def assert_located(path: Path, message: str, *wheres: str) -> None:
    """The message starts with ``<file>: <where>: `` (an array element index after
    ``where``, e.g. ``tags[1]``, is a finer location and accepted)."""
    patterns = [re.compile(rf"{re.escape(str(path))}: {re.escape(w)}(\[\d+\])?: ") for w in wheres]
    assert any(p.match(message) for p in patterns), (
        f"expected a message located at one of {wheres}, got: {message}"
    )


def _mod(b: int):
    def get(d: dict) -> dict:
        return d["module"][b]

    return get


def _ch(b: int, k: int):
    def get(d: dict) -> dict:
        return d["module"][b]["channels"][k]

    return get


def _set(getter, key, value):
    def mutate(d: dict) -> None:
        getter(d)[key] = value

    return mutate


def _del(getter, key):
    def mutate(d: dict) -> None:
        del getter(d)[key]

    return mutate


def _dev(d: dict) -> dict:
    return d


NINE_6I_SNS = tuple(f"040011{n}" for n in range(21, 30))
M0 = "device[0].module[0]"
M1 = "device[0].module[1]"
C10 = f"{M1}.channels[0]"

# (id, mutation of base(), accepted locations, fragment the message must contain)
CASES = [
    ("name-missing", _del(_dev, "name"), ("device[0].name",), None),
    ("name-space", _set(_dev, "name", "bench lab"), ("device[0].name",), None),
    ("name-slash", _set(_dev, "name", "bench/lab"), ("device[0].name",), None),
    ("name-empty", _set(_dev, "name", ""), ("device[0].name",), None),
    ("name-65", _set(_dev, "name", "n" * 65), ("device[0].name",), None),
    ("name-int", _set(_dev, "name", 3), ("device[0].name",), None),
    ("sn-missing", _del(_dev, "serial_number"), ("device[0].serial_number",), None),
    ("sn-letters", _set(_dev, "serial_number", "02A01109"), ("device[0].serial_number",), None),
    ("sn-int", _set(_dev, "serial_number", 2001109), ("device[0].serial_number",), None),
    (
        "sn-not-master",
        _set(_dev, "serial_number", "02001110"),
        ("device[0].serial_number", "device[0].module[0].serial_number"),
        None,
    ),
    ("port-missing", _del(_dev, "port"), ("device[0].port",), None),
    ("port-empty", _set(_dev, "port", ""), ("device[0].port",), None),
    ("port-4097", _set(_dev, "port", "/" + "p" * 4096), ("device[0].port",), None),
    ("port-newline", _set(_dev, "port", "/dev/ttyUSB0\n"), ("device[0].port",), None),
    ("port-int", _set(_dev, "port", 0), ("device[0].port",), None),
    (
        "mains-60",
        _set(_dev, "mains_hz", 60),
        ("device[0].mains_hz",),
        "60 Hz is not validated: the divisor and the sampleCount band at 60 Hz are unknown",
    ),
    ("mains-49", _set(_dev, "mains_hz", 49), ("device[0].mains_hz",), None),
    ("mains-string", _set(_dev, "mains_hz", "50"), ("device[0].mains_hz",), None),
    ("mains-float", _set(_dev, "mains_hz", 50.0), ("device[0].mains_hz",), None),
    ("mains-bool", _set(_dev, "mains_hz", True), ("device[0].mains_hz",), None),
    ("web-ftp", _set(_dev, "web_url", "ftp://192.0.2.10"), ("device[0].web_url",), None),
    ("web-bare", _set(_dev, "web_url", "192.0.2.10"), ("device[0].web_url",), None),
    ("web-int", _set(_dev, "web_url", 80), ("device[0].web_url",), None),
    ("modules-none", _set(_dev, "module", []), ("device[0].module",), None),
    (
        "modules-10",
        _set(
            _dev,
            "module",
            [master()] + [six_i(b + 1, sn) for b, sn in enumerate(NINE_6I_SNS)],
        ),
        ("device[0].module",),
        None,
    ),
    (
        "first-is-6I",
        _set(_dev, "module", [six_i(1, SIX_I_SNS[0]), six_i(2, SIX_I_SNS[1])]),
        ("device[0].module[0].kind", "device[0].module[0].id", "device[0].module[0]"),
        None,
    ),
    (
        "two-masters",
        _set(
            _dev,
            "module",
            [master(), master([channel(1, "x")], sn="02001110", id=1), six_i(2, SIX_I_SNS[1])],
        ),
        ("device[0].module[1].kind", "device[0].module[1].id", "device[0].module[1]"),
        None,
    ),
    (
        "6I-descending",
        _set(
            _dev,
            "module",
            [master(), six_i(1, SIX_I_SNS[1]), six_i(2, SIX_I_SNS[0], [channel(1, "A b2")])],
        ),
        ("device[0].module[2].serial_number",),
        None,
    ),
    ("master-mono", _set(_mod(0), "kind", "master-mono"), ("device[0].module[0].kind",), "mono"),
    ("kind-unknown", _set(_mod(1), "kind", "7I"), ("device[0].module[1].kind",), None),
    ("id-missing", _del(_mod(1), "id"), ("device[0].module[1].id",), None),
    ("master-id-1", _set(_mod(0), "id", 1), ("device[0].module[0].id",), None),
    ("6I-id-0", _set(_mod(1), "id", 0), ("device[0].module[1].id",), None),
    ("id-duplicate", _set(_mod(2), "id", 1), ("device[0].module[2].id",), None),
    ("id-bool", _set(_mod(1), "id", True), ("device[0].module[1].id",), None),
    ("id-negative", _set(_mod(1), "id", -1), ("device[0].module[1].id",), None),
    ("id-string", _set(_mod(1), "id", "1"), ("device[0].module[1].id",), None),
    ("module-sn-missing", _del(_mod(1), "serial_number"), (f"{M1}.serial_number",), None),
    ("module-sn-letters", _set(_mod(1), "serial_number", "04A"), (f"{M1}.serial_number",), None),
    ("module-sn-int", _set(_mod(1), "serial_number", 4001121), (f"{M1}.serial_number",), None),
    (
        "module-sn-duplicate",
        _set(_mod(2), "serial_number", SIX_I_SNS[0]),
        ("device[0].module[2].serial_number",),
        None,
    ),
    ("channels-int", _set(_mod(1), "channels", 3), ("device[0].module[1].channels",), None),
    (
        "channels-of-strings",
        _set(_mod(1), "channels", ["m1.ch1"]),
        ("device[0].module[1].channels[0]", "device[0].module[1].channels"),
        None,
    ),
    ("index-master-4", _set(_ch(0, 0), "index", 4), (f"{M0}.channels[0].index",), None),
    ("index-0", _set(_ch(1, 0), "index", 0), (f"{C10}.index",), None),
    ("index-missing", _del(_ch(1, 0), "index"), (f"{C10}.index",), None),
    ("index-bool", _set(_ch(1, 0), "index", True), (f"{C10}.index",), None),
    ("index-float", _set(_ch(1, 0), "index", 1.0), (f"{C10}.index",), None),
    ("index-duplicate", _set(_ch(1, 1), "index", 1), (f"{M1}.channels[1].index",), None),
    ("ch-name-missing", _del(_ch(1, 0), "name"), (f"{C10}.name",), None),
    ("ch-name-empty", _set(_ch(1, 0), "name", ""), (f"{C10}.name",), None),
    ("ch-name-65", _set(_ch(1, 0), "name", "c" * 65), (f"{C10}.name",), None),
    ("ch-name-tab", _set(_ch(1, 0), "name", "A\tb1"), (f"{C10}.name",), None),
    (
        "ch-name-duplicate",
        _set(_ch(2, 0), "name", "A b1"),
        ("device[0].module[2].channels[0].name",),
        None,
    ),
    ("phase-0", _set(_ch(1, 0), "phase", 0), (f"{C10}.phase",), None),
    ("phase-4", _set(_ch(1, 0), "phase", 4), (f"{C10}.phase",), None),
    ("phase-bool", _set(_ch(1, 0), "phase", True), (f"{C10}.phase",), None),
    ("enabled-string", _set(_ch(1, 0), "enabled", "yes"), (f"{C10}.enabled",), None),
    ("enabled-int", _set(_ch(1, 0), "enabled", 1), (f"{C10}.enabled",), None),
    ("group-empty", _set(_ch(1, 0), "group", ""), (f"{C10}.group",), None),
    ("group-65", _set(_ch(1, 0), "group", "g" * 65), (f"{C10}.group",), None),
    ("tags-9", _set(_ch(1, 0), "tags", [f"t{n}" for n in range(9)]), (f"{C10}.tags",), None),
    ("tags-duplicate", _set(_ch(1, 0), "tags", ["a", "a"]), (f"{C10}.tags",), None),
    ("tag-33", _set(_ch(1, 0), "tags", ["t" * 33]), (f"{C10}.tags",), None),
    ("tag-empty", _set(_ch(1, 0), "tags", [""]), (f"{C10}.tags",), None),
    ("tags-string", _set(_ch(1, 0), "tags", "screen"), (f"{C10}.tags",), None),
    ("tag-int", _set(_ch(1, 0), "tags", [3]), (f"{C10}.tags",), None),
]


@pytest.mark.parametrize(
    ("mutate", "wheres", "fragment"), [c[1:] for c in CASES], ids=[c[0] for c in CASES]
)
def test_each_rule_is_refused_with_its_location(tmp_path, mutate, wheres, fragment):
    d = base()
    mutate(d)
    path, message = refused(tmp_path, d)
    assert_located(path, message, *wheres)
    if fragment is not None:
        assert fragment in message


def test_the_documented_example_message(tmp_path):
    """configuration.md: `device[0].module[2].channels[1].index: 7 is out of range 1..6
    for a 6I module`."""
    d = base()
    d["module"][2]["channels"][1]["index"] = 7
    path, message = refused(tmp_path, d)
    assert message == (
        f"{path}: device[0].module[2].channels[1].index: 7 is out of range 1..6 for a 6I module"
    )


@pytest.mark.parametrize(
    ("table", "getter", "allowed"),
    [
        ("device[0]", _dev, DEVICE_KEYS),
        ("device[0].module[1]", _mod(1), MODULE_KEYS),
        ("device[0].module[1].channels[0]", _ch(1, 0), CHANNEL_KEYS),
    ],
)
def test_an_unknown_key_is_refused_naming_the_allowed_keys(tmp_path, table, getter, allowed):
    d = base()
    getter(d)["colour"] = "red"
    path, message = refused(tmp_path, d)
    assert_located(path, message, table, f"{table}.colour")
    assert "colour" in message
    for key in allowed:
        assert key in message, f"allowed key {key!r} not named: {message}"


def test_an_unknown_top_level_key_is_refused(tmp_path):
    _, message = refused(tmp_path, 'colour = "red"\n' + toml_text([base()]))
    assert "colour" in message and "device" in message


def test_a_file_without_device_is_refused(tmp_path):
    path, message = refused(tmp_path, "# nothing declared\n")
    assert_located(path, message, "device")


def test_device_must_be_an_array_of_tables(tmp_path):
    path, message = refused(tmp_path, 'device = "bench"\n')
    assert_located(path, message, "device")


def test_a_toml_syntax_error_reports_the_line_and_column(tmp_path):
    text = toml_text([base()]).replace('port = "', "port = ", 1)
    line = next(n for n, row in enumerate(text.splitlines(), 1) if row.startswith("port = "))
    path, message = refused(tmp_path, text)
    assert message.startswith(f"{path}: ")
    assert f"line {line}" in message and "column" in message


def test_a_file_that_is_not_utf8_is_refused(tmp_path):
    path = tmp_path / "mv2.toml"
    path.write_bytes(toml_text([base()]).replace("A b1", "A b1 \xe9").encode("latin-1"))
    with pytest.raises(ConfigError) as info:
        load_config(path)
    assert str(path) in str(info.value)


@pytest.mark.parametrize("kind", ["missing", "directory"])
def test_an_unreadable_file_is_a_config_error(tmp_path, kind):
    path = tmp_path / "nothing.toml"
    if kind == "directory":
        path.mkdir()
    with pytest.raises(ConfigError) as info:
        load_config(path)
    assert str(path) in str(info.value)


def test_device_names_are_unique(tmp_path):
    second = bench(1, sn="02001110")
    second["module"][0]["serial_number"] = "02001110"
    path, message = refused(tmp_path, [base(), second])
    assert_located(path, message, "device[1].name")


def test_device_serial_numbers_are_unique(tmp_path):
    second = bench(1, name="other")
    path, message = refused(tmp_path, [base(), second])
    assert_located(path, message, "device[1].serial_number")


# --------------------------------------------------------------------------- accepted


def test_the_loaded_model(tmp_path):
    d = base()
    d["module"][1]["channels"][1].update(phase=3, enabled=False, group="desk", tags=["screen", "x"])
    dev = load_device(tmp_path, d)
    assert (dev.name, dev.serial_number, dev.port, dev.mains_hz, dev.web_url) == (
        "bench",
        MASTER_SN,
        "/nonexistent/adecwatts-test-port",
        50,
        "http://192.0.2.10",
    )
    assert [(m.id, m.serial_number, m.kind, m.block) for m in dev.modules] == [
        (0, MASTER_SN, "master-tri", 0),
        (1, SIX_I_SNS[0], "6I", 1),
        (2, SIX_I_SNS[1], "6I", 2),
    ]
    assert dev.n_blocks == 3
    ch = dev.modules[1].channels
    assert (ch[0].index, ch[0].name, ch[0].phase, ch[0].enabled, ch[0].group) == (
        1,
        "A b1",
        1,
        True,
        None,
    )
    assert tuple(ch[0].tags) == ()
    assert (ch[1].phase, ch[1].enabled, ch[1].group, tuple(ch[1].tags)) == (
        3,
        False,
        "desk",
        ("screen", "x"),
    )
    assert [ref.id for ref in dev.channels()] == [
        "m0.ch1",
        "m0.ch2",
        "m1.ch1",
        "m1.ch2",
        "m2.ch1",
        "m2.ch2",
    ]
    ref = dev.channel("m2.ch1")
    assert ref is not None and ref.module.serial_number == SIX_I_SNS[1] and ref.channel.index == 1
    assert dev.channel("m3.ch1") is None and dev.channel("m1.ch3") is None


def test_optional_fields_default(tmp_path):
    d = base()
    del d["web_url"]
    dev = load_device(tmp_path, d)
    assert dev.mains_hz == 50 and dev.web_url is None


def test_the_upper_limits_are_accepted(tmp_path):
    """Every limit at its boundary: 64-char names, a 4096-char port, 9 modules,
    index 3 on the master and 6 on a 6I, phase 3, 8 tags of 32 characters."""
    tags = [f"{n}" * 32 for n in range(8)]
    mods = [master([channel(3, "m" * 64, phase=3, group="g" * 64, tags=tags)])]
    mods += [
        six_i(b + 1, sn, [channel(6, f"six {b + 1}", phase=2)])
        for b, sn in enumerate(NINE_6I_SNS[:8])
    ]
    name, port = "N._-" + "n" * 60, "/" + "p" * 4095
    d = device(mods, name=name, port=port, mains_hz=50, web_url="https://mv2")
    dev = load_device(tmp_path, d)
    assert dev.n_blocks == 9 and len(dev.name) == 64 and len(dev.port) == 4096
    first = dev.modules[0].channels[0]
    assert (first.index, len(first.name), first.phase, len(first.group), len(first.tags)) == (
        3,
        64,
        3,
        64,
        8,
    )
    assert [m.block for m in dev.modules] == list(range(9))


def test_a_module_without_channels_keeps_its_block(tmp_path):
    mods = [master([]), six_i(1, SIX_I_SNS[0], []), six_i(2, SIX_I_SNS[1], [channel(4, "x")])]
    del mods[0]["channels"]
    dev = load_device(tmp_path, device(mods))
    assert [m.block for m in dev.modules] == [0, 1, 2]
    assert [ref.id for ref in dev.channels()] == ["m2.ch4"]
    assert dev.channels()[0].module.block == 2


def test_module_ids_need_not_equal_blocks(tmp_path):
    mods = [master(), six_i(7, SIX_I_SNS[0]), six_i(5, SIX_I_SNS[1], [channel(2, "x")])]
    dev = load_device(tmp_path, device(mods))
    assert [(m.id, m.block) for m in dev.modules] == [(0, 0), (7, 1), (5, 2)]
    assert [ref.id for ref in dev.channels()] == ["m0.ch1", "m7.ch1", "m5.ch2"]


def test_channel_names_are_unique_per_device_only(tmp_path):
    other = bench(1, name="other", sn="02001110")
    other["module"][0]["serial_number"] = "02001110"
    config = load_config(write_config(tmp_path, [base(), other]))
    assert [d.name for d in config.devices] == ["bench", "other"]


def test_the_shipped_example_loads():
    config = load_config(PACKAGE_DIR / "examples" / "adecwatts.example.toml")
    assert config.devices


# A four-module bench as an operator writes it: a master and three 6I on one RJ
# chain, two monitored channels per module, indented module tables and inline
# channel tables.
FOUR_MODULE_BENCH = """
[[device]]
name = "bench"
serial_number = "02001109"
port = "/dev/ttyUSB0"
mains_hz = 50
""" + "".join(
    f"""
  [[device.module]]
  id = {i}
  serial_number = "{sn}"
  kind = "{kind}"
  channels = [
    {{ index = 1, name = "monitor A ({i})", phase = 1, group = "monitor A" }},
    {{ index = 2, name = "monitor B ({i})", phase = 1, group = "monitor B" }},
  ]
"""
    for i, sn, kind in (
        (0, "02001109", "master-tri"),
        (1, "04001121", "6I"),
        (2, "04001122", "6I"),
        (3, "04001123", "6I"),
    )
)


def test_a_four_module_bench_loads_in_block_order(tmp_path):
    path = tmp_path / "bench.toml"
    path.write_text(FOUR_MODULE_BENCH, encoding="utf-8")
    dev = load_config(path).device(MASTER_SN)
    assert [(m.id, m.serial_number, m.block) for m in dev.modules] == [
        (0, "02001109", 0),
        (1, "04001121", 1),
        (2, "04001122", 2),
        (3, "04001123", 3),
    ]
    assert [ref.id for ref in dev.channels()] == [f"m{m}.ch{c}" for m in range(4) for c in (1, 2)]


# --------------------------------------------------------------------------- devices


def two_devices() -> list[dict]:
    other = bench(1, name="other", sn="02001110")
    other["module"][0]["serial_number"] = "02001110"
    return [base(), other]


def test_one_device_is_chosen_implicitly(tmp_path):
    config = load_config(write_config(tmp_path, base()))
    assert config.device(None).name == "bench"
    assert config.device(MASTER_SN).name == "bench"
    with pytest.raises(UsageError):
        config.device("02001110")


def test_several_devices_need_a_serial_number(tmp_path):
    config = load_config(write_config(tmp_path, two_devices()))
    with pytest.raises(UsageError) as info:
        config.device(None)
    assert "--device" in str(info.value)
    assert config.device("02001110").name == "other"
    assert config.device(MASTER_SN).name == "bench"
    with pytest.raises(UsageError):
        config.device("02009999")


# --------------------------------------------------------------------------- selection


def selection_device(tmp_path, *, disabled: tuple[str, ...] = ()) -> object:
    d = base()
    for m in d["module"]:
        for c in m["channels"]:
            if f"m{m['id']}.ch{c['index']}" in disabled:
                c["enabled"] = False
    return load_device(tmp_path, d)


def ids_of(sel) -> list[str]:
    return [ref.id for ref in sel.channels]


def test_legacy_takes_the_only_enabled_channel(tmp_path):
    enabled = "m1.ch2"
    all_ids = [f"m{m}.ch{c}" for m in range(3) for c in (1, 2)]
    dev = selection_device(tmp_path, disabled=tuple(i for i in all_ids if i != enabled))
    assert ids_of(select(dev, "legacy")) == [enabled]


@pytest.mark.parametrize("n_enabled", [0, 2, 6])
def test_legacy_refuses_any_other_count_without_channels(tmp_path, n_enabled):
    all_ids = [f"m{m}.ch{c}" for m in range(3) for c in (1, 2)]
    dev = selection_device(tmp_path, disabled=tuple(all_ids[n_enabled:]))
    with pytest.raises(UsageError) as info:
        select(dev, "legacy")
    assert "--channels" in str(info.value)


def test_legacy_takes_exactly_one_given_channel(tmp_path):
    dev = selection_device(tmp_path)
    assert ids_of(select(dev, "legacy", ["m2.ch1"])) == ["m2.ch1"]
    with pytest.raises(UsageError):
        select(dev, "legacy", ["m0.ch1", "m1.ch1"])


def test_rich_takes_every_enabled_channel_in_config_order(tmp_path):
    dev = selection_device(tmp_path, disabled=("m0.ch2", "m2.ch1"))
    assert ids_of(select(dev, "rich")) == ["m0.ch1", "m1.ch1", "m1.ch2", "m2.ch2"]


def test_rich_refuses_a_config_without_enabled_channel(tmp_path):
    all_ids = tuple(f"m{m}.ch{c}" for m in range(3) for c in (1, 2))
    dev = selection_device(tmp_path, disabled=all_ids)
    with pytest.raises(UsageError):
        select(dev, "rich")


def test_given_channels_keep_the_config_order(tmp_path):
    dev = selection_device(tmp_path)
    assert ids_of(select(dev, "rich", ["m2.ch2", "m0.ch1", "m1.ch2"])) == [
        "m0.ch1",
        "m1.ch2",
        "m2.ch2",
    ]


@pytest.mark.parametrize("fmt", ["rich", "legacy"])
@pytest.mark.parametrize(
    "ids",
    [["m1.ch1", "m1.ch1"], ["m3.ch1"], ["m1.ch3"], ["m0.ch2"]],
    ids=["duplicate", "unknown-module", "unknown-index", "disabled"],
)
def test_refused_channel_ids(tmp_path, fmt, ids):
    dev = selection_device(tmp_path, disabled=("m0.ch2",))
    with pytest.raises(UsageError):
        select(dev, fmt, ids)


def test_channel_ids_parse():
    assert parse_channel_ids("m0.ch1") == ["m0.ch1"]
    assert parse_channel_ids("m0.ch1,m12.ch6") == ["m0.ch1", "m12.ch6"]


@pytest.mark.parametrize(
    "text",
    ["", "m1", "m1ch2", "m1.ch", "m.ch2", "x", "m1.ch2,", ",m1.ch2", "M1.CH2", "m-1.ch2"]
    + ["m1.ch2.x", "m1.c2"],
)
def test_malformed_channel_ids_are_refused(text):
    with pytest.raises(UsageError):
        parse_channel_ids(text)


def series_ids(sel) -> list[str]:
    return [s.id for s in sel.series]


def test_rich_series_voltages_of_the_used_phases_then_channels(tmp_path):
    """Voltages by phase (only the phases the selected channels use), then channels in
    config order, current before power (docs/output-formats.md, "Ordering")."""
    d = base()
    d["module"][2]["channels"][0]["phase"] = 3
    dev = load_device(tmp_path, d)
    sel = select(dev, "rich", ["m2.ch1", "m0.ch2"])
    assert series_ids(sel) == [
        "bench/m0.u1/voltage",
        "bench/m0.u3/voltage",
        "bench/m0.ch2/current",
        "bench/m0.ch2/power",
        "bench/m2.ch1/current",
        "bench/m2.ch1/power",
    ]
    only_6i_phase_3 = select(dev, "rich", ["m2.ch1"])
    assert series_ids(only_6i_phase_3) == [
        "bench/m0.u3/voltage",
        "bench/m2.ch1/current",
        "bench/m2.ch1/power",
    ]


# --------------------------------------------------------------------------- UTF-8 byte limits
# docs/configuration.md: channel names and groups are 1..64
# bytes in UTF-8, tags 1..32 bytes, the port 1..4096 bytes; a character counts its
# encoded size. The device name keeps its ASCII pattern and its 64 limit.

FOUR = "\U0001f600"  # 4 bytes in UTF-8
THREE = "€"  # 3 bytes
TWO = "é"  # 2 bytes

# (id, longest accepted text, shortest refused text) for a 64-byte limit
TEXT_64 = [
    ("4-byte", FOUR * 16, FOUR * 17),  # 64 B accepted, 68 B refused
    ("4-byte+ascii", FOUR * 15 + "abcd", FOUR * 15 + "abcde"),  # 64 B, 65 B
    ("3-byte", THREE * 21, THREE * 22),  # 63 B, 66 B
    ("3-byte+ascii", THREE * 21 + "a", THREE * 21 + "ab"),  # 64 B, 65 B
    ("2-byte", TWO * 32, TWO * 33),  # 64 B, 66 B
    ("ascii", "c" * 64, "c" * 65),
]
# the same for a tag (32 bytes)
TAG_32 = [
    ("4-byte", FOUR * 8, FOUR * 9),  # 32 B, 36 B
    ("4-byte+ascii", FOUR * 7 + "abcd", FOUR * 7 + "abcde"),  # 32 B, 33 B
    ("3-byte", THREE * 10, THREE * 11),  # 30 B, 33 B
    ("2-byte", TWO * 16, TWO * 17),  # 32 B, 34 B
    ("ascii", "t" * 32, "t" * 33),
]
# the same for the port (4096 bytes)
PORT_4096 = [
    ("4-byte", "/" + FOUR * 1023 + "abc", "/" + FOUR * 1023 + "abcd"),  # 4096 B, 4097 B
    ("4-byte-only", "/" + FOUR * 1023 + "abc", "/" + FOUR * 1024),  # 4097 B in 1025 chars
    ("ascii", "/" + "p" * 4095, "/" + "p" * 4096),
]


def _ids(cases: list[tuple]) -> list[str]:
    return [c[0] for c in cases]


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def assert_refused_at(path: Path, message: str, where: str, limit: str) -> None:
    """Located exactly at ``where`` (no other field), the limit given in bytes."""
    assert message.startswith(f"{path}: {where}: "), f"expected {where}, got: {message}"
    assert limit in message, f"the limit {limit!r} is not stated in bytes: {message}"


@pytest.mark.parametrize(("ok", "bad"), [c[1:] for c in TEXT_64], ids=_ids(TEXT_64))
def test_a_channel_name_of_64_utf8_bytes_is_accepted(tmp_path, ok, bad):
    assert _utf8_len(ok) <= 64 < _utf8_len(bad)  # the cases themselves
    d = base()
    d["module"][1]["channels"][0]["name"] = ok
    assert load_device(tmp_path, d).modules[1].channels[0].name == ok


@pytest.mark.parametrize(("ok", "bad"), [c[1:] for c in TEXT_64], ids=_ids(TEXT_64))
def test_a_channel_name_over_64_utf8_bytes_is_refused(tmp_path, ok, bad):
    d = base()
    d["module"][1]["channels"][0]["name"] = bad
    path, message = refused(tmp_path, d)
    assert_refused_at(path, message, "device[0].module[1].channels[0].name", "64 bytes")


@pytest.mark.parametrize(("ok", "bad"), [c[1:] for c in TEXT_64], ids=_ids(TEXT_64))
def test_a_group_of_64_utf8_bytes_is_accepted(tmp_path, ok, bad):
    d = base()
    d["module"][2]["channels"][1]["group"] = ok
    assert load_device(tmp_path, d).modules[2].channels[1].group == ok


@pytest.mark.parametrize(("ok", "bad"), [c[1:] for c in TEXT_64], ids=_ids(TEXT_64))
def test_a_group_over_64_utf8_bytes_is_refused(tmp_path, ok, bad):
    d = base()
    d["module"][2]["channels"][1]["group"] = bad
    path, message = refused(tmp_path, d)
    assert_refused_at(path, message, "device[0].module[2].channels[1].group", "64 bytes")


@pytest.mark.parametrize(("ok", "bad"), [c[1:] for c in TAG_32], ids=_ids(TAG_32))
def test_a_tag_of_32_utf8_bytes_is_accepted(tmp_path, ok, bad):
    assert _utf8_len(ok) <= 32 < _utf8_len(bad)
    d = base()
    d["module"][0]["channels"][1]["tags"] = ["first", ok]
    assert tuple(load_device(tmp_path, d).modules[0].channels[1].tags) == ("first", ok)


@pytest.mark.parametrize(("ok", "bad"), [c[1:] for c in TAG_32], ids=_ids(TAG_32))
def test_a_tag_over_32_utf8_bytes_is_refused(tmp_path, ok, bad):
    """The second tag is too long: the location is that tag (``tags[1]``) or the tag
    list, never the first tag or another field."""
    d = base()
    d["module"][0]["channels"][1]["tags"] = ["first", bad]
    path, message = refused(tmp_path, d)
    where = "device[0].module[0].channels[1].tags"
    assert message.startswith((f"{path}: {where}[1]: ", f"{path}: {where}: ")), message
    assert "32 bytes" in message, message


def test_eight_tags_of_32_utf8_bytes_are_accepted(tmp_path):
    tags = [chr(0x1F600 + n) + FOUR * 7 for n in range(8)]  # 8 distinct tags of 32 B
    d = base()
    d["module"][1]["channels"][1]["tags"] = tags
    assert tuple(load_device(tmp_path, d).modules[1].channels[1].tags) == tuple(tags)


@pytest.mark.parametrize(("ok", "bad"), [c[1:] for c in PORT_4096], ids=_ids(PORT_4096))
def test_a_port_of_4096_utf8_bytes_is_accepted(tmp_path, ok, bad):
    assert _utf8_len(ok) == 4096 < _utf8_len(bad)
    assert load_device(tmp_path, device(port=ok)).port == ok


@pytest.mark.parametrize(("ok", "bad"), [c[1:] for c in PORT_4096], ids=_ids(PORT_4096))
def test_a_port_over_4096_utf8_bytes_is_refused(tmp_path, ok, bad):
    path, message = refused(tmp_path, device(port=bad))
    assert_refused_at(path, message, "device[0].port", "4096 bytes")


@pytest.mark.parametrize("name", [TWO * 32, "b" + TWO + "nch", "n" * 60 + FOUR])
def test_the_device_name_stays_ascii(tmp_path, name):
    """The device name keeps [A-Za-z0-9._-]+: a non-ASCII name is refused even
    within 64 bytes (it names the series)."""
    path, message = refused(tmp_path, device(name=name))
    assert message.startswith(f"{path}: device[0].name: "), message


def test_the_device_name_keeps_its_64_character_limit(tmp_path):
    assert load_device(tmp_path, device(name="d" * 64)).name == "d" * 64
    path, message = refused(tmp_path, device(name="d" * 65))
    assert message.startswith(f"{path}: device[0].name: "), message


# web_url takes 1..4096 bytes in UTF-8, like the port (docs/configuration.md), on top of
# its http:// or https:// prefix.
ZERO_WIDTH_SPACE = chr(0x200B)  # format character (Cf): not printable
WEB_URL_4096 = [
    ("ascii", "http://" + "w" * 4089, "http://" + "w" * 4090),  # 4096 B, 4097 B
    ("4-byte+ascii", "https://" + FOUR * 1022, "https://" + FOUR * 1022 + "x"),  # 4096 B, 4097 B
    ("4-byte-only", "https://" + FOUR * 1022, "https://" + FOUR * 1023),  # 4100 B in 1031 chars
]


@pytest.mark.parametrize(("ok", "bad"), [c[1:] for c in WEB_URL_4096], ids=_ids(WEB_URL_4096))
def test_a_web_url_of_4096_utf8_bytes_is_accepted(tmp_path, ok, bad):
    assert _utf8_len(ok) == 4096 < _utf8_len(bad)
    d = base()
    d["web_url"] = ok
    assert load_device(tmp_path, d).web_url == ok


@pytest.mark.parametrize(("ok", "bad"), [c[1:] for c in WEB_URL_4096], ids=_ids(WEB_URL_4096))
def test_a_web_url_over_4096_utf8_bytes_is_refused(tmp_path, ok, bad):
    d = base()
    d["web_url"] = bad
    path, message = refused(tmp_path, d)
    assert_refused_at(path, message, "device[0].web_url", "4096 bytes")


@pytest.mark.parametrize(
    "value",
    ["", "http://mv2\n", "http://m\tv2", "http://mv2\x7f", "http://mv2" + ZERO_WIDTH_SPACE],
    ids=["empty", "newline", "tab", "del", "zero-width-space"],
)
def test_an_empty_or_unprintable_web_url_is_refused(tmp_path, value):
    """Given but empty is not "absent": refused at the key, as an unprintable URL is."""
    d = base()
    d["web_url"] = value
    path, message = refused(tmp_path, d)
    assert message.startswith(f"{path}: device[0].web_url: "), message


UNPRINTABLE = ["a\tb", "end\n", "del\x7f", "zero" + ZERO_WIDTH_SPACE + "width"]
UNPRINTABLE_IDS = ["tab", "newline", "del", "zero-width-space"]


@pytest.mark.parametrize("text", UNPRINTABLE, ids=UNPRINTABLE_IDS)
def test_an_unprintable_group_is_refused_where_it_is(tmp_path, text):
    """Printable text, as a name: well within 64 bytes, still refused at its own key."""
    d = base()
    d["module"][2]["channels"][1]["group"] = text
    path, message = refused(tmp_path, d)
    assert message.startswith(f"{path}: device[0].module[2].channels[1].group: "), message


@pytest.mark.parametrize("text", UNPRINTABLE, ids=UNPRINTABLE_IDS)
def test_an_unprintable_tag_is_refused_where_it_is(tmp_path, text):
    d = base()
    d["module"][0]["channels"][1]["tags"] = ["first", text]
    path, message = refused(tmp_path, d)
    where = "device[0].module[0].channels[1].tags"
    assert message.startswith((f"{path}: {where}[1]: ", f"{path}: {where}: ")), message


# --------------------------------------------------------------------------- serials and ids
# configuration.md (maintainer): a serial number, the device's and every
# module's, is a string of 1 to 16 digits (real ones have 8); a module id is 0 for the
# master and 1 to 999 for a 6I. Out of range: a ConfigError at that key naming the
# limit, never a bare ValueError (int() refuses a string over 4300 digits). The other
# rules on ids are unchanged.

SN_LOCATIONS = [
    "device[0].serial_number",
    "device[0].module[0].serial_number",
    "device[0].module[1].serial_number",
    "device[0].module[2].serial_number",
]


def with_serial(where: str, value: str) -> dict:
    """base() with ``value`` at ``where`` only (the device's is not the master's then)."""
    d = base()
    if where == "device[0].serial_number":
        d["serial_number"] = value
    else:
        d["module"][int(where[len("device[0].module[")])]["serial_number"] = value
    return d


@pytest.mark.parametrize(
    ("master_sn", "six_i_sns"),
    [
        ("9" * 16, ("4" + "0" * 14 + "1", "4" + "0" * 14 + "2")),
        ("0" * 15 + "7", ("0" * 15 + "8", "0" * 15 + "9")),  # 16 digits, leading zeros
        ("2", ("4", "5")),  # 1 digit
    ],
    ids=["16-digits", "16-leading-zeros", "1-digit"],
)
def test_serial_numbers_of_1_to_16_digits_are_accepted(tmp_path, master_sn, six_i_sns):
    d = base()
    d["serial_number"] = d["module"][0]["serial_number"] = master_sn
    d["module"][1]["serial_number"], d["module"][2]["serial_number"] = six_i_sns
    dev = load_device(tmp_path, d)
    assert dev.serial_number == master_sn
    assert [m.serial_number for m in dev.modules] == [master_sn, *six_i_sns]


@pytest.mark.parametrize(
    "value",
    ["1" * 17, "0" * 16 + "1", "9" * 4301, "9" * 5000],
    ids=["17-digits", "17-leading-zeros", "4301-digits", "5000-digits"],
)
@pytest.mark.parametrize("where", SN_LOCATIONS)
def test_a_serial_number_over_16_digits_is_refused_where_it_is(tmp_path, where, value):
    """Located at that key, stating the 16-digit limit; a ConfigError even where the
    6I order check would compare it as an integer (module[1], module[2])."""
    path, message = refused(tmp_path, with_serial(where, value))  # a ValueError fails here
    prefix = f"{path}: {where}: "
    assert message.startswith(prefix), message[:300]
    rule = message[len(prefix) :]  # the tmp path may hold "16" (pytest-16xx)
    assert "16" in rule.replace(value, "") and "digit" in rule, rule[:300]


SUPERSCRIPT_TWO = chr(0xB2)  # str.isdigit() but not decimal: int() raises ValueError
ARABIC_INDIC_SN = "".join(chr(0x660 + int(c)) for c in MASTER_SN)  # decimal to int() and \d
FULLWIDTH_SN = "".join(chr(0xFF10 + int(c)) for c in "02")  # decimal to int() and \d


@pytest.mark.parametrize(
    "value",
    ["", SUPERSCRIPT_TWO, "0200110" + SUPERSCRIPT_TWO, ARABIC_INDIC_SN, FULLWIDTH_SN],
    ids=["empty", "superscript-2", "superscript-last", "arabic-indic", "fullwidth"],
)
@pytest.mark.parametrize("where", SN_LOCATIONS)
def test_a_serial_number_of_no_digit_or_other_digits_is_refused_where_it_is(tmp_path, where, value):
    """1 to 16 of the digits 0-9, as the MV2 reports them: an empty string is refused,
    and so are other Unicode digits. U+00B2 (superscript two) is a digit to
    str.isdigit() but int() raises a bare ValueError on it (the 6I order check, module[1]
    and module[2]); Arabic-Indic and fullwidth digits are decimal to int() and to \\d.
    Located at that key, stating the rule."""
    path, message = refused(tmp_path, with_serial(where, value))  # a ValueError fails here
    prefix = f"{path}: {where}: "
    assert message.startswith(prefix), message[:300]
    rule = message[len(prefix) :]
    assert "16" in rule and "digit" in rule, rule[:300]


@pytest.mark.parametrize("ids", [(999, 998), (1, 999), (999, 1)])
def test_6i_ids_up_to_999_are_accepted(tmp_path, ids):
    d = base()
    d["module"][1]["id"], d["module"][2]["id"] = ids
    dev = load_device(tmp_path, d)
    assert [m.id for m in dev.modules] == [0, *ids]
    assert [ref.id for ref in dev.channels()][2:] == [
        f"m{ids[0]}.ch1",
        f"m{ids[0]}.ch2",
        f"m{ids[1]}.ch1",
        f"m{ids[1]}.ch2",
    ]


@pytest.mark.parametrize("ident", [1000, 1001, 10**6, 2**63 - 1])
@pytest.mark.parametrize("b", [1, 2])
def test_a_6i_id_over_999_is_refused_where_it_is(tmp_path, b, ident):
    d = base()
    d["module"][b]["id"] = ident
    path, message = refused(tmp_path, d)
    prefix = f"{path}: device[0].module[{b}].id: "
    assert message.startswith(prefix), message
    assert "999" in message[len(prefix) :], message  # the rule, not the tmp path


@pytest.mark.parametrize("ident", [1, 999, 1000, -1])
def test_the_master_id_is_still_0(tmp_path, ident):
    d = base()
    d["module"][0]["id"] = ident
    path, message = refused(tmp_path, d)
    assert message.startswith(f"{path}: device[0].module[0].id: "), message


@pytest.mark.parametrize(
    "ident", [0, -1, True, "999", 999.0], ids=["zero", "negative", "bool", "string", "float"]
)
def test_the_other_6i_id_rules_are_unchanged(tmp_path, ident):
    d = base()
    d["module"][2]["id"] = ident
    path, message = refused(tmp_path, d)
    assert message.startswith(f"{path}: device[0].module[2].id: "), message


def test_two_6i_modules_cannot_share_id_999(tmp_path):
    d = base()
    d["module"][1]["id"] = d["module"][2]["id"] = 999
    path, message = refused(tmp_path, d)
    assert message.startswith(f"{path}: device[0].module[2].id: "), message
