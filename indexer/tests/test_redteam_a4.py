"""Scores v5 — the one-universe release (red-team H5b / M7 / M8 / H7)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import scores                                            # noqa: E402
import wash                                              # noqa: E402
import wash_cycles                                       # noqa: E402
from scores import _seller_letter                        # noqa: E402
from storage import Store                                # noqa: E402


# ---- M8: platform apexes earn no domain age; self-served lift caps at C ----

def test_platform_hosts_are_recognised_by_suffix():
    assert scores._is_platform_hosted("attacker.vercel.app")
    assert scores._is_platform_hosted("deep.sub.herokuapp.com")
    assert scores._is_platform_hosted("x.onrender.com")
    assert not scores._is_platform_hosted("exa.ai")
    assert not scores._is_platform_hosted("vercel.app.example.com")   # suffix, not substring


def test_self_served_lift_caps_B_at_C_without_T2():
    base = dict(tx=100, payers=20, self_ratio=0.0, nflag=False, recip=False,
                hflag=False, cflag=False)
    g, note = _seller_letter(48.0, **base, t2_ok=False, self_served_lift=True)
    assert g == "C" and note == "self_served_capped"
    # merona-measured evidence confirms the B
    assert _seller_letter(48.0, **base, t2_ok=True, self_served_lift=True)[0] == "B"
    # and without the lift the band is unchanged
    assert _seller_letter(48.0, **base, t2_ok=False)[0] == "B"


# ---- M7: concentration is a cap with the share persisted, never conduct ----

def test_concentration_signal_never_reads_as_live_flag(tmp_path):
    s = Store(tmp_path / "t.sqlite")
    s.record_wash_signal("2026-09-01", "base", "0xseller", {
        "tx_count": 300, "flagged": False, "reciprocal": False,
        "thresholds": {"concentration": True, "top_payer_vol_share": 0.99,
                       "recip_scan_ok": True}}, "t")
    s.db.commit()
    sig, dates, rok = scores._load_wash_signals(s)
    fr, recip, nflag, conc = sig[("base", "0xseller")]
    assert nflag is False and conc == 0.99
    assert rok["base"] is True
    g, note = _seller_letter(70.0, 1000, 1100, 0.0, nflag, recip, False, False,
                             True, max(0.0, conc))
    assert g == "B" and note == "concentration_capped"   # cap, not F
    s.close()


# ---- H7: on-cycle warn persisted and loadable; funding walk goes two hops ---

def test_on_cycle_warn_row_recorded_and_loaded(tmp_path):
    s = Store(tmp_path / "t.sqlite")
    res = {"chain": "base", "params": wash_cycles.params(),
           "flagged": {"0xa"}, "cycle_wallets": {"0xa", "0xb", "0xc"},
           "balanced": {"0xa": 0.01}, "cycles": [], "notes": []}
    wash_cycles.record(s, "2026-09-01", res, "t")
    flagged, d, _ = wash_cycles.load_flagged(s)
    assert ("base", "0xa") in flagged and ("base", "0xb") not in flagged
    warn = wash_cycles.load_on_cycle(s)
    assert warn == {("base", "0xb"), ("base", "0xc")}
    s.close()


def test_funding_ancestry_reaches_payer_through_one_intermediary(monkeypatch):
    # seller -> mule -> payer ; v3's direct set never contained the payer
    graph = {"seller": {"mule"}, "mule": {"payer1", "other"}, "other": set()}
    monkeypatch.setattr(wash, "fetch_sent_recipients",
                        lambda sess, rpc, usdc, w, lo, hi: set(graph.get(w, set())))
    payers = {"payer1", "payer2"}
    reached, hops = wash.fetch_funding_ancestry(
        None, "rpc", "usdc", "seller", 0, 10, payers, hops=2, fanout=25,
        deadline=float("inf"))
    assert hops == 2 and "payer1" in reached
    assert payers & reached == {"payer1"}
    # hops=1 is the v3 behaviour, exactly
    reached1, hops1 = wash.fetch_funding_ancestry(
        None, "rpc", "usdc", "seller", 0, 10, payers, hops=1, fanout=25,
        deadline=float("inf"))
    assert hops1 == 1 and reached1 == {"mule"}


def test_funding_ancestry_hop1_failure_is_none(monkeypatch):
    monkeypatch.setattr(wash, "fetch_sent_recipients",
                        lambda *a, **k: None)
    reached, hops = wash.fetch_funding_ancestry(
        None, "rpc", "usdc", "seller", 0, 10, set(), 2, 25, float("inf"))
    assert reached is None and hops == 0


# ---- H5(b): the snapshot filter is per-chain, registry-scoped ---------------

def test_scoped_filter_is_per_chain(tmp_path, monkeypatch):
    import daily_snapshot as ds
    reg = tmp_path / "reg.json"
    reg.write_text(json.dumps({"relayers_by_chain": {
        "base": ["0xABC"], "solana": ["SoLRelayer"], "polygon": []}}))
    monkeypatch.setattr(ds, "REGISTRY", reg)
    sf = ds._scoped_filter(None)
    assert "(chain='base' AND facilitator IN ('0xabc'))" in sf      # EVM lowercased
    assert "(chain='solana' AND facilitator IN ('SoLRelayer'))" in sf  # base58 kept
    assert "polygon" not in sf                                       # empty = unscopable
    monkeypatch.setattr(ds, "REGISTRY", tmp_path / "missing.json")
    assert ds._scoped_filter(None) == ""
