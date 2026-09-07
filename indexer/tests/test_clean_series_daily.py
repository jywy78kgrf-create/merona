"""clean_series_daily: the hero-chart feed must be DAILY flow, current era.

Live incident 2026-08-06: the first emission published the raw cumulative
clean_volume_usd — the hero charted lifetime totals as a "$50M daily"
staircase, and pre-wash-v3 rows rendered the July 31 restatement as a market
crash. This pins the three rules that prevent a recurrence: deltas not
levels, nothing before CLEAN_SERIES_SINCE, negative deltas clamp to zero.
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import daily_snapshot                                    # noqa: E402
from storage import Store                                # noqa: E402


def test_series_is_daily_delta_current_era_only(tmp_path, monkeypatch):
    # Dated relative to TODAY: the series has a trailing 31-day wall-clock window
    # (daily_snapshot cutoff = max(today-31d, CLEAN_SERIES_SINCE)), so fixed
    # literal dates rot out of it as real time passes — this test failed for
    # the first time on 2026-09-02 (L18, red-team). Same fix as its sibling
    # test_endpoint_probe_gate.
    from datetime import date, timedelta
    D = [(date.today() - timedelta(days=3 - i)).isoformat() for i in range(4)]
    monkeypatch.setattr(daily_snapshot, "CLEAN_SERIES_SINCE",
                        (date.today() - timedelta(days=10)).isoformat())
    s = Store(tmp_path / "t.sqlite")
    rows = [
        # old-methodology era: inflated cumulative levels — must never appear
        ("2026-07-29", 25_000_000.0),
        ("2026-07-30", 50_000_000.0),
        # restatement night: cumulative collapses — the delta would be hugely
        # negative; as the first in-era row it only seeds the first diff
        (D[0], 400_000.0),
        (D[1], 414_000.0),      # +14,000
        (D[2], 413_500.0),      # -500 -> clamps to 0 (restatement)
        (D[3], 417_882.0),      # +4,382
    ]
    for d, cv in rows:
        s.record_clean_metrics(d, "base", {
            "scoped_settlements": 1, "scoped_volume_usd": cv,
            "flagged_sellers": 0, "excluded_settlements": 0,
            "clean_settlements": 1, "clean_volume_usd": cv,
            "coverage_note": "t"}, "t")
    s.db.commit()
    out = daily_snapshot.build_instr_metrics(s)
    ser = out["clean_series_daily"]["base"]
    assert [p["d"] for p in ser] == [D[1], D[2], D[3]]
    assert [p["v"] for p in ser] == [14000.0, 0.0, 4382.0]
    # levels are cumulative lifetime totals; none may leak through as a "day"
    assert all(p["v"] < 100_000 for p in ser)
    s.close()


def test_single_in_era_row_emits_nothing(tmp_path, monkeypatch):
    """One night of corrected data = zero deltas to chart. The dashboard's
    seed shapes (no dollar ticks) are more honest than a one-point 'series'."""
    monkeypatch.setattr(daily_snapshot, "CLEAN_SERIES_SINCE", "2026-08-01")
    s = Store(tmp_path / "t.sqlite")
    s.record_clean_metrics("2026-08-04", "base", {
        "scoped_settlements": 1, "scoped_volume_usd": 1.0,
        "flagged_sellers": 0, "excluded_settlements": 0,
        "clean_settlements": 1, "clean_volume_usd": 1.0,
        "coverage_note": "t"}, "t")
    s.db.commit()
    out = daily_snapshot.build_instr_metrics(s)
    assert "clean_series_daily" not in out or \
        "base" not in out.get("clean_series_daily", {})
    s.close()


def test_clean_digest_carries_each_chains_own_latest_row(tmp_path):
    """2026-08-15 live, second site of the same bug fixed in
    build_dashboard_metrics: out["clean"] used a global MAX(measured_date),
    so polygon failing a night while base/solana recorded made the hero
    pie's purple slice vanish. Each chain must carry its OWN newest row
    (with per-chain asof), bounded by the 8-day staleness floor."""
    from datetime import datetime, timedelta, timezone
    today = datetime.now(timezone.utc).date()
    d = lambda n: (today - timedelta(days=n)).isoformat()  # noqa: E731
    row = lambda v: {  # noqa: E731
        "scoped_settlements": 1, "scoped_volume_usd": v,
        "flagged_sellers": 0, "excluded_settlements": 0,
        "clean_settlements": 1, "clean_volume_usd": v,
        "coverage_note": "t"}
    s = Store(tmp_path / "t.sqlite")
    s.record_clean_metrics(d(0), "base", row(100.0), "t")
    s.record_clean_metrics(d(1), "polygon", row(55.0), "t")   # lagged a night
    s.record_clean_metrics(d(9), "solana", row(7.0), "t")     # past the floor
    s.db.commit()
    c = daily_snapshot.build_instr_metrics(s)["clean"]
    assert c["date"] == d(0)
    assert c["base"]["volume_usd"] == 100.0 and c["base"]["asof"] == d(0)
    assert c["polygon"]["volume_usd"] == 55.0 and c["polygon"]["asof"] == d(1)
    assert "solana" not in c
    s.close()


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))
