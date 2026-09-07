"""Tests for the per-chain wall-clock budget guard in daily_snapshot.

The 2026-08-26 incident: an additive chain's RPC stalled after Base finished and
the nightly hung ~14h at ~0 CPU (the ChainClient's 45s timeout is per-HTTP-
request, so a slow-trickle response never trips it). time_budget is the
wall-clock ceiling that turns that silent stall into a caught, logged skip.
"""

import signal
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from daily_snapshot import TimeBudgetExceeded, time_budget  # noqa: E402


pytestmark = pytest.mark.skipif(
    not hasattr(signal, "SIGALRM"), reason="SIGALRM unavailable on this platform")


def test_budget_trips_on_overrun():
    """A block that blocks past its budget raises TimeBudgetExceeded — and
    quickly (the alarm breaks the blocked sleep, it doesn't wait it out)."""
    started = time.monotonic()
    with pytest.raises(TimeBudgetExceeded):
        with time_budget(0.2, "polygon"):
            time.sleep(5)
    # the alarm fired near the budget, not after the full sleep
    assert time.monotonic() - started < 2.0


def test_budget_message_carries_label():
    with pytest.raises(TimeBudgetExceeded) as ei:
        with time_budget(0.1, "avalanche"):
            time.sleep(5)
    assert "avalanche" in str(ei.value)


def test_fast_block_does_not_trip():
    """A block that finishes inside its budget returns normally."""
    ran = []
    with time_budget(5, "base"):
        ran.append(True)
    assert ran == [True]


def test_timer_is_disarmed_after_block():
    """No pending alarm leaks past the context manager — a later, longer sleep
    with NO budget must not inherit the previous timer and fire mid-work."""
    with time_budget(5, "base"):
        pass
    # if the itimer leaked, this sleep would be interrupted; it must complete
    time.sleep(0.3)
    remaining = signal.setitimer(signal.ITIMER_REAL, 0)[0]
    assert remaining == 0.0


def test_handler_is_restored_after_block():
    """The prior SIGALRM handler is put back — nesting/repeat use stays clean."""
    sentinel = signal.getsignal(signal.SIGALRM)
    with time_budget(5, "base"):
        pass
    assert signal.getsignal(signal.SIGALRM) is sentinel


def test_nonpositive_budget_is_noop():
    """A zero/negative budget runs the block unbounded (no alarm armed)."""
    with time_budget(0, "base"):
        time.sleep(0.2)
    assert signal.setitimer(signal.ITIMER_REAL, 0)[0] == 0.0


def test_caught_timeout_lets_run_continue():
    """The real usage shape: the best-effort try/except swallows the budget
    exception so the loop moves to the next chain instead of dying."""
    handled = []
    for chain in ("polygon", "avalanche"):
        try:
            with time_budget(0.15, chain):
                if chain == "polygon":
                    time.sleep(5)        # this one hangs
                handled.append(chain)     # avalanche should still run
        except TimeBudgetExceeded:
            handled.append(f"{chain}:skipped")
    assert handled == ["polygon:skipped", "avalanche"]
