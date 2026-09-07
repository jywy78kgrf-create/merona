"""Pins the 2026-09-02 red-team data-integrity fixes (A1): H8, H6, H5(a)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import poison                                            # noqa: E402
import index_permit2 as P                                # noqa: E402
import index_solana as I                                 # noqa: E402
from decode import TRANSFER_TOPIC                        # noqa: E402
from storage import Store                                # noqa: E402

TX = "0x" + "aa" * 32
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
ATTACKER = "0x" + "bb" * 20


def _topic_addr(a):  # 20-byte address as a 32-byte topic
    return "0x" + "00" * 12 + a[2:]


def _transfer_log(emitter, payer, seller, data_hex, idx):
    return {"address": emitter,
            "topics": [TRANSFER_TOPIC, _topic_addr(payer), _topic_addr(seller)],
            "data": "0x" + data_hex, "blockNumber": hex(100),
            "transactionHash": TX, "logIndex": hex(idx)}


class _Chain:
    name = "base"; usdc = USDC; subrange = 1000


class _Client:
    """Fake EVM client: one Settled() log; receipt is whatever the test says."""
    def __init__(self, receipt, null_times=0):
        self.receipt = receipt; self.null_times = null_times; self.calls = 0
    def get_logs_chunked(self, **kw):
        yield {"transactionHash": TX}
    def get_transaction_receipt(self, tx):
        self.calls += 1
        if self.null_times and self.calls <= self.null_times:
            return None
        return self.receipt
    def get_block_timestamp(self, bn):
        return 1_700_000_000


# ---------------------------------------------------------------- H8 ---------
def test_crafted_transfer_log_is_skipped_not_fatal(tmp_path, monkeypatch):
    """A Transfer-shaped log with 40 bytes of data used to overflow the amount
    column and abort this chain's Permit2 index at the same gap every night.
    Now: the bad log is recorded + skipped, the real one is written, and the
    range COMMITS."""
    monkeypatch.setattr(poison, "RECEIPT_BACKOFF_S", 0)
    s = Store(tmp_path / "t.sqlite")
    good = _transfer_log(USDC, "0x" + "11" * 20, "0x" + "22" * 20, "00" * 31 + "0a", 1)
    crafted = _transfer_log(ATTACKER, "0x" + "33" * 20, "0x" + "44" * 20, "ff" * 40, 2)
    from_proxy = _transfer_log(P.PERMIT2_PROXY, "0x" + "55" * 20, "0x" + "66" * 20, "00" * 32, 3)
    rcpt = {"logs": [good, crafted, from_proxy]}
    n = P.index_subrange_permit2(_Client(rcpt), s, 100, 100, _Chain())
    assert n == 1                                            # only the good row
    assert s.find_gaps(P.permit2_label(_Chain()), 100, 100) == []   # range committed
    notes = poison._load(s, P.permit2_label(_Chain()))
    assert TX in notes and "not 32" in notes[TX]["reason"] or "proxy" in notes[TX]["reason"]
    s.close()


# ---------------------------------------------------------------- H6 ---------
def test_null_receipt_leaves_range_uncommitted_then_poisons(tmp_path, monkeypatch):
    monkeypatch.setattr(poison, "RECEIPT_BACKOFF_S", 0)
    monkeypatch.setattr(poison, "POISON_AFTER", 2)
    s = Store(tmp_path / "t.sqlite")
    label = P.permit2_label(_Chain())
    never = _Client(None, null_times=10**6)   # receipt is null every time

    # run 1: known tx, null receipt -> raise; range must NOT be committed
    import pytest
    with pytest.raises(poison.MissingReceipt):
        P.index_subrange_permit2(never, s, 100, 100, _Chain())
    assert s.find_gaps(label, 100, 100) == [(100, 100)]
    assert poison.misses(s, label, TX) == 1

    # run 2: still null -> reaches POISON_AFTER -> skipped, range commits
    n = P.index_subrange_permit2(never, s, 100, 100, _Chain())
    assert n == 0
    assert s.find_gaps(label, 100, 100) == []
    assert poison.misses(s, label, TX) >= 2
    s.close()


def test_transient_null_receipt_recovers_within_run(monkeypatch, tmp_path):
    monkeypatch.setattr(poison, "RECEIPT_BACKOFF_S", 0)
    s = Store(tmp_path / "t.sqlite")
    good = _transfer_log(USDC, "0x" + "11" * 20, "0x" + "22" * 20, "00" * 31 + "0a", 1)
    flaky = _Client({"logs": [good]}, null_times=2)    # null twice, then ok
    n = P.index_subrange_permit2(flaky, s, 100, 100, _Chain())
    assert n == 1 and flaky.calls == 3
    s.close()


# ---------------------------------------------------------------- H5(a) ------
REL = "RelayerWalked111111111111111111111111111111"
EVIL = "AttackerFeePayer1111111111111111111111111111"


class _Sol:
    def __init__(self, sigs, fee_payer_by_sig):
        self._sigs = sigs; self.fp = fee_payer_by_sig
    def signatures_window(self, address, until_sig, before=None, max_sigs=5000, page=1000):
        names = [x["signature"] for x in self._sigs]
        lo = names.index(until_sig) + 1 if until_sig else 0
        hi = names.index(before) if before else len(self._sigs)
        return list(reversed(self._sigs[lo:hi]))[:max_sigs]
    def head_signature(self, address):
        x = self._sigs[-1]; return (x["signature"], x["slot"])
    def _call(self, method, params):
        return list(reversed(self._sigs))
    def get_transaction(self, sig):
        return {"sig": sig, "slot": 1, "fp": self.fp[sig]}


def _decode_with_fee_payer(tx, sig):
    return [dict(tx_hash=sig, log_index=0, chain="solana", token="usdc",
                 payer="p", seller="s", amount=1, block_number=tx["slot"],
                 block_timestamp=0, facilitator=tx["fp"])]


def test_solana_drops_rows_whose_fee_payer_is_not_the_walked_relayer(tmp_path, monkeypatch):
    monkeypatch.setattr(I, "decode_solana_settlements", _decode_with_fee_payer)
    monkeypatch.setattr(I, "SOLANA_MAX_WINDOW", 100)
    monkeypatch.setattr(I, "SOLANA_CHUNK", 10)
    s = Store(tmp_path / "t.sqlite")
    sigs = [{"signature": "c0", "slot": 100, "err": None},
            {"signature": "own1", "slot": 201, "err": None},     # fee payer == relayer
            {"signature": "ref1", "slot": 202, "err": None},     # merely references it
            {"signature": "own2", "slot": 203, "err": None}]
    s.set_solana_cursor(REL, "c0", 100, "2026-01-01T00:00:00+00:00")
    client = _Sol(sigs, {"own1": REL, "ref1": EVIL, "own2": REL})
    n = I.index_relayer(client, s, REL)
    assert n == 2                                            # ref1 dropped
    assert s.stats("solana")["settlements"] == 2
    assert s.get_solana_cursor(REL)[0] == "own2"             # cursor still advances past it
    s.close()
