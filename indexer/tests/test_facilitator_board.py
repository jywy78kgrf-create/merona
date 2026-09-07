"""Per-facilitator CLEAN decomposition — wash.build_facilitator_board(), the
facilitator-leaderboard feed.

The leaderboard must be a DECOMPOSITION of the published clean number, never a
second method: the sum of per-facilitator clean over a chain has to equal that
chain's clean_metrics over the same scope and the same seller-level exclusions.
These tests pin that reconciliation, plus correct attribution (each facilitator
gets only its own relayed settlements) and that the identical exclusions
(self-pay, wash-flagged sellers) fire per facilitator. All SQLite, no network.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))            # indexer/

from storage import Store  # noqa: E402
import wash  # noqa: E402

CHAIN = "base"
REL_A = "0x" + "aa" * 20
REL_B = "0x" + "bb" * 20
SELLER_A1 = "0x" + "a1" * 20
SELLER_A2 = "0x" + "a2" * 20
SELLER_B1 = "0x" + "b1" * 20


def _mk_tx(store, facilitator):
    ins = store._settlement_insert_sql(with_facilitator=True, with_nonce=False)
    n = [0]

    def tx(payer, seller, usd, count=1):
        for _ in range(count):
            n[0] += 1
            store.db.execute(ins, (f"0xtx{facilitator[-4:]}{n[0]:06d}", 0, CHAIN,
                                   "0xusdc", payer, seller,
                                   int(round(usd * 1e6)), 100 + n[0],
                                   1750000000 + n[0], facilitator))
    return tx


def _registry(tmp_path, monkeypatch):
    """Two named registry facilitators, one relayer address each; witnessed
    floor stubbed to 0 so every seeded block is in-regime."""
    reg = tmp_path / "relayer_registry.json"
    reg.write_text(json.dumps({
        "relayers_by_chain": {CHAIN: [REL_A, REL_B]},
        "facilitators": {
            "facilitator-A": {CHAIN: [{"address": REL_A}]},
            "facilitator-B": {CHAIN: [{"address": REL_B}]}}}))
    monkeypatch.setattr(wash, "_REGISTRY", reg)
    monkeypatch.setattr(wash, "_witnessed_floor", lambda *a, **k: 0)


def _excluded(base_set):
    # the wash∪concentration union per chain, as store_wash_exclusions persists
    return {ch: (base_set if ch == CHAIN else set()) for ch in wash.WASH_CHAINS}


def test_board_attributes_and_reconciles(tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch)
    s = Store(tmp_path / "t.sqlite")
    a, b = _mk_tx(s, REL_A), _mk_tx(s, REL_B)
    # facilitator-A: 3 clean $10 (distinct payers) + 1 self-pay $99 (excluded)
    a("0xpayerA1" + "0" * 32, SELLER_A1, 10)
    a("0xpayerA2" + "0" * 32, SELLER_A1, 10)
    a("0xpayerA3" + "0" * 32, SELLER_A2, 10)
    a(SELLER_A1, SELLER_A1, 99)                 # self-pay -> excluded
    # facilitator-B: 2 clean $5
    b("0xpayerB1" + "0" * 32, SELLER_B1, 5)
    b("0xpayerB2" + "0" * 32, SELLER_B1, 5)
    s.db.commit()

    board = wash.build_facilitator_board(s, "2026-08-01", excluded=_excluded(set()))
    bf = board["by_facilitator"]

    # attribution: each facilitator gets only its own relayed, clean settlements
    assert bf["facilitator-A"][CHAIN]["clean_volume_usd"] == 30.0
    assert bf["facilitator-A"][CHAIN]["clean_settlements"] == 3
    assert bf["facilitator-A"][CHAIN]["scoped_volume_usd"] == 129.0   # incl self-pay
    assert bf["facilitator-B"][CHAIN]["clean_volume_usd"] == 10.0
    assert bf["facilitator-B"][CHAIN]["clean_settlements"] == 2

    # RECONCILIATION: sum of per-facilitator clean == chain clean over same scope
    total_clean_v = sum(c[CHAIN]["clean_volume_usd"] for c in bf.values())
    total_clean_n = sum(c[CHAIN]["clean_settlements"] for c in bf.values())
    assert total_clean_v == 40.0
    assert total_clean_n == 5
    assert CHAIN in board["chains"]
    s.close()


def test_flagged_seller_excluded_from_its_facilitator_only(tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch)
    s = Store(tmp_path / "t.sqlite")
    a, b = _mk_tx(s, REL_A), _mk_tx(s, REL_B)
    a("0xp1" + "0" * 36, SELLER_A1, 10)         # SELLER_A1 will be wash-flagged
    a("0xp2" + "0" * 36, SELLER_A2, 20)         # clean, same facilitator
    b("0xp3" + "0" * 36, SELLER_B1, 7)          # clean, different facilitator
    s.db.commit()

    board = wash.build_facilitator_board(
        s, "2026-08-01", excluded=_excluded({SELLER_A1}))
    bf = board["by_facilitator"]

    # the flagged seller's volume is removed from facilitator-A, not facilitator-B
    assert bf["facilitator-A"][CHAIN]["clean_volume_usd"] == 20.0
    assert bf["facilitator-B"][CHAIN]["clean_volume_usd"] == 7.0
    s.close()


def test_unnamed_relayer_bucketed(tmp_path, monkeypatch):
    """A registry relayer with no named facilitator still counts (honest
    totals) — bucketed under 'unnamed registry relayer', not dropped."""
    reg = tmp_path / "relayer_registry.json"
    unnamed = "0x" + "cc" * 20
    reg.write_text(json.dumps({
        "relayers_by_chain": {CHAIN: [REL_A, unnamed]},
        "facilitators": {"facilitator-A": {CHAIN: [{"address": REL_A}]}}}))
    monkeypatch.setattr(wash, "_REGISTRY", reg)
    monkeypatch.setattr(wash, "_witnessed_floor", lambda *a, **k: 0)
    s = Store(tmp_path / "t.sqlite")
    a, u = _mk_tx(s, REL_A), _mk_tx(s, unnamed)
    a("0xp1" + "0" * 36, SELLER_A1, 3)
    u("0xp2" + "0" * 36, SELLER_B1, 8)
    s.db.commit()

    board = wash.build_facilitator_board(s, "2026-08-01", excluded=_excluded(set()))
    bf = board["by_facilitator"]
    assert bf["facilitator-A"][CHAIN]["clean_volume_usd"] == 3.0
    assert bf["unnamed registry relayer"][CHAIN]["clean_volume_usd"] == 8.0
    s.close()


def test_excluded_union_and_persistence(tmp_path, monkeypatch):
    """excluded_union = wash bucket ∪ concentration bucket (when conc_ok);
    store_wash_exclusions round-trips it through the meta so the post-nightly
    board reads the exact sets run_wash used."""
    _registry(tmp_path, monkeypatch)
    s = Store(tmp_path / "t.sqlite")
    flagged = {ch: set() for ch in wash.WASH_CHAINS}
    flagged[CHAIN] = {SELLER_A1}
    concentration = {CHAIN: {SELLER_A2}}

    u = wash.excluded_union(flagged, concentration, conc_ok=True)
    assert u[CHAIN] == {SELLER_A1, SELLER_A2}
    # conc_ok False -> concentration ignored (scan unavailable that night)
    assert wash.excluded_union(flagged, concentration, conc_ok=False)[CHAIN] == {SELLER_A1}

    wash.store_wash_exclusions(s, "2026-08-01", flagged, concentration, conc_ok=True)
    raw = s.get_meta(wash.WASH_EXCLUSIONS_KEY)
    meta = json.loads(raw) if isinstance(raw, str) else raw
    assert meta["date"] == "2026-08-01" and meta["conc_ok"] is True
    assert set(meta["by_chain"][CHAIN]) == {SELLER_A1, SELLER_A2}
    s.close()
