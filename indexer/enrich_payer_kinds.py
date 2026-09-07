"""Payer account-kind enrichment — classify each distinct x402 payer as an
EOA, a EIP-7702-delegated EOA, or a (smart-account) contract, via eth_getCode.

WHY: the index (and every score/wash detector built on it) implicitly treats
a "payer" as one distinct economic actor. That assumption predates two
developments in USDC v2.2 / account abstraction:
  - EIP-3009 (`transferWithAuthorization`) signatures were assumed to come
    from EOAs, but USDC v2.2 also accepts ERC-1271 (contract) signatures — a
    "payer" address can be a smart-account wallet, not a private key.
  - The AA-sidecar pattern (one smart-account TREASURY funding many spending
    EOAs, e.g. one agent operator topping up a fleet of session keys) plus
    EIP-7702 (an EOA that delegates its execution to contract code, live on
    every EVM chain here) mean a rising share of "distinct payer addresses"
    are not distinct economic actors at all.

This module is STEP 1 only: per-address account kind, nothing more. It does
NOT attempt to link payers to a common funding ancestor/treasury — that
clustering (which would let us collapse a sidecar fleet into one actor) is a
separate future pass; this table is one of its inputs, not a substitute.
Published as "what share of x402 demand comes from smart-account payers vs
EOAs vs 7702-delegated EOAs" — a first, if partial, measurement of
autonomous-agent (vs human-wallet) adoption on the payer side.

SCOPE: EVM chains only (`base`, `polygon` — the same two chains wash.py's
funding lookback covers). Solana is explicitly OUT of scope: its account
model has no equivalent of "get the code at an address" via a single cheap
call in the way eth_getCode gives one here (a Solana "smart wallet" is a
program-owned PDA, not a code blob at the payer's own address) — classifying
Solana payers needs a different method and is left for a future pass.

WORK SELECTION: distinct payers from X402-SCOPED settlements only (facilitator
IN the registry relayer set for that chain — the same scope as
wash.py's/build_x402_scoped's "true x402" subset, not the broader EIP-3009
superset) that don't already have a row in payer_kinds for that chain. A
payer's kind CAN change (EIP-7702 lets a previously-plain EOA gain delegation
code later), so a re-check is a legitimate re-classification, not noise —
record_payer_kind upserts on (chain, payer).

RPC: batched JSON-RPC (`eth_getCode`, batches of 100 addresses per POST) —
one HTTP round-trip covers 100 payers instead of 100, which matters at
tens-of-thousands-of-payers scale. Responses are matched back to addresses by
`id`, never by list position: JSON-RPC batch responses may return out of
order. A transport/parse failure for a whole batch, or a malformed/error
entry for one address within an otherwise-good batch, leaves those payers
UNCHECKED (no row written) — never recorded as 'eoa'. An RPC hiccup must
never masquerade as ground truth; unchecked payers are picked up by the next
run (idempotent resume).

COVERAGE HONESTY: bounded per run by X402_PAYER_KIND_CAP (default 5000
addresses per chain per run); every run prints checked-this-run vs the
scoped backlog still unchecked afterward, exactly like wash.py's/
enrich_relayers.py's coverage prints. A partial pass is a partial pass, not a
silently-declared-complete one.

Usage (standalone):
  PYTHONPATH=indexer .venv/bin/python indexer/enrich_payer_kinds.py [--cap N] [--chain base]

Or import enrich_chain(store, chain_name, cap) from the nightly runner
(daily_snapshot.py), isolated exactly like enrich_relayers/wash: a failure on
this pass never touches the settlement ledger and never fails the run.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from evm_chains import CHAINS  # noqa: E402
from index_base import DB_PATH  # noqa: E402
from storage import open_store  # noqa: E402

# EVM chains with a facilitator registry to scope against. Solana is out of
# scope (see module docstring) and the other EVM chains (arbitrum/avalanche/
# optimism) have no registry set yet, so they're not x402-SCOPABLE either
# (mirrors WASH_CHAINS in wash.py / _SELLER_INDEX_CHAINS' EVM half).
EVM_CHAINS = ("base", "polygon")

ROOT = Path(__file__).resolve().parent.parent
_REGISTRY = ROOT / "data" / "indexer" / "relayer_registry.json"

CAP = int(os.environ.get("X402_PAYER_KIND_CAP", "5000"))
RPC_TIMEOUT = float(os.environ.get("X402_PAYER_KIND_TIMEOUT", "20"))
BATCH_SIZE = 100
SLEEP_BETWEEN_BATCHES = 0.2   # be a polite neighbor on shared/public RPC endpoints

# EIP-7702 delegation designator (EIP-7702, live on every EVM chain indexed
# here): an EOA that has delegated its execution carries code = exactly
# 0xef0100 followed by the 20-byte delegate address. Any other code —
# including a near-miss like 0xef01 NOT followed by 0x00, which some
# legitimate contract bytecode could coincidentally start with — is a plain
# contract, not a delegated EOA.
DELEGATION_PREFIX = "0xef0100"


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _rpc_url(chain_name: str) -> str:
    cfg = CHAINS[chain_name]
    return os.environ.get(cfg.rpc_env) or cfg.default_rpc


def _scoped_relayers(chain: str) -> list[str]:
    """The registry relayer set for `chain` — the ONLY correct x402 scope
    (same source/shape as wash.py's _scoped_relayers). Returns [] (not
    scopable) if the registry is missing/unreadable or has no entry."""
    try:
        r = json.loads(_REGISTRY.read_text())
        return [a.lower() for a in r.get("relayers_by_chain", {}).get(chain, [])]
    except Exception:
        return []


def _code_prefix(code: str) -> str:
    """First 8 bytes of `code` as '0x' + 16 hex chars — an audit-trail slice,
    not a full record (bytecode can be many KB; this table is a cheap
    classification cache, not a bytecode store)."""
    body = code[2:] if code.lower().startswith("0x") else code
    return "0x" + body[:16].lower()


def classify_code(code: str | None) -> tuple[str, str | None]:
    """(kind, code_prefix) from one eth_getCode result.

    kind is one of:
      'eoa'           — no code ("0x" / "0x0" / empty): a plain private key.
      'eoa_delegated' — code is EXACTLY the EIP-7702 delegation designator
                        (0xef0100 + 20-byte address). This is the
                        smart-account-UX-ON-AN-EOA path: the address still
                        signs like an EOA, but every tx now executes through
                        delegated logic (paymasters, batching, session keys —
                        the same UX wins agent operators want from a smart
                        account). Bucketing these WITH plain contracts would
                        UNDERSTATE agent-style adoption (7702 delegation is
                        itself agent/AA tooling adoption); bucketing them
                        WITH plain EOAs would OVERSTATE how many payers are
                        "just a wallet" — neither collapse is honest, hence
                        the third bucket.
      'contract'      — any other non-empty code: a deployed smart-account
                        (or other contract) signing via ERC-1271.
    code_prefix is the first-8-bytes audit trail (see _code_prefix), or None
    for a plain EOA (nothing to store).
    """
    if not code:
        return "eoa", None
    c = code.lower()
    if c in ("0x", "0x0"):
        return "eoa", None
    if c.startswith(DELEGATION_PREFIX):
        return "eoa_delegated", _code_prefix(c)
    return "contract", _code_prefix(c)


def _fetch_codes_batch(session: requests.Session, url: str, addrs: list[str],
                       timeout: float) -> dict[str, str]:
    """POST one JSON-RPC BATCH of eth_getCode calls; return {address: code}
    for entries that resolved cleanly.

    Addresses NOT present in the returned dict are simply unresolved this
    round (transport/parse failure for the whole batch, or a per-entry RPC
    error / malformed entry) — callers must never treat an absence as 'eoa'.
    Responses are matched back to addresses by the request `id`, not by list
    position: the JSON-RPC batch spec does not guarantee response order."""
    payload = [{"jsonrpc": "2.0", "id": i, "method": "eth_getCode",
                "params": [addr, "latest"]} for i, addr in enumerate(addrs)]
    try:
        r = session.post(url, json=payload, timeout=timeout)
        r.raise_for_status()
        body = r.json()
    except Exception:
        return {}   # whole-batch failure: every address in it stays unchecked
    if not isinstance(body, list):
        # A single-item batch collapsed to one object by a lenient RPC, or a
        # whole-batch-level error object — either way nothing here is a
        # per-address result we can trust positionally.
        return {}
    out: dict[str, str] = {}
    for entry in body:
        if not isinstance(entry, dict):
            continue
        i = entry.get("id")
        if not isinstance(i, int) or not (0 <= i < len(addrs)):
            continue   # malformed entry: no reliable id -> can't attribute, skip
        result = entry.get("result")
        if not isinstance(result, str):
            continue   # RPC error object for this address -> leave unchecked
        out[addrs[i]] = result
    return out


def _scoped_payer_backlog_count(store, chain: str, relayers: list[str]) -> int:
    """COUNT(DISTINCT payer) among x402-SCOPED settlements on `chain` that
    have no row yet in payer_kinds. Same LEFT JOIN shape as the work-selection
    query below, without the LIMIT — used both to size this run's backlog and
    to report the honest remainder afterward."""
    ph = ",".join([store.PH] * len(relayers))
    row = store.db.execute(store.q(
        f"SELECT COUNT(DISTINCT s.payer) FROM settlements s "
        f"LEFT JOIN payer_kinds pk ON pk.chain = s.chain AND pk.payer = s.payer "
        f"WHERE s.chain=? AND s.facilitator IN ({ph}) AND pk.payer IS NULL"),
        (chain, *relayers)).fetchone()
    return int(row[0] or 0)


def _scoped_unchecked_payers(store, chain: str, relayers: list[str],
                             cap: int) -> list[str]:
    """Up to `cap` distinct x402-SCOPED payers on `chain` not yet in
    payer_kinds — the LEFT JOIN ... IS NULL "minus already classified" shape
    the task calls for, mirroring the un-enriched-relayer scan in
    enrich_relayers.py (`facilitator IS NULL`)."""
    ph = ",".join([store.PH] * len(relayers))
    rows = store.db.execute(store.q(
        f"SELECT DISTINCT s.payer FROM settlements s "
        f"LEFT JOIN payer_kinds pk ON pk.chain = s.chain AND pk.payer = s.payer "
        f"WHERE s.chain=? AND s.facilitator IN ({ph}) AND pk.payer IS NULL "
        f"LIMIT ?"), (chain, *relayers, cap)).fetchall()
    return [r[0] for r in rows]


def enrich_chain(store, chain_name: str, cap: int | None = None) -> tuple[int, int]:
    """Classify up to `cap` un-checked x402-scoped payers on one EVM chain.
    Returns (checked_this_run, remaining_unchecked_after). Never raises past
    a per-batch RPC problem — those addresses simply stay unchecked."""
    cap = CAP if cap is None else cap
    relayers = _scoped_relayers(chain_name)
    if not relayers:
        print(f"[payer_kinds:{chain_name}] no registry relayers -> not "
              f"x402-scopable, skipping")
        return 0, 0

    # Lift the statement timeout for this pass (no-op on SQLite): the backlog
    # count is a DISTINCT over ~13M scoped rows, and the indexer role's
    # default timeout cancels exactly this query class (observed 2026-08-11
    # on an ad-hoc scoped aggregate). Without this, the nightly would throw
    # here, run()'s isolation would swallow it, and coverage would silently
    # stay at zero — the same lifted-timeout discipline wash.py uses.
    try:
        store.db.execute("SET statement_timeout='600000'")   # 10 min
        store.db.commit()
    except Exception:
        try:
            store.db.rollback()
        except Exception:
            pass

    backlog_before = _scoped_payer_backlog_count(store, chain_name, relayers)
    if backlog_before == 0:
        print(f"[payer_kinds:{chain_name}] coverage complete: 0 scoped "
              f"payers unchecked")
        return 0, 0

    addrs = _scoped_unchecked_payers(store, chain_name, relayers, cap)
    url = _rpc_url(chain_name)
    session = requests.Session()
    session.headers["User-Agent"] = "x402-index-payer-kinds/1.0 (+read-only analysis)"

    checked_at = _utcnow()
    checked = 0
    counts = {"eoa": 0, "eoa_delegated": 0, "contract": 0}
    for i in range(0, len(addrs), BATCH_SIZE):
        batch = addrs[i:i + BATCH_SIZE]
        codes = _fetch_codes_batch(session, url, batch, RPC_TIMEOUT)
        for addr in batch:
            code = codes.get(addr)
            if code is None:
                continue   # unresolved this round -> stays unchecked, next run's LEFT JOIN picks it up
            kind, prefix = classify_code(code)
            store.record_payer_kind(chain_name, addr, kind, prefix, checked_at)
            counts[kind] += 1
            checked += 1
        # Commit per RPC batch (not per address, not once at the end) — same
        # shape as enrich_relayers' per-block-chunk commit: bounded memory,
        # resumable if the process dies mid-run, live progress in the logs.
        store.db.commit()
        print(f"[payer_kinds:{chain_name}] {min(i + BATCH_SIZE, len(addrs))}/"
              f"{len(addrs)} addresses probed, {checked} classified so far",
              flush=True)
        if i + BATCH_SIZE < len(addrs):
            time.sleep(SLEEP_BETWEEN_BATCHES)

    remaining = _scoped_payer_backlog_count(store, chain_name, relayers)
    print(f"[payer_kinds:{chain_name}] checked {checked}/{backlog_before} "
          f"scoped payers this run ({remaining} remain unchecked) — "
          f"eoa={counts['eoa']} eoa_delegated={counts['eoa_delegated']} "
          f"contract={counts['contract']}")
    return checked, remaining


def run(store, cap: int | None = None,
        chains: tuple[str, ...] = EVM_CHAINS) -> None:
    """Run the enrichment for each chain, isolated per chain so one chain's
    RPC trouble never blocks another's (same isolation style as
    enrich_relayers.main / index_evm_best_effort)."""
    for ch in chains:
        try:
            enrich_chain(store, ch, cap)
        except Exception as e:
            print(f"[payer_kinds:{ch}] error (non-fatal): {type(e).__name__}: {e}",
                  file=sys.stderr)
            try:
                store.db.rollback()
            except Exception:
                pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cap", type=int, default=CAP,
                    help="max un-checked payers per chain this run")
    ap.add_argument("--chain", choices=EVM_CHAINS, help="one chain (default: all)")
    ap.add_argument("--db", default=str(DB_PATH))
    args = ap.parse_args()
    store = open_store(Path(args.db))
    chains = (args.chain,) if args.chain else EVM_CHAINS
    run(store, args.cap, chains)
    store.close()


if __name__ == "__main__":
    main()
