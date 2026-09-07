"""Daily snapshot runner — the moat-builder. Starts the history clock.

Each run, idempotently:
  1. Indexes new Base blocks to the (reorg-safe) tip.
  2. HALTS LOUDLY if there is any gap below the frontier — a longitudinal
     dataset with silent holes is worthless, so a hole is a hard error, not a
     warning that scrolls past.
  3. Writes an immutable, date-stamped per-seller aggregate snapshot to
     data/indexer/snapshots/<UTC-date>/ — never overwriting. These snapshots
     are the time series; the SQLite DB is the queryable substrate.

Run it from cron/systemd daily (or more often). Fully resumable; if a run is
missed, the next run's index step simply covers the wider range.
"""

from __future__ import annotations

import csv
import json
import os
import signal
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from chain import ChainClient, RpcError  # noqa: E402
from index_base import CHAIN, DB_PATH, run  # noqa: E402
import index_base  # noqa: E402
import index_permit2  # noqa: E402
import coverage_canary  # noqa: E402
from index_base import finalized_end  # noqa: E402
from evm_chains import (ARBITRUM, AVALANCHE, BASE, OPTIMISM,  # noqa: E402
                        POLYGON, start_meta_key)
from index_permit2 import permit2_label  # noqa: E402
from storage import Store, open_store  # noqa: E402

# Structured mechanisms live in this dataset (for the snapshot fingerprint).
MECHANISMS = ("eip3009_usdc", "spl_facilitator", "permit2_erc20")

# First night whose clean_metrics rows are computed by the current (wash-v3)
# methodology. Rows before this mix eras: charting them beside corrected rows
# renders the 2026-07-31 Polygon restatement as a market crash.
CLEAN_SERIES_SINCE = os.environ.get("CLEAN_SERIES_SINCE", "2026-08-01")

# Additive EVM chains indexed after Base+Solana each run, best-effort. Base is
# the primary series; these never block its snapshot. Arbitrum uses the
# receipt-based fetch (use_receipts=True) so its ~345k blocks/day + high USDC
# volume stays cheap. (Sei is configured in evm_chains.py but NOT indexed yet —
# no x402 volume on its native USDC so far.)
ADDITIVE_EVM_CHAINS = (POLYGON, AVALANCHE, OPTIMISM, ARBITRUM)

# EVM chains on which we also index the Permit2 (non-USDC ERC-20) path via the
# canonical x402ExactPermit2Proxy. Best-effort, tiny volume today. Tracked under
# a separate '<chain>_permit2' coverage label so it never collides with the
# chain's EIP-3009 (USDC) index.
PERMIT2_CHAINS = (BASE, POLYGON, AVALANCHE, OPTIMISM, ARBITRUM)

ROOT = Path(__file__).resolve().parent.parent
SNAP_DIR = ROOT / "data" / "indexer" / "snapshots"
REGISTRY = ROOT / "data" / "indexer" / "relayer_registry.json"
PUBLIC_BASE_RPC = "https://mainnet.base.org"


def utc_date() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def snapshot_date() -> str:
    """The UTC date to stamp tonight's snapshot dir with.

    Defaults to today (utc_date()). X402_SNAPSHOT_DATE overrides it — the
    recovery valve for the one case where a hung/late run slips past 00:00 UTC
    and would otherwise write TOMORROW's snapshot, leaving a one-row hole where
    today's should be (the 2026-08-26 hang's failure mode). Set it to the
    intended UTC date (YYYY-MM-DD) and the run writes that dir instead, so a
    late-but-faithful snapshot lands in the right slot. The date is validated
    STRICTLY — a typo must never silently mis-date immutable history — and can
    never POST-DATE: a future date is refused. (Writing over a date that already
    has a snapshot_meta.json is separately impossible: write_seller_snapshot
    refuses to overwrite, and main() skips an already-captured date.)
    """
    override = os.environ.get("X402_SNAPSHOT_DATE", "").strip()
    if not override:
        return utc_date()
    try:
        d = datetime.strptime(override, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise SystemExit(
            f"X402_SNAPSHOT_DATE={override!r} is not a valid YYYY-MM-DD date; "
            f"refusing to stamp a snapshot with it.")
    # Require the CANONICAL zero-padded form — strptime accepts '2026-8-26', but
    # that would create a dir that doesn't match the '2026-08-26' the rest of the
    # series uses, silently forking the timeline.
    if d.strftime("%Y-%m-%d") != override:
        raise SystemExit(
            f"X402_SNAPSHOT_DATE={override!r} must be canonical zero-padded "
            f"YYYY-MM-DD (e.g. {d.strftime('%Y-%m-%d')}); refusing.")
    today = datetime.now(timezone.utc).date()
    if d.date() > today:
        raise SystemExit(
            f"X402_SNAPSHOT_DATE={override} is in the future (today is {today} "
            f"UTC); refusing to post-date immutable history.")
    print(f"[snapshot] date OVERRIDE via X402_SNAPSHOT_DATE: writing {override} "
          f"(UTC today is {today}) — recovery valve for a run that slipped the "
          f"date boundary.", file=sys.stderr)
    return override


class TimeBudgetExceeded(Exception):
    """A chain's index step ran past its wall-clock ceiling (see time_budget)."""


# Per-chain wall-clock budget for the best-effort index steps (Solana, the
# additive EVM chains, Permit2), via SIGALRM. DISABLED BY DEFAULT (0 = no-op),
# deliberately: the 2026-08-26 postmortem showed BOTH "RPC hangs" were actually
# dead Postgres sockets (fixed at the transport layer — see PostgresStore's
# keepalives), and the budget's one real firing that night did active damage:
# SIGALRM landed mid-psycopg-write during the Solana step, left the connection
# out of sync, and every later query died with "another command is already in
# progress" — the whole run failed at 19:19 UTC. A signal that can interrupt a
# DB driver mid-protocol is not a safe default. Kept as an OPT-IN escape hatch
# for a genuinely wedged RPC walk (set the env var), until replaced by the
# right design: cooperative deadline checks at subrange/relayer boundaries,
# where nothing is mid-write. If a budget does trip, the except-handlers below
# now roll the DB connection back so a poisoned transaction can't cascade.
CHAIN_BUDGET_SEC = int(os.environ.get("X402_CHAIN_BUDGET_SEC", "0"))
# Base's own opt-in ceiling: aborts LOUDLY (exit 1) rather than being skipped —
# committed ranges are durable, the next run resumes from the frontier.
BASE_BUDGET_SEC = int(os.environ.get("X402_BASE_BUDGET_SEC", "0"))


@contextmanager
def time_budget(seconds: float, label: str):
    """Wall-clock ceiling for a block of RPC-walking work, via SIGALRM.

    Unix main-thread only (the nightly is exactly that). A non-positive budget,
    or a platform/thread without SIGALRM, runs the block unbounded (no-op) — the
    behavior before this guard existed. Always restores the previous handler and
    disarms the timer on exit, even if the block raises.
    """
    if seconds <= 0 or not hasattr(signal, "SIGALRM"):
        yield
        return

    def _fire(signum, frame):
        raise TimeBudgetExceeded(f"{label}: exceeded {seconds:g}s wall-clock budget")

    try:
        prev = signal.signal(signal.SIGALRM, _fire)
    except ValueError:
        # signal only works on the main thread; off it, run unbounded.
        yield
        return
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prev)


def last_snapshot_chain_heads(snap_dir: Path = SNAP_DIR) -> dict:
    """Per-chain max indexed block from the most recent COMMITTED snapshot.

    The dated snapshots are the durable git record, so they anchor recovery: if
    the working DB is ever wiped (a fresh box, an evicted actions/cache), we can
    resume from the last snapshot head instead of leaving a silent gap between
    the old data and a fresh head-bootstrap. Returns {chain: max_block}.
    """
    metas = sorted(snap_dir.glob("*/snapshot_meta.json")) if snap_dir.exists() else []
    if not metas:
        return {}
    try:
        m = json.loads(metas[-1].read_text())
    except Exception:
        return {}
    return {k: v["max_block"] for k, v in m.items()
            if isinstance(v, dict) and isinstance(v.get("max_block"), int)}


def _skip_polygon_tonight() -> bool:
    wd = os.environ.get("X402_POLYGON_WEEKDAY")
    if wd is None or wd == "":
        return False
    try:
        keep = int(wd) % 7
    except ValueError:
        return False
    today = datetime.now(timezone.utc).weekday()
    if today != keep:
        print(f"[snapshot:polygon] weekly schedule (X402_POLYGON_WEEKDAY={keep}): "
              f"skipped tonight (weekday {today}); rows carry forward",
              file=sys.stderr)
        return True
    return False


def bootstrap_start_block(store, chain, end: int, snapshot_heads: dict) -> int:
    """Start block for `chain`'s EIP-3009 index.

    If already bootstrapped, the stored start_block. On a FRESH bootstrap:
    RECOVER by anchoring to the last committed snapshot's head for this chain
    (durable, no silent gap) when one exists; otherwise seed ~24h back from tip.
    """
    sk = start_meta_key(chain)
    stored = store.get_meta(sk)
    if stored is not None:
        return int(stored)
    anchor = snapshot_heads.get(chain.name)
    if anchor:
        boot = min(int(anchor) + 1, end)
        print(f"[snapshot:{chain.name}] RECOVERY: fresh DB but committed "
              f"snapshots exist — resuming from block {boot} (last snapshot "
              f"head {anchor}); no gap.", file=sys.stderr)
        # M10: a recovery restarts LIFETIME aggregates from `boot` — every
        # cumulative figure after this is smaller than the pre-wipe series
        # and must never be read as a decline. Recorded in meta and surfaced
        # in every later snapshot's coverage_start (build_coverage_start).
        store.set_meta(f"recovery_{chain.name}", json.dumps({
            "resumed_from_block": boot, "last_snapshot_head": int(anchor),
            "at": datetime.now(timezone.utc).isoformat(),
            "note": "fresh DB resumed from the last snapshot head; "
                    "cumulative aggregates restart here"}))
    else:
        boot = end - chain.bootstrap_lookback_blocks
        print(f"[snapshot:{chain.name}] first run: seeding "
              f"~{chain.bootstrap_lookback_blocks} blocks from {boot}")
    store.set_meta(sk, str(boot))
    store.set_meta(f"usdc_{chain.name}", chain.usdc)
    store.set_meta(f"created_at_{chain.name}",
                   datetime.now(timezone.utc).isoformat())
    return boot


def build_coverage_start(store: Store) -> dict:
    """Per-chain coverage-start stamp: the block/slot + date each chain ENTERED
    the dataset. Distinguishes 'chain not yet covered' (0 in an early snapshot)
    from 'no activity'. Solana is explicit (P0.1); EVM chains carry created_at +
    their bootstrap start_block."""
    cs: dict = {}
    sslot = store.get_meta("solana_coverage_start_slot")
    if sslot is not None:
        cs["solana"] = {
            "start_slot": int(sslot),
            "start_date": store.get_meta("solana_coverage_start_date"),
            "note": "forward-bootstrap at deploy; Solana slots before start_slot "
                    "are NOT indexed (a 0 in earlier snapshots = not-yet-covered)",
        }
    for ch in (BASE, POLYGON, AVALANCHE, OPTIMISM, ARBITRUM):
        sb = store.get_meta(start_meta_key(ch))
        ca = store.get_meta(f"created_at_{ch.name}")
        if sb is not None or ca is not None:
            cs[ch.name] = {"start_block": int(sb) if sb is not None else None,
                           "created_at": ca}
            rec = store.get_meta(f"recovery_{ch.name}")
            if rec:
                try:
                    cs[ch.name]["recovery"] = json.loads(rec)
                except Exception:
                    cs[ch.name]["recovery"] = {"raw": str(rec)[:200]}
    return cs


def build_coverage_fingerprint(store: Store, finalized_heights: dict,
                               canary: dict) -> dict:
    """Structured coverage fingerprint per snapshot: which chains/mechanisms/
    registry version were live, the finalized read heights, and the day's
    attribution ratios. Lets a future reader tell an ECOSYSTEM change from a
    COVERAGE change."""
    # Defense in depth: this function is the last DB reader before the snapshot
    # meta is written, so it's the crash point if ANY upstream step left the
    # transaction aborted. Clear any poison before our own reads so a stray
    # failure elsewhere can never take the whole snapshot down here.
    try:
        store.db.rollback()
    except Exception:
        pass
    try:
        n_relayers = len(json.load(open(REGISTRY)).get("solana_relayers", [])) \
            if REGISTRY.exists() else None
    except Exception:
        n_relayers = None
    ratios = {c: v.get("eip3009", {}).get("ratio")
              for c, v in (canary or {}).items()}
    return {
        "fingerprint_version": 1,
        "chains": ["base", "polygon", "avalanche", "optimism", "arbitrum", "solana"],
        "mechanisms": list(MECHANISMS),
        "read_height_policy": "finalized",  # snapshots source from finalized, not tip
        "relayer_registry_commit": store.get_meta("relayer_registry_commit"),
        "solana_relayer_count": n_relayers,
        "finalized_heights": finalized_heights or {},
        "eip3009_coverage_ratio": ratios,
    }


def _witnessed_filter(store: Store) -> str:
    """SQL fragment restricting per-chain rows to the WITNESSED regime (at or
    above meta witnessed_start_<chain>, set when a historical backfill loads).
    Chains without a boundary are unrestricted. Empty string when no chain has
    a backfill. Values are ints from our own meta — safe to inline."""
    parts = []
    for ch in ("base", "polygon", "avalanche", "optimism", "arbitrum", "solana"):
        v = store.get_meta(f"witnessed_start_{ch}")
        if v is not None:
            parts.append(f"WHEN '{ch}' THEN {int(v)}")
    if not parts:
        return ""
    return (" AND block_number >= CASE chain " + " ".join(parts) +
            " ELSE 0 END")


def _scoped_filter(store: Store) -> str:
    """SQL fragment restricting settlements to registry-relayer facilitators,
    per chain (EVM lowercased, Solana case-preserved — same as the wash
    helpers). Empty string when no registry can be read, in which case the
    snapshot meta says so (aggregates_scope) rather than silently widening."""
    try:
        by_chain = json.load(open(REGISTRY)).get("relayers_by_chain", {})
    except Exception:
        by_chain = {}
    parts = []
    for ch, rel in sorted(by_chain.items()):
        if not rel:
            continue
        addrs = list(rel) if ch == "solana" else [a.lower() for a in rel]
        lit = ",".join("'" + a.replace("'", "") + "'" for a in addrs)
        parts.append(f"(chain='{ch}' AND facilitator IN ({lit}))")
    return (" AND (" + " OR ".join(parts) + ") ") if parts else ""


def write_seller_snapshot(store: Store, snapshot_date: str, head: int,
                          finalized_heights: dict | None = None,
                          canary: dict | None = None) -> Path:
    out_dir = SNAP_DIR / snapshot_date
    out_dir.mkdir(parents=True, exist_ok=True)
    sellers_csv = out_dir / "seller_aggregates.csv"
    payers_csv_final = out_dir / "payer_aggregates.csv"
    meta_path = out_dir / "snapshot_meta.json"
    # snapshot_meta.json is the COMPLETION MARKER: it is written last, after
    # every file promoted cleanly. Its presence — not the CSVs' — is what
    # "this snapshot exists" means. (2026-08-22: ENOSPC killed the seller CSV
    # at exactly 512KiB, the run carried on, and a 3.5%-of-a-snapshot stump
    # was published as #47 because the old guard checked the CSV.)
    if meta_path.exists():
        raise FileExistsError(
            f"snapshot for {snapshot_date} already exists — refusing to "
            f"overwrite immutable history: {meta_path}")
    # CSVs present WITHOUT meta are debris from a failed attempt — clear them
    # so this attempt starts clean instead of appending confusion.
    for stale in (sellers_csv, payers_csv_final,
                  *out_dir.glob("*.part")):
        if stale.exists():
            stale.unlink()
    # group per (chain, seller) so a wallet active on both chains stays split.
    # The Permit2 (non-USDC) labels are EXCLUDED here: they span many tokens with
    # different decimals, so a single `volume` base-unit sum would be meaningless.
    # They're reported per-token in snapshot_meta (see permit2_summary).
    #
    # WITNESSED REGIME ONLY: chains with a historical backfill carry a
    # meta witnessed_start_<chain> boundary (set by backfill_load.py). The
    # snapshot aggregates only rows AT/ABOVE it — snapshots attest what this
    # indexer observed live, and stay git-committable in size; the
    # reconstructed history lives in the DB (externally verifiable, never
    # re-snapshotted). The public anchors only ever attest this regime.
    # THE snapshot aggregation below is a full GROUP BY over settlements with
    # COUNT(DISTINCT payer); its cost grows with the table and just jumped as
    # recovered Solana rows landed. It MUST run under the bounded publish
    # timeout, not the role default (~2min): the 2026-08-28 run reached here on
    # a connection the Solana step's _db_recover had reconnected (resetting the
    # earlier publish SET back to the default), and the aggregate was cancelled
    # mid-snapshot (QueryCanceled). Set our own timeout, committed so a later
    # rollback can't revert it — same guard the publish/wash passes use.
    # Bounded, never unbounded: an unbounded query here risks systemd's
    # TimeoutStartSec wall killing the whole run (the 2026-08-13 lesson).
    if store.PH == "%s":
        try:
            store.db.execute(
                f"SET statement_timeout='{PUBLISH_STATEMENT_TIMEOUT_MS}'")
            store.db.commit()
        except Exception:
            store.db.rollback()
    wf = _witnessed_filter(store)
    # ONE UNIVERSE (red-team H5, scores v5): the seller/payer aggregates —
    # and so every trust score — cover only settlements whose facilitator is
    # a registry relayer for that chain, the same scope every wash detector
    # runs on. Before this, anyone could submit their own EIP-3009 transfers
    # (gas only) and be scored on rows no detector ever screened. Chains
    # with no registry are not scorable and are not in the file.
    sf = _scoped_filter(store)
    scope_note = ("facilitator in relayer registry, per chain" if sf
                  else "UNSCOPED — no registry available")

    def _seller_rows(scope_sql: str):
        return store.db.execute(
            r"SELECT chain, seller, COUNT(*) tx_count, COUNT(DISTINCT payer) unique_payers, "
            rf"{store.volume_agg()} volume, MIN(block_timestamp) first_ts, "
            r"MAX(block_timestamp) last_ts, "
            r"SUM(CASE WHEN payer=seller THEN 1 ELSE 0 END) self_pay_tx "
            r"FROM settlements WHERE chain NOT LIKE '%\_permit2' ESCAPE '\' "
            + wf + scope_sql +
            # Deterministic tiebreak (chain, seller) so equal-volume rows always
            # sort identically -> the anchored seller_aggregates.csv is byte-for-byte
            # reproducible by anyone re-deriving it (audit LB-9 / snapshot integrity).
            r" GROUP BY chain, seller ORDER BY volume DESC, chain, seller").fetchall()

    # THE SNAPSHOT IS NEVER LOST TO THE SCOPED AGGREGATE (2026-09-02): the
    # v5 facilitator filter is new SQL against a 37M-row table. If it is
    # cancelled by the bounded statement timeout, or fails for any reason,
    # fall back to the pre-v5 unscoped aggregate for tonight and say so in
    # snapshot_meta (aggregates_scope) — a snapshot with an honest scope
    # note beats a missing day. Scores that night read the note's meaning
    # from the docs; the next clean night is scoped again.
    try:
        rows = _seller_rows(sf)
    except Exception as e:
        print(f"[snapshot] SCOPED seller aggregate failed "
              f"({type(e).__name__}: {str(e)[:120]}) — falling back to the "
              f"unscoped aggregate for this snapshot", file=sys.stderr)
        try:
            store.db.rollback()
        except Exception:
            pass
        if store.PH == "%s":
            try:
                store.db.execute(
                    f"SET statement_timeout='{PUBLISH_STATEMENT_TIMEOUT_MS}'")
                store.db.commit()
            except Exception:
                store.db.rollback()
        sf = ""
        scope_note = (f"UNSCOPED — scoped aggregate failed tonight "
                      f"({type(e).__name__}); pre-v5 universe")
        rows = _seller_rows(sf)
    # top single-payer settlement count per seller (v4.2 concentration input):
    # same filters, per-payer counts rolled up to a max. A seller whose volume
    # is one counterparty must not wear an A on breadth it doesn't have.
    top_rows = store.db.execute(
        r"SELECT chain, seller, MAX(c) FROM (SELECT chain, seller, payer, "
        r"COUNT(*) c FROM settlements WHERE chain NOT LIKE '%\_permit2' "
        r"ESCAPE '\' " + wf + sf +
        r" GROUP BY chain, seller, payer) t GROUP BY chain, seller").fetchall()
    top_by = {(r[0], r[1]): int(r[2] or 0) for r in top_rows}
    # Normalize the volume column (SQLite total()->REAL, Postgres SUM->Decimal) to
    # a clean integer so snapshots stay byte-identical across backends.
    rows = [(*r[:4], store._norm_vol(r[4]), *r[5:],
             top_by.get((r[0], r[1]), 0)) for r in rows]
    # Write-to-.part + fsync + verify + promote: a short write (full disk,
    # killed process) must never leave a truncated file under the real name.
    sellers_part = sellers_csv.with_name(sellers_csv.name + ".part")
    with open(sellers_part, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["chain", "seller", "tx_count", "unique_payers",
                    "volume_base_units", "first_ts", "last_ts", "self_pay_tx",
                    "top_payer_tx"])
        w.writerows(rows)
        f.flush()
        os.fsync(f.fileno())
    _verify_csv_rows(sellers_part, expected_rows=len(rows))

    # PAYER side of the same ledger. Sellers are scored on how many distinct
    # payers they attract; payers are scored on how many distinct sellers they
    # pay — and `unique_sellers` is the column that makes a farm wallet
    # separable from a power user, since both have a high tx_count. Written
    # into the snapshot (not derived later) so payer scores are re-derivable
    # from the anchored file, exactly like seller scores.
    payers_csv = payers_csv_final.with_name(payers_csv_final.name + ".part")
    prows = store.db.execute(
        r"SELECT chain, payer, COUNT(*) tx_count, COUNT(DISTINCT seller) "
        rf"unique_sellers, {store.volume_agg()} volume, "
        r"MIN(block_timestamp) first_ts, MAX(block_timestamp) last_ts, "
        r"SUM(CASE WHEN payer=seller THEN 1 ELSE 0 END) self_pay_tx "
        r"FROM settlements WHERE chain NOT LIKE '%\_permit2' ESCAPE '\' "
        + wf + sf +
        r" GROUP BY chain, payer ORDER BY volume DESC, chain, payer").fetchall()
    prows = [(*r[:4], store._norm_vol(r[4]), *r[5:]) for r in prows]
    with open(payers_csv, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["chain", "payer", "tx_count", "unique_sellers",
                    "volume_base_units", "first_ts", "last_ts", "self_pay_tx"])
        w.writerows(prows)
        f.flush()
        os.fsync(f.fileno())
    _verify_csv_rows(payers_csv, expected_rows=len(prows))
    meta = {
        "snapshot_date": snapshot_date,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "head_block_base": head,
        "definition": ("settlement = USDC gasless/authorized transfer — EVM "
                       "chains (Base, Polygon, Avalanche, Optimism, Arbitrum) via "
                       "EIP-3009, Solana via SPL transfer from a facilitator "
                       "relayer. Superset of facilitator-scoped x402."),
        # scores v5: the aggregates files are facilitator-SCOPED (registry
        # relayers only), one universe with the wash detectors.
        "aggregates_scope": scope_note,
        "base": store.stats("base"),
        "polygon": store.stats("polygon"),
        "avalanche": store.stats("avalanche"),
        "optimism": store.stats("optimism"),
        "arbitrum": store.stats("arbitrum"),
        "solana": store.stats("solana"),
        # non-USDC ERC-20 x402 via Permit2 — per-chain, per-token (no cross-token
        # volume sum; tokens have different decimals).
        "permit2_non_usdc": permit2_summary(store),
        # x402-SCOPED (relayer in facilitator registry) vs the EIP-3009 superset.
        # The scoped block is the true x402 metric; superset conflates non-x402
        # gasless USDC. Complete as relayer_enriched_fraction -> 1.0.
        "x402_scoped_vs_superset": build_x402_scoped(store),
        # P0.1 — per-chain coverage-start (block/slot + date each chain entered).
        "coverage_start": build_coverage_start(store),
        # P0.4 — structured coverage fingerprint (chains/mechanisms/registry/
        # finalized heights/ratios) so ecosystem change != coverage change.
        "coverage_fingerprint": build_coverage_fingerprint(
            store, finalized_heights, canary),
    }
    # Promote in dependency order; meta goes ABSOLUTELY LAST — it is the
    # completion marker every consumer (the site's snapshot count, the
    # already-captured guard, the anchor step) keys on.
    os.replace(sellers_part, sellers_csv)
    os.replace(payers_csv, payers_csv_final)
    meta_part = meta_path.with_name(meta_path.name + ".part")
    with open(meta_part, "w") as f:
        f.write(json.dumps(meta, indent=2))
        f.flush()
        os.fsync(f.fileno())
    os.replace(meta_part, meta_path)
    return sellers_csv


def _verify_csv_rows(path: Path, expected_rows: int) -> None:
    """A written aggregate file must contain exactly header + expected rows
    and end in a newline. Anything else is a short/corrupt write — raise so
    the run FAILS here, loudly, instead of publishing a stump (2026-08-22)."""
    with open(path, "rb") as f:
        data_tail = b""
        n = 0
        for chunk in iter(lambda: f.read(1 << 20), b""):
            n += chunk.count(b"\n")
            data_tail = chunk[-1:]
    if n != expected_rows + 1 or data_tail != b"\n":
        raise IOError(
            f"snapshot export verification failed for {path}: "
            f"{n} lines written, {expected_rows + 1} expected"
            f"{'' if data_tail == chr(10).encode() else ' (no trailing newline — truncated write)'}")


def index_evm_best_effort(store: Store, chain, snapshot_heads: dict,
                          finalized_heights: dict | None = None) -> None:
    """Index one additive EVM chain to tip, best-effort.

    Never raises to the caller: a bad RPC or exhausted key on an additive chain
    must not block the primary Base snapshot. Keyed->public RPC fallback; the
    chain's own per-chain gap ledger keeps coverage honest (gaps WARN, not
    abort, since these rows are additive to the Base series). Fresh-DB bootstrap
    recovers from the last committed snapshot head (no silent gap).
    """
    try:
        keyed = os.environ.get(chain.rpc_env)
        client = ChainClient(keyed or chain.default_rpc)
        try:
            head = client.block_number()
        except RpcError:
            if not keyed:
                raise
            client = ChainClient(chain.default_rpc)
            head = client.block_number()
        end, src = finalized_end(client, chain, head)
        if finalized_heights is not None:
            finalized_heights[chain.name] = {"finalized_block": end, "source": src,
                                             "head": head, "lag_blocks": head - end}
        start = bootstrap_start_block(store, chain, end, snapshot_heads)
        frontier = store.covered_frontier(chain.name, start)
        try:
            index_base.run(client, store, max(start, frontier + 1), end, chain)
        except RpcError as e:
            if not keyed:
                raise
            print(f"[snapshot:{chain.name}] keyed RPC failing ({e}); falling "
                  f"back to public", file=sys.stderr)
            client = ChainClient(chain.default_rpc)
            frontier = store.covered_frontier(chain.name, start)
            index_base.run(client, store, max(start, frontier + 1), end, chain)
        cmax = store.stats(chain.name)["max_block"]
        if cmax:
            gaps = store.find_gaps(chain.name, start, cmax)
            if gaps:
                print(f"[snapshot:{chain.name}] WARNING {len(gaps)} gap(s) below "
                      f"{cmax}; first {gaps[0]} (non-fatal; retried next run)",
                      file=sys.stderr)
    except Exception as e:
        print(f"[snapshot] {chain.name} index step error (Base snapshot "
              f"unaffected): {e}", file=sys.stderr)
        _db_recover(store)


def _db_recover(store: Store) -> None:
    """Best-effort: put the DB connection back in a usable state after an
    exception that may have interrupted a statement mid-protocol (a SIGALRM
    budget trip, a keepalive-detected dead socket). A plain rollback clears an
    aborted transaction; if even that fails the connection is broken beyond
    salvage and the NEXT query will raise loudly rather than hang — which the
    per-section isolation handles. Never raises. (2026-08-26 19:19 UTC: a
    budget signal mid-write left psycopg with 'another command is already in
    progress' and every subsequent section died; this is that lesson.)

    Escalation: if even rollback fails, the connection itself is dead (a
    keepalive-detected peer loss, a pooler culling a long session) — swap in
    a fresh one via Store.reconnect() so one connection death costs one
    errored section, not every remaining section of the night. Uncommitted
    work is lost, which is safe here: every write path commits per batch and
    resumes from its ledger/cursor."""
    try:
        store.db.rollback()
        return
    except Exception:
        pass
    try:
        if store.reconnect():
            print("[snapshot] DB connection was dead — reconnected; resuming "
                  "from last committed state", file=sys.stderr)
    except Exception:
        pass


def index_permit2_best_effort(store: Store, chain) -> None:
    """Index one chain's Permit2 (non-USDC) settlements to tip, best-effort.
    Separate '<chain>_permit2' coverage label + start block; never blocks Base."""
    try:
        label = permit2_label(chain)
        sk = f"start_block_{label}"
        keyed = os.environ.get(chain.rpc_env)
        client = ChainClient(keyed or chain.default_rpc)
        try:
            head = client.block_number()
        except RpcError:
            if not keyed:
                raise
            client = ChainClient(chain.default_rpc)
            head = client.block_number()
        end, _src = finalized_end(client, chain, head)
        if store.get_meta(sk) is None:
            boot = end - chain.bootstrap_lookback_blocks
            store.set_meta(sk, str(boot))
            print(f"[permit2:{chain.name}] first run: seeding "
                  f"~{chain.bootstrap_lookback_blocks} blocks from {boot}")
        start = int(store.get_meta(sk))
        frontier = store.covered_frontier(label, start)
        try:
            index_permit2.run_permit2(client, store, max(start, frontier + 1), end, chain)
        except RpcError as e:
            if not keyed:
                raise
            print(f"[permit2:{chain.name}] keyed RPC failing ({e}); falling "
                  f"back to public", file=sys.stderr)
            client = ChainClient(chain.default_rpc)
            frontier = store.covered_frontier(label, start)
            index_permit2.run_permit2(client, store, max(start, frontier + 1), end, chain)
    except Exception as e:
        print(f"[snapshot] {chain.name} permit2 step error (Base snapshot "
              f"unaffected): {e}", file=sys.stderr)
        _db_recover(store)


def permit2_summary(store: Store) -> dict:
    """Per-chain, per-token Permit2 counts for snapshot_meta. Deliberately NOT a
    single 'volume' — these are many different tokens (different decimals), so a
    summed base-unit number would be meaningless. Count + distinct sellers only."""
    rows = store.db.execute(
        r"SELECT chain, token, COUNT(*), COUNT(DISTINCT seller) FROM settlements "
        r"WHERE chain LIKE '%\_permit2' ESCAPE '\' GROUP BY chain, token "
        r"ORDER BY 3 DESC").fetchall()
    out: dict = {}
    for chain, token, n, sellers in rows:
        base_chain = chain[:-len("_permit2")]
        entry = out.setdefault(base_chain, {"settlements": 0, "tokens": {}})
        entry["settlements"] += n
        entry["tokens"][token] = {"settlements": n, "sellers": sellers}
    return out


def _fmt_since(store: Store, key: str):
    """A chain's coverage-start date as an ISO string (or None). Kept as ISO so
    the front-end can format it; cheap meta read, no table scan."""
    return store.get_meta(key)


# Meta key under which the nightly run stashes the precomputed dashboard metrics.
DASHBOARD_METRICS_KEY = "dashboard_metrics"

# Statement timeout for the PUBLISH step (seller-index tiers + dashboard-metrics
# scoped/superset aggregates), ms. Mirrors wash.py's WASH_STATEMENT_TIMEOUT_MS:
# BOUNDED, never '0'/unbounded. On 2026-08-13, with wash+scores already fixed to
# complete, the run reached this publish step and one of its unbounded
# COUNT(DISTINCT ...) aggregates (a facilitator-scoped GROUP BY seller over the
# grown ~13.9M-row Base settlements) ran long enough that the whole nightly hit
# systemd's TimeoutStartSec wall and got SIGTERM'd mid-publish — losing the
# ENTIRE dashboard/seller-index blob for every chain, not just the slow one,
# even though wash and scores had already succeeded. An unbounded query can't
# even be caught by our own try/except (the OS kills the process out from under
# it); a BOUNDED one raises in time for the per-chain isolation below to catch
# it, roll back, and carry forward/mark that one chain while the rest of the
# blob still gets published. 20 min is generous for these aggregates and still
# guarantees the publish step gives up and moves on well inside the run's
# overall time budget.
PUBLISH_STATEMENT_TIMEOUT_MS = int(
    os.environ.get("PUBLISH_STATEMENT_TIMEOUT_MS", "1200000"))


def _median(vals):
    vals = sorted(v for v in vals if v is not None)
    return vals[len(vals) // 2] if vals else None


def _prior_dashboard_blob(store: Store) -> dict:
    """Best-effort read of the last-published dashboard_metrics blob (meta
    key DASHBOARD_METRICS_KEY). Used as the carry-forward source when
    tonight's per-chain/per-section publish queries fail (isolated, below):
    a stale-but-real prior number beats a fabricated zero or a silently
    missing chain. Never raises; returns {} if there is no prior blob, or it
    can't be parsed — callers then fall through to "unavailable" markers."""
    try:
        raw = store.get_meta(DASHBOARD_METRICS_KEY)
        if not raw:
            return {}
        blob = json.loads(raw) if isinstance(raw, str) else raw
        return blob if isinstance(blob, dict) else {}
    except Exception:
        return {}


def build_instr_metrics(store: Store) -> dict:
    """Dashboard-sized digest of the passive instrumentation tables (liveness,
    domains, facilitators, hourly pulse, canary) — each section isolated so one
    empty/missing table never blanks the rest. All queries hit tiny per-day
    tables, so this adds ~nothing to the precompute cost."""
    out: dict = {}

    # Bazaar directory size vs what we actually probed (stored by instrumentation)
    try:
        raw = store.get_meta("bazaar_last")
        if raw:
            out["bazaar"] = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        pass

    # Network watch (mainnets the Bazaar lists that we DON'T index) is
    # deliberately NOT in this payload: stats.json is public, and the watch is
    # an operator signal, not an audience one. It lives in the journal alerts,
    # the network_watch/-_ledger meta keys, and the committed WATCHLIST.md
    # (private repo). See instrumentation.py.

    # Endpoint liveness: latest day's probe results
    try:
        d = store.db.execute(
            "SELECT MAX(measured_date) FROM endpoint_liveness").fetchone()[0]
        if d:
            rows = store.db.execute(store.q(
                "SELECT http_status, latency_ms, valid_402, error "
                "FROM endpoint_liveness WHERE measured_date=?"), (d,)).fetchall()
            alive = [r for r in rows if r[0] is not None and not r[3]]
            out["liveness"] = {
                "date": d, "probed": len(rows), "alive": len(alive),
                "valid_402": sum(1 for r in rows if r[2]),
                "median_latency_ms": _median([r[1] for r in alive]),
            }
    except Exception:
        pass

    # Domain intel: latest day — how established are the seller domains?
    try:
        d = store.db.execute(
            "SELECT MAX(measured_date) FROM domain_intel").fetchone()[0]
        if d:
            rows = store.db.execute(store.q(
                "SELECT whois_created, cert_age_days, changed_since_last, error "
                "FROM domain_intel WHERE measured_date=?"), (d,)).fetchall()
            now = datetime.now(timezone.utc)
            ages = []
            for w, _, _, err in rows:
                if err or not w:
                    continue
                try:
                    created = datetime.fromisoformat(str(w).replace("Z", "+00:00"))
                    if created.tzinfo is None:
                        created = created.replace(tzinfo=timezone.utc)
                    ages.append((now - created).days)
                except Exception:
                    pass
            out["domains"] = {
                "date": d, "tracked": len(rows),
                "median_age_days": _median(ages),
                "young_30d": sum(1 for a in ages if a < 30),
                "dns_changed": sum(1 for r in rows if r[2]),
            }
    except Exception:
        pass

    # Facilitator health: latest day — distinct facilitators + top 3 per chain
    try:
        d = store.db.execute(
            "SELECT MAX(measured_date) FROM facilitator_health").fetchone()[0]
        if d:
            fac: dict = {}
            # NB: the placeholder-parameterized pattern (not a literal '%…' in
            # the SQL) matters — a literal % breaks psycopg's placeholder parser.
            skip = r"\_%"
            for ch in ("base", "polygon", "solana"):
                rows = store.db.execute(store.q(
                    "SELECT facilitator, settlement_count, volume_share "
                    "FROM facilitator_health WHERE measured_date=? AND chain=? "
                    "AND facilitator NOT LIKE ? ESCAPE '\\' "
                    "ORDER BY settlement_count DESC LIMIT 3"), (d, ch, skip)).fetchall()
                n = store.db.execute(store.q(
                    "SELECT COUNT(DISTINCT facilitator) FROM facilitator_health "
                    "WHERE measured_date=? AND chain=? "
                    "AND facilitator NOT LIKE ? ESCAPE '\\'"), (d, ch, skip)).fetchone()[0]
                fac[ch] = {"active": n, "top": [
                    {"addr": r[0], "count": r[1],
                     "share": round(r[2], 4) if r[2] is not None else None}
                    for r in rows]}
            out["facilitators"] = {"date": d, **fac}
    except Exception:
        pass

    # Hourly pulse: ROLLING last-24h window per chain. The collector writes the
    # last 2 UTC days of (date,hour) rows, and the nightly runs at ~02:17 — a
    # calendar-day window would show 2 real bars and 22 blanks every morning.
    # Instead, take the trailing 24 populated hours across the date boundary.
    try:
        rows = store.db.execute(
            "SELECT measured_date, hour, chain, settlement_count "
            "FROM hourly_settlements ORDER BY measured_date DESC LIMIT 400").fetchall()
        if rows:
            dates = sorted({r[0] for r in rows})[-2:]     # latest 2 days present
            grid: dict = {}                               # (date,hour) -> {chain: n}
            for d0, hour, ch, cnt in rows:
                if d0 in dates and 0 <= hour < 24:
                    grid.setdefault((d0, hour), {})[ch] = cnt
            keys = sorted(grid.keys())
            # end the window at the last populated hour; take the 24 slots up to it
            end_d, end_h = keys[-1]
            slots = []
            for i in range(23, -1, -1):
                h = end_h - i
                d0 = end_d
                if h < 0:
                    h += 24
                    d0 = dates[0] if len(dates) > 1 and end_d == dates[1] else None
                slots.append((d0, h))
            pulse = {ch: [grid.get(k, {}).get(ch, 0) if k[0] else 0 for k in slots]
                     for ch in ("base", "polygon", "solana")}
            out["pulse"] = {"date": f"24h to {end_d} {end_h:02d}:00 UTC", **pulse}
    except Exception:
        pass

    # Price book: distribution of asked prices across the latest census
    try:
        d = store.db.execute(
            "SELECT MAX(measured_date) FROM bazaar_census").fetchone()[0]
        if d:
            amts = sorted(a for (a,) in store.db.execute(store.q(
                "SELECT amount_usd FROM bazaar_census WHERE measured_date=? "
                "AND amount_usd IS NOT NULL"), (d,)).fetchall())
            # bazaar_census is now one row per accepts LEG, not per resource
            # (audit fix) — COUNT(*) would count a 2-leg resource twice and
            # inflate "listed" beyond the catalog's actual resource count.
            listed = store.db.execute(store.q(
                "SELECT COUNT(DISTINCT resource) FROM bazaar_census "
                "WHERE measured_date=?"), (d,)).fetchone()[0]
            if amts:
                pct = lambda p: amts[min(len(amts) - 1, int(len(amts) * p))]
                out["prices"] = {"date": d, "listed": listed, "priced": len(amts),
                                 "median_usd": round(pct(0.5), 6),
                                 "p10_usd": round(pct(0.10), 6),
                                 "p90_usd": round(pct(0.90), 6)}
    except Exception:
        pass

    # Unit economics: latest per-chain fee-vs-payment medians
    try:
        d = store.db.execute(
            "SELECT MAX(measured_date) FROM unit_economics").fetchone()[0]
        if d:
            ue = {}
            for ch, fee, pay, ratio in store.db.execute(store.q(
                    "SELECT chain, median_fee_usd, median_payment_usd, "
                    "fee_over_payment FROM unit_economics WHERE measured_date=? "
                    "AND median_fee_usd IS NOT NULL"), (d,)).fetchall():
                ue[ch] = {"fee_usd": round(fee, 6), "pay_usd": round(pay, 4) if pay else None,
                          "ratio": round(ratio, 5) if ratio else None}
            if ue:
                out["unit_econ"] = {"date": d, **ue}
    except Exception:
        pass

    # Scores digest: grade histograms for the latest scoring day
    try:
        d = store.db.execute(
            "SELECT MAX(measured_date) FROM endpoint_scores").fetchone()[0]
        if d:
            hist = dict(store.db.execute(store.q(
                "SELECT grade, COUNT(*) FROM endpoint_scores "
                "WHERE measured_date=? GROUP BY grade"), (d,)).fetchall())
            out["endpoint_grades"] = {"date": d, **{g: hist.get(g, 0)
                                                    for g in "ABCDF"},
                                      # provisional origins carry no letter
                                      "unrated": hist.get(None, 0)}
        d = store.db.execute(
            "SELECT MAX(measured_date) FROM seller_scores").fetchone()[0]
        if d:
            hist = dict(store.db.execute(store.q(
                "SELECT grade, COUNT(*) FROM seller_scores "
                "WHERE measured_date=? GROUP BY grade"), (d,)).fetchall())
            prov = store.db.execute(store.q(
                "SELECT COUNT(*) FROM seller_scores WHERE measured_date=? "
                "AND provisional"), (d,)).fetchone()[0]
            out["seller_grades"] = {"date": d, "provisional": bool(prov),
                                    **{g: hist.get(g, 0) for g in "ABCDF"}}
    except Exception:
        pass

    # Clean numbers: latest wash-filtered totals PER CHAIN — same shape as
    # build_dashboard_metrics' clean attach (2026-08-15): a global
    # MAX(measured_date) here dropped polygon whenever its clean pass failed
    # a night while the others recorded, and the hero pie lost its purple
    # slice even though the chain had a perfectly good previous-night row.
    # Each chain's own newest row, bounded by the same 8-day staleness floor;
    # per-chain "asof" keeps a lagging row auditable. Top-level "date" stays
    # the newest of the included rows (prior consumer contract).
    try:
        stale_floor = (datetime.now(timezone.utc).date()
                       - timedelta(days=8)).isoformat()
        cm = {}
        newest = None
        for ch, md, cn, cv, ex, fl in store.db.execute(store.q(
                "SELECT chain, measured_date, clean_settlements, "
                "clean_volume_usd, excluded_settlements, flagged_sellers "
                "FROM clean_metrics cm WHERE measured_date = "
                "(SELECT MAX(measured_date) FROM clean_metrics "
                " WHERE chain = cm.chain) AND measured_date >= ?"),
                (stale_floor,)).fetchall():
            cm[ch] = {"settlements": cn, "volume_usd": cv,
                      "excluded": ex, "flagged_sellers": fl, "asof": md}
            newest = md if newest is None else max(newest, md)
        if cm:
            out["clean"] = {"date": newest, **cm}
    except Exception:
        pass

    # Clean series: per-chain DAILY clean volume (day-over-day delta of the
    # nightly cumulative) over the trailing 30 days, for the dashboard's hero
    # charts — one step per day, same metric as the clean figure on each card.
    #
    # Two hard lessons encoded here (2026-08-06, live):
    #  - clean_metrics.clean_volume_usd is CUMULATIVE-as-of-that-night. The
    #    first emission published it raw and the hero charted a "$50M daily"
    #    staircase — lifetime totals mistaken for daily flow.
    #  - rows before the wash-v3 restatement carry the OLD methodology's
    #    numbers; charted next to corrected rows they render our own July 31
    #    correction as a market crash. Pre-cutover rows never enter the series.
    # New key (clean_series_daily) so a stale cumulative payload can never
    # feed a chart that now expects daily deltas.
    try:
        window_start = max((datetime.now(timezone.utc).date()
                             - timedelta(days=31)).isoformat(),
                            CLEAN_SERIES_SINCE)
        # Query one extra day before window_start to seed the first day's
        # delta (each point needs the prior night's cumulative) — but never
        # before CLEAN_SERIES_SINCE, since a pre-cutover baseline would
        # diff old-methodology against new and reintroduce the restatement
        # cliff this whole series exists to hide. Without this, the rolling
        # 31-day floor silently drops window_start's own delta once
        # window_start advances past CLEAN_SERIES_SINCE (as of 2026-09-02).
        cutoff = max(CLEAN_SERIES_SINCE,
                     (datetime.strptime(window_start, "%Y-%m-%d")
                      - timedelta(days=1)).strftime("%Y-%m-%d"))
        rows_by_chain: dict = {}
        for ch, md, cv in store.db.execute(store.q(
                "SELECT chain, measured_date, clean_volume_usd FROM "
                "clean_metrics WHERE measured_date >= ? "
                "ORDER BY measured_date"), (cutoff,)).fetchall():
            rows_by_chain.setdefault(ch, []).append((md, float(cv or 0)))
        series: dict = {}
        for ch, rows in rows_by_chain.items():
            pts = []
            for (pd, pv), (md, cv) in zip(rows, rows[1:]):
                pt = {"d": md, "v": round(max(0.0, cv - pv), 2)}
                # (L5) a missed night folds two days into one bar — say so
                # rather than let the taller bar read as a busier day; and a
                # restatement is a correction, not negative commerce: clamp
                # to zero AND label it, so the flat bar isn't read as a lull.
                try:
                    gap = (datetime.strptime(str(md)[:10], "%Y-%m-%d")
                           - datetime.strptime(str(pd)[:10], "%Y-%m-%d")).days
                except Exception:
                    gap = 1
                if gap > 1:
                    pt["days"] = gap
                if cv < pv:
                    pt["restated"] = True
                pts.append(pt)
            if len(pts) >= 2:
                series[ch] = pts[-30:]
        if series:
            out["clean_series_daily"] = series
    except Exception:
        pass

    # Coverage canary: latest attributed/total ratio per chain
    try:
        rows = store.db.execute(
            "SELECT chain, ratio, measured_date FROM coverage_ratio "
            "WHERE mechanism='eip3009' AND (measured_date, chain) IN "
            "(SELECT MAX(measured_date), chain FROM coverage_ratio "
            " WHERE mechanism='eip3009' GROUP BY chain)").fetchall()
        if rows:
            out["canary"] = {r[0]: {"ratio": round(r[1], 4) if r[1] is not None else None,
                                    "date": r[2]} for r in rows}
    except Exception:
        pass
    return out


# "Real Seller Index" tiers: an increasing evidence bar a seller must clear
# (distinct EXTERNAL payers — payer <> seller, so a wallet paying itself never
# counts as demand — plus lifetime USDC volume) rather than one headline
# "N sellers" number that can't distinguish a seller with one whale payer from
# one with genuine repeat demand. (label, min_payers, min_usd). min_usd is
# DOLLARS (converted to base units, 1e6 = $1, inside the query).
SELLER_INDEX_TIERS = [
    ("any",         0,  0),    # every seller ever paid, no bar at all
    ("active",      2,  1),    # real repeat demand
    ("established", 3,  5),
    ("substantial", 5,  10),
    ("busy",        10, 50),
]

# Only chains with registry relayers can be x402-SCOPED (facilitator IN
# registry); the watched-but-unattributed chains (avalanche/optimism/arbitrum)
# have no registry set, so a seller index there could only be the raw
# EIP-3009 superset — publishing that under an "x402 economy" label is
# exactly the mirage this index exists to call out, so those chains are
# excluded rather than mislabeled.
_SELLER_INDEX_CHAINS = ("base", "polygon", "solana")


def build_seller_index(store: Store) -> dict:
    """Per-chain gradient of seller counts at increasing evidence thresholds —
    "the real x402 economy": instead of one easily-inflated headline seller
    count, publish how many sellers clear each evidence bar.

    SCOPE (restated 2026-08-11): x402-SCOPED — facilitator IN the registry
    relayer set, witnessed regime. The original version reused the seller
    snapshot's scope (ALL gasless-USDC settlements, no facilitator filter),
    which is the EIP-3009 SUPERSET — it published 104,814 Base "sellers"
    under an x402 label when the x402-scoped count was 89,337 (and the
    active tier 2,094 vs the scoped 1,184). Labeling superset numbers as
    the x402 economy is the exact inflation merona exists to correct, so
    the tiers now use the same facilitator scope as the dashboard's
    headline seller count (build_x402_scoped/scoped_stats) — the 'any'
    tier and chains[ch].sellers must agree by construction.

    One SQL statement per chain: a per-seller grouped subquery (payers/volume)
    wrapped in a single conditional-aggregation pass that buckets every tier at
    once — no per-seller Python loop over the ~100k Base sellers.

    ISOLATION + CARRY-FORWARD (added after the 2026-08-13 incident): each
    chain's tier query is now bounded (PUBLISH_STATEMENT_TIMEOUT_MS) and
    individually isolated. If a chain's query still fails (timeout or
    otherwise), that chain — and ONLY that chain — falls back, in order:
      1. The LAST-PUBLISHED tiers for that chain, read from
         meta[DASHBOARD_METRICS_KEY]['seller_index']['tiers'][chain] (only
         if that prior value is itself a real tier list, not a previous
         "unavailable" marker) — recorded under the returned dict's
         "stale_chains" so a consumer can tell the numbers are old. A
         stale-but-real tier count is better than a fabricated one.
      2. If there is no usable prior value, the chain key gets an explicit
         {"unavailable": True, "reason": ...} marker in place of a tier
         list — never a fabricated all-zero tier list, which would read as
         "measured: no sellers" instead of "not measured tonight".
    Every other chain's freshly-measured tiers are unaffected.
    """
    wf = _witnessed_filter(store)
    try:
        by_chain = json.load(open(REGISTRY)).get("relayers_by_chain", {})
    except Exception:
        by_chain = {}
    prior_tiers = ((_prior_dashboard_blob(store).get("seller_index") or {})
                   .get("tiers") or {})
    tiers_by_chain: dict = {}
    stale_chains: dict = {}
    for ch in _SELLER_INDEX_CHAINS:
        # Registry relayers, inlined as quoted literals (never user input:
        # the registry is our own reviewed file). Inlining keeps the query
        # parameterless — see the '%'-placeholder comment below. Solana
        # addresses are base58/case-sensitive: no lowercasing beyond what
        # the registry itself stores.
        rel = by_chain.get(ch) or []
        if not rel:
            continue   # no registry set -> not scopable -> no index row
        rel_sql = ",".join(
            "'" + a.replace("'", "") + "'"
            for a in (r.lower() if ch != "solana" else r for r in rel))
        # Conditional SUM/CASE pair per tier: count of qualifying sellers, and
        # the volume summed ONLY over those qualifying sellers (not all
        # sellers) — so "substantial" volume_usd means "volume earned by
        # substantial-tier sellers", the number quoted in the dashboard copy.
        agg_cols = ", ".join(
            f"SUM(CASE WHEN payers>={mp} AND vol>={mu * 1_000_000} THEN 1 ELSE 0 END), "
            f"COALESCE(SUM(CASE WHEN payers>={mp} AND vol>={mu * 1_000_000} THEN vol ELSE 0 END), 0)"
            for _, mp, mu in SELLER_INDEX_TIERS)
        # EXECUTED WITH NO BOUND PARAMETERS — load-bearing, not style. An
        # earlier version bound (ch,) against SQL containing a literal '%'
        # (the then-present permit2 LIKE filter); psycopg treats '%' as a
        # format placeholder the moment params are bound, the query raised,
        # and the try/except around this function shipped a blob with no
        # seller_index at all for a full nightly (2026-08-10). SQLite ignores
        # '%', so no test caught it. Chain and relayers are inlined from our
        # own reviewed constants/registry — never user input. If you ever add
        # a parameter here, escape any literal '%' as '%%' first. (The
        # facilitator IN filter also implicitly excludes '<chain>_permit2'
        # rows: those never carry registry facilitators.)
        # PERF: this is THE slow query (2026-08-13 incident) — a per-seller
        # GROUP BY with COUNT(DISTINCT CASE WHEN payer<>seller ...) over the
        # full facilitator-scoped settlements set, ~13.9M rows on Base. See
        # the final report's PART C section for candidate indexes/rewrites
        # (flagged for human EXPLAIN validation, not applied here).
        sql = (
            r"SELECT " + agg_cols + " FROM (SELECT seller, "
            # external payers only: a seller paying itself is not demand.
            r"COUNT(DISTINCT CASE WHEN payer<>seller THEN payer END) payers, "
            rf"{store.volume_agg()} vol FROM settlements "
            rf"WHERE chain='{ch}' AND facilitator IN ({rel_sql})"
            + wf +
            r" GROUP BY seller) t")
        try:
            row = store.db.execute(sql).fetchone()
            tiers = []
            for i, (label, mp, mu) in enumerate(SELLER_INDEX_TIERS):
                sellers = int(row[2 * i] or 0)
                vol = store._norm_vol(row[2 * i + 1])
                tiers.append({
                    "tier": label, "min_payers": mp, "min_usd": mu,
                    "sellers": sellers, "volume_usd": round((vol or 0) / 1e6, 2),
                })
            tiers_by_chain[ch] = tiers
        except Exception as e:
            print(f"[seller-index] {ch} failed (isolated): {e}", file=sys.stderr)
            try:
                store.db.rollback()
            except Exception:
                pass
            prior = prior_tiers.get(ch)
            if isinstance(prior, list):
                tiers_by_chain[ch] = prior
                stale_chains[ch] = {"reason": str(e), "carried_forward": True}
            else:
                tiers_by_chain[ch] = {"unavailable": True, "reason": str(e)}
                stale_chains[ch] = {"reason": str(e), "carried_forward": False}
    out = {
        "method": ("x402-scoped: settlements via registry facilitators only; "
                   "distinct external payers = payers excluding self-pay; "
                   "lifetime USDC volume"),
        "tiers": tiers_by_chain,
    }
    if stale_chains:
        out["stale_chains"] = stale_chains
    return out


def build_dashboard_metrics(store: Store) -> dict:
    """The DB-HEAVY half of the dashboard payload: per-chain scoped/superset
    aggregates + totals + coverage-start dates + db size + row count.

    These are full-table COUNT(DISTINCT)/SUM aggregates over ~2M rows across 6
    chains — seconds-to-minutes on a busy or small Postgres tier, and they were
    timing out when the live stats server ran them on every refresh. The nightly
    run (nothing else competing, no tight timeout) computes them ONCE and stores
    the result in meta[DASHBOARD_METRICS_KEY]; the server reads that blob and
    serves it instantly. The cheap, filesystem-derived parts (snapshot freshness,
    cycle timing) are still computed live by the server so staleness stays honest
    even if a nightly run is missed.
    """
    scoped = build_x402_scoped(store)
    # Last-published chain rows, for carry-forward when tonight's per-chain
    # aggregates fail (see build_x402_scoped's isolation + the invariant test
    # test_build_dashboard_metrics_always_publishes_under_chain_failure).
    prior_chains = (_prior_dashboard_blob(store).get("chains") or {})
    if not isinstance(prior_chains, dict):
        prior_chains = {}
    chains, tot_set, tot_vol = {}, 0, 0.0
    # CARRY-FORWARD PRECEDENCE (chain-level, mirrors build_seller_index's):
    #   1. Tonight's freshly-measured row (the normal case).
    #   2. On failure (build_x402_scoped marks the chain {"unavailable": True}
    #      after rolling back), the LAST-PUBLISHED row for that chain from
    #      meta[DASHBOARD_METRICS_KEY]['chains'][chain] — stale but real.
    #   3. If there is no usable prior row either, an explicit
    #      {"unavailable": True, "reason": ...} marker — never a fabricated
    #      zero-settlements row.
    # Every note lands in metrics["stale_chains"] so a consumer can tell which
    # numbers are old/missing without having to diff against yesterday's blob.
    stale_chains: dict = {}
    for ch, v in scoped.items():
        if v.get("unavailable"):
            prior_row = prior_chains.get(ch)
            if isinstance(prior_row, dict) and not prior_row.get("unavailable"):
                chains[ch] = prior_row
                stale_chains.setdefault(ch, []).append(
                    {"section": "scoped_stats", "reason": v.get("reason"),
                     "carried_forward": True})
                s = prior_row.get("settlements")
                vol = prior_row.get("volume_usd")
                if isinstance(s, (int, float)):
                    tot_set += s
                if isinstance(vol, (int, float)):
                    tot_vol += vol
            else:
                chains[ch] = {"unavailable": True, "reason": v.get("reason")}
                stale_chains.setdefault(ch, []).append(
                    {"section": "scoped_stats", "reason": v.get("reason"),
                     "carried_forward": False})
            continue
        sup, sc = v["eip3009_superset"], v.get("x402_scoped")
        row = {"scopable": v["scopable"], "registry": v["relayer_registry_size"],
               "enriched": round(v["relayer_enriched_fraction"], 4),
               "superset_settlements": sup["settlements"],
               "superset_volume_usd": round(sup["volume_base_units"] / 1e6, 2),
               "min_block": sup.get("min_block"), "max_block": sup.get("max_block")}
        if sc:
            s = sc["settlements"]
            vol = sc["volume_base_units"] / 1e6
            tot_set += s
            tot_vol += vol
            row.update({"settlements": s, "volume_usd": round(vol, 2),
                        "sellers": sc["unique_sellers"],
                        "payers": sc.get("unique_payers"),
                        "avg_usd": round(vol / s, 4) if s else 0,
                        "share_count": round(s / sup["settlements"], 4) if sup["settlements"] else 0,
                        "share_vol": round(vol / (sup["volume_base_units"] / 1e6), 5) if sup["volume_base_units"] else 0})
        chains[ch] = row

    # Tier ladder. MERCHANT = scoped minus facilitator relayer addresses acting
    # as sellers (a facilitator's own address is not a merchant). Computed
    # DIRECTLY here — a plain query, always fresh, INDEPENDENT of the wash pass,
    # so the key tier (the facilitator-address gap) always renders. CLEAN
    # (wash-adjusted) comes from the nightly clean_metrics only when present.
    try:
        by_chain = json.load(open(REGISTRY)).get("relayers_by_chain", {})
    except Exception:
        by_chain = {}
    for ch in list(chains):
        rel = [a.lower() for a in (by_chain.get(ch) or [])]
        if not rel or "volume_usd" not in chains[ch]:
            continue
        try:
            ph = ",".join([store.PH] * len(rel))
            mn, mv = store.db.execute(store.q(
                f"SELECT COUNT(*), COALESCE({store.volume_agg()},0) FROM settlements "
                f"WHERE chain=? AND facilitator IN ({ph}) "
                f"AND seller NOT IN ({ph})"), (ch, *rel, *rel)).fetchone()
            chains[ch]["merchant_settlements"] = int(mn)
            chains[ch]["merchant_volume_usd"] = round(store._norm_vol(mv) / 1e6, 2)
        except Exception as e:
            print(f"[dashboard] {ch} merchant-tier query failed (isolated): {e}",
                  file=sys.stderr)
            try:
                store.db.rollback()
            except Exception:
                pass
            # Carry forward the prior merchant-tier numbers for this chain
            # rather than just dropping the keys — same precedence as the
            # chain-level scoped/superset carry-forward above.
            prior_row = prior_chains.get(ch) or {}
            if isinstance(prior_row, dict) and "merchant_settlements" in prior_row:
                chains[ch]["merchant_settlements"] = prior_row["merchant_settlements"]
                chains[ch]["merchant_volume_usd"] = prior_row.get("merchant_volume_usd")
                stale_chains.setdefault(ch, []).append(
                    {"section": "merchant_tier", "reason": str(e),
                     "carried_forward": True})
            else:
                stale_chains.setdefault(ch, []).append(
                    {"section": "merchant_tier", "reason": str(e),
                     "carried_forward": False})

    # Payer account-kind split (indexer/enrich_payer_kinds.py): EOA vs
    # EIP-7702-delegated EOA vs contract, among x402-scoped payers CHECKED so
    # far — a partial-coverage count, not "all payers". Isolated per chain,
    # like the merchant-tier loop just above: one chain's failure never blanks
    # another's row, and a chain with zero checked payers gets no key at all
    # rather than a misleading all-zero row. NOT surfaced on
    # serving/stats_server.py yet — this stays an internal/precomputed-only
    # figure until enough coverage has accumulated to be worth publishing
    # (see enrich_payer_kinds.py's coverage-honesty prints for the run-by-run
    # backlog); wire it into the server once that bar is cleared.
    for ch in list(chains):
        try:
            counts = store.payer_kind_counts(ch)
        except Exception:
            counts = {}
            try:
                store.db.rollback()
            except Exception:
                pass
        if not counts:
            continue
        entry = {"eoa": counts.get("eoa", 0),
                 "eoa_delegated": counts.get("eoa_delegated", 0),
                 "contract": counts.get("contract", 0),
                 "checked": sum(counts.values())}
        payers = chains[ch].get("payers")   # already computed above, cheap reuse
        if payers is not None:
            entry["payers"] = payers
        chains[ch]["payer_kinds"] = entry

    try:
        # PER-CHAIN latest row, not the global MAX(measured_date): the wash
        # pass is per-chain fault-tolerant (wash.py's clean loop catches and
        # continues), so one chain can fail a night while the others record.
        # Under the old global-date read, base succeeding while polygon's
        # clean pass failed ERASED polygon's clean figure from the published
        # blob (no row at the new max date) and its card silently fell back
        # to the raw-volume label — observed live 2026-08-15. clean is
        # cumulative-as-of-that-night, so yesterday's row understates (never
        # overstates) the figure and the dashboard's descent guard still
        # applies; rows older than 8 days are dropped rather than published
        # as if current. clean_asof makes the row's age auditable downstream.
        stale_floor = (datetime.now(timezone.utc).date()
                       - timedelta(days=8)).isoformat()
        for ch, cv, cn, sn, cd in store.db.execute(store.q(
                "SELECT chain, clean_volume_usd, clean_settlements, "
                "scoped_settlements, measured_date "
                "FROM clean_metrics cm WHERE measured_date = "
                "(SELECT MAX(measured_date) FROM clean_metrics "
                " WHERE chain = cm.chain) AND measured_date >= ?"),
                (stale_floor,)).fetchall():
            if ch in chains and cv is not None:
                chains[ch]["clean_volume_usd"] = float(cv)
                chains[ch]["clean_asof"] = cd
                # clean-by-COUNT share (the 97% / 19% / 0.005% story). This is
                # the settlement-count ratio and is deliberately DISTINCT from
                # the dollar figure above: Base wash is high-count/low-value, so
                # its count share (~19%) runs far below its volume share (~40%).
                # Kept as its own field + label so the two are never conflated.
                if cn is not None and sn:
                    chains[ch]["clean_settlements"] = int(cn)
                    # 4 decimals so Polygon's ~0.005% survives (2dp rounds to 0)
                    chains[ch]["clean_pct"] = round(100.0 * int(cn) / int(sn), 4)
    except Exception:
        # No rollback previously: on Postgres a failed statement here left the
        # transaction ABORTED, and every query below (db_size, rows count,
        # build_seller_index) would then die with InFailedSqlTransaction —
        # exactly the kind of one-section failure that used to blank the
        # whole blob. Guard it like every other isolated section.
        try:
            store.db.rollback()
        except Exception:
            pass

    since = {"base": _fmt_since(store, "created_at_base"),
             "polygon": _fmt_since(store, "created_at_polygon"),
             "solana": _fmt_since(store, "solana_coverage_start_date")}
    try:
        if store.PH == "%s":
            db_size = store.db.execute(
                "SELECT pg_size_pretty(pg_database_size(current_database()))").fetchone()[0]
        else:
            db_size = f"{DB_PATH.stat().st_size / 1e6:.0f} MB"
    except Exception:
        db_size = None
        try:
            store.db.rollback()
        except Exception:
            pass
    try:
        rows = store.db.execute("SELECT COUNT(*) FROM settlements").fetchone()[0]
    except Exception:
        # (L6) publish nothing rather than a substitute: `rows` is the raw
        # archive count and tot_set is the scoped count — different numbers.
        rows = None
        try:
            store.db.rollback()
        except Exception:
            pass
    metrics = {"generated_at": datetime.now(timezone.utc).isoformat(),
               "chains": chains, "since": since,
               "totals": {"settlements": tot_set, "volume_usd": round(tot_vol, 2), "rows": rows},
               "db_size": db_size,
               "instr": build_instr_metrics(store)}
    if stale_chains:
        metrics["stale_chains"] = stale_chains
    # Real Seller Index — isolated exactly like every other section folded into
    # this blob (instr, merchant/clean tiers above): a bug or a slow/locked
    # table here must never blank the rest of the dashboard payload.
    try:
        metrics["seller_index"] = build_seller_index(store)
    except Exception as e:
        print(f"[dashboard] seller_index precompute failed (non-fatal): {e}",
              file=sys.stderr)
        try:
            store.db.rollback()
        except Exception:
            pass
    return metrics


def vacuum_settlements(store: Store) -> None:
    """Reclaim dead tuples left by the nightly relayer-enrichment UPDATEs so the
    aggregate scans (snapshot stats + dashboard precompute) don't slowly bloat
    back to the timeouts we just fixed. Postgres-only, best-effort: VACUUM can't
    run inside a transaction, so we flip autocommit for the duration and restore
    it after. Never raises — a skipped vacuum must not fail the run."""
    if store.PH != "%s":
        return
    try:
        store.db.commit()            # close any open txn — VACUUM needs none
        store.db.autocommit = True
        store.db.execute("VACUUM (ANALYZE) settlements")
        print("[vacuum] VACUUM (ANALYZE) settlements complete")
    except Exception as e:
        print(f"[vacuum] skipped (non-fatal): {e}", file=sys.stderr)
    finally:
        try:
            store.db.autocommit = False
        except Exception:
            pass


def store_dashboard_metrics(store: Store) -> dict | None:
    """Compute + persist the dashboard metrics into meta. Best-effort: on the
    small tier these aggregates can be slow, so we raise the statement timeout
    (to PUBLISH_STATEMENT_TIMEOUT_MS — bounded, NOT unbounded) for just this
    step. Never raises to the caller — a metrics-precompute failure must not
    fail the run.

    Was 'SET statement_timeout=0' (unbounded) until the 2026-08-13 incident:
    with wash+scores already fixed to complete, the run reached this publish
    step and one unbounded COUNT(DISTINCT ...) aggregate ran long enough to
    hit systemd's TimeoutStartSec wall — the whole nightly process got
    SIGTERM'd mid-publish, and NOTHING published for any chain, even though
    wash and scores had already succeeded. Bounding this (see
    PUBLISH_STATEMENT_TIMEOUT_MS) means a slow query now raises in time for
    the per-chain isolation in build_x402_scoped/build_seller_index to catch
    it, roll back, and carry forward/mark just that chain — instead of the
    OS killing the process out from under an unbounded query and losing the
    whole blob."""
    try:
        if store.PH == "%s":
            try:
                store.db.execute(
                    f"SET statement_timeout='{PUBLISH_STATEMENT_TIMEOUT_MS}'")
                store.db.commit()
            except Exception:
                store.db.rollback()
        metrics = build_dashboard_metrics(store)
        store.set_meta(DASHBOARD_METRICS_KEY, metrics)
        print(f"[dashboard] precomputed metrics stored "
              f"({metrics['totals']['settlements']:,} scoped settlements)")
        # Facilitator totals for the /probe name/address lookups. A live
        # COUNT+SUM over a big facilitator's rows (Coinbase on base = 8M+)
        # blows any serving-side statement timeout — the probe must only ever
        # READ these. Isolated: a failure here keeps the metrics above.
        try:
            store_facilitator_totals(store)
        except Exception as fe:
            print(f"[dashboard] facilitator totals precompute failed "
                  f"(non-fatal; probe shows relayer counts only): {fe}",
                  file=sys.stderr)
        return metrics
    except Exception as e:
        try:
            store.db.rollback()
        except Exception:
            pass
        print(f"[dashboard] metrics precompute failed (non-fatal; server falls "
              f"back to last stored/live): {e}", file=sys.stderr)
        return None


FACILITATOR_TOTALS_KEY = "probe_facilitator_totals"


def store_facilitator_totals(store: Store) -> None:
    """Precompute per-facilitator settlement totals for the probe. One bounded
    GROUP BY per chain over the REGISTRY relayer addresses only (a handful of
    IN-list values against the (chain,facilitator) index) — runs in the same
    unbounded-timeout window as the metrics precompute. Stored as:
      {"date": ..., "by_facilitator": {fid: {chain: [n, vol]}},
       "by_address": {chain: {addr: [n, vol]}}}"""
    reg = json.load(open(REGISTRY))
    by_chain = reg.get("relayers_by_chain", {})
    addr_to_fid: dict[tuple, str] = {}
    for fid, nets in (reg.get("facilitators") or {}).items():
        for net, lst in nets.items():
            if not isinstance(lst, list):
                continue
            for a in lst:
                addr = a["address"] if net == "solana" else a["address"].lower()
                addr_to_fid[(net, addr)] = fid
    by_fac: dict = {}
    by_addr: dict = {}
    for ch, addrs in by_chain.items():
        if not addrs:
            continue
        ph = ",".join(["?"] * len(addrs))
        rows = store.db.execute(store.q(
            f"SELECT facilitator, COUNT(*), COALESCE(SUM(amount),0) "
            f"FROM settlements WHERE chain=? AND facilitator IN ({ph}) "
            f"GROUP BY facilitator"), (ch, *addrs)).fetchall()
        for addr, n, vol in rows:
            by_addr.setdefault(ch, {})[addr] = [int(n), int(vol)]
            fid = addr_to_fid.get((ch, addr))
            if fid:
                cur = by_fac.setdefault(fid, {}).setdefault(ch, [0, 0])
                cur[0] += int(n)
                cur[1] += int(vol)
    store.set_meta(FACILITATOR_TOTALS_KEY, {
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "by_facilitator": by_fac, "by_address": by_addr})
    print(f"[dashboard] facilitator totals stored "
          f"({len(by_fac)} facilitators, {sum(len(v) for v in by_addr.values())} "
          f"relayer addresses)")


def build_x402_scoped(store: Store) -> dict:
    """Per-chain x402-SCOPED subset (relayer in the facilitator registry) next to
    the EIP-3009 superset + enrichment coverage. The scoped numbers are the TRUE
    x402 metric; the superset (store.stats) conflates x402 with all gasless USDC
    (measured: Polygon superset is ~0% x402; Base ~95% by count / ~5% by volume).
    A chain with no registry (arbitrum/avalanche/optimism) is not scopable ->
    superset-only, labeled. Scoped numbers are complete only as enriched_fraction
    -> 1.0 (see enrich_relayers.py).

    ISOLATED PER CHAIN (added after the 2026-08-13 incident): this loop used to
    run with no try/except at all — one chain's slow/failing COUNT(DISTINCT)
    aggregate raised straight out of this function, past build_dashboard_metrics
    (which has no catch-all of its own), into store_dashboard_metrics's outer
    except — losing the ENTIRE dashboard blob for every chain over one chain's
    query. Each chain's aggregates are now individually isolated: a failure
    rolls back and yields an {"unavailable": True, "reason": ...} marker for
    just that chain instead of raising. build_dashboard_metrics (the caller)
    is what turns that marker into a carry-forward from the prior blob."""
    try:
        by_chain = json.load(open(REGISTRY)).get("relayers_by_chain", {})
    except Exception:
        by_chain = {}
    out: dict = {}
    for ch in ("base", "polygon", "avalanche", "optimism", "arbitrum", "solana"):
        relayers = by_chain.get(ch)
        try:
            cov = store.relayer_enriched_fraction(ch)
            # PERF: scoped_stats' COUNT(DISTINCT seller)/COUNT(DISTINCT payer)
            # over the full facilitator-scoped chain (no GROUP BY) is the other
            # heavy aggregate alongside build_seller_index's tier query — see
            # the final report's PART C section for candidate indexes/rewrites.
            scoped = store.scoped_stats(ch, relayers) if relayers else None
            sup = store.stats(ch)
            out[ch] = {
                "scopable": bool(relayers),
                "relayer_registry_size": len(relayers) if relayers else 0,
                "relayer_enriched_fraction": round(cov["fraction"], 4),
                "x402_scoped": scoped,
                "eip3009_superset": sup,
            }
        except Exception as e:
            print(f"[dashboard] {ch} scoped/superset query failed (isolated): {e}",
                  file=sys.stderr)
            try:
                store.db.rollback()
            except Exception:
                pass
            out[ch] = {"unavailable": True, "reason": str(e)}
    return out


# Chains the EIP-3009 canary measures (all live EVM chains). Solana settles via
# SPL (a different signal), so it isn't part of the AuthorizationUsed ratio.
CANARY_CHAINS = (BASE, POLYGON, AVALANCHE, OPTIMISM, ARBITRUM)


def run_coverage_canary(store: Store, date: str, finalized_heights: dict) -> dict:
    """Measure + store attributed/total per chain over a finalized window; loud
    alert when attribution leaves the band. Best-effort — never blocks the
    snapshot. Returns {chain: {mechanism: result}}."""
    results: dict = {}
    for chain in CANARY_CHAINS:
        try:
            client = ChainClient(os.environ.get(chain.rpc_env) or chain.default_rpc)
            fh = finalized_heights.get(chain.name)
            fin = (fh or {}).get("finalized_block") or client.finalized_block() \
                or (client.block_number() - chain.confirmations)
            lo, hi = coverage_canary.window_for(chain, fin)
            m = coverage_canary.measure_eip3009(client, chain, lo, hi)
            ratio = store.record_coverage_ratio(
                date, chain.name, "eip3009", (lo, hi),
                m["total"], m["attributed"], m["volume"],
                datetime.now(timezone.utc).isoformat())
            results.setdefault(chain.name, {})["eip3009"] = {**m, "ratio": ratio}
            band = (m["total"] and ratio < coverage_canary.RATIO_ALERT_BELOW)
            if band:
                print(f"[canary] ALERT {chain.name} eip3009 ratio={ratio:.4f} "
                      f"({m['attributed']}/{m['total']}) below "
                      f"{coverage_canary.RATIO_ALERT_BELOW} — possible new "
                      f"facilitator/pattern our attribution misses",
                      file=sys.stderr)
            rtxt = f"{ratio:.4f}" if m["total"] else "n/a"
            print(f"[canary] {chain.name} eip3009 {m['attributed']}/{m['total']} "
                  f"ratio={rtxt} vol=${m['volume']/1e6:,.0f}"
                  f"{'  <<< ALERT' if band else ''}")
        except Exception as e:
            print(f"[canary] {chain.name} measurement failed (non-fatal): {e}",
                  file=sys.stderr)
            # CRITICAL: a failed canary query (e.g. a chain whose RPC is down)
            # can leave the shared psycopg transaction ABORTED. Without this
            # rollback the poison propagates to the next chain and — fatally —
            # to build_coverage_fingerprint after the loop, whose uncaught
            # InFailedSqlTransaction crashed the entire run and lost the
            # 2026-07-07/08 snapshots. Clear it so "non-fatal" is actually true.
            try:
                store.db.rollback()
            except Exception:
                pass
    return results


def main() -> None:
    store = open_store(DB_PATH)
    # The nightly run is the one place these full-table aggregates (the snapshot's
    # per-chain stats + the scoped/superset build) get more room than the tight
    # serving-side timeout: it runs once, off-peak, with nothing else on the DB.
    # A short serving timeout here just aborts the query mid-snapshot, poisons
    # the transaction (InFailedSqlTransaction), and cascade-crashes the whole
    # run. Raise it — but BOUNDED (PUBLISH_STATEMENT_TIMEOUT_MS), not unbounded
    # ('0'): unbounded is exactly what let one slow aggregate run past
    # systemd's TimeoutStartSec wall and take the whole nightly down with it on
    # 2026-08-13 (see PUBLISH_STATEMENT_TIMEOUT_MS's docstring and
    # store_dashboard_metrics, which sets the same value again immediately
    # before the publish step below — this early SET covers the indexing-time
    # stats() calls too).
    if store.PH == "%s":
        try:
            store.db.execute(
                f"SET statement_timeout='{PUBLISH_STATEMENT_TIMEOUT_MS}'")
            store.db.commit()
        except Exception:
            store.db.rollback()
    # Keyed RPC (Alchemy/QuickNode free tier) handles the large USDC getLogs in
    # one shot instead of the public endpoint's split-and-crawl (~28min -> ~2min
    # per run, and far more reliable). Falls back to public if the secret is
    # unset, so the job still runs without it — just slowly.
    keyed = os.environ.get("X402_BASE_RPC")
    client = ChainClient(keyed or PUBLIC_BASE_RPC)
    try:
        head = client.block_number()
    except RpcError:
        if not keyed:
            raise
        keyed = None
        client = ChainClient(PUBLIC_BASE_RPC)
        head = client.block_number()
    # Reorg discipline: read only to the FINALIZED height, never head-confirms
    # (a reorg above finalized is silent corruption the ledger can't catch).
    finalized_heights: dict = {}
    end, src = finalized_end(client, BASE, head)
    finalized_heights[BASE.name] = {"finalized_block": end, "source": src,
                                    "head": head, "lag_blocks": head - end}
    print(f"[snapshot:base] head={head} end={end} (via {src}, lag {head-end} blk)")
    # Bootstrap forward from launch on a fresh DB — never anchor to full history.
    # On a WIPED DB with committed snapshots present, recover from the last
    # snapshot head instead of head-lookback (no silent gap). Shared by every
    # EIP-3009 chain; computed once from the durable git-committed snapshots.
    snapshot_heads = last_snapshot_chain_heads()
    start = bootstrap_start_block(store, BASE, end, snapshot_heads)
    if store.get_meta("relayer_registry_commit") is None and REGISTRY.exists():
        store.set_meta("relayer_registry_commit",
                       json.load(open(REGISTRY)).get("source_commit", "?"))

    frontier = store.covered_frontier(CHAIN, start)
    try:
        with time_budget(BASE_BUDGET_SEC, "base"):
            try:
                run(client, store, max(start, frontier + 1), end)
            except RpcError as e:
                if not keyed:
                    raise
                # A misbehaving keyed endpoint (bad key, exhausted quota) must not
                # stall the daily accrual. Committed ranges are already durable, so
                # resume the remainder on the public RPC — slow, but it finishes.
                print(f"[snapshot] keyed Base RPC failing ({e}); "
                      f"falling back to public RPC", file=sys.stderr)
                client = ChainClient(PUBLIC_BASE_RPC)
                frontier = store.covered_frontier(CHAIN, start)
                run(client, store, max(start, frontier + 1), end)
    except TimeBudgetExceeded as e:
        # A hung Base RPC can't be silently skipped (its snapshot is the point) —
        # fail LOUDLY instead of stalling for hours. Committed ranges are durable;
        # the next run resumes from the frontier. This is the 2026-08-26 hang's
        # loud counterpart for the primary chain.
        print(f"[snapshot] ABORT: {e}. Committed ranges are durable; re-run to "
              f"resume from the frontier.", file=sys.stderr)
        store.close()
        sys.exit(1)

    # HARD gap check — refuse to snapshot over holes
    max_blk = store.stats(CHAIN)["max_block"]
    if max_blk:
        gaps = store.find_gaps(CHAIN, start, max_blk)
        if gaps:
            print(f"[snapshot] ABORT: {len(gaps)} gap(s) below max indexed block "
                  f"{max_blk}. First: {gaps[0]}. Fix with "
                  f"`index_base.py --from {gaps[0][0]} --to {gaps[0][1]}` "
                  f"then re-run.", file=sys.stderr)
            store.close()
            sys.exit(1)

    # Solana: cursor-based per-relayer index (gap-free forward by construction —
    # no block-range gap check applies). Failures preserve per-relayer cursors
    # and resume next run; a Solana RPC outage never blocks the Base snapshot.
    try:
        from solana_chain import SolanaClient
        import index_solana
        with time_budget(CHAIN_BUDGET_SEC, "solana"):
            index_solana.run(SolanaClient(index_solana.DEFAULT_RPC), store)
    except Exception as e:
        print(f"[snapshot] Solana index step error (Base snapshot unaffected): {e}",
              file=sys.stderr)
        _db_recover(store)

    # Additive EVM chains (Polygon, Avalanche, Optimism): same EIP-3009 engine
    # as Base, best-effort like Solana — an RPC issue on any never blocks the
    # Base snapshot. Each keeps its own per-chain gap ledger AND its own
    # wall-clock budget: a hung RPC on one chain is skipped, not fatal (the
    # 2026-08-26 Polygon 14h-hang class).
    for _chain in ADDITIVE_EVM_CHAINS:
        # D1 (2026-09-02): Polygon's index step is the 14h-hang class and its
        # x402 share is ~0.005% by count. X402_POLYGON_WEEKDAY=<0-6> (Mon=0)
        # runs it on that weekday only; unset = every night (unchanged).
        if _chain is POLYGON and _skip_polygon_tonight():
            continue
        try:
            with time_budget(CHAIN_BUDGET_SEC, _chain.name):
                index_evm_best_effort(store, _chain, snapshot_heads,
                                      finalized_heights)
        except TimeBudgetExceeded as e:
            print(f"[snapshot] {_chain.name} index step timed out "
                  f"(Base snapshot unaffected): {e}", file=sys.stderr)
            _db_recover(store)

    # Permit2 (non-USDC ERC-20) settlements per EVM chain, best-effort. Tiny
    # volume today; captured for longitudinal completeness under '<chain>_permit2'.
    for _chain in PERMIT2_CHAINS:
        try:
            with time_budget(CHAIN_BUDGET_SEC, f"{_chain.name}_permit2"):
                index_permit2_best_effort(store, _chain)
        except TimeBudgetExceeded as e:
            print(f"[snapshot] {_chain.name} permit2 step timed out "
                  f"(Base snapshot unaffected): {e}", file=sys.stderr)
            _db_recover(store)

    # Dark-matter canary: per-chain attributed-vs-total ratio over a finalized
    # window. Stored daily; loud alert if attribution drops out of band (a new
    # facilitator/pattern our labels miss). Best-effort — never blocks the snapshot.
    date = snapshot_date()
    canary = run_coverage_canary(store, date, finalized_heights)

    # The index above always runs (keeps the DB current). The daily snapshot is
    # one-per-UTC-day and immutable: a same-day re-run advances the index but
    # cleanly skips re-writing the snapshot rather than crashing or clobbering.
    fingerprint = build_coverage_fingerprint(store, finalized_heights, canary)
    # Completion is snapshot_meta.json (written last), NOT the CSV: a partial
    # CSV from a failed attempt must trigger a clean re-write, not a skip.
    if (SNAP_DIR / date / "snapshot_meta.json").exists():
        print(f"[snapshot] {date} already captured; index advanced to "
              f"{store.stats(CHAIN)['max_block']}. Skipping duplicate snapshot.")
    else:
        path = write_seller_snapshot(store, date, head, finalized_heights, canary)
        print(f"[snapshot] {date}: wrote {path}")
        print(json.dumps(store.stats(CHAIN), indent=2))

    # Relayer enrichment (A) — fill tx.from on EVM rows so the x402-scoped view
    # is computable. Best-effort, bounded per run, ledger-safe (only sets a NULL
    # relayer; never mutates a settlement). Runs after the snapshot so it never
    # delays the moat; scoped numbers converge as coverage -> 1.0 over runs.
    try:
        import enrich_relayers
        # Only EVM chains with a facilitator registry are x402-SCOPABLE — enriching
        # the rest spends RPC for no scoping benefit (scoped_stats is None without a
        # registry). Derive from the registry so a newly-registered chain auto-joins.
        try:
            _by_chain = json.load(open(REGISTRY)).get("relayers_by_chain", {})
        except Exception:
            _by_chain = {}
        scopable = [c for c in enrich_relayers.EVM if _by_chain.get(c)]
        # The per-run cap must EXCEED a day's inflow or coverage decays over time
        # (a chain adds up to a few hundred k settlements/day). Default is sized to
        # clear a full day plus catch-up; bump DAILY_ENRICH_LIMIT if a chain surges.
        limit = int(os.environ.get("DAILY_ENRICH_LIMIT", "1500000"))
        for _ch in scopable:
            enrich_relayers.enrich_chain(store, _ch, limit)
    except Exception as e:
        print(f"[enrich] runner error (isolated; ledger unaffected): {e}",
              file=sys.stderr)

    # Payer account-kind enrichment (indexer/enrich_payer_kinds.py) — classify
    # distinct x402-scoped payers as EOA / EIP-7702-delegated EOA / contract
    # via eth_getCode. Same isolation shape as relayer enrichment just above:
    # observe-only (writes only payer_kinds, never touches settlements),
    # bounded per run, resumable. Kill switch X402_PAYER_KINDS=0 for an
    # RPC-quota emergency without touching the rest of the nightly run.
    if os.environ.get("X402_PAYER_KINDS", "1") == "1":
        try:
            import enrich_payer_kinds
            enrich_payer_kinds.run(store)
        except Exception as e:
            print(f"[payer_kinds] runner error (isolated; ledger unaffected): {e}",
                  file=sys.stderr)
            try:
                store.db.rollback()
            except Exception:
                pass
    else:
        print("[payer_kinds] disabled via X402_PAYER_KINDS=0")

    # Passive instrumentation — STRICTLY AFTER the settlement index + snapshot.
    # Fully isolated: writes only to its own tables, never raises, cannot corrupt
    # the ledger or block the snapshot (which is already done above).
    try:
        import instrumentation
        instrumentation.run_instrumentation(
            store, date, fingerprint,
            chains=["base", "polygon", "avalanche", "optimism", "arbitrum", "solana"])
    except Exception as e:
        print(f"[instr] runner error (isolated; settlement data unaffected): {e}",
              file=sys.stderr)
        # every section below shares this same store.db — an unrolled-back
        # DB error here would otherwise poison payto-watch/wash/scores too
        # (same class of bug fixed 2026-08-12 inside wash.py/scores.py).
        try:
            store.db.rollback()
        except Exception:
            pass

    # payTo integrity feed — the free public mismatch JSON (catalog payTo vs
    # live-probe payTo + rotation history). Pure derivation over the
    # instrumentation tables; isolated, best-effort.
    try:
        import payto_watch
        payto_watch.write_feed(store)
    except Exception as e:
        print(f"[payto-watch] failed (isolated): {e}", file=sys.stderr)
        try:
            store.db.rollback()
        except Exception:
            pass

    # Wash/self-dealing filter (indexer/wash.py): reciprocal pairs +
    # funded-payer lookback on the top sellers -> nightly CLEAN metrics
    # (the publishable numbers). Isolated, best-effort. MUST run before the
    # scoring layer: scores v2 joins the same-day wash_signals rows.
    try:
        import wash
        wash.run_wash(store, date)
    except Exception as e:
        print(f"[wash] runner error (isolated): {e}", file=sys.stderr)
        # defense-in-depth: run_wash isolates its own sections internally
        # (2026-08-12 fix), but a rollback here too means a future exception
        # that escapes run_wash entirely still can't poison scores.run_scores
        # right after it.
        try:
            store.db.rollback()
        except Exception:
            pass

    # Scoring layer — endpoint reliability grades + payment-grounded seller
    # trust scores, computed from the day's immutable snapshot + the
    # instrumentation tables + tonight's wash signals (see indexer/scores.py).
    # Isolated, best-effort.
    try:
        import scores
        scores.run_scores(store, date)
    except Exception as e:
        print(f"[scores] runner error (isolated): {e}", file=sys.stderr)
        try:
            store.db.rollback()
        except Exception:
            pass

    # Reclaim the dead tuples the enrichment UPDATEs just created, so the table
    # doesn't bloat back into the aggregate-timeout territory we fixed. Best-effort
    # and Postgres-only; runs before the metrics precompute so it scans a clean table.
    vacuum_settlements(store)

    # Precompute the DB-heavy dashboard metrics and stash them in meta, so the
    # live stats server serves them instantly instead of re-running full-table
    # aggregates (COUNT DISTINCT / SUM over ~2M rows) on every refresh — which
    # timed out on the serving tier. Runs last, off-peak, with the statement
    # timeout lifted; best-effort so it never fails the nightly run.
    store_dashboard_metrics(store)
    store.close()


if __name__ == "__main__":
    main()
