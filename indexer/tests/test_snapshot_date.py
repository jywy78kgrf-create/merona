"""Tests for the X402_SNAPSHOT_DATE recovery valve.

When a hung/late run slips past 00:00 UTC it would write TOMORROW's snapshot,
leaving a one-row hole where today's should be (the 2026-08-26 hang). The
override lets a late-but-faithful snapshot land in the correct dated slot —
but must never silently mis-date or post-date immutable history.
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from daily_snapshot import snapshot_date, utc_date  # noqa: E402


def test_no_override_is_today(monkeypatch):
    monkeypatch.delenv("X402_SNAPSHOT_DATE", raising=False)
    assert snapshot_date() == utc_date()


def test_blank_override_is_today(monkeypatch):
    monkeypatch.setenv("X402_SNAPSHOT_DATE", "   ")
    assert snapshot_date() == utc_date()


def test_valid_past_date_is_honored(monkeypatch):
    yesterday = (datetime.now(timezone.utc).date()
                 - timedelta(days=1)).isoformat()
    monkeypatch.setenv("X402_SNAPSHOT_DATE", yesterday)
    assert snapshot_date() == yesterday


def test_today_is_allowed(monkeypatch):
    today = utc_date()
    monkeypatch.setenv("X402_SNAPSHOT_DATE", today)
    assert snapshot_date() == today


def test_future_date_is_refused(monkeypatch):
    tomorrow = (datetime.now(timezone.utc).date()
                + timedelta(days=1)).isoformat()
    monkeypatch.setenv("X402_SNAPSHOT_DATE", tomorrow)
    with pytest.raises(SystemExit):
        snapshot_date()


@pytest.mark.parametrize("bad", ["2026-8-26", "08-26-2026", "2026/08/26",
                                 "yesterday", "2026-13-01", "20260826"])
def test_malformed_date_is_refused(monkeypatch, bad):
    monkeypatch.setenv("X402_SNAPSHOT_DATE", bad)
    with pytest.raises(SystemExit):
        snapshot_date()
