"""M2 (2026-09-02 red-team): the trust-API payment layer must never raise on
a non-object facilitator response — it fails closed with a client message."""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "serving") not in sys.path:
    sys.path.insert(0, str(ROOT / "serving"))

import x402pay                                           # noqa: E402

PAYLOAD = base64.b64encode(json.dumps({"x402Version": 2, "payload": {}}).encode()).decode()


class _R:
    def __init__(self, obj):
        self._o = obj

    def json(self):
        return self._o


def _post_seq(monkeypatch, answers):
    it = iter(answers)
    monkeypatch.setattr(x402pay.requests, "post", lambda *a, **k: _R(next(it)))


def _enable(monkeypatch):
    monkeypatch.setattr(x402pay, "PAYTO", "0x" + "ab" * 20)


def test_non_object_verify_fails_closed(monkeypatch):
    _enable(monkeypatch)
    for junk in ([], None, "ok", 3):
        _post_seq(monkeypatch, [junk])
        ok, receipt, payer, err = x402pay.settle(PAYLOAD, "r", "d", price_usd=0.01)
        assert ok is False and receipt is None
        assert "unavailable" in err


def test_non_object_settle_is_unknown_not_a_crash(monkeypatch):
    _enable(monkeypatch)
    for junk in ([], None, "ok"):
        _post_seq(monkeypatch, [{"isValid": True}, junk])
        ok, receipt, payer, err = x402pay.settle(PAYLOAD, "r", "d", price_usd=0.01)
        assert ok is False
        assert "do not retry" in err            # money may have moved


def test_success_must_be_literal_true(monkeypatch):
    _enable(monkeypatch)
    _post_seq(monkeypatch, [{"isValid": True}, {"success": "true", "payer": 123}])
    ok, *_ = x402pay.settle(PAYLOAD, "r", "d", price_usd=0.01)
    assert ok is False
    _post_seq(monkeypatch, [{"isValid": True}, {"success": True, "payer": 123}])
    ok, receipt, payer, err = x402pay.settle(PAYLOAD, "r", "d", price_usd=0.01)
    assert ok is True and payer == "123" and receipt
