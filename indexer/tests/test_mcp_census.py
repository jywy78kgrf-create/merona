"""mcp_census + its wiring into the free payTo feed (payto_watch).

The mcp_x402 section is public, so the same false-positive discipline applies:
a mismatch is flagged ONLY when both the schema-advertised and the live-accepts
payTo are known and differ; one side missing is never a mismatch, and absence
is never a clearance.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from storage import Store           # noqa: E402
import mcp_census                   # noqa: E402
import payto_watch                  # noqa: E402

ADV = "0x" + "a1" * 20
LIVE = "0x" + "b2" * 20
URL = "https://mcp.example/x402"


def _row(**kw):
    base = {"source": "mcp-registry", "server_name": "ai.example/mcp",
            "endpoint_url": URL, "tool_name": "buy", "ok": True,
            "is_payment_gated": True, "markers": ["text:x402"],
            "advertised_payto": None, "live_payto": None,
            "payTo": None, "asset": None, "network": "base",
            "price_usd": 0.05, "probed_at": "2026-08-15T00:00:00Z"}
    base.update(kw)
    return base


def test_build_section_mismatch_only_when_both_known():
    rows = [
        _row(tool_name="a", advertised_payto=ADV, live_payto=LIVE),   # mismatch
        _row(tool_name="b", advertised_payto=ADV, live_payto=ADV),    # agree
        _row(tool_name="c", advertised_payto=ADV, live_payto=None),   # one-side
        _row(tool_name="d", advertised_payto=None, live_payto=LIVE),  # one-side
    ]
    entries, wallets = mcp_census.build_mcp_section(rows)
    by = {e["tool_name"]: e for e in entries}
    assert by["a"]["mismatch"] is True
    assert by["b"]["mismatch"] is False
    assert by["c"]["mismatch"] is False
    assert by["d"]["mismatch"] is False
    assert ADV in wallets and LIVE in wallets
    # mismatches sort first
    assert entries[0]["tool_name"] == "a"


def test_build_section_drops_error_and_ungated_rows():
    rows = [
        _row(tool_name="ok", advertised_payto=ADV, live_payto=ADV),
        _row(tool_name="err", ok=False, is_payment_gated=False),
        {"source": "mcp-registry", "ok": False, "error": "http 401",
         "stage": "connect"},                       # a bare error row
        _row(tool_name="free", is_payment_gated=False),
    ]
    entries, _ = mcp_census.build_mcp_section(rows)
    assert [e["tool_name"] for e in entries] == ["ok"]


def test_build_section_dedupes_newest_probe_wins():
    rows = [
        _row(tool_name="a", advertised_payto=ADV,
             probed_at="2026-08-14T00:00:00Z"),
        _row(tool_name="a", advertised_payto=LIVE,
             probed_at="2026-08-15T00:00:00Z"),   # newer
    ]
    entries, _ = mcp_census.build_mcp_section(rows)
    assert len(entries) == 1
    assert entries[0]["advertised_payto"] == LIVE


def test_load_latest_picks_newest_and_skips_garbage(tmp_path):
    (tmp_path / "2026-08-14.jsonl").write_text(
        json.dumps(_row(tool_name="old")) + "\n")
    (tmp_path / "2026-08-15.jsonl").write_text(
        json.dumps(_row(tool_name="new")) + "\nnot json\n{bad\n")
    rows, date = mcp_census.load_latest(tmp_path)
    assert date == "2026-08-15"
    assert [r["tool_name"] for r in rows] == ["new"]   # garbage lines dropped


def test_load_latest_missing_dir_is_empty(tmp_path):
    rows, date = mcp_census.load_latest(tmp_path / "nope")
    assert rows == [] and date is None


def test_feed_carries_mcp_section_and_search_finds_it(tmp_path, monkeypatch):
    mcp_dir = tmp_path / "mcp_endpoints"
    mcp_dir.mkdir()
    (mcp_dir / "2026-08-15.jsonl").write_text(
        json.dumps(_row(tool_name="buy", advertised_payto=ADV,
                        live_payto=LIVE)) + "\n")
    monkeypatch.setattr(mcp_census, "MCP_DIR", mcp_dir)

    s = Store(tmp_path / "t.sqlite")
    feed = payto_watch.compute_feed(s)
    assert feed["meta"]["counts"]["mcp_x402"] == 1
    assert feed["meta"]["counts"]["mcp_x402_mismatch"] == 1
    assert feed["meta"]["as_of"]["mcp_probe"] == "2026-08-15"
    e = feed["mcp_x402"][0]
    assert e["mismatch"] is True
    # seen_onchain enrichment ran (empty store -> False, never absent)
    assert e["advertised_seen_onchain"] is False
    assert "live_seen_onchain" in e

    # searchable by advertised payTo, by live payTo, by endpoint URL host,
    # and by server name
    assert payto_watch.search_feed(feed, ADV)["records_found"] == 1
    assert payto_watch.search_feed(feed, LIVE)["records_found"] == 1
    assert payto_watch.search_feed(feed, "mcp.example")["records_found"] == 1
    r = payto_watch.search_feed(feed, "ai.example/mcp")
    assert r["records_found"] == 1 and r["mcp_x402"][0]["tool_name"] == "buy"
    # a clean address returns nothing, and says absence != clearance
    miss = payto_watch.search_feed(feed, "0x" + "cc" * 20)
    assert miss["records_found"] == 0 and "NOT a clearance" in miss["note"]
    s.db.close()


def test_feed_builds_when_mcp_pass_never_ran(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_census, "MCP_DIR", tmp_path / "absent")
    s = Store(tmp_path / "t.sqlite")
    feed = payto_watch.compute_feed(s)          # must not raise
    assert feed["meta"]["counts"]["mcp_x402"] == 0
    assert feed["mcp_x402"] == []
    assert feed["meta"]["as_of"]["mcp_probe"] is None
    s.db.close()
