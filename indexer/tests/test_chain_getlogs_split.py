"""ChainClient.get_logs_chunked / _call range+size error handling — the real
chunker, not a mock. Regression guard for 2026-08-24: Base answered
"Response is too big" on the live-pulse getLogs window, but the adaptive-halving
trigger only matched range words ("big" was absent), so the split never fired
and the pulse failed every ~10min. These pin that a response-SIZE error both
(a) halves the window in get_logs_chunked and (b) is treated as deterministic
by _call (raise immediately, don't burn retries), while a genuine throttle
(429) still gets the backoff-retry path.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import chain  # noqa: E402
from chain import ChainClient, RpcError, _err_has, \
    _SPLITTABLE_ERR, _DETERMINISTIC_ERR  # noqa: E402


def test_response_too_big_is_splittable_and_deterministic():
    # the exact Base phrasing that slipped through
    msg = "eth_getLogs failed after 6 tries: Response is too big"
    assert _err_has(msg, _SPLITTABLE_ERR)      # get_logs_chunked will halve
    assert _err_has(msg, _DETERMINISTIC_ERR)   # _call won't waste retries


def test_429_splits_but_is_not_deterministic():
    # a throttle should still get backoff-retries in _call, and also be
    # splittable as a fallback in get_logs_chunked
    assert _err_has("http 429", _SPLITTABLE_ERR)
    assert not _err_has("http 429", _DETERMINISTIC_ERR)


def test_get_logs_chunked_halves_on_too_big_then_succeeds():
    """A window that raises 'Response is too big' until the span is small
    enough must halve down and still yield every log — never skip a range."""
    c = ChainClient("http://rpc.invalid", max_range=1000)
    calls = []

    def fake_call(method, params):
        p = params[0]
        lo = int(p["fromBlock"], 16)
        hi = int(p["toBlock"], 16)
        span = hi - lo
        calls.append((lo, hi))
        # provider rejects any window wider than 250 blocks as "too big"
        if span > 250:
            raise RpcError("Response is too big")
        return [{"blk": lo}, {"blk": hi}]

    c._call = fake_call
    out = list(c.get_logs_chunked(address="0xusdc", topics=[],
                                  from_block=0, to_block=999))
    # it must have shrunk the window and covered the whole range with no gap
    assert c.max_range <= 250
    covered = sorted(calls)
    assert covered[0][0] == 0 and covered[-1][1] == 999
    # contiguity: each accepted chunk starts right after the previous ended
    accepted = [(lo, hi) for (lo, hi) in calls if hi - lo <= 250]
    accepted.sort()
    for (a, b) in zip(accepted, accepted[1:]):
        assert b[0] == a[1] + 1
    assert len(out) == 2 * len(accepted)


def test_get_logs_chunked_raises_when_single_block_too_big():
    """If even one block is 'too big', there's nothing left to split — the
    error must surface, never silently skip the block."""
    c = ChainClient("http://rpc.invalid", max_range=1)

    def fake_call(method, params):
        raise RpcError("Response is too big")

    c._call = fake_call
    with pytest.raises(RpcError):
        list(c.get_logs_chunked(address="0xusdc", topics=[],
                                from_block=5, to_block=5))


class _FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.headers = {}

    def json(self):
        return self._payload


def test_get_transactions_from_batches_and_maps(monkeypatch):
    """The real batch primitive: many tx.from in one HTTP request, results
    mapped back by id, order-independent. This is the pulse's cure — thousands
    of sequential eth_getTransactionByHash become a few batched posts."""
    c = ChainClient("http://rpc.invalid", max_retries=2)
    posted = {"batches": 0, "sizes": []}

    def fake_post(url, json=None, timeout=None):
        posted["batches"] += 1
        posted["sizes"].append(len(json))
        # answer each sub-request; return them OUT OF ORDER to prove id-mapping
        out = []
        for req in json:
            h = req["params"][0]
            frm = {"0xa": "0xREL", "0xb": "0xOUT"}.get(h)
            item = {"jsonrpc": "2.0", "id": req["id"]}
            if frm is None:
                item["result"] = None            # unknown tx -> ""
            else:
                item["result"] = {"from": frm, "hash": h}
            out.append(item)
        return _FakeResp(list(reversed(out)))
    monkeypatch.setattr(c.session, "post", fake_post)

    froms = c.get_transactions_from(["0xA", "0xB", "0xC"], batch_size=2)
    assert froms == {"0xa": "0xrel", "0xb": "0xout", "0xc": ""}
    assert posted["batches"] == 2                 # 3 hashes, batch_size 2
    assert posted["sizes"] == [2, 1]


def test_get_transactions_from_dedupes_and_lowercases(monkeypatch):
    c = ChainClient("http://rpc.invalid", max_retries=2)

    def fake_post(url, json=None, timeout=None):
        return _FakeResp([{"jsonrpc": "2.0", "id": req["id"],
                           "result": {"from": "0xAbC"}} for req in json])
    monkeypatch.setattr(c.session, "post", fake_post)
    froms = c.get_transactions_from(["0xAA", "0xaa", "0xAA"])
    assert froms == {"0xaa": "0xabc"}             # deduped, lowercased
