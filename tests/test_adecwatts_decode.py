"""Frame layout and decoding: codec, decode_values, against the audit's decoder.

docs/protocol.md: little-endian ``FE FD FC FB | len u16 = 22 + 48 M | id u16 |
delta u32 | sampleCount u32 | U1..U3 f32 | per block I[6] f32, P[6] f32 | XOR``.
Urms = sqrt(U / 156), Irms = sqrt(I / 156), P = P / 156: the divisor is fixed,
never the header sampleCount. The expected sums of the captures come from the
audit's independent decoder (tests/data/README.md), never from this driver.
"""

import functools
import hashlib
import math
import operator
import random
import struct

import pytest
from adecwatts.device.decode import decode_values
from adecwatts.protocol.codec import RawFrame, decode, encode, xor_checksum
from adecwatts.protocol.framing import Framer
from adecwatts_streams import DIVISOR, SYNC, audit_reference, fixture, steady

REFERENCE = audit_reference()
CAPTURES = sorted(REFERENCE)


def framed(name: str):
    framer = Framer()
    out = framer.feed(fixture(name), None) + framer.close()
    return out, framer


def canonical(raw: RawFrame) -> bytes:
    """The digest input of tests/data/README.md: id, sampleCount, then every sum
    as float32 in the order U, I (block major), P (block major)."""
    sums = (*raw.u_sums, *raw.i_sums, *raw.p_sums)
    return struct.pack("<HI", raw.frame_id, raw.sample_count) + struct.pack(f"<{len(sums)}f", *sums)


@pytest.mark.parametrize("name", CAPTURES)
def test_capture_frames_match_the_audit_decoder(name):
    ref = REFERENCE[name]
    frames, framer = framed(name)
    size = ref["frame_size"]
    assert len(frames) == ref["frames"]
    assert [f.offset for f in frames] == [
        ref["first_offset"] + k * size for k in range(len(frames))
    ]
    assert all(len(f.data) == size for f in frames)
    raws = [decode(f.data) for f in frames]
    assert [r.frame_id for r in raws] == [ref["first_id"] + k for k in range(len(raws))]
    assert [r.sample_count for r in raws] == ref["sample_counts"]
    assert {r.n_blocks for r in raws} == {(size - 29) // 48}
    digest = hashlib.sha256(b"".join(canonical(r) for r in raws)).hexdigest()
    assert digest == ref["sums_sha256"]
    counters = framer.counters
    assert dict(counters.rejected) == ref["rejected"]
    assert counters.bytes_in == ref["bytes"]
    # the only bytes outside frames are the head before the first one (t1.6: a
    # partial first frame, the CRC reject the audit counts too)
    assert counters.bytes_skipped == ref["first_offset"] + ref["bytes_outside_frames"]
    assert counters.bytes_framed == ref["frames"] * size


@pytest.mark.parametrize("name", CAPTURES)
def test_master_payload_changes_where_the_audit_sees_them(name):
    """The master payload (U + block 0) changes every 4th frame only."""
    raws = [decode(f.data) for f in framed(name)[0]]
    changes = [
        k for k in range(1, len(raws)) if raws[k].master_payload() != raws[k - 1].master_payload()
    ]
    assert changes == REFERENCE[name]["master_changes"]
    assert all(b - a == 4 for a, b in zip(changes, changes[1:]))


@pytest.mark.parametrize("name", CAPTURES)
def test_the_explicit_frame_decodes_with_the_fixed_divisor(name):
    ex = REFERENCE[name]["explicit"]
    raw = decode(framed(name)[0][ex["index"]].data)
    assert raw.sample_count == ex["sample_count"] == 157
    assert list(raw.u_sums) == ex["u_sums"]
    assert list(raw.i_sums) == ex["i_sums"]
    assert list(raw.p_sums) == ex["p_sums"]
    values = decode_values(raw)
    for got, s in zip(values.u, ex["u_sums"]):
        assert got == pytest.approx(math.sqrt(s / 156), rel=1e-12)
        # the header count is not the divisor: 157 gives a value 0.32 % lower
        assert got != pytest.approx(math.sqrt(s / 157), rel=1e-4)
    for got, s in zip(values.i, ex["i_sums"]):
        assert got == pytest.approx(math.sqrt(s / 156), rel=1e-12, abs=0)
    for got, s in zip(values.p, ex["p_sums"]):
        assert got == pytest.approx(s / 156, rel=1e-12, abs=0)
    assert all(values.module_ok) and values.pads_zero


@pytest.mark.parametrize("name", CAPTURES)
def test_every_capture_frame_decodes_with_156(name):
    for f in framed(name)[0]:
        raw = decode(f.data)
        values = decode_values(raw)
        assert values.u == pytest.approx([math.sqrt(s / DIVISOR) for s in raw.u_sums], rel=1e-12)
        assert values.i == pytest.approx([math.sqrt(s / DIVISOR) for s in raw.i_sums], rel=1e-12)
        assert values.p == pytest.approx([s / DIVISOR for s in raw.p_sums], rel=1e-12)
        assert values.module_ok == (True,) * raw.n_blocks
        assert values.pads_zero  # tri master ch4-6 read exactly 0.0


def test_power_cut_frames_keep_the_fixed_divisor():
    """bench_cut: sampleCount 116 and 200 carry sums that still divide by 156."""
    raws = [decode(f.data) for f in framed("bench_cut_34855.bin")[0]]
    for k in (10, 11, 33):
        raw = raws[k]
        assert raw.sample_count in (116, 200)
        assert decode_values(raw).u[0] == pytest.approx(math.sqrt(raw.u_sums[0] / 156), rel=1e-12)
    # U1 near 0.57 V during the cut, about 230 V before it
    assert decode_values(raws[11]).u[0] == pytest.approx(0.567, abs=0.002)
    assert decode_values(raws[0]).u[0] == pytest.approx(229.889, abs=0.001)


def hand_built(frame_id: int, delta: int, sc: int, u, i_blocks, p_blocks) -> bytes:
    """A frame written field by field from the table of docs/protocol.md."""
    m = len(i_blocks)
    body = struct.pack("<HHII", 22 + 48 * m, frame_id, delta, sc) + struct.pack("<3f", *u)
    for i6, p6 in zip(i_blocks, p_blocks):
        body += struct.pack("<6f", *i6) + struct.pack("<6f", *p6)
    crc = functools.reduce(operator.xor, body, 0)
    return SYNC + body + bytes([crc])


@pytest.mark.parametrize("m", range(1, 10))
def test_the_layout_of_docs_protocol(m):
    u = (8252400.0, 156.0, 624.0)
    i_blocks = [[b * 10 + k + 0.5 for k in range(6)] for b in range(m)]
    p_blocks = [[-(b * 10 + k) - 0.25 for k in range(6)] for b in range(m)]
    data = hand_built(65535, 0xDEADBEEF, 157, u, i_blocks, p_blocks)
    assert len(data) == 29 + 48 * m
    raw = decode(data)
    assert (raw.frame_id, raw.delta, raw.sample_count) == (65535, 0xDEADBEEF, 157)
    assert raw.u_sums == u
    assert raw.i_sums == tuple(x for blk in i_blocks for x in blk)
    assert raw.p_sums == tuple(x for blk in p_blocks for x in blk)
    assert raw.n_blocks == m and raw.length == 22 + 48 * m
    assert raw.master_payload() == u + tuple(i_blocks[0]) + tuple(p_blocks[0])
    assert encode(raw) == data
    assert xor_checksum(data[4:-1]) == data[-1]


def test_xor_checksum_is_the_xor_of_every_byte():
    rng = random.Random(7)
    for n in list(range(0, 40)) + [76, 77, 220, 459, 460, 461, 1000]:
        data = bytes(rng.randrange(256) for _ in range(n))
        assert xor_checksum(data) == functools.reduce(operator.xor, data, 0), n
    assert xor_checksum(bytearray(b"\x01\x02\x04")) == 7
    assert xor_checksum(memoryview(b"\xff\xff")) == 0


@pytest.mark.parametrize(
    "data",
    [b"", SYNC, SYNC + b"\x46", steady(1)[0].bytes()[:-1], steady(1)[0].bytes() + b"\x00"],
    ids=["empty", "sync", "half-len", "short", "long"],
)
def test_decode_refuses_a_bad_size(data):
    with pytest.raises(ValueError):
        decode(data)


def test_decode_refuses_a_bad_len_field():
    data = bytearray(steady(1)[0].bytes())
    data[4:6] = struct.pack("<H", 71)
    with pytest.raises(ValueError):
        decode(bytes(data))


@pytest.mark.parametrize(
    ("u", "i", "p"),
    [
        ((1.0, 2.0), (0.0,) * 6, (0.0,) * 6),
        ((1.0, 2.0, 3.0), (0.0,) * 6, (0.0,) * 5),
        ((1.0, 2.0, 3.0), (0.0,) * 7, (0.0,) * 7),
        ((1.0, 2.0, 3.0), (0.0,) * 60, (0.0,) * 60),
        ((1.0, 2.0, 3.0), (), ()),
    ],
    ids=["two-u", "p-short", "seven-channels", "ten-blocks", "no-block"],
)
def test_encode_refuses_a_bad_shape(u, i, p):
    with pytest.raises(ValueError):
        encode(RawFrame(1, 0, 156, u, i, p))


def three_blocks() -> RawFrame:
    return steady(1, blocks=3)[0].raw()


def edited(raw: RawFrame, *, u=None, i=None, p=None) -> RawFrame:
    us, is_, ps = list(raw.u_sums), list(raw.i_sums), list(raw.p_sums)
    for k, v in (u or {}).items():
        us[k] = v
    for k, v in (i or {}).items():
        is_[k] = v
    for k, v in (p or {}).items():
        ps[k] = v
    return RawFrame(raw.frame_id, raw.delta, raw.sample_count, tuple(us), tuple(is_), tuple(ps))


@pytest.mark.parametrize(
    ("edit", "module_ok"),
    [
        ({}, (True, True, True)),
        ({"i": {6 + 2: -1.0}}, (True, False, True)),  # negative sum of squares, unselected ch3
        ({"i": {12 + 5: math.nan}}, (True, True, False)),
        ({"p": {12: math.inf}}, (True, True, False)),
        ({"i": {6: -math.inf}}, (True, False, True)),
        ({"p": {6: -1e9}}, (True, True, True)),  # a negative power is a power
        ({"u": {2: math.nan}}, (False, True, True)),  # master = U and block 0
        ({"u": {0: -1.0}}, (False, True, True)),
        ({"i": {1: -0.5}}, (False, True, True)),
        ({"p": {2: math.inf}}, (False, True, True)),
    ],
    ids=[
        "clean",
        "6I-negative-i",
        "6I-nan",
        "6I-inf-p",
        "6I-minus-inf-i",
        "negative-p",
        "u3-nan",
        "u1-negative",
        "master-negative-i",
        "master-inf-p",
    ],
)
def test_validity_per_module(edit, module_ok):
    assert decode_values(edited(three_blocks(), **edit)).module_ok == module_ok


@pytest.mark.parametrize(
    ("edit", "pads_zero"),
    [
        ({}, True),
        ({"i": {3: 1e-3}}, False),
        ({"p": {5: 1.0}}, False),
        ({"i": {4: 1e-30}}, False),
        ({"i": {6 + 4: 5.0}, "p": {12 + 5: 5.0}}, True),  # a 6I's ch4-6 are real inputs
    ],
    ids=["zero", "i4", "p6", "tiny-i5", "6I-ch4-6"],
)
def test_master_pads_are_exactly_zero(edit, pads_zero):
    assert decode_values(edited(three_blocks(), **edit)).pads_zero is pads_zero


def test_synthetic_values_are_exact():
    """The helper's sums decode to the round values the other tests rely on."""
    values = decode_values(steady(1, blocks=2)[0].raw())
    assert values.u == (230.0, 1.0, 2.0)
    assert values.i[:2] == (2.0, 1.0) and values.i[6:8] == (2.0, 1.0)
    assert values.p[:2] == (1.0, -1.0) and values.p[6:8] == (1.25, -1.25)
