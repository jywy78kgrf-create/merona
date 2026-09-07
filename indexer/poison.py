"""Poison-tx handling shared by the EVM indexers (2026-09-02 red-team H6 / H8).

Two failure classes used to be silent:

H6  A tx we KNOW exists (we just read its AuthorizationUsed / Settled log in
    this very range) comes back with a NULL receipt. That is a valid JSON-RPC
    reply, not an error, so chain.py's transport retry never fires — and the
    indexer `continue`d and committed the range as complete. Silent data loss
    that neither the gap ledger nor the coverage canary could see.

H8  A crafted log in a settled tx (Transfer-shaped, but `data` > 32 bytes)
    overflowed the amount column, `commit_range` raised, and that chain's
    Permit2 index aborted at the same gap every night, forever.

Policy here:
  * a null receipt is retried with backoff; if still null the range is left
    UNCOMMITTED (raise) so the existing gap-driven resume retries it next run —
    loud, not lost;
  * but a tx that stays receipt-less for POISON_AFTER consecutive runs is a
    genuinely bad tx, not a hiccup: record it and SKIP it so it can never block
    a range forever;
  * a malformed log is never fatal: record it and skip it (the range commits
    without that row).
Notes live in `meta` (key `poison:<label>`) — counts and reasons only.
"""
import json
import time

POISON_AFTER = 3            # consecutive runs a null receipt may persist before we skip it
RECEIPT_TRIES = 3           # in-run retries on a null receipt
RECEIPT_BACKOFF_S = 1.5


class MissingReceipt(RuntimeError):
    """A known tx returned a null receipt after retries — range must not commit."""


def _key(label: str) -> str:
    return f"poison:{label}"


def _load(store, label: str) -> dict:
    raw = store.get_meta(_key(label))
    try:
        d = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:
        d = {}
    return d if isinstance(d, dict) else {}


def note(store, label: str, tx: str, reason: str) -> None:
    """Record a skipped tx (never raises — recording must not break indexing)."""
    try:
        d = _load(store, label)
        ent = d.get(tx) or {"count": 0, "first": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        ent["count"] = int(ent.get("count", 0)) + 1
        ent["reason"] = reason[:160]
        ent["last"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        d[tx] = ent
        store.set_meta(_key(label), json.dumps(d))
    except Exception:
        pass


def misses(store, label: str, tx: str) -> int:
    return int((_load(store, label).get(tx) or {}).get("count", 0))


def receipt_or_skip(client, store, label: str, tx: str):
    """Receipt for a tx we know exists. Returns the receipt dict, or None when
    the tx has been poisoned (skip it). Raises MissingReceipt when the receipt
    is null after retries and the tx is NOT yet poisoned — so the caller leaves
    the range uncommitted and the gap-resume retries it next run."""
    rcpt = None
    for attempt in range(RECEIPT_TRIES):
        rcpt = client.get_transaction_receipt(tx)
        if rcpt:
            return rcpt
        if attempt < RECEIPT_TRIES - 1:
            time.sleep(RECEIPT_BACKOFF_S * (attempt + 1))
    # still null: count this run's miss
    note(store, label, tx, "null receipt after retries")
    if misses(store, label, tx) >= POISON_AFTER:
        print(f"[{label}] POISON: {tx} null receipt for {POISON_AFTER}+ runs — "
              f"skipping so it can never block this range again", flush=True)
        return None
    raise MissingReceipt(
        f"{label}: known tx {tx} returned a null receipt after {RECEIPT_TRIES} "
        f"tries — leaving range uncommitted for retry (miss {misses(store, label, tx)}/{POISON_AFTER})")


def transfer_log_ok(lg: dict, transfer_topic: str, exclude_address: str | None = None) -> str | None:
    """Return None if `lg` is a well-formed ERC-20 Transfer log, else the reason
    it must be skipped (H8). A Transfer's `data` is exactly one uint256."""
    topics = lg.get("topics") or []
    if len(topics) != 3 or str(topics[0]).lower() != transfer_topic:
        return "not a 3-topic Transfer"
    addr = str(lg.get("address", "")).lower()
    if exclude_address and addr == exclude_address.lower():
        return "Transfer emitted by the settlement proxy itself"
    data = str(lg.get("data") or "")
    h = data[2:] if data.startswith("0x") else data
    if len(h) != 64:
        return f"Transfer data is {len(h)//2} bytes, not 32"
    return None
