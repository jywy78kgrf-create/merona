"""Nonce capture (EIP-3009 double-settle work, x402 #3208) + the candidate
double-settle pairing, including its honest bounds."""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import decode                                            # noqa: E402
import double_settle as ds                               # noqa: E402
from storage import Store                                # noqa: E402

AUTH = decode.AUTHORIZATION_USED_TOPIC
XFER = decode.TRANSFER_TOPIC
PAYER = "0x" + "11" * 20
SELLER = "0x" + "22" * 20
NONCE1 = "0x" + "a1" * 32
NONCE2 = "0x" + "b2" * 32


def _topic_addr(a):
    return "0x" + "0" * 24 + a[2:]


def test_authorization_nonce_extracts_topic2():
    lg = {"topics": [AUTH, _topic_addr(PAYER), NONCE1]}
    assert decode.authorization_nonce(lg) == NONCE1
    import pytest
    with pytest.raises(ValueError):
        decode.authorization_nonce({"topics": [AUTH, _topic_addr(PAYER)]})


def test_decode_transfer_defaults_nonce_none():
    lg = {"topics": [XFER, _topic_addr(PAYER), _topic_addr(SELLER)],
          "address": decode.USDC_BASE, "data": hex(1000),
          "blockNumber": "0x1", "blockTimestamp": "0x2",
          "transactionHash": "0x" + "cd" * 32, "logIndex": "0x0"}
    assert decode.decode_transfer(lg)["nonce"] is None


def test_bind_nonce_only_when_unambiguous():
    from index_base import _bind_nonce
    r = {"payer": PAYER}
    _bind_nonce(r, {PAYER: [NONCE1]})
    assert r["nonce"] == NONCE1                          # one nonce -> bound
    r2 = {"payer": PAYER}
    _bind_nonce(r2, {PAYER: [NONCE1, NONCE2]})
    assert r2.get("nonce") is None                       # two -> never guess
    r3 = {"payer": PAYER}
    _bind_nonce(r3, {PAYER: []})
    assert r3.get("nonce") is None


def test_pair_rapid_repeats_flags():
    rows = [
        {"ts": 100, "nonce": NONCE1, "tx_hash": "0xa"},
        {"ts": 200, "nonce": NONCE2, "tx_hash": "0xb"},   # 100s later, distinct -> strong
        {"ts": 5000, "nonce": NONCE1, "tx_hash": "0xc"},  # far apart -> not a pair
    ]
    prs = ds.pair_rapid_repeats(rows, window_sec=900)
    assert len(prs) == 1 and prs[0]["nonce_distinct"] is True
    # same nonce twice within window: on-chain-impossible -> flagged False
    same = [{"ts": 1, "nonce": NONCE1, "tx_hash": "0xa"},
            {"ts": 2, "nonce": NONCE1, "tx_hash": "0xb"}]
    assert ds.pair_rapid_repeats(same, 900)[0]["nonce_distinct"] is False
    # missing nonce -> coarse (None)
    miss = [{"ts": 1, "nonce": None, "tx_hash": "0xa"},
            {"ts": 2, "nonce": NONCE1, "tx_hash": "0xb"}]
    assert ds.pair_rapid_repeats(miss, 900)[0]["nonce_distinct"] is None


def test_storage_roundtrips_nonce(tmp_path):
    s = Store(tmp_path / "t.sqlite")
    s.commit_range("base", 1, 9, [
        {"tx_hash": "0x1", "log_index": 0, "chain": "base", "token": "0xu",
         "payer": PAYER, "seller": SELLER, "amount": 1000, "block_number": 1,
         "block_timestamp": 100, "nonce": NONCE1},
        {"tx_hash": "0x2", "log_index": 0, "chain": "base", "token": "0xu",
         "payer": PAYER, "seller": SELLER, "amount": 1000, "block_number": 2,
         "block_timestamp": 200, "nonce": NONCE2},
    ], "t")
    got = dict(s.db.execute("SELECT tx_hash, nonce FROM settlements ORDER BY tx_hash").fetchall())
    assert got == {"0x1": NONCE1, "0x2": NONCE2}
    # Solana path leaves nonce NULL
    s.commit_solana_batch([{"tx_hash": "sig", "log_index": 0, "chain": "solana",
                            "token": "m", "payer": "p", "seller": "s", "amount": 5,
                            "block_number": 7, "block_timestamp": 300, "facilitator": "r"}])
    assert s.db.execute("SELECT nonce FROM settlements WHERE chain='solana'").fetchone()[0] is None
    s.close()


def test_scan_reports_candidate_and_coverage(tmp_path):
    s = Store(tmp_path / "t.sqlite")
    import time as _t
    now = int(_t.time())
    reg = tmp_path / "reg.json"
    reg.write_text('{"relayers_by_chain": {"base": ["0xfac"]}}')
    ds.REGISTRY = reg
    def row(tx, ts, nonce, amt=1000, seller=SELLER):
        return {"tx_hash": tx, "log_index": 0, "chain": "base", "token": "0xu",
                "payer": PAYER, "seller": seller, "amount": amt, "block_number": 1,
                "block_timestamp": ts, "nonce": nonce, "facilitator": "0xfac"}
    # a candidate pair (distinct nonce, 60s apart) + an unrelated single
    s.commit_range("base", 1, 9, [row("0x1", now - 100, NONCE1),
                                  row("0x2", now - 40, NONCE2),
                                  row("0x9", now - 50, None, amt=7, seller="0x"+"33"*20)], "t")
    # nonce column populated via commit_range's facilitator? commit_range has no
    # facilitator arg — set it directly so the scoped scan sees the rows.
    s.db.execute("UPDATE settlements SET facilitator='0xfac'"); s.db.commit()
    rep = ds.scan(s, days=1, window_sec=900, scoped=True)
    b = rep["chains"]["base"]
    assert b["candidate_pairs_upper_bound"] == 1
    assert b["nonce_confirmed_distinct"] == 1
    assert b["nonce_coverage_pct"] is not None
    s.close()
