"""detect_x402 + extract_accepts — pure, no network.

Fixtures mirror the real shapes: merona's own trust_score tool (a `payment`
input param -> must be flagged gated) and the payment_required / accepts block
merona's server returns (serving/trust_api._mcp_tool_call ->
x402pay.payment_required) for an unpaid call.
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))                      # indexer/
sys.path.insert(0, str(HERE.parent.parent / "serving"))

import mcp_x402_detect as det  # noqa: E402

# --- fixtures ---------------------------------------------------------------
FREE_TOOL = {
    "name": "lookup",
    "description": "Look up a record by id. No key, no cost.",
    "inputSchema": {"type": "object", "required": ["id"],
                    "properties": {"id": {"type": "string"}}},
}

# gated via an explicit payment input parameter + accepts field in schema
PAYMENT_PARAM_TOOL = {
    "name": "priced_lookup",
    "description": "Look up a record.",
    "inputSchema": {"type": "object", "required": ["id"],
                    "properties": {
                        "id": {"type": "string"},
                        "payment": {"type": "string",
                                    "description": "x402 payment payload"}}},
}

# gated via x402 LANGUAGE in the description only (no payment param)
DESC_ONLY_TOOL = {
    "name": "quote",
    "description": "Returns a quote. Micropayment via x402 required to fetch "
                   "the full dataset ($0.05 on base).",
    "inputSchema": {"type": "object", "properties": {
        "symbol": {"type": "string"}}},
}

# merona's OWN trust_score tool shape (abridged to the load-bearing bits):
# has a `payment` property -> must be detected as gated.
MERONA_TRUST_SCORE = {
    "name": "trust_score",
    "description": "Score a specific seller wallet before paying it. Free — "
                   "no key or payment needed. Optional: pass payment=<base64 "
                   "X-PAYMENT payload> to pay $0.001 via x402.",
    "inputSchema": {"type": "object", "required": ["chain", "address"],
                    "properties": {
                        "chain": {"type": "string"},
                        "address": {"type": "string"},
                        "api_key": {"type": "string"},
                        "payment": {"type": "string",
                                    "description": "Base64 X-PAYMENT "
                                                   "payload for a single x402 "
                                                   "payment."}}},
}

# an unpaid tools/call result exactly as merona's server emits it
UNPAID_CALL_RESULT = {
    "content": [{"type": "text", "text": None}],       # filled below
    "isError": False,
    "structuredContent": {
        "payment_required": {
            "x402Version": 1, "error": "payment required",
            "accepts": [{
                "scheme": "exact", "network": "base",
                "maxAmountRequired": "1000",
                "resource": "https://merona.io/mcp/trust_score",
                "payTo": "0x" + "FE" * 20,
                "asset": "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
                "extra": {"name": "USD Coin", "version": "2"}}]},
        "how": "sign an exact-scheme x402 payment ...",
    },
}


def _by_name(results):
    return {r["name"]: r for r in results}


# --- detect_x402 ------------------------------------------------------------
def test_free_tool_not_gated():
    res = _by_name(det.detect_x402([FREE_TOOL]))
    assert res["lookup"]["is_payment_gated"] is False
    assert res["lookup"]["markers"] == []


def test_payment_param_tool_gated():
    res = _by_name(det.detect_x402([PAYMENT_PARAM_TOOL]))
    r = res["priced_lookup"]
    assert r["is_payment_gated"] is True
    assert any(m.startswith("payment-param:payment") for m in r["markers"])


def test_x402_language_only_in_description_gated():
    res = _by_name(det.detect_x402([DESC_ONLY_TOOL]))
    r = res["quote"]
    assert r["is_payment_gated"] is True
    assert any(m.startswith("text:") for m in r["markers"])
    # best-effort schema extraction pulls the $ price and network from the text
    assert r["price_usd"] == 0.05
    assert r["network"] == "base"


def test_merona_trust_score_detected_as_gated():
    res = _by_name(det.detect_x402([MERONA_TRUST_SCORE]))
    r = res["trust_score"]
    assert r["is_payment_gated"] is True
    assert any(m.startswith("payment-param:payment") for m in r["markers"])


def test_mixed_list_flags_only_the_gated_ones():
    res = _by_name(det.detect_x402(
        [FREE_TOOL, PAYMENT_PARAM_TOOL, DESC_ONLY_TOOL, MERONA_TRUST_SCORE]))
    assert res["lookup"]["is_payment_gated"] is False
    assert res["priced_lookup"]["is_payment_gated"] is True
    assert res["quote"]["is_payment_gated"] is True
    assert res["trust_score"]["is_payment_gated"] is True


def test_detect_is_fail_soft_on_junk():
    assert det.detect_x402(None) == []
    assert det.detect_x402("not a list") == []
    # non-dict entries are skipped, valid ones still processed
    res = det.detect_x402([None, 42, FREE_TOOL])
    assert [r["name"] for r in res] == ["lookup"]


# --- extract_accepts --------------------------------------------------------
def test_extract_accepts_from_structured_content():
    acc = det.extract_accepts(UNPAID_CALL_RESULT)
    assert acc is not None
    assert acc["payTo"] == "0x" + "fe" * 20        # 0x lowercased
    assert acc["network"] == "base"
    assert acc["scheme"] == "exact"
    assert acc["price_usd"] == 0.001               # 1000 units / 1e6
    assert acc["asset"].endswith("bda02913")


def test_extract_accepts_from_text_content():
    """Older/structuredContent-less clients: the same JSON rides in the text
    content item instead."""
    import json
    payload = {"payment_required": {"accepts": [{
        "scheme": "exact", "network": "polygon",
        "maxAmountRequired": "50000",
        "payTo": "0x" + "cd" * 20, "asset": "0xusdc"}]}}
    result = {"content": [{"type": "text", "text": json.dumps(payload)}],
              "isError": False}
    acc = det.extract_accepts(result)
    assert acc["network"] == "polygon"
    assert acc["price_usd"] == 0.05                # 50000 / 1e6
    assert acc["payTo"] == "0x" + "cd" * 20


def test_extract_accepts_from_raw_x402_body():
    body = {"x402Version": 1, "error": "payment required",
            "accepts": [{"scheme": "exact", "network": "base",
                         "maxAmountRequired": "2500",
                         "payTo": "0x" + "11" * 20, "asset": "0xusdc"}]}
    acc = det.extract_accepts(body)
    assert acc["price_usd"] == 0.0025
    assert acc["payTo"] == "0x" + "11" * 20


def test_extract_accepts_none_for_free_tool_result():
    free = {"content": [{"type": "text", "text": "{\"ok\": true}"}],
            "isError": False, "structuredContent": {"ok": True}}
    assert det.extract_accepts(free) is None
    assert det.extract_accepts(None) is None
    assert det.extract_accepts("garbage") is None
    assert det.extract_accepts({"structuredContent": {"accepts": []}}) is None


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))
