"""Defensive Solana JSON-RPC client. Retries, cursor pagination for signatures.

Solana has no log-topic filter, so we enumerate each facilitator relayer's
signature history (getSignaturesForAddress, cursor-based) and fetch each tx.
"""

from __future__ import annotations

import time

import requests


class SolRpcError(RuntimeError):
    pass


class SolAuthError(SolRpcError):
    """Key rejected (401/403/-32401). Deterministic — never retried."""


class SolanaClient:
    def __init__(self, url: str, *, timeout: int = 45, max_retries: int = 6,
                 user_agent: str = "x402-audit-indexer/1.0"):
        self.url = url
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = requests.Session()
        self.session.headers["User-Agent"] = user_agent
        self._id = 0

    def _call(self, method: str, params: list):
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, "method": method,
                   "params": params}
        last = None
        for attempt in range(self.max_retries):
            try:
                r = self.session.post(self.url, json=payload, timeout=self.timeout)
                if r.status_code == 429:
                    # public mainnet-beta throttles aggressively; honor
                    # Retry-After and back off hard. A keyed RPC (Helius/Triton/
                    # QuickNode free tier) avoids this — see README.
                    wait = float(r.headers.get("Retry-After", 0)) or min(2 ** attempt, 20)
                    time.sleep(wait + 0.5)
                    last = SolRpcError("http 429 (rate limited)")
                    continue
                if r.status_code in (401, 403):
                    # Helius (and some keyed RPCs) return 401/403 for RATE
                    # LIMITING a burst, not only for a bad key. Back off and
                    # retry; only conclude the key is genuinely rejected if it
                    # STILL 401s after exhausting retries (handled below). This
                    # stops a momentary rate blip from aborting a multi-hour walk.
                    wait = float(r.headers.get("Retry-After", 0)) or min(2 ** attempt, 20)
                    time.sleep(wait + 0.5)
                    last = SolAuthError(f"http {r.status_code}")
                    continue
                if r.status_code in (500, 502, 503, 504):
                    raise SolRpcError(f"http {r.status_code}")
                body = r.json()
                if "error" in body:
                    # 429-equivalent rate limits come back as JSON errors too
                    msg = str(body["error"])
                    low = msg.lower()
                    if ("-32401" in msg or "api key" in low
                            or "unauthorized" in low or "forbidden" in low):
                        raise SolAuthError(msg)
                    raise SolRpcError(msg)
                return body["result"]
            except (requests.RequestException, SolRpcError, ValueError) as e:
                if isinstance(e, SolAuthError):
                    raise
                last = e
                time.sleep(min(2 ** attempt, 30))
        # Persistent 401/403 across every retry = the key really is rejected;
        # surface it as the fatal auth error so the caller can stop cleanly.
        if isinstance(last, SolAuthError):
            raise last
        raise SolRpcError(f"{method} failed after {self.max_retries}: {last}")

    def get_slot(self) -> int:
        return self._call("getSlot", [{"commitment": "finalized"}])

    def signatures_since(self, address: str, until_sig: str | None,
                         page: int = 1000):
        """All signatures for `address` newer than `until_sig`, oldest-first.

        getSignaturesForAddress returns newest-first; we page backward with
        `before` until we either reach `until_sig` or run out, then reverse so
        the caller processes chronologically. `until` makes the RPC stop at the
        cursor, so a fully-paginated result has no gap above the cursor.
        """
        collected = []
        before = None
        while True:
            params = [address, {"limit": page}]
            opts = params[1]
            if before:
                opts["before"] = before
            if until_sig:
                opts["until"] = until_sig
            batch = self._call("getSignaturesForAddress", params)
            if not batch:
                break
            collected.extend(batch)
            if len(batch) < page:
                break
            before = batch[-1]["signature"]
        collected.reverse()   # chronological (oldest -> newest)
        return collected

    def signatures_window(self, address: str, until_sig: str | None,
                          before: str | None = None, max_sigs: int = 5000,
                          page: int = 1000):
        """Up to `max_sigs` signatures for `address`, NEWEST-first, strictly
        between `before` (exclusive newer bound — the `before` RPC param) and
        `until_sig` (exclusive older bound — the `until` RPC param).

        Lightweight refs only ({signature, slot, err}) so a deep backlog is
        walked in bounded memory — one window at a time — instead of the whole
        history at once (the OOM that `signatures_since` caused). The caller
        keeps memory flat by processing this window, advancing its `before`
        anchor to the window's oldest sig, and fetching the next window.

        Returns fewer than `max_sigs` exactly when the walk reached `until_sig`
        (or ran out) — that's the caller's signal the backlog is drained.
        """
        out: list[dict] = []
        cur_before = before
        while len(out) < max_sigs:
            opts: dict = {"limit": min(page, max_sigs - len(out))}
            if cur_before:
                opts["before"] = cur_before
            if until_sig:
                opts["until"] = until_sig
            batch = self._call("getSignaturesForAddress", [address, opts])
            if not batch:
                break
            for s in batch:
                out.append({"signature": s["signature"], "slot": s.get("slot"),
                            "err": s.get("err")})
            if len(batch) < opts["limit"]:
                break
            cur_before = batch[-1]["signature"]
        return out          # newest-first; len < max_sigs => reached until_sig

    def head_signature(self, address: str):
        """(signature, slot) of the newest signature for `address`, or
        (None, None). Used to set the collapse target when a backfill starts."""
        r = self._call("getSignaturesForAddress", [address, {"limit": 1}])
        return (r[0]["signature"], r[0].get("slot")) if r else (None, None)

    def get_transaction(self, signature: str):
        return self._call("getTransaction", [signature, {
            # v1 (Agave 4.2) activates on a separate feature gate with no date;
            # declaring support up to v1 is safe today (no v1 txs exist yet) and
            # prevents this call erroring the moment they appear. The parser
            # reads only fee-payer + parsed SPL transfers, which v1 doesn't move
            # (priority fees relocated in v1, but we don't parse those).
            "encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}])

    def get_block(self, slot: int):
        """Full jsonParsed block for one slot, or None if the slot was skipped
        / not available (Solana skips slots routinely — a null result is normal,
        not an error). Rewards excluded to keep the payload small."""
        try:
            return self._call("getBlock", [slot, {
                # See get_transaction: v1-ready. Critical here — a getBlock at
                # max=0 errors on the WHOLE slot if any single tx in it is v1,
                # so leaving this at 0 would drop entire Solana blocks post-gate.
                "encoding": "jsonParsed", "transactionDetails": "full",
                "maxSupportedTransactionVersion": 1, "rewards": False}])
        except SolRpcError as e:
            m = str(e).lower()
            # skipped slot / no block at this slot: a normal gap, treat as empty
            if ("skip" in m or "-32009" in m or "-32007" in m
                    or "not available" in m or "-32004" in m):
                return None
            raise
