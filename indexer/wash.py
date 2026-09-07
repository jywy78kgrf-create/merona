"""Wash / self-dealing filter — the "clean numbers" layer for the report.

Artemis demonstrated (verified, see docs/report/strategy_research.md) that
roughly half of observed x402 transactions are artificial, via three
patterns:
  1. SELF-DEALING  — same wallet as payer and seller. Already captured per
     seller in every snapshot (self_pay_tx).
  2. WASH LOOPS    — the seller funds a buyer wallet, which immediately pays
     the money back as a "settlement".
  3. SINGLE-PAYER CONCENTRATION — one-directional single-payer monoculture:
     a seller with no self-pay, no reciprocal pair and no detected funded
     loop, whose volume is nonetheless almost entirely ONE payer paying
     itself-adjacently through a single counterparty, not a market. Caught
     2026-08-09: one Base seller (BlockRun) was 38.8% of the *published
     clean* Base volume while 99.58% of its own volume came from a single
     payer — invisible to (1) and (2) because nothing loops back and no
     wallet pays itself. scores.py v4.2 already caps grades on top-payer TX
     share; this module adds the matching exclusion for clean VOLUME.

This module computes, nightly and best-effort:
  a. RECIPROCAL settlement pairs — (chain, A, B) where A pays B AND B pays A
     inside our own settlements table (a settlement-visible wash loop).
  b. FUNDED-PAYER lookback — for the TOP-N sellers by settlement count (who
     dominate the counts), fetch on-chain USDC Transfer logs SENT BY the
     seller over the coverage window and intersect recipients with that
     seller's payer set. funded_payer_ratio ~ how much of their "demand" the
     seller manufactured. SAMPLED coverage (top N sellers, EVM chains only) —
     the cap is logged, never hidden.
  c. CONCENTRATION scan — per seller (ALL scoped sellers, not sampled): top
     single-payer VOLUME share. Flags sellers whose top payer supplies
     >= CONC_SHARE of their volume, above minimum tx/volume floors (so a
     brand-new or tiny seller with one early customer isn't flagged). A
     GENERIC pattern detector, not a curated address list.
  d. CLEAN METRICS — per chain: settlements/volume excluding flagged sellers
     (self_pay_ratio > SELF_THRESH, or funded_payer_ratio > FUNDED_THRESH, or
     reciprocal-pair participant, or cycle-flagged, or batch-flagged), MINUS
     a separate, named concentration-excluded bucket ((c) above, sellers not
     already counted in the first bucket). These are the publishable clean
     numbers.

Classification is PER SELLER (Artemis-style), thresholds documented below and
stored with every row. Observe-only; writes only wash_signals/clean_metrics.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from evm_chains import CHAINS  # noqa: E402

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
# Coverage/threshold knobs (env-overridable, all recorded in output rows).
TOP_SELLERS = int(os.environ.get("WASH_TOP_SELLERS", "150"))
SELF_THRESH = float(os.environ.get("WASH_SELF_THRESH", "0.20"))
FUNDED_THRESH = float(os.environ.get("WASH_FUNDED_THRESH", "0.20"))
RPC_TIMEOUT = float(os.environ.get("WASH_RPC_TIMEOUT", "20"))
# v5 (H7): the funded-payer lookback walks this many hops of USDC transfers
# out from the seller (1 = direct seller→payer only, the v3 blind spot: one
# intermediary defeated it). Fan-out and a per-chain wall budget bound the
# RPC cost; the hops actually achieved are recorded per seller.
FUNDING_HOPS = int(os.environ.get("WASH_FUNDING_HOPS", "2"))
FUNDING_FANOUT = int(os.environ.get("WASH_FUNDING_FANOUT", "25"))
FUNDING_HOP_BUDGET_S = float(os.environ.get("WASH_FUNDING_HOP_BUDGET_S", "240"))
# Statement timeout for the wash/clean pass (ms). 600000 (10 min) fit a
# same-day run but not a multi-day catch-up: on 2026-08-12 a 3-day catch-up's
# Polygon clean-metrics aggregate (indexer/wash.py's per-chain clean loop)
# blew past 10 min and got canceled mid-query, which (pre-rollback-fix)
# cascaded into solana clean + every score pass failing InFailedSqlTransaction.
# Same shape as daily_snapshot.py's heavy off-peak passes (statement_timeout
# lifted to '0'/unbounded there), but explicitly bounded here rather than
# unbounded — an unbounded clean-metrics query is exactly the kind of thing
# that can run past systemd's TimeoutStartSec and take the whole service down
# with it (see deploy/run.sh's timeout wrapper around anchor.sh/attest.sh for
# the same reasoning). 30 min comfortably covers a multi-day catch-up while
# still guaranteeing the pass eventually gives up and moves on.
WASH_STATEMENT_TIMEOUT_MS = int(os.environ.get("WASH_STATEMENT_TIMEOUT_MS", "1800000"))
# Single-payer concentration thresholds (pattern 3 above). All three must
# hold before a seller is flagged: a high top-payer share ALONE would catch
# every honest seller's first week (one customer = 100% share); the tx/volume
# floors exist so a seller only gets judged once it has enough history for
# "one payer" to mean something.
CONC_SHARE = float(os.environ.get("X402_WASH_CONC_SHARE", "0.95"))
CONC_MIN_TX = int(os.environ.get("X402_WASH_CONC_MIN_TX", "200"))
CONC_MIN_VOL = float(os.environ.get("X402_WASH_CONC_MIN_VOL", "500.0"))   # USD
WASH_CHAINS = ("base", "polygon")   # EVM lookback; Solana funding graph = v2
_REGISTRY = Path(__file__).resolve().parent.parent / "data" / "indexer" / "relayer_registry.json"
# merona's own payTo wallet(s): excluded from clean metrics as sellers exactly
# like relayer addresses (attest/README.md policy #3). merona never generates
# self-directed commerce, so these should never appear as sellers at all —
# the exclusion guarantees that even a stray inbound settlement (someone
# paying our x402 trust endpoint) can't put our own receipts inside the
# clean numbers we publish. The address is public (it's the published payment
# address); comma-separated env override for rotation.
OWN_PAYTO = [a.strip().lower() for a in os.environ.get(
    "X402_OWN_PAYTO",
    "0x31ee6253e34df1ab3a45e00ffa9f5dc2be1040b6").split(",") if a.strip()]


def _excluded_sellers(rel: list[str]) -> list[str]:
    """Sellers structurally outside "merchant" scope: registry relayers (a
    facilitator's own address receiving is fee/self-relay, not a sale) plus
    merona's own payTo (our receipts are not evidence of the market)."""
    return rel + [a for a in OWN_PAYTO if a not in rel]


def _scoped_relayers(chain: str) -> list[str]:
    """The registry relayer set — the ONLY correct scope for clean metrics.
    Clean was computed over `facilitator IS NOT NULL`, which is far broader:
    it includes enriched-but-unregistered submitters, i.e. the payout-rail
    mirage (on Base a single such address moved $47M). That inflated the scoped
    base ~140x and made 'clean volume' meaningless as an x402 figure. Scoped =
    facilitator in registry, matching store.scoped_stats and the dashboard."""
    try:
        r = json.loads(_REGISTRY.read_text())
        return [a.lower() for a in r.get("relayers_by_chain", {}).get(chain, [])]
    except Exception:
        return []


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _batch_flags(chain: str) -> tuple[set, str | None]:
    """Curated sellers to EXCLUDE FROM CLEAN METRICS, read from
    data/indexer/wash_flags_<chain>.csv — but only rows whose header-named
    `clean_exclude` column is "1". The marker keeps two very different flag
    populations apart inside one file format:
      - curated evidence rows (e.g. the 2026-07-31 Polygon payment ring)
        carry clean_exclude=1 and subtract from the published clean series;
      - bulk HISTORICAL batch flags (analytics/wash_history.py wrote 7,842
        Base sellers on the box) have no such column and stay what they
        always were — a grade penalty in scores.py, never a silent
        restatement of the current clean number.
    scores.py reads the same files first-column-only, so both populations
    cap grades. Returns (sellers, sha12); the sha lands in the clean-metrics
    coverage note so the exclusion is re-derivable from the published file."""
    p = _REGISTRY.parent / f"wash_flags_{chain}.csv"
    if not p.exists():
        return set(), None
    body = p.read_bytes()
    lines = body.decode().splitlines()
    if not lines:
        return set(), None
    header = [h.strip().lower() for h in lines[0].split(",")]
    try:
        ci = header.index("clean_exclude")
    except ValueError:
        return set(), None   # no marker column -> grades-only file
    sellers = set()
    for ln in lines[1:]:
        if not ln.strip():
            continue
        cols = ln.split(",")
        if len(cols) > ci and cols[ci].strip() == "1":
            sellers.add(cols[0].strip())
    return sellers, hashlib.sha256(body).hexdigest()[:12]


def _pad_addr(a: str) -> str:
    return "0x" + a.lower().replace("0x", "").rjust(64, "0")


def _unpad(topic: str) -> str:
    return "0x" + topic[-40:]


def fetch_sent_recipients(session, rpc: str, usdc: str, seller: str,
                          lo: int, hi: int, depth: int = 0) -> set | None:
    """Recipients of USDC Transfers SENT BY `seller` in [lo,hi]. Splits the
    range on RPC errors (result-too-large); None = gave up (recorded, not
    silently treated as empty)."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs",
            "params": [{"address": usdc, "fromBlock": hex(lo), "toBlock": hex(hi),
                        "topics": [TRANSFER_TOPIC, _pad_addr(seller)]}]}
    try:
        r = session.post(rpc, json=body, timeout=RPC_TIMEOUT).json()
    except Exception:
        r = {"error": {"message": "transport"}}
    if "result" in r:
        return {_unpad(lg["topics"][2]) for lg in r["result"]
                if len(lg.get("topics", [])) >= 3}
    if depth >= 6 or hi - lo < 2000:
        return None
    mid = (lo + hi) // 2
    left = fetch_sent_recipients(session, rpc, usdc, seller, lo, mid, depth + 1)
    right = fetch_sent_recipients(session, rpc, usdc, seller, mid + 1, hi, depth + 1)
    if left is None or right is None:
        return None
    return left | right


def fetch_funding_ancestry(session, rpc: str, usdc: str, seller: str,
                           lo: int, hi: int, payers: set, hops: int,
                           fanout: int, deadline: float,
                           skip: set | None = None) -> tuple[set | None, int]:
    """Wallets reachable from `seller` by up to `hops` USDC transfers
    (seller → X → Y …), for the funded-payer intersection. Hop 1 is the v3
    direct set; deeper hops expand at most `fanout` intermediaries each (never
    a wallet in `payers` — a payer is already a hit — nor one in `skip`,
    e.g. relayers) and stop at `deadline`. Returns (reached | None, hops_done):
    None = hop 1 itself failed (recorded as lookback_ok=False upstream);
    hops_done < hops = budget/fan-out truncated the walk, honestly recorded."""
    first = fetch_sent_recipients(session, rpc, usdc, seller, lo, hi)
    if first is None:
        return None, 0
    reached = set(first)
    frontier = {w for w in first if w not in payers and w not in (skip or ())}
    done = 1
    for h in range(2, max(1, hops) + 1):
        if not frontier or time.time() >= deadline:
            break
        nxt: set = set()
        for w in sorted(frontier)[:fanout]:
            if time.time() >= deadline:
                break
            r = fetch_sent_recipients(session, rpc, usdc, w, lo, hi)
            if r:
                nxt |= r
        if not nxt:
            break
        done = h
        frontier = {w for w in nxt if w not in reached and w not in payers
                    and w not in (skip or ())}
        reached |= nxt
    return reached, done


def _witnessed_floor(store, chain: str) -> int:
    """WITNESSED-regime lower bound for nightly analysis. After a historical
    backfill, the nightly wash/clean pipeline analyzes only what the indexer
    observes live (>= witnessed_start_<chain>); the reconstructed history gets
    its own one-time batch pass for the report. Without this, the self-join /
    per-seller scans against 148M+ historical rows starved the DB and blew the
    service timeout (observed 2026-07-11)."""
    try:
        return int(store.get_meta(f"witnessed_start_{chain}") or 0)
    except Exception:
        return 0


# Hard client-side deadline for the reciprocal scan, seconds. This is the
# belt for the server timeout's suspenders: 2026-08-27 proved (by elimination
# — the role default cancels at 2min, a committed SET at 30min, and the client
# heard NEITHER for 2.5h) that Supabase's pooler can kill the backend while
# holding the client's socket open, a state no server-side timeout and no TCP
# keepalive can surface. The deadline runs the scan on its own DISPOSABLE
# connection in a worker thread; on expiry the main thread cancels/closes that
# connection and moves on — the run's primary connection is never touched, so
# nothing can be poisoned and nothing can wait forever.
RECIP_DEADLINE_SEC = int(os.environ.get("X402_RECIP_DEADLINE_SEC", "1200"))


def _reciprocal_sql(floors: dict) -> str:
    """The reciprocal-pair SQL. Distinct-pairs rewrite (2026-08-27): the old
    row-level self-join probed the (chain,seller) index once per settlement
    row (~30M probes) — hours, and the query that froze three nights running.
    Collapsing to DISTINCT (chain,seller,payer) pairs first (~one bounded
    index scan), then self-joining the small pairs set, computes the IDENTICAL
    result — reciprocality is about pair EXISTENCE, row multiplicity never
    mattered — in minutes."""
    case = " ".join(f"WHEN '{ch}' THEN {fl}" for ch, fl in floors.items() if fl)
    bound = (f" AND block_number >= CASE chain {case} ELSE 0 END") if case else ""
    return (
        "WITH pairs AS (SELECT DISTINCT chain, seller, payer FROM settlements "
        f"WHERE seller <> payer{bound}) "
        "SELECT p1.chain, p1.seller, p1.payer FROM pairs p1 "
        "JOIN pairs p2 ON p2.chain = p1.chain AND p2.seller = p1.payer "
        "AND p2.payer = p1.seller")


def _reciprocal_sellers(store) -> dict:
    """{(chain, wallet)} participating in A<->B reciprocal settlement pairs
    within the witnessed regime. Postgres: runs under a hard client deadline
    on a disposable connection (see RECIP_DEADLINE_SEC). SQLite (tests/dev):
    direct call — small data, no pooler, no zombie class."""
    floors = {ch: _witnessed_floor(store, ch) for ch in WASH_CHAINS}
    sql = _reciprocal_sql(floors)
    if store.PH == "%s":
        rows = _run_with_deadline(store, sql, RECIP_DEADLINE_SEC)
    else:
        rows = store.db.execute(sql).fetchall()
    out: dict = {}
    for ch, seller, payer in rows:
        out.setdefault(ch, set()).update((seller, payer))
    return out


def _run_with_deadline(store, sql: str, deadline_sec: int):
    """Execute `sql` on a fresh, dedicated Postgres connection in a worker
    thread; enforce a wall-clock deadline from the MAIN thread. On expiry:
    cancel the query (best-effort), close the disposable connection, and
    raise TimeoutError — which _reciprocal_sellers' caller already handles as
    'scan unavailable, continue'. The run's primary connection never
    participates, so a zombie socket here costs one skipped scan, never a
    frozen night. The abandoned worker thread is a daemon on a doomed
    connection: it dies with the close/cancel, and even in the worst case it
    can never block the run again."""
    import threading
    conn = store._connect()
    result: list = []
    err: list = []

    def _work():
        try:
            cur = conn.cursor()
            cur.execute(f"SET statement_timeout='{WASH_STATEMENT_TIMEOUT_MS}'")
            conn.commit()
            cur.execute(sql)
            result.append(cur.fetchall())
        except Exception as e:   # pragma: no cover - transport-dependent
            err.append(e)

    t = threading.Thread(target=_work, daemon=True,
                         name="wash-reciprocal-deadline")
    t.start()
    t.join(deadline_sec)
    if t.is_alive():
        try:
            conn.cancel()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass
        raise TimeoutError(
            f"reciprocal scan exceeded {deadline_sec}s client deadline "
            f"(disposable connection cancelled+closed; run unaffected)")
    try:
        conn.close()
    except Exception:
        pass
    if err:
        raise err[0]
    return result[0] if result else []


def _concentration_scan(store, date: str) -> dict:
    """Per-seller TOP-PAYER VOLUME share, over the SAME scope as the clean
    loop (registry-relayer facilitator, witnessed floor, merchants only).
    Catches one-directional single-payer monoculture — a seller with zero
    self-pay, no reciprocal pair, and no funded-loop hit, but whose volume is
    almost entirely one payer — which (a)/(b)/cycles are structurally blind
    to: nothing loops back and no wallet pays itself, so there is no pair or
    cycle edge to find (BlockRun on Base, caught 2026-08-09: 38.8% of
    published clean volume, 99.58% from one payer).

    ONE SQL statement per chain, not a per-seller Python loop: a per-seller
    totals subquery joined to a per-(seller,payer) max-volume subquery, group
    by seller. Same shape as the reciprocal self-join, scales the same way,
    and runs under the same lifted 10-min statement timeout (run_wash sets it
    before calling this).

    Returns {chain: {ALL concentration-matched sellers}} — every match gets a
    wash_signals evidence row here, but the clean loop decides what actually
    subtracts (matches not already in the wash bucket) and words the coverage
    note from ITS counts, so note and exclusion can never drift apart."""
    out: dict = {ch: set() for ch in WASH_CHAINS}
    for ch in WASH_CHAINS:
        rel = _scoped_relayers(ch)
        if not rel:
            continue
        rph = ",".join(["?"] * len(rel))
        wb = _witnessed_floor(store, ch)
        exs = _excluded_sellers(rel)
        xph = ",".join(["?"] * len(exs))
        scope = (f"chain=? AND facilitator IN ({rph}) AND block_number >= ? "
                 f"AND seller NOT IN ({xph})")
        sargs = (ch, *rel, wb, *exs)
        rows = store.db.execute(store.q(
            f"SELECT s.seller, s.tx_count, s.volume, mp.max_payer_vol FROM "
            f"(SELECT seller, COUNT(*) tx_count, COALESCE(SUM(amount),0) volume "
            f" FROM settlements WHERE {scope} GROUP BY seller) s "
            f"JOIN (SELECT seller, MAX(payer_vol) max_payer_vol FROM "
            f" (SELECT seller, payer, SUM(amount) payer_vol FROM settlements "
            f"  WHERE {scope} AND payer <> seller GROUP BY seller, payer) pp "
            f" GROUP BY seller) mp ON mp.seller = s.seller "
            f"WHERE s.tx_count >= ? AND s.volume >= ? "
            f"AND mp.max_payer_vol >= ? * s.volume"),
            (*sargs, *sargs, CONC_MIN_TX, CONC_MIN_VOL * 1e6, CONC_SHARE)
        ).fetchall()
        for seller, cnt, vol, max_pv in rows:
            # normalize BEFORE any arithmetic: on Postgres SUM(amount) comes
            # back as Decimal, and Decimal / float raises TypeError — SQLite
            # tests can't catch that, so the norm here is load-bearing
            vol = store._norm_vol(vol)
            max_pv = store._norm_vol(max_pv)
            pshare = (max_pv / vol) if vol else 0.0
            out[ch].add(seller)
            # v5 (M7): concentration is a CAP signal, not conduct. It must
            # not set `flagged` (scores read that as a live wash flag → F /
            # DECLINE, and anyone can make a small seller "concentrated" by
            # pushing volume at it), and it must not overwrite the funded-
            # lookback row that shares this PK: merge onto whatever the
            # lookback already recorded, and persist the share itself.
            prev = store.db.execute(store.q(
                "SELECT unique_payers, self_pay_ratio, funded_payers, "
                "funded_payer_ratio, lookback_ok, reciprocal, flagged, "
                "thresholds FROM wash_signals WHERE measured_date=? AND "
                "chain=? AND seller=?"), (date, ch, seller)).fetchone()
            prev_thr: dict = {}
            if prev and prev[7]:
                try:
                    prev_thr = json.loads(prev[7]) or {}
                except Exception:
                    prev_thr = {}
            store.record_wash_signal(date, ch, seller, {
                "tx_count": int(cnt),
                "unique_payers": prev[0] if prev else None,
                "self_pay_ratio": prev[1] if prev else None,
                "funded_payers": prev[2] if prev else None,
                "funded_payer_ratio": prev[3] if prev else None,
                "lookback_ok": prev[4] if prev else None,
                "reciprocal": bool(prev[5]) if prev else False,
                "flagged": bool(prev[6]) if prev else False,
                "thresholds": {**prev_thr,
                               "concentration": True,
                               "top_payer_vol_share": round(pshare, 4),
                               "volume_usd": round(vol / 1e6, 2),
                               "conc_share": CONC_SHARE,
                               "conc_min_tx": CONC_MIN_TX,
                               "conc_min_vol_usd": CONC_MIN_VOL}}, _utcnow())
    store.db.commit()
    return out


FACILITATOR_BOARD_KEY = "facilitator_leaderboard"


def _facilitator_name_map() -> dict:
    """(chain, addr) -> facilitator display name, from the registry's
    `facilitators` block. EVM addresses lowercased, Solana kept case-sensitive
    — matching store_facilitator_totals' addr_to_fid convention."""
    out: dict = {}
    try:
        reg = json.loads(_REGISTRY.read_text())
    except Exception:
        return out
    for name, chains in (reg.get("facilitators") or {}).items():
        if not isinstance(chains, dict):
            continue
        for ch, lst in chains.items():
            if not isinstance(lst, list):
                continue
            for e in lst:
                a = e.get("address") if isinstance(e, dict) else e
                if not a:
                    continue
                out[(ch, a if ch == "solana" else a.lower())] = name
    return out


WASH_EXCLUSIONS_KEY = "wash_exclusions"


def excluded_union(flagged, concentration, conc_ok):
    """The set of sellers run_wash removed from clean, per chain: the wash
    bucket UNION the single-payer concentration bucket. (Self-pay is handled
    in-query, not by seller-set, so it isn't listed here.) This union is what
    a per-facilitator clean scan must exclude to reconcile with clean_metrics."""
    out = {}
    for ch in WASH_CHAINS:
        s = set(flagged.get(ch, set()))
        if conc_ok:
            s |= set(concentration.get(ch, set()))
        out[ch] = s
    return out


def store_wash_exclusions(store, date, flagged, concentration, conc_ok):
    """Persist the EXACT seller-exclusion sets run_wash used for `date`, so the
    (heavier) per-facilitator leaderboard scan can run AFTER the nightly —
    off its critical path — yet still reconcile exactly with clean_metrics.
    Cheap: it serializes seller lists, runs no scan. Called from run_wash."""
    payload = {
        "date": date,
        "conc_ok": conc_ok,
        "by_chain": {ch: sorted(s) for ch, s in
                     excluded_union(flagged, concentration, conc_ok).items()},
    }
    store.set_meta(WASH_EXCLUSIONS_KEY, payload)
    return payload


def build_facilitator_board(store, date, excluded):
    """Per-facilitator CLEAN (wash-adjusted) volume for the EVM witnessed
    regime, using the pre-computed `excluded` seller sets (see excluded_union /
    store_wash_exclusions) rather than re-running the wash heuristics. Same
    scope + same exclusions as the per-chain clean_metrics, with `facilitator`
    added to the GROUP BY, so summing per-facilitator clean over a chain
    reconciles exactly with that chain's clean_metrics row — a decomposition of
    the same clean number, never a different method.

    `excluded`: {chain: set(sellers)} — the wash∪concentration union. Self-pay
    is excluded in-query (payer=seller, for sellers not already in `excluded`).
    One scoped scan per chain; meant to run POST-nightly (serving/
    precompute_facilitator_board.py). Best-effort: a chain that errors is
    skipped, never poisoning the rest. Returns the meta payload.
    """
    name_map = _facilitator_name_map()
    board: dict = {}   # name -> {chain: {clean_settlements, clean_volume_usd, scoped_*}}
    covered = []
    for ch in WASH_CHAINS:
        try:
            wb = _witnessed_floor(store, ch)
            rel = _scoped_relayers(ch)
            if not rel:
                continue
            rph = ",".join(["?"] * len(rel))
            exs = _excluded_sellers(rel)
            xph = ",".join(["?"] * len(exs))
            scope = (f"chain=? AND facilitator IN ({rph}) AND block_number >= ? "
                     f"AND seller NOT IN ({xph})")
            sargs = (ch, *rel, wb, *exs)
            excl = sorted(excluded.get(ch) or set())

            def _cnt_sum(cond, cargs):
                if cond is None:
                    return ["0", "0"], []
                return ([f"COUNT(*) FILTER (WHERE {cond})",
                         f"COALESCE(SUM(amount) FILTER (WHERE {cond}),0)"],
                        [*cargs, *cargs])
            # wash+concentration union (a single seller-set) + self-pay for
            # sellers not already in that set — matches clean_metrics exactly.
            ex_sel, ex_args = _cnt_sum(
                f"seller IN ({','.join(['?'] * len(excl))})" if excl else None, excl)
            sp_sel, sp_args = _cnt_sum(
                "payer=seller"
                + (f" AND seller NOT IN ({','.join(['?'] * len(excl))})"
                   if excl else ""), excl)
            rows = store.db.execute(store.q(
                "SELECT facilitator, COUNT(*), COALESCE(SUM(amount),0), "
                + ", ".join([*ex_sel, *sp_sel])
                + f" FROM settlements WHERE {scope} GROUP BY facilitator"),
                (*ex_args, *sp_args, *sargs)).fetchall()
            for r in rows:
                fac = r[0]
                total, vol = int(r[1]), int(r[2])
                ex_n, ex_v, sp_n, sp_v = (int(x) for x in r[3:7])
                clean_n = total - ex_n - sp_n
                clean_v = vol - ex_v - sp_v
                key = fac if ch == "solana" else (fac or "").lower()
                name = name_map.get((ch, key)) or "unnamed registry relayer"
                slot = board.setdefault(name, {}).setdefault(ch, {
                    "clean_settlements": 0, "clean_volume_usd": 0.0,
                    "scoped_settlements": 0, "scoped_volume_usd": 0.0})
                slot["clean_settlements"] += clean_n
                slot["clean_volume_usd"] = round(
                    slot["clean_volume_usd"] + clean_v / 1e6, 2)
                slot["scoped_settlements"] += total
                slot["scoped_volume_usd"] = round(
                    slot["scoped_volume_usd"] + vol / 1e6, 2)
            covered.append(ch)
        except Exception as e:
            print(f"[wash] facilitator board {ch} failed: {e}", file=sys.stderr)
            try:
                store.db.rollback()
            except Exception:
                pass
    return {
        "date": date,
        "method_version": 1,
        "chains": covered,
        "regime": ("EVM witnessed; x402-scoped (facilitator in registry); "
                   "wash-adjusted (flagged sellers + single-payer concentration "
                   "+ self-pay excluded) — a decomposition of clean_metrics by "
                   "facilitator, same scope and exclusions"),
        "by_facilitator": board,
    }


def run_wash(store, date: str) -> None:
    """Compute wash signals for the top sellers + clean per-chain metrics."""
    session = requests.Session()
    session.headers["User-Agent"] = "x402-index-wash/1.0 (+read-only analysis)"

    # Lift the statement timeout HERE, not in the caller: the reciprocal
    # self-join outgrew the default as the witnessed set grew, and a timeout
    # used to abort the whole pass (silently, pre-rollback-fix). No-op on
    # SQLite, which has no SET.
    try:
        store.db.execute(
            f"SET statement_timeout='{WASH_STATEMENT_TIMEOUT_MS}'")   # 30 min
        # COMMIT the SET immediately: under psycopg (autocommit=False) it
        # joins the open transaction, and Postgres reverts a non-LOCAL SET
        # when that transaction rolls back — so without this commit, the
        # FIRST section-failure rollback below silently dropped the 30-min
        # lift and every later heavy scan ran under the role's short default
        # timeout, cancelling the rest of the pass piecemeal (2026-08-27
        # review finding). Committed, the SET survives any later rollback.
        store.db.commit()
    except Exception:
        try:
            store.db.rollback()
        except Exception:
            pass

    recip_ok = True
    try:
        reciprocal = _reciprocal_sellers(store)
        n_recip = sum(len(v) for v in reciprocal.values())
        print(f"[wash] reciprocal-pair participants: {n_recip} wallets")
    except Exception as e:
        reciprocal = {}
        recip_ok = False   # recorded per signal row: reciprocal=False here
        # means "scan unavailable", NOT "scanned clean" (2026-08-01 lesson)
        print(f"[wash] reciprocal scan failed (continuing): {e}", file=sys.stderr)
        # Postgres: a failed statement aborts the transaction; without a
        # rollback every later query dies with InFailedSqlTransaction
        # (observed 2026-08-01 when the scan hit the statement timeout).
        # If even rollback fails the MAIN connection is dead (pooler zombie)
        # — swap it for a fresh one so the rest of the pass still runs.
        try:
            store.db.rollback()
        except Exception:
            try:
                store.reconnect()
            except Exception:
                pass

    flagged: dict = {ch: set() for ch in WASH_CHAINS}   # chain -> flagged sellers
    # batch/manual flags (e.g. the 2026-07-31 Polygon payment ring): loaded
    # up front so clean metrics exclude them even when the sellers fall
    # outside the nightly top-N funding lookback
    batch_sha: dict = {}
    for ch in WASH_CHAINS:
        bf, sha = _batch_flags(ch)
        if bf:
            flagged[ch] |= bf
            batch_sha[ch] = sha
            print(f"[wash] {ch}: {len(bf)} batch-flagged sellers "
                  f"(wash_flags_{ch}.csv sha {sha})")

    # WASH V3 — cycle detection (SCC + net-flow balance). Depth-unbounded:
    # this is the check the 2026-07-31 Polygon ring defeated at depth ≤ 2.
    # Flagged wallets subtract from clean metrics exactly like batch flags.
    # Kill switch X402_WASH_CYCLES=0; isolated so a failure never blocks
    # the rest of the pass.
    #
    # Runs on Solana too — the detector is chain-agnostic (opaque wallet
    # strings, so base58 addresses just work) and Solana's own clean path is
    # still depth-2 (self-pay + reciprocal + funded-loop, the exact set the
    # ring defeated). Solana cycle flags are recorded here UNGATED so scores.py
    # caps a Solana ring hub even when the Solana clean number is switched off
    # (scores' cycle-flag join is chain-agnostic); the Solana clean SUBTRACTION
    # still happens only in the gated compute_clean_solana, which reads this
    # recorded set. Solana flags go in their own bucket, not `flagged` (which
    # is keyed to the EVM WASH_CHAINS clean loop below).
    cycle_note: dict = {}
    solana_cycle_flagged: set = set()
    if os.environ.get("X402_WASH_CYCLES", "1") == "1":
        import wash_cycles
        for ch in (*WASH_CHAINS, "solana"):
            try:
                # Solana relayers are base58 (case-sensitive) — the EVM helper
                # lowercases, which would match zero settlements. Use the
                # case-preserving Solana helper for that chain.
                if ch == "solana":
                    import wash_solana
                    rel = wash_solana.solana_relayers()
                else:
                    rel = _scoped_relayers(ch)
                if not rel:
                    continue
                res = wash_cycles.detect(store, ch, rel, _witnessed_floor(store, ch))
                wash_cycles.record(store, date, res, _utcnow())
                if ch in flagged:
                    flagged[ch] |= res["flagged"]
                else:
                    solana_cycle_flagged |= res["flagged"]
                warn_only = len(res["balanced"]) - len(res["flagged"])
                cycle_note[ch] = (f"; cycle v3 (k={res['params']['k']}, "
                                  f"bal<{res['params']['balance_thresh']}): "
                                  f"{len(res['flagged'])} flagged")
                print(f"[wash] {ch} cycles: {res['n_sccs']} SCCs, "
                      f"{len(res['cycle_wallets'])} on-cycle wallets, "
                      f"{len(res['flagged'])} flagged (SCC+balance), "
                      f"{warn_only} balance-warn-only"
                      + (f"; NOTES: {'; '.join(res['notes'])}"
                         if res["notes"] else ""))
            except Exception as e:
                print(f"[wash] {ch} cycle detection failed (isolated): "
                      f"{type(e).__name__}: {e}", file=sys.stderr)
                try:
                    store.db.rollback()
                except Exception:
                    pass
    # Chains whose flagging pass FAILED mid-way. Such a chain must be skipped
    # by clean metrics + the exclusions store below: computing "clean" with a
    # partially-built flag set would publish an overstated number, which is
    # worse than the honest carry-forward a missing row triggers. (2026-08-27
    # review: this loop used to be unwrapped — one DB error here aborted the
    # whole pass, losing BOTH chains' clean rows and the exclusions meta.)
    flagging_failed: set = set()
    for ch in WASH_CHAINS:
      try:
        cfg = CHAINS.get(ch)
        if not cfg:
            continue
        rel = _scoped_relayers(ch)
        if not rel:
            print(f"[wash] {ch}: no registry relayers — flagging skipped",
                  file=sys.stderr)
            continue
        rph = ",".join(["?"] * len(rel))
        rpc = os.environ.get(cfg.rpc_env) or cfg.default_rpc
        wb = _witnessed_floor(store, ch)
        # SCOPED, and MERCHANTS ONLY: examine wash within the x402 economy, not
        # within the rails, and exclude sellers that are themselves registered
        # relayer addresses. A facilitator's own address is not a merchant; when
        # it receives, that's fee/self-relay, not agent-to-merchant commerce
        # (mrdn's address self-washed $142k and was 98.6% of the Base wash band).
        # merona's own payTo is excluded on the same footing (_excluded_sellers).
        exs = _excluded_sellers(rel)
        xph = ",".join(["?"] * len(exs))
        scope = (f"chain=? AND facilitator IN ({rph}) AND block_number >= ? "
                 f"AND seller NOT IN ({xph})")
        sargs = (ch, *rel, wb, *exs)
        rng = store.db.execute(store.q(
            f"SELECT MIN(block_number), MAX(block_number) FROM settlements "
            f"WHERE {scope}"), sargs).fetchone()
        if not rng or rng[0] is None:
            continue
        lo, hi = int(rng[0]), int(rng[1])
        tops = store.db.execute(store.q(
            f"SELECT seller, COUNT(*) c, SUM(CASE WHEN payer=seller THEN 1 ELSE 0 END) "
            f"FROM settlements WHERE {scope} GROUP BY seller "
            f"ORDER BY c DESC LIMIT ?"), (*sargs, TOP_SELLERS)).fetchall()
        covered = sum(t[1] for t in tops)
        total = store.db.execute(store.q(
            f"SELECT COUNT(*) FROM settlements WHERE {scope}"),
            sargs).fetchone()[0]
        print(f"[wash] {ch}: lookback on top {len(tops)} scoped sellers "
              f"({covered:,}/{total:,} scoped settlements = "
              f"{covered/max(1,total):.0%} coverage)")
        hop_deadline = time.time() + FUNDING_HOP_BUDGET_S
        rel_set = set(rel)
        for seller, cnt, self_pay in tops:
            payers = {p for (p,) in store.db.execute(store.q(
                "SELECT DISTINCT payer FROM settlements WHERE chain=? AND seller=? "
                "AND block_number >= ?"), (ch, seller, wb)).fetchall()}
            recips, hops_done = fetch_funding_ancestry(
                session, rpc, cfg.usdc, seller, lo, hi, payers,
                FUNDING_HOPS, FUNDING_FANOUT, hop_deadline, skip=rel_set)
            funded = (payers & recips) if recips is not None else None
            funded_ratio = (len(funded) / len(payers)) if (funded is not None and payers) else None
            self_ratio = (self_pay or 0) / cnt if cnt else 0
            is_recip = seller in reciprocal.get(ch, set())
            is_flagged = (self_ratio > SELF_THRESH
                          or (funded_ratio is not None and funded_ratio > FUNDED_THRESH)
                          or is_recip
                          or seller in flagged[ch])   # batch/cycle flags
            if is_flagged:
                flagged[ch].add(seller)
            store.record_wash_signal(date, ch, seller, {
                "tx_count": cnt, "unique_payers": len(payers),
                "self_pay_ratio": round(self_ratio, 4),
                "funded_payers": len(funded) if funded is not None else None,
                "funded_payer_ratio": round(funded_ratio, 4) if funded_ratio is not None else None,
                "lookback_ok": recips is not None,
                "reciprocal": is_recip, "flagged": is_flagged,
                "thresholds": {"self": SELF_THRESH, "funded": FUNDED_THRESH,
                               "top_n": TOP_SELLERS,
                               "funding_hops": hops_done,
                               "recip_scan_ok": recip_ok}}, _utcnow())
            time.sleep(0.15)
        store.db.commit()
      except Exception as e:
        flagging_failed.add(ch)
        print(f"[wash] {ch} flagging pass FAILED (isolated; clean metrics "
              f"for {ch} will carry forward): {type(e).__name__}: {e}",
              file=sys.stderr)
        try:
            store.db.rollback()
        except Exception:
            pass

    # WASH pattern 3 — single-payer concentration (see module docstring).
    # ALL scoped sellers, not sampled to TOP_SELLERS: unlike the funded-payer
    # lookback this is pure SQL over our own settlements table, no RPC, so
    # there is no coverage cap to apply.
    conc_ok = True
    try:
        concentration = _concentration_scan(store, date)
        n_conc = sum(len(v) for v in concentration.values())
        print(f"[wash] single-payer concentration: {n_conc} seller(s) flagged")
    except Exception as e:
        concentration = {}
        conc_ok = False   # recorded in the clean coverage_note: "scan
        # unavailable", NOT "scanned clean" (same 2026-08-01 lesson as
        # recip_ok — an exception here must not silently imply a clean pass)
        print(f"[wash] concentration scan failed (continuing): "
              f"{type(e).__name__}: {e}", file=sys.stderr)
        try:
            store.db.rollback()
        except Exception:
            pass

    # clean metrics: exclude flagged sellers' settlements + ALL self-pay rows.
    # WITNESSED regime only — the nightly clean series measures what we watch
    # live; historical clean numbers come from the one-time report batch pass.
    for ch in WASH_CHAINS:
        try:
            if ch in flagging_failed:
                # a partial flag set would OVERSTATE clean — no row tonight;
                # the dashboard carries the last real row forward honestly
                print(f"[wash] {ch}: clean metrics skipped — flagging failed "
                      f"this run (carry-forward)", file=sys.stderr)
                continue
            wb = _witnessed_floor(store, ch)
            rel = _scoped_relayers(ch)
            if not rel:
                print(f"[wash] {ch}: no registry relayers — clean metrics "
                      f"skipped (not scopable)", file=sys.stderr)
                continue
            rph = ",".join(["?"] * len(rel))
            # merchants only — a relayer address receiving is not a merchant
            # sale, and merona's own payTo never counts toward its own numbers
            exs = _excluded_sellers(rel)
            xph = ",".join(["?"] * len(exs))
            scope = (f"chain=? AND facilitator IN ({rph}) AND block_number >= ? "
                     f"AND seller NOT IN ({xph})")
            sargs = (ch, *rel, wb, *exs)
            excl = list(flagged[ch])
            # CONCENTRATION — a separate, named exclusion class (pattern 3).
            # Only sellers NOT already in the wash bucket count here, or a
            # seller flagged by both cycles/self-pay/etc AND concentration
            # would have its settlements subtracted twice.
            conc_only = [s for s in concentration.get(ch, set()) if s not in flagged[ch]] \
                if conc_ok else []
            # self-pay must skip BOTH exclusion buckets, or a self-pay row
            # belonging to an already-excluded seller (wash OR concentration)
            # gets subtracted a second time — that seller's rows are already
            # fully removed by the wash/concentration figures.
            already = excl + conc_only

            # ONE scan, four figures. These used to be four sequential
            # aggregates over the same scope; on 2026-08-15 polygon's pass
            # (7.7M scoped rows x 4 scans) ran past the 30-min statement
            # timeout and the chain lost its clean row for the night, while
            # base's squeaked through in ~4 min. FILTER folds every
            # exclusion class into the ONE scope scan, so adding exclusion
            # classes no longer multiplies the runtime. (FILTER is standard
            # SQL, supported by Postgres and SQLite >= 3.30.)
            def _cnt_sum(cond, cargs):
                if cond is None:
                    return ["0", "0"], []
                return ([f"COUNT(*) FILTER (WHERE {cond})",
                         f"COALESCE(SUM(amount) FILTER (WHERE {cond}),0)"],
                        [*cargs, *cargs])
            ex_sel, ex_args = _cnt_sum(
                f"seller IN ({','.join(['?'] * len(excl))})" if excl else None,
                excl)
            cx_sel, cx_args = _cnt_sum(
                f"seller IN ({','.join(['?'] * len(conc_only))})"
                if conc_only else None, conc_only)
            sp_sel, sp_args = _cnt_sum(
                "payer=seller"
                + (f" AND seller NOT IN ({','.join(['?'] * len(already))})"
                   if already else ""), already)
            (total, vol, ex_n, ex_v, cx_n, cx_v, sp_n, sp_v) = store.db.execute(
                store.q("SELECT " + ", ".join(
                    ["COUNT(*)", "COALESCE(SUM(amount),0)",
                     *ex_sel, *cx_sel, *sp_sel])
                    + f" FROM settlements WHERE {scope}"),
                (*ex_args, *cx_args, *sp_args, *sargs)).fetchone()
            clean_n = int(total) - int(ex_n) - int(cx_n) - int(sp_n)
            clean_v = int(vol) - int(ex_v) - int(cx_v) - int(sp_v)
            # The concentration decomposition is persisted in coverage_note
            # (with the actual amounts) + per-seller wash_signals rows —
            # clean_metrics has a fixed column set and no migration machinery,
            # so new columns would mean a hand-run prod ALTER; the note IS the
            # audit channel this table already uses for exactly this.
            if conc_ok:
                conc_frag = (f"; single-payer concentration excluded "
                             f"(top-payer vol share >= {CONC_SHARE:.0%}, "
                             f"min {CONC_MIN_TX} tx, min ${CONC_MIN_VOL:g}): "
                             f"{len(conc_only)} sellers, {int(cx_n):,} "
                             f"settlements, ${int(cx_v)/1e6:,.2f}")
            else:
                conc_frag = ("; single-payer concentration scan unavailable "
                             "(see stderr)")
            store.record_clean_metrics(date, ch, {
                "scoped_settlements": int(total),
                "scoped_volume_usd": round(int(vol) / 1e6, 2),
                "flagged_sellers": len(excl),
                "excluded_settlements": int(ex_n) + int(cx_n) + int(sp_n),
                "clean_settlements": clean_n,
                "clean_volume_usd": round(clean_v / 1e6, 2),
                "coverage_note": f"x402-scoped (facilitator in registry, "
                                 f"{len(rel)} relayers), witnessed regime "
                                 f"(block >= {wb}); funding lookback covers top "
                                 f"{TOP_SELLERS} scoped sellers by count; "
                                 f"self-pay excluded globally; own payTo "
                                 f"excluded as seller (self-dealing guard)"
                                 + (f"; batch flags sha {batch_sha[ch]}"
                                    if ch in batch_sha else "")
                                 + cycle_note.get(ch, "")
                                 + conc_frag},
                _utcnow())
            print(f"[wash] {ch} clean: {clean_n:,} settlements / "
                  f"${clean_v/1e6:,.2f} (excluded {int(ex_n)+int(cx_n)+int(sp_n):,} "
                  f"from {len(excl)} wash-flagged + {len(conc_only)} "
                  f"concentration-flagged sellers + self-pay)")
        except Exception as e:
            print(f"[wash] clean metrics {ch} failed: {e}", file=sys.stderr)
            # Postgres: a failed statement (e.g. a statement-timeout cancel on
            # a 3-day catch-up) aborts the whole transaction; every later
            # query on this connection then dies with InFailedSqlTransaction
            # until a rollback. WASH_CHAINS is base+polygon in one loop, and
            # this is the section that runs right before scores.py joins the
            # same connection — without this, one chain's timeout took out
            # the other chain's clean metrics AND every score pass downstream
            # (observed 2026-08-12: polygon clean-metrics timeout here left
            # solana clean + endpoint/seller/payer scores all failing
            # InFailedSqlTransaction). Isolated per chain, so each iteration
            # must clear the poison before the next chain (or Solana below)
            # runs on the same store.
            try:
                store.db.rollback()
            except Exception:
                pass

    # Persist the exact exclusion sets for the facilitator leaderboard. This is
    # CHEAP (serializes seller lists, no scan) — it keeps the leaderboard off
    # the nightly's critical path: the heavier per-facilitator scan runs
    # AFTER the nightly (serving/precompute_facilitator_board.py) against these
    # exact sets, so it still reconciles with clean_metrics without lengthening
    # the nightly. Guarded so it can never affect the clean_metrics above.
    try:
        if flagging_failed:
            # a chain with a partial flag set must not feed the leaderboard —
            # the board would overstate its clean figure. Keep the last GOOD
            # exclusions meta in place (the board's freshness gate handles
            # staleness); storing partial sets would look complete.
            print(f"[wash] exclusions store SKIPPED — flagging failed for "
                  f"{sorted(flagging_failed)}; leaderboard keeps last good "
                  f"sets", file=sys.stderr)
        else:
            store_wash_exclusions(store, date, flagged, concentration, conc_ok)
            print("[wash] wash exclusion sets stored (facilitator leaderboard "
                  "feeds off these post-nightly)")
    except Exception as e:
        print(f"[wash] wash exclusions store failed: {e}", file=sys.stderr)
        try:
            store.db.rollback()
        except Exception:
            pass

    # SOLANA clean (v2) — GATED. Solana has no eth_getLogs equivalent, so its
    # funded-loop signal comes from an off-rail funding graph built by a separate
    # low-priority monthly job (deploy/solana_funding.sh); we only READ that file
    # here, never RPC in the nightly. Off unless X402_SOLANA_CLEAN=1, so shipping
    # this code cannot by itself publish a Solana clean number — the flag is the
    # switch, flipped only after the dry-run verifies.
    if os.environ.get("X402_SOLANA_CLEAN") == "1":
        try:
            import wash_solana
            gpath = os.environ.get(
                "X402_SOLANA_FUNDING",
                str(Path(__file__).resolve().parent.parent
                    / "analytics" / "out_scoped" / "funding_solana.csv.gz"))
            if os.path.exists(gpath):
                graph = wash_solana.load_funding_graph(gpath)
                # cycle flags (recorded ungated above) subtract from the
                # gated Solana clean number, same as they do on base/polygon
                wash_solana.compute_clean_solana(
                    store, date, graph, write=True,
                    extra_flagged=solana_cycle_flagged,
                    cycle_note=cycle_note.get("solana", ""))
            else:
                print(f"[wash] solana clean enabled but no funding graph at "
                      f"{gpath} — skipped", file=sys.stderr)
        except Exception as e:
            print(f"[wash] solana clean failed (isolated): {e}", file=sys.stderr)
            # Same poisoning risk as the base/polygon clean-metrics except
            # above: this is the LAST thing wash.run_wash does, and
            # scores.run_scores joins the same connection right after it
            # returns — an unrolled-back failure here silently carried
            # straight into endpoint/seller/payer scores (2026-08-12).
            try:
                store.db.rollback()
            except Exception:
                pass
