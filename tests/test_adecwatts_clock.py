"""SystemClock.anchor(): (realtime ns, monotonic ns) of one instant.

docs/output-formats.md ("Timestamps": one realtime anchor per segment) and ADR 0021
s5 ("each clock reading is bracketed by two monotonic reads, so neither the few
nanoseconds between two readings nor a preemption shifts or skews" a segment).
An attempt reads ``time.monotonic_ns()``, then
``time.time_ns()``, then ``time.monotonic_ns()``; ``SystemClock.READ_ATTEMPTS`` (5)
attempts are made; the one whose two monotonic reads are closest is kept (the
earliest on a tie), its monotonic value the midpoint ``(before + after) // 2``.

The clocks are scripted: every read is logged in order, a read beyond the script
fails the test, and the whole script must be consumed.
"""

import time

import pytest
from adecwatts.device.timing import SystemClock

MONO = 5_000_000_000  # about 5 s after boot
OFFSET = 1_791_273_440_000_000_000  # realtime - monotonic, about 2026-10-27
PREEMPTED_NS = 4_000_000  # a 4 ms preemption between two reads


class ScriptedClocks:
    """``attempts``: one (mono before, realtime, mono after) per attempt, in read order."""

    def __init__(self, attempts: list[tuple[int, int, int]]) -> None:
        self.mono = [v for before, _, after in attempts for v in (before, after)]
        self.real = [real for _, real, _ in attempts]
        self.log: list[str] = []

    def monotonic_ns(self) -> int:
        self.log.append("mono")
        if not self.mono:
            raise AssertionError(f"monotonic clock read more often than scripted: {self.log}")
        return self.mono.pop(0)

    def time_ns(self) -> int:
        self.log.append("real")
        if not self.real:
            raise AssertionError(f"realtime clock read more often than scripted: {self.log}")
        return self.real.pop(0)


def anchor_with(monkeypatch, attempts: list[tuple[int, int, int]]):
    clocks = ScriptedClocks(attempts)
    with monkeypatch.context() as m:
        m.setattr(time, "monotonic_ns", clocks.monotonic_ns)
        m.setattr(time, "time_ns", clocks.time_ns)
        pair = SystemClock().anchor()
    return pair, clocks


def attempts_of(widths: list[int], *, start: int = MONO, gap: int = 1_000) -> list[tuple]:
    """Consecutive attempts with the given brackets (mono after - mono before). Each
    realtime read sits in its bracket at a distinct offset, so a value taken from
    the wrong attempt, or a realtime paired with another attempt's monotonic, shows."""
    out = []
    t = start
    for n, width in enumerate(widths):
        before, after = t, t + width
        real = before + width // 3 + OFFSET + n * 1_000_000_007
        out.append((before, real, after))
        t = after + gap
    return out


def expected(attempt: tuple[int, int, int]) -> tuple[int, int]:
    before, real, after = attempt
    return real, (before + after) // 2


def test_five_attempts():
    assert SystemClock.READ_ATTEMPTS == 5


def test_each_attempt_reads_the_realtime_between_two_monotonic_reads(monkeypatch):
    attempts = attempts_of([300, 200, 100, 400, 500])
    _, clocks = anchor_with(monkeypatch, attempts)
    assert clocks.log == ["mono", "real", "mono"] * 5
    assert clocks.mono == [] and clocks.real == []  # 10 monotonic, 5 realtime reads


def test_the_tightest_bracket_is_kept_with_its_midpoint(monkeypatch):
    """Attempt 1 was preempted (4 ms bracket); attempt 2 is the tightest (41 ns, an
    odd width: the midpoint is floored)."""
    attempts = attempts_of([900, PREEMPTED_NS, 41, 60, 45])
    pair, _ = anchor_with(monkeypatch, attempts)
    before, real, after = attempts[2]
    assert pair == (real, before + 20)
    assert pair == expected(attempts[2])


@pytest.mark.parametrize("best", range(5))
def test_the_tightest_attempt_wins_wherever_it_is(monkeypatch, best):
    widths = [700, 500, 900, 600, 800]
    widths[best] = 30
    attempts = attempts_of(widths)
    pair, clocks = anchor_with(monkeypatch, attempts)
    assert pair == expected(attempts[best])
    assert clocks.log == ["mono", "real", "mono"] * 5


@pytest.mark.parametrize("preempted", range(5))
def test_a_preempted_attempt_is_never_kept(monkeypatch, preempted):
    """The preempted attempt's realtime was read late (after the preemption): kept,
    it would date the anchor 4 ms off. The tightest of the others is kept."""
    widths = [200, 180, 220, 190, 210]
    widths[preempted] = PREEMPTED_NS
    attempts = attempts_of(widths)
    before, _, after = attempts[preempted]
    attempts[preempted] = (before, after - 1 + OFFSET + 7, after)  # read at the end
    pair, _ = anchor_with(monkeypatch, attempts)
    tightest = min((w, n) for n, w in enumerate(widths))[1]
    assert tightest != preempted
    assert pair == expected(attempts[tightest])


@pytest.mark.parametrize(
    ("width", "midpoint"),
    [(0, 0), (1, 0), (2, 1), (3, 1), (7, 3), (1_000_001, 500_000)],
)
def test_the_midpoint_is_exact(monkeypatch, width, midpoint):
    """The narrowest is attempt 2 (the others 10 ns wider): its monotonic value is
    before + (width // 2), to the nanosecond, at a large monotonic time."""
    widths = [width + 10, width + 10, width, width + 10, width + 10]
    attempts = attempts_of(widths, start=9_000_000_000_123)
    pair, _ = anchor_with(monkeypatch, attempts)
    before, real, _ = attempts[2]
    assert pair == (real, before + midpoint)


def test_the_midpoint_stays_exact_after_months_of_uptime(monkeypatch):
    """200 days after boot the sum of two monotonic reads is past 2**53 ns, where a
    float holds only every 4th integer: the midpoint is still the floored integer one,
    to the nanosecond (a float division would give 1 ns more here)."""
    attempts = attempts_of([51, 51, 41, 51, 51], start=200 * 86_400 * 10**9 + 1)
    before, real, after = attempts[2]
    assert (before, after) == (17_280_000_000_002_103, 17_280_000_000_002_144)
    assert before + after > 2**53
    pair, _ = anchor_with(monkeypatch, attempts)
    assert pair == (real, 17_280_000_000_002_123)


@pytest.mark.parametrize("tie", [(0, 1), (1, 3), (0, 4), (2, 3, 4), (3, 4)])
def test_on_a_tie_the_earliest_attempt_wins(monkeypatch, tie):
    widths = [500] * 5
    for n in tie:
        widths[n] = 77
    attempts = attempts_of(widths)
    pair, _ = anchor_with(monkeypatch, attempts)
    assert pair == expected(attempts[tie[0]])


def test_all_five_attempts_even_after_a_perfect_one(monkeypatch):
    """A 0 ns bracket on the first attempt cannot be beaten, yet all 5 are made."""
    attempts = attempts_of([0, 10, 20, 30, 40])
    pair, clocks = anchor_with(monkeypatch, attempts)
    assert pair == (attempts[0][1], attempts[0][0])
    assert clocks.log == ["mono", "real", "mono"] * 5


def test_equal_attempts_keep_the_first(monkeypatch):
    """Five identical brackets with different realtime readings (an NTP step between
    attempts): the first attempt's pair, never a mix."""
    attempts = [(MONO + 10 * n, OFFSET + MONO + 3 + n * 10**9, MONO + 10 * n + 6) for n in range(5)]
    pair, _ = anchor_with(monkeypatch, attempts)
    assert pair == (OFFSET + MONO + 3, MONO + 3)


def test_the_real_clocks_give_one_instant():
    """Unpatched: integers, the monotonic value inside the call's own bracket, the
    realtime between two realtime reads taken around the call."""
    m0, r0 = time.monotonic_ns(), time.time_ns()
    real, mono = SystemClock().anchor()
    r1, m1 = time.time_ns(), time.monotonic_ns()
    assert type(real) is int and type(mono) is int
    assert m0 <= mono <= m1
    assert r0 <= real <= r1
