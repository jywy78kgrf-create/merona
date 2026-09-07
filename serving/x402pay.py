"""Server-side x402 payments for the trust API — the index becomes a
merchant on the rail it measures.

Flow (exact scheme, Base USDC; emits x402 v2 by default, still speaks v1):
  1. Client hits a paid endpoint with no key and no payment ->
     402. In v2 the machine offer rides in a base64 PAYMENT-REQUIRED response
     header (payment_required_header()); the body (payment_required()) still
     carries the same `accepts` so a lenient v1 reader keeps working. Set
     X402_VERSION=1 to emit the old v1-only body.
  2. Client retries with a PAYMENT-SIGNATURE header (v2) — or the legacy
     X-PAYMENT header (v1); the caller reads whichever is present. The value
     is a base64 JSON signed EIP-3009 transferWithAuthorization. We POST the
     payload + our advertised requirements to a facilitator: /verify
     (signature/funds check), then /settle (broadcasts on-chain), echoing the
     payload's own x402Version so the facilitator interprets it correctly.
     settle() returns the settle receipt, which the caller base64s into both
     the PAYMENT-RESPONSE (v2) and X-PAYMENT-RESPONSE (v1) headers.

The on-chain settlement is identical across v1/v2 — this is an HTTP-transport
change only (headers vs body, dropped X- prefixes), which is why the index's
on-chain counting is unaffected by the version an endpoint speaks.

Design constraints:
  - ENV-GATED: X402_PAYTO unset -> the whole path is disabled and the API
    behaves exactly as before (keys only). Deploying this code changes
    nothing until the wallet is configured.
  - Verify-then-settle happens ONLY after the lookup succeeded, so a client
    is never charged for a 404/503.
  - One settle attempt, no retry: a retried settle risks double-charging on
    an ambiguous timeout. Ambiguity fails CLOSED (client not served, and told
    settlement state is unknown).
  - Payloads are size-capped and parsed strictly; signatures are never
    logged (tx hash + payer are — they're public on-chain anyway).
"""
from __future__ import annotations

import base64
import binascii
import json
import os

import requests

PAYTO = (os.environ.get("X402_PAYTO") or "").strip().lower() or None
FACILITATOR = os.environ.get("X402_FACILITATOR",
                             "https://x402.org/facilitator").rstrip("/")
# Nominal since 2026-08-15: the paid lane is an OPTIONAL receipts path (the
# tools serve free by default) — priced at dust so merona stays a functioning
# x402 seller on the rails it audits, not as a revenue gate.
PRICE_USD = float(os.environ.get("X402_PRICE_USD", "0.001"))
# x402 protocol version to EMIT. 2 (default): 402s carry the base64
# PAYMENT-REQUIRED header and an x402Version:2 body; retries accept
# PAYMENT-SIGNATURE or X-PAYMENT. 1: legacy v1 body only. Reading a
# counterparty's 402 (attest/payprobe.py, instrumentation.py) already handles
# both dialects regardless of this knob — this only controls what WE serve.
PROTOCOL_VERSION = int(os.environ.get("X402_VERSION", "2"))
NETWORK = os.environ.get("X402_NETWORK", "base")
# native USDC on Base (6 decimals)
ASSET = os.environ.get(
    "X402_ASSET", "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913").lower()
TIMEOUT_S = float(os.environ.get("X402_FACILITATOR_TIMEOUT", "12"))
MAX_PAYLOAD = 16 * 1024


def enabled() -> bool:
    return PAYTO is not None


# x402 v2 (spec v2.0, 2025-12-9) names networks by CAIP-2 id. Our parsers
# accept both dialects (payprobe.BASE_NETWORKS, trust_api's dict-or-string
# resource), but the EMIT must lead with the spec's vocabulary — KGNINJA's
# "divergent" dialect turned out to be the spec; ours was the drift.
_CAIP2 = {"base": "eip155:8453", "base-sepolia": "eip155:84532",
          "polygon": "eip155:137", "arbitrum": "eip155:42161",
          "optimism": "eip155:10", "avalanche": "eip155:43114"}


def caip2(network: str) -> str:
    """CAIP-2 id for a legacy plain network name; already-CAIP-2 (or unknown)
    values pass through untouched, so the env override keeps working."""
    return _CAIP2.get(network, network)


def requirements(resource: str, description: str,
                 price_usd: float | None = None) -> dict:
    """The single accepts-entry we advertise AND verify against — the same
    dict must be used in both places or the facilitator rightly rejects.

    Emits the CURRENT v2 shape (CAIP-2 `network`, `amount`, structured
    `resource`) while dual-emitting the legacy `maxAmountRequired` name and
    flat description/mimeType for one release cycle, so a reader of the old
    shape keeps working. `resource` and `network` can't carry both dialects
    under one key — the spec value wins there.

    price_usd overrides the module-wide PRICE_USD for this one entry (e.g. a
    route priced differently from the default). None -> PRICE_USD, exactly
    the prior behavior, so every existing call site is unaffected."""
    price = PRICE_USD if price_usd is None else price_usd
    units = str(int(round(price * 1e6)))
    return {
        "scheme": "exact",
        "network": caip2(NETWORK),
        "amount": units,
        "maxAmountRequired": units,          # legacy alias (pre-v2.0 name)
        "resource": {"url": resource, "description": description,
                     "mimeType": "application/json"},
        "description": description,          # legacy flat fields kept for
        "mimeType": "application/json",      # old readers; harmless extras
        "payTo": PAYTO,
        "maxTimeoutSeconds": 60,
        "asset": ASSET,
        "extra": {"name": "USD Coin", "version": "2"},
    }


def payment_required(resource: str, description: str,
                     price_usd: float | None = None,
                     version: int | None = None) -> dict:
    """The 402 BODY. Carries `accepts` in both dialects so a lenient v1 reader
    still works even when we emit v2; `version` defaults to PROTOCOL_VERSION.
    In v2 the authoritative machine offer is the PAYMENT-REQUIRED header
    (payment_required_header) — the body is a compatibility echo."""
    v = PROTOCOL_VERSION if version is None else version
    return {"x402Version": v,
            "error": "payment required",
            "accepts": [requirements(resource, description, price_usd)]}


def payment_required_header(resource: str, description: str,
                            price_usd: float | None = None) -> str:
    """The base64 value for the x402 v2 PAYMENT-REQUIRED response header — the
    machine offer moved out of the body (observed live 2026-08-07; the same
    shape attest/payprobe.py.parse_offer reads back). Always advertises
    version 2: the header IS the v2 transport."""
    offer = {"x402Version": 2,
             "accepts": [requirements(resource, description, price_usd)]}
    return base64.b64encode(json.dumps(offer).encode()).decode()


def settle(payment_b64: str, resource: str, description: str,
          price_usd: float | None = None):
    """(ok, receipt_b64_or_None, payer_or_None, client_error_msg).
    Facilitator errors surface as client-facing strings without internals.

    price_usd MUST match what was advertised in the 402 for this resource —
    requirements() builds the verify/settle body from it, so a mismatch
    between what a caller advertised and what it settles at makes the
    facilitator rightly reject the payment."""
    if not enabled():
        return False, None, None, "x402 not enabled"
    if not payment_b64 or len(payment_b64) > MAX_PAYLOAD:
        return False, None, None, "invalid X-PAYMENT header"
    try:
        payload = json.loads(base64.b64decode(payment_b64, validate=True))
        if not isinstance(payload, dict):
            raise ValueError
    except (ValueError, binascii.Error, json.JSONDecodeError):
        return False, None, None, "X-PAYMENT is not valid base64 JSON"

    req = requirements(resource, description, price_usd)
    # Echo the payload's own declared version so the facilitator interprets it
    # correctly (a v2 PaymentPayload carries x402Version:2); fall back to 1 for
    # a version-less legacy payload, preserving the prior behaviour exactly.
    body = {"x402Version": payload.get("x402Version") or 1,
            "paymentPayload": payload, "paymentRequirements": req}
    try:
        v = requests.post(f"{FACILITATOR}/verify", json=body,
                          timeout=TIMEOUT_S).json()
    except Exception:
        return False, None, None, "payment verification unavailable"
    if not isinstance(v, dict):
        # M2: a facilitator answering [] / null / "ok" used to raise
        # AttributeError out of the handler thread. Nothing has settled yet
        # at this point, so failing closed is safe.
        return False, None, None, "payment verification unavailable"
    if not (v.get("isValid") or v.get("valid")):
        return False, None, None, (
            "payment invalid: "
            + str(v.get("invalidReason") or v.get("error") or "rejected")[:120])

    # single settle attempt — an ambiguous outcome fails closed
    try:
        s = requests.post(f"{FACILITATOR}/settle", json=body,
                          timeout=TIMEOUT_S).json()
    except Exception:
        return False, None, None, ("settlement outcome unknown — do not "
                                   "retry the same authorization; check "
                                   "on-chain before paying again")
    if not isinstance(s, dict):
        # M2: the settle call was MADE — money may have moved — and the
        # facilitator's answer is unreadable. Fail closed with the same
        # "do not retry" warning as a transport error, never raise.
        return False, None, None, ("settlement outcome unknown — do not "
                                   "retry the same authorization; check "
                                   "on-chain before paying again")
    if s.get("success") is not True:
        return False, None, None, (
            "settlement failed: " + str(s.get("errorReason")
                                        or s.get("error") or "unknown")[:120])
    try:
        receipt = base64.b64encode(json.dumps(s).encode()).decode()
    except Exception:
        receipt = base64.b64encode(json.dumps(
            {"success": True, "note": "receipt payload not serialisable"}).encode()).decode()
    payer = str(s.get("payer") or "")[:64] or None
    return True, receipt, payer, None
