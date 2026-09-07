"""Streaming deep-backlog backfill for Solana: a relayer far behind its cursor
is drained in bounded windows (oldest-first) instead of materializing the whole
history — flat memory, resumable across runs, idempotent, no gap or skip.

Network is faked; correctness is asserted against the DB (settlements + cursor +
backfill anchors), not the logs.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import index_solana as I  # noqa: E402
from storage import Store  # noqa: E402

REL = "SoLBackfillRelayer11111111111111111111111"


def _sig(name, slot, err=None):
    return {"signature": name, "slot": slot, "err": err}


class FakeSol:
    """Chronological signature list (oldest->newest) + per-sig tx. Implements the
    real client's window pager semantics so index_relayer drives it as it would
    the live RPC. `unavailable` names model not-yet-fetchable txs."""

    def __init__(self, sigs, unavailable=frozenset()):
        self._sigs = sigs
        self._unavail = set(unavailable)
        self.fetched = []
        self.window_calls = 0
        self.max_resident = 0     # largest window ever returned (memory proxy)

    def signatures_window(self, address, until_sig, before=None,
                          max_sigs=5000, page=1000):
        self.window_calls += 1
        names = [s["signature"] for s in self._sigs]
        lo = names.index(until_sig) + 1 if until_sig else 0
        hi = names.index(before) if before else len(self._sigs)
        newest_first = list(reversed(self._sigs[lo:hi]))[:max_sigs]
        self.max_resident = max(self.max_resident, len(newest_first))
        return newest_first

    def head_signature(self, address):
        s = self._sigs[-1]
        return (s["signature"], s["slot"])

    def _call(self, method, params):
        return list(reversed(self._sigs))

    def get_transaction(self, sig):
        self.fetched.append(sig)
        if sig in self._unavail:
            return None
        slot = next(s["slot"] for s in self._sigs if s["signature"] == sig)
        return {"n": 1, "slot": slot}


def _fake_decode(tx, sig):
    if not tx:
        return []
    # facilitator = the relayer being walked: these fakes model the relayer's
    # OWN fee-paid txs, which is what the H5(a) fee-payer filter keeps.
    return [dict(tx_hash=sig, log_index=j, chain="solana", token="usdc",
                 payer="p", seller="s", amount=1,
                 block_number=tx["slot"], block_timestamp=0,
                 facilitator=REL)
            for j in range(tx["n"])]


def _seed_cursor(store, sig, slot):
    """Put a relayer's cursor deliberately far behind (as if days-old)."""
    store.set_solana_cursor(REL, sig, slot, "2026-01-01T00:00:00+00:00")


def test_deep_backlog_drains_in_windows_flat_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(I, "decode_solana_settlements", _fake_decode)
    monkeypatch.setattr(I, "SOLANA_MAX_WINDOW", 4)   # tiny window forces paging
    monkeypatch.setattr(I, "SOLANA_CHUNK", 2)
    s = Store(tmp_path / "t.sqlite")
    # cursor at 'c0'; 20 newer signatures to drain
    all_sigs = [_sig("c0", 100)] + [_sig(f"n{i}", 200 + i) for i in range(20)]
    _seed_cursor(s, "c0", 100)
    client = FakeSol(all_sigs)

    n = I.index_relayer(client, s, REL)   # generous default budget: full drain

    # every newer sig indexed exactly once (idempotent decode = 1 row each)
    assert n == 20
    assert s.stats("solana")["settlements"] == 20
    # collapsed: cursor advanced to head-at-start, backfill state cleared
    assert s.get_solana_cursor(REL)[0] == "n19"
    assert s.get_solana_backfill(REL) == (None, None)
    # memory stayed flat: never held more than one window (<= SOLANA_MAX_WINDOW)
    assert client.max_resident <= 4
    # it actually paged (didn't slurp all 20 at once)
    assert client.window_calls >= 5
    s.close()


def test_unavailable_tx_midbackfill_holds_anchor_then_resumes(tmp_path, monkeypatch):
    monkeypatch.setattr(I, "decode_solana_settlements", _fake_decode)
    monkeypatch.setattr(I, "SOLANA_MAX_WINDOW", 3)
    monkeypatch.setattr(I, "SOLANA_CHUNK", 3)
    s = Store(tmp_path / "t.sqlite")
    all_sigs = [_sig("c0", 100)] + [_sig(f"n{i}", 200 + i) for i in range(9)]
    _seed_cursor(s, "c0", 100)

    # 'n2' unavailable on the first pass -> backfill must not complete/collapse
    c1 = FakeSol(all_sigs, unavailable={"n2"})
    I.index_relayer(c1, s, REL)
    assert s.get_solana_backfill(REL) != (None, None)      # still mid-backfill
    assert s.get_solana_cursor(REL)[0] == "c0"             # frontier NOT collapsed

    # everything available now -> drains to head, collapses, no double count
    c2 = FakeSol(all_sigs)
    I.index_relayer(c2, s, REL)
    assert s.stats("solana")["settlements"] == 9           # each sig exactly once
    assert s.get_solana_cursor(REL)[0] == "n8"
    assert s.get_solana_backfill(REL) == (None, None)
    s.close()


def test_small_delta_stays_on_incremental_path(tmp_path, monkeypatch):
    """A relayer only a little behind must NOT enter backfill mode — it advances
    the cursor directly, same as before this change."""
    monkeypatch.setattr(I, "decode_solana_settlements", _fake_decode)
    monkeypatch.setattr(I, "SOLANA_MAX_WINDOW", 100)      # delta well under this
    monkeypatch.setattr(I, "SOLANA_CHUNK", 10)
    s = Store(tmp_path / "t.sqlite")
    all_sigs = [_sig("c0", 100)] + [_sig(f"n{i}", 200 + i) for i in range(5)]
    _seed_cursor(s, "c0", 100)
    c = FakeSol(all_sigs)
    n = I.index_relayer(c, s, REL)
    assert n == 5
    assert s.get_solana_cursor(REL)[0] == "n4"
    assert s.get_solana_backfill(REL) == (None, None)      # never entered backfill
    s.close()
