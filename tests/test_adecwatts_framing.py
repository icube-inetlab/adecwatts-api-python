"""Framer: sync scan, len gate, XOR, next-sync confirmation, rescan, accounting.

Rules (docs/protocol.md, "Frame"; docs/architecture.md, data path): a candidate
starts at the sync pattern ``FE FD FC FB``; it is accepted when its len field is
22 + 48 M (M = 1..9), its XOR checksum (len .. payload) matches and the next
bytes are a sync. ``flush()`` (read timeout) and ``close()`` release a complete
frame without the next sync (``confirmed`` False). On a failure the scan restarts
at the byte after the failed sync. Every byte fed is framed, skipped or pending.
"""

import random
import struct

import pytest
from adecwatts.protocol.codec import decode, encode, xor_checksum
from adecwatts.protocol.framing import Framer, Reject
from adecwatts_streams import SYNC, F, flip, steady


def frames_bytes(n: int = 4, blocks: int = 2, first_id: int = 100) -> list[bytes]:
    return [f.bytes() for f in steady(n, blocks=blocks, first_id=first_id)]


def mixed_blocks() -> list[bytes]:
    """Frames of 1, 2, 4 and 9 blocks back to back (77, 125, 221 and 461 bytes)."""
    out = []
    for n, blocks in enumerate((1, 2, 4, 9)):
        out.append(steady(1, blocks=blocks, first_id=500 + n)[0].bytes())
    return out


def ident(frames) -> list[tuple[int, bytes, bool]]:
    return [(f.offset, f.data, f.confirmed) for f in frames]


def assert_accounting(framer: Framer) -> None:
    c = framer.counters
    assert c.bytes_in == c.bytes_framed + c.bytes_skipped + framer.pending


def run(chunks: list[bytes], *, end: str = "close") -> tuple[list, Framer]:
    framer = Framer()
    out = []
    for n, chunk in enumerate(chunks):
        out += framer.feed(chunk, n)
        assert_accounting(framer)
    if end == "close":
        out += framer.close()
        assert framer.pending == 0
    elif end == "flush":
        out += framer.flush()
    assert_accounting(framer)
    return out, framer


def offsets(parts: list[bytes]) -> list[int]:
    out, pos = [], 0
    for p in parts:
        out.append(pos)
        pos += len(p)
    return out


def test_a_frame_waits_for_the_next_sync():
    a, b, c = frames_bytes(3)
    framer = Framer()
    assert framer.feed(a, 1) == [] and framer.pending == len(a)
    assert framer.feed(b[:3], 2) == []  # 3 bytes of the next sync do not confirm it
    released = framer.feed(b[3:], 3)
    assert ident(released) == [(0, a, True)]
    assert released[0].t_mono_ns == 1  # the chunk that delivered the CRC byte
    assert framer.pending == len(b)
    flushed = framer.flush()
    assert ident(flushed) == [(len(a), b, False)]
    assert framer.pending == 0
    assert framer.feed(c, 4) == []
    assert ident(framer.close()) == [(len(a) + len(b), c, False)]
    counters = framer.counters
    assert (counters.frames, counters.unconfirmed) == (3, 2)
    assert counters.bytes_in == counters.bytes_framed == len(a + b + c)
    assert counters.bytes_skipped == 0 and counters.rejected_total == 0


def test_an_empty_feed_changes_nothing():
    framer = Framer()
    assert framer.feed(b"", 1) == []
    assert framer.counters.bytes_in == 0 and framer.pending == 0


def test_every_split_point_gives_the_same_frames():
    parts = mixed_blocks()
    data = b"".join(parts)
    expected = [(o, p, True) for o, p in zip(offsets(parts), parts)]
    expected[-1] = (expected[-1][0], expected[-1][1], False)  # released at close
    reference, _ = run([data])
    assert ident(reference) == expected
    for cut in range(len(data) + 1):
        frames, framer = run([data[:cut], data[cut:]])
        assert ident(frames) == expected, f"split at {cut}"
        assert framer.counters.bytes_framed == len(data)


def test_two_split_points_around_every_frame_boundary():
    parts = mixed_blocks()
    data = b"".join(parts)
    reference = ident(run([data])[0])
    for boundary in offsets(parts)[1:]:
        for d1 in range(-5, 6):
            for d2 in range(1, 8):
                c1, c2 = boundary + d1, boundary + d1 + d2
                frames, _ = run([data[:c1], data[c1:c2], data[c2:]])
                assert ident(frames) == reference, (c1, c2)


def test_byte_by_byte():
    parts = frames_bytes(3, blocks=4)
    data = b"".join(parts)
    frames, framer = run([data[n : n + 1] for n in range(len(data))])
    assert [f.data for f in frames] == parts
    assert [f.confirmed for f in frames] == [True, True, False]
    # each frame carries the stamp of the chunk (here: the byte) holding its CRC
    ends = [o + len(p) - 1 for o, p in zip(offsets(parts), parts)]
    assert [f.t_mono_ns for f in frames] == ends
    assert framer.counters.frames == 3


def test_the_stamp_is_the_chunk_that_delivered_the_crc_byte():
    a, b, c = frames_bytes(3)
    framer = Framer()
    out = framer.feed(a[:-1], 10)
    out += framer.feed(a[-1:], 20)
    out += framer.feed(b[:2], 30)
    out += framer.feed(b[2:] + c[:4], 40)
    out += framer.feed(c[4:], 50)
    out += framer.close()
    assert [(f.data, f.t_mono_ns) for f in out] == [(a, 20), (b, 40), (c, 50)]


def test_garbage_before_the_first_frame_is_skipped():
    garbage = bytes(range(50))  # no sync in it
    parts = frames_bytes(3)
    frames, framer = run([garbage + b"".join(parts)])
    assert [f.data for f in frames] == parts
    first = frames[0]
    assert (first.offset, first.skipped_before, first.rejected_before) == (50, 50, ())
    assert framer.counters.bytes_skipped == 50 and framer.counters.rejected_total == 0


def test_a_partial_sync_is_garbage_not_a_candidate():
    garbage = b"\xfe\xfd\xfc\x00\xfe\xfd"
    parts = frames_bytes(2)
    frames, framer = run([garbage + b"".join(parts)])
    assert [f.data for f in frames] == parts
    assert frames[0].skipped_before == len(garbage) and frames[0].rejected_before == ()


def test_garbage_between_frames_loses_the_frame_before_it():
    """The frame before the garbage is not followed by a sync: rejected
    (no_next_sync); the scan resumes and finds the next frame."""
    a, b, c, d = frames_bytes(4)
    garbage = b"\x00\x11\x22\x33\x44"
    frames, framer = run([a + garbage + b + c + d])
    assert [f.data for f in frames] == [b, c, d]
    first = frames[0]
    assert first.offset == len(a) + len(garbage)
    assert dict(first.rejected_before) == {Reject.NO_NEXT_SYNC: 1}
    assert first.skipped_before == len(a) + len(garbage)
    assert [f.rejected_before for f in frames[1:]] == [(), ()]
    assert dict(framer.counters.rejected) == {"no_next_sync": 1}
    assert framer.counters.bytes_skipped == len(a) + len(garbage)


@pytest.mark.parametrize("pos", [8, 20, 60, -2, -1], ids=["id", "u1", "block1", "last-p", "crc"])
def test_a_crc_error_rejects_only_that_frame(pos):
    a, b, c, d = frames_bytes(4)
    bad = flip(b, pos)
    frames, framer = run([a + bad + c + d])
    assert [(f.data, f.confirmed) for f in frames] == [(a, True), (c, True), (d, False)]
    after = frames[1]
    assert after.offset == len(a) + len(b)
    assert dict(after.rejected_before) == {Reject.CRC: 1}
    assert after.skipped_before == len(b)
    assert dict(framer.counters.rejected) == {"crc": 1}


@pytest.mark.parametrize("length", [0, 21, 22, 23, 69, 71, 22 + 48 * 10, 0xFFFF])
def test_a_bad_len_is_refused(length):
    a, b, c, d = frames_bytes(4)
    bad = bytearray(b)
    bad[4:6] = struct.pack("<H", length)
    frames, framer = run([a + bytes(bad) + c + d])
    assert [f.data for f in frames] == [a, c, d]
    assert dict(frames[1].rejected_before) == {Reject.BAD_LEN: 1}
    assert frames[1].skipped_before == len(b)


@pytest.mark.parametrize("blocks", range(1, 10))
def test_every_valid_len_is_accepted(blocks):
    parts = frames_bytes(3, blocks=blocks)
    frames, framer = run([b"".join(parts)])
    assert [f.data for f in frames] == parts
    assert all(len(p) == 29 + 48 * blocks for p in parts)
    assert framer.counters.rejected_total == 0


def test_a_frame_shorter_than_its_len_is_rejected():
    """Bytes lost inside a frame: its len reaches into the next frame; it is
    rejected and the scan finds the next frame at its real offset."""
    a, b, c, d = frames_bytes(4)
    frames, framer = run([a + b[:60] + c + d])
    assert [(f.offset, f.data) for f in frames] == [
        (0, a),
        (len(a) + 60, c),
        (len(a) + 60 + len(c), d),
    ]
    assert sum(n for _, n in frames[1].rejected_before) == 1
    assert {r for r, _ in frames[1].rejected_before} <= {Reject.CRC, Reject.NO_NEXT_SYNC}
    assert frames[1].skipped_before == 60


def test_a_frame_cut_at_the_end_is_truncated():
    a, b = frames_bytes(2)
    frames, framer = run([a + b[:50]])
    assert ident(frames) == [(0, a, True)]  # b's sync confirms a
    assert dict(framer.counters.rejected) == {"truncated": 1}
    assert framer.counters.bytes_skipped == 50 and framer.pending == 0


def test_a_lone_sync_with_no_len_is_truncated_at_close():
    a = frames_bytes(1)[0]
    frames, framer = run([a + SYNC + b"\x46"])
    assert ident(frames) == [(0, a, True)]
    assert dict(framer.counters.rejected) == {"truncated": 1}
    assert framer.counters.bytes_skipped == 5


def test_trailing_garbage_is_skipped_at_close():
    a = frames_bytes(1)[0]
    frames, framer = run([a + b"\x00\x01\x02"])
    assert frames == []  # garbage right after a: no next sync
    assert dict(framer.counters.rejected) == {"no_next_sync": 1}
    assert framer.counters.bytes_skipped == len(a) + 3


def with_sync_in_payload(frame: F, ch: int = 2, after: bytes = b"\x00\x00\x00\x00") -> F:
    """Put the sync pattern in a P sum of block 1 and ``after`` in the next sum."""
    frame.p[6 + ch] = struct.unpack("<f", SYNC)[0]
    frame.p[6 + ch + 1] = struct.unpack("<f", after)[0]
    return frame


def test_a_sync_pattern_inside_a_valid_payload_does_not_cut_it():
    fr = steady(4)
    with_sync_in_payload(fr[1])
    parts = [f.bytes() for f in fr]
    assert SYNC in parts[1][4:]
    frames, framer = run([b"".join(parts)])
    assert [(f.offset, f.data) for f in frames] == list(zip(offsets(parts), parts))
    assert framer.counters.rejected_total == 0


def test_rescan_after_a_false_sync_in_a_rejected_frame():
    """A frame fails its CRC; the rescan meets the sync pattern inside its payload
    (a false sync, here with len 0: bad_len), rejects it too and resumes."""
    fr = steady(4)
    with_sync_in_payload(fr[1])
    a, b, c, d = [f.bytes() for f in fr]
    bad = flip(b, 20)
    frames, framer = run([a + bad + c + d])
    assert [(f.offset, f.data) for f in frames] == [
        (0, a),
        (len(a) + len(b), c),
        (len(a) + len(b) + len(c), d),
    ]
    assert dict(frames[1].rejected_before) == {Reject.CRC: 1, Reject.BAD_LEN: 1}
    assert frames[1].skipped_before == len(b)
    assert dict(framer.counters.rejected) == {"crc": 1, "bad_len": 1}


def test_a_stream_starting_on_a_false_sync_with_a_valid_len():
    """The stream starts inside a frame, on the sync pattern of its payload, which
    is followed by a valid len (70): that candidate fails, the next frame is found."""
    fr = steady(4)
    with_sync_in_payload(fr[0], after=b"\x46\x00\x00\x00")
    a, b, c, d = [f.bytes() for f in fr]
    start = a.index(SYNC, 4)
    tail = a[start:]
    frames, framer = run([tail + b + c + d])
    assert [f.data for f in frames] == [b, c, d]
    assert frames[0].offset == len(tail) and frames[0].skipped_before == len(tail)
    assert sum(n for _, n in frames[0].rejected_before) == 1


def test_flush_keeps_an_incomplete_frame():
    a, b = frames_bytes(2)
    framer = Framer()
    assert framer.feed(a[:50], 1) == []
    assert framer.flush() == [] and framer.pending == 50
    assert framer.feed(a[50:], 2) == []
    assert ident(framer.flush()) == [(0, a, False)]
    # the stream goes on after the pause
    out = framer.feed(b + a, 3)
    assert ident(out) == [(len(a), b, True)]
    assert ident(framer.close()) == [(len(a) + len(b), a, False)]
    assert (framer.counters.frames, framer.counters.unconfirmed) == (3, 2)
    assert_accounting(framer)


def test_flush_of_a_frame_followed_by_a_partial_sync():
    a, b = frames_bytes(2)
    framer = Framer()
    assert framer.feed(a + b[:2], 1) == []
    flushed = framer.flush()
    assert ident(flushed) == [(0, a, False)]
    out = framer.feed(b[2:], 2) + framer.close()
    assert ident(out) == [(len(a), b, False)]


def test_frames_decode_to_what_was_encoded():
    fr = steady(5, blocks=3)
    frames, _ = run([b"".join(f.bytes() for f in fr)])
    assert [decode(f.data) for f in frames] == [f.raw() for f in fr]


def messy_stream(seed: int):
    """Segments of intact frames, corrupted frames and garbage, with the frames the
    rules guarantee: an intact frame is found iff the bytes after it start with a
    sync (or it ends the stream)."""
    rng = random.Random(seed)
    fr = steady(120, blocks=rng.choice([1, 2, 4]), first_id=rng.randrange(65536))
    segments: list[tuple[str, bytes]] = []
    for f in fr:
        data = f.bytes()
        assert SYNC not in data[1:]
        roll = rng.random()
        if roll < 0.1:
            segments.append(("bad", flip(data, rng.randrange(8, len(data)))))
        elif roll < 0.15:
            segments.append(("bad", data[: rng.randrange(4, len(data) - 1)]))
        elif roll < 0.2:
            segments.append(("bad", SYNC[: rng.randrange(1, 4)]))
        else:
            segments.append(("frame", data))
        if rng.random() < 0.08:
            segments.append(
                ("garbage", bytes(rng.randrange(0xF0) for _ in range(rng.randrange(1, 40))))
            )
    data = b"".join(s for _, s in segments)
    expected, pos = [], 0
    for n, (kind, seg) in enumerate(segments):
        rest = data[pos + len(seg) :]
        if kind == "frame" and (not rest or rest.startswith(SYNC)):
            expected.append((pos, seg))
        pos += len(seg)
    cuts = sorted(rng.sample(range(1, len(data)), 60))
    chunks = [data[i:j] for i, j in zip([0, *cuts], [*cuts, len(data)])]
    return data, chunks, expected


@pytest.mark.parametrize("seed", range(8))
def test_messy_streams_frame_exactly_the_guaranteed_frames(seed):
    data, chunks, expected = messy_stream(seed)
    framer = Framer()
    out = []
    for n, chunk in enumerate(chunks):
        out += framer.feed(chunk, n)
        assert_accounting(framer)
        if n % 7 == 3:  # a read timeout now and then
            out += framer.flush()
            assert_accounting(framer)
    out += framer.close()
    assert [(f.offset, f.data) for f in out] == expected
    c = framer.counters
    assert framer.pending == 0
    assert c.bytes_in == len(data)
    assert c.bytes_framed == sum(len(f.data) for f in out)
    assert c.bytes_in == c.bytes_framed + c.bytes_skipped
    assert c.frames == len(out)
    assert c.unconfirmed == sum(not f.confirmed for f in out)
    for prev_end, f in zip([0] + [g.offset + len(g.data) for g in out], out):
        assert f.skipped_before == f.offset - prev_end
        assert xor_checksum(f.data[4:-1]) == f.data[-1] and f.data[:4] == SYNC


def test_encode_is_the_frame_the_framer_accepts():
    f = steady(1, blocks=2)[0]
    data = encode(f.raw())
    assert data[:4] == SYNC and len(data) == 125
