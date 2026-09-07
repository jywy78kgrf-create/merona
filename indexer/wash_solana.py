"""Solana wash consumer (v2) — GATED, NOT in the nightly yet.

wash.py's funded-loop signal fetches a seller's USDC sends via eth_getLogs, an
EVM-only path — which is why WASH_CHAINS = ("base","polygon") and Solana falls
back to a scoped-not-cleaned number on the dashboard. analytics/funding_solana.py
already produces Solana's equivalent: it walks each top-N seller's SPL transfer
history (INCLUDING off-rail CPI edges the on-rail pass can't see) and writes
seller->recipient edges to funding_solana.csv.gz.

This module CONSUMES that graph and computes Solana clean_metrics with the exact
same discipline as wash.run_wash — per-seller self-pay + reciprocal + funded-
payer intersection, scoped to the registry relayers, witnessed regime only.

GATED BY DESIGN:
  * The nightly (wash.run_wash) calls this ONLY when env X402_SOLANA_CLEAN=1 AND
    a funding graph file exists. Default (flag unset) = never called, so
    deploying the code cannot auto-publish a Solana clean number.
  * The CLI writes clean_metrics ONLY with --write. Default is a dry-run that
    prints the figure, so verification can never publish by accident.
  * The funding graph is produced by a SEPARATE, low-priority monthly job
    (deploy/solana_funding.sh) — never RPC in the nightly.

CRITICAL vs the EVM path: Solana addresses are case-sensitive base58 — do NOT
lowercase relayers, sellers, payers, or funding edges (wash._scoped_relayers
lowercases, which is right for EVM and wrong here). This module keeps raw case
throughout.

Usage (box):
  python indexer/wash_solana.py --funding analytics/out/funding_solana.csv.gz
  python indexer/wash_solana.py --funding <path> --write   # promote the row
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wash  # noqa: E402  (thresholds + witnessed floor; NOT its EVM relayers)
from storage import open_store  # noqa: E402

CHAIN = "solana"
# Solana evaluates its top-N sellers by VOLUME. 150 (matching wash.TOP_SELLERS)
# for accuracy — top-50 measurably under-caught wash in sellers ranked 51-150
# ($55.5K clean vs $54.3K at 150). The monthly walk stays gentle via SOFT
# SCHEDULING (daily budgeted slices, deploy/solana_funding.sh), NOT by cutting
# the seller count. Both the dump and the clean pass share this, so the graph
# always covers exactly the sellers scored.
SOLANA_TOP = 150
_REGISTRY = Path(__file__).resolve().parent.parent / "data" / "indexer" / "relayer_registry.json"


def solana_relayers() -> list[str]:
    """The Solana registry relayer set, CASE PRESERVED (base58). Unlike the EVM
    helper this must not lowercase — a lowercased base58 key matches nothing."""
    try:
        r = json.loads(_REGISTRY.read_text())
        rbc = r.get("relayers_by_chain", {}).get(CHAIN)
        if rbc:
            return list(rbc)
        return list(r.get("solana_relayers", []))   # legacy top-level fallback
    except Exception:
        return []


def _gz_lines(p: str) -> list[str]:
    """Text lines from a possibly MULTI-MEMBER, possibly MIDDLE-TRUNCATED gzip.

    funding_solana.py appends a gzip member on every resumed run, so the file is
    concatenated members and a killed run can leave one incomplete. A plain read
    stops at the first tear and loses every member written AFTER it. Instead,
    split on the gzip magic and decompress each member independently: a truncated
    member contributes its valid prefix, and members past the tear are still
    recovered. A false-magic split just yields a member that fails to inflate and
    is skipped."""
    import zlib
    raw = Path(p).read_bytes()
    MAGIC = b"\x1f\x8b\x08"                 # gzip magic + deflate method
    offs, s = [], 0
    while True:
        j = raw.find(MAGIC, s)
        if j < 0:
            break
        offs.append(j)
        s = j + 3
    lines: list[str] = []
    for k, off in enumerate(offs):
        end = offs[k + 1] if k + 1 < len(offs) else len(raw)
        d = zlib.decompressobj(31)          # gzip
        buf = bytearray()
        try:                                # truncated member -> partial, no raise
            buf += d.decompress(raw[off:end])
            buf += d.flush()
        except zlib.error:                  # mis-split / corrupt member -> skip
            pass
        if not buf:
            continue
        txt = buf.decode("utf-8", "replace")
        mem = txt.split("\n")
        # A member that didn't end on a newline was torn mid-line: drop that
        # trailing partial so it can't splice onto the next member's first line.
        if not txt.endswith("\n"):
            mem = mem[:-1]
        lines.extend(mem)
    return lines


def load_funding_graph(path) -> dict[str, set[str]]:
    """Parse funding_solana.csv.gz (sender,recipient,amount) into
    {seller -> {recipients}}. Case preserved. Recovers every intact gzip member
    even past a truncated one; a malformed/short line is skipped, never fatal."""
    graph: dict[str, set[str]] = {}
    p = str(path)
    lines = _gz_lines(p) if p.endswith(".gz") else \
        Path(p).read_text(errors="replace").splitlines()
    for line in lines:
        line = line.strip()
        if not line:
            continue
        parts = line.split(",")
        if len(parts) < 2:
            continue
        sender, recipient = parts[0], parts[1]
        if sender == "sender":              # header
            continue
        graph.setdefault(sender, set()).add(recipient)
    return graph


def flag_seller(*, tx_count: int, self_pay: int, payers: set,
                funded_recipients: set | None, is_recip: bool,
                self_thresh: float = wash.SELF_THRESH,
                funded_thresh: float = wash.FUNDED_THRESH):
    """Pure per-seller classifier — identical rule to wash.run_wash. Returns
    (flagged, self_ratio, funded_ratio). funded_recipients=None means the graph
    had no coverage for this seller (funded signal abstains, like a failed EVM
    lookback), so flagging falls back to self-pay + reciprocal only."""
    self_ratio = (self_pay or 0) / tx_count if tx_count else 0.0
    funded = (payers & funded_recipients) if funded_recipients is not None else None
    funded_ratio = (len(funded) / len(payers)) if (funded is not None and payers) else None
    flagged = (self_ratio > self_thresh
               or (funded_ratio is not None and funded_ratio > funded_thresh)
               or is_recip)
    return flagged, self_ratio, funded_ratio


def _reciprocal_solana(store, wb: int) -> set:
    """{wallets} in A<->B reciprocal settlement pairs on Solana within the
    witnessed regime. Case-preserving (base58 is case-sensitive, no lowering).

    Distinct-pairs rewrite + client deadline — the SAME 2026-08-27 fix EVM got
    in wash._reciprocal_sellers, which this Solana twin never received. The old
    row-level self-join here probed the (chain,seller) index once per settlement
    row; harmless at ~2.5M Solana rows, it began hitting the statement timeout
    once the deep-backlog backfill pushed the table past ~4M. Collapsing to
    DISTINCT (seller,payer) pairs first (one bounded index scan), then joining
    the small pairs set, computes the IDENTICAL result — reciprocality is pair
    EXISTENCE, row multiplicity never mattered — in seconds. On Postgres it runs
    on a disposable connection under a wall-clock deadline (wash._run_with_deadline);
    a timeout abstains ('scan unavailable', empty set) exactly like EVM, never a
    crash and never a poisoned primary connection. CHAIN + wb are a constant and
    an int, inlined (the deadline wrapper takes no params), so no injection path."""
    sql = (
        "WITH pairs AS (SELECT DISTINCT seller, payer FROM settlements "
        f"WHERE chain='{CHAIN}' AND seller <> payer "
        f"AND block_number >= {int(wb)}) "
        "SELECT p1.seller, p1.payer FROM pairs p1 "
        "JOIN pairs p2 ON p2.seller = p1.payer AND p2.payer = p1.seller")
    try:
        if store.PH == "%s":
            rows = wash._run_with_deadline(store, sql, wash.RECIP_DEADLINE_SEC)
        else:
            rows = store.db.execute(sql).fetchall()
    except Exception as e:
        # 'scan unavailable, NOT scanned clean' (2026-08-01 lesson): losing this
        # one signal just means reciprocal-only washers aren't caught here; the
        # self-pay / funded-loop / cycle signals still flag them.
        print(f"[wash:solana] reciprocal scan unavailable (continuing): {e}",
              file=sys.stderr)
        return set()
    out: set = set()
    for seller, payer in rows:
        out.add(seller)
        out.add(payer)
    return out


def compute_clean_solana(store, date: str, graph: dict[str, set[str]], *,
                         top: int = SOLANA_TOP,
                         write: bool = False,
                         extra_flagged: set | None = None,
                         cycle_note: str = "") -> dict | None:
    """Compute Solana clean_metrics from the funding graph + settlements, using
    the same scope/thresholds as wash.py. Returns the metrics dict (also written
    to clean_metrics iff write=True). None if Solana isn't scopable."""
    rel = solana_relayers()
    if not rel:
        print("[wash:solana] no registry relayers — not scopable", file=sys.stderr)
        return None
    wb = wash._witnessed_floor(store, CHAIN)
    rph = ",".join(["?"] * len(rel))
    # merchants only: x402-scoped, exclude relayer addresses acting as sellers.
    scope = (f"chain=? AND facilitator IN ({rph}) AND block_number >= ? "
             f"AND seller NOT IN ({rph})")
    sargs = (CHAIN, *rel, wb, *rel)

    total, vol = store.db.execute(store.q(
        f"SELECT COUNT(*), COALESCE(SUM(amount),0) FROM settlements "
        f"WHERE {scope}"), sargs).fetchone()
    if not total:
        print("[wash:solana] no scoped settlements in witnessed regime")
        return None

    reciprocal = _reciprocal_solana(store, wb)
    # Rank by VOLUME, not count: funding_solana.py walks top sellers by volume,
    # so this aligns the graph's coverage with the sellers we evaluate; and a
    # clean-VOLUME figure cares about the dollar-dominant sellers (Solana's wash
    # is volume-concentrated — high-count micropayment sellers are a different
    # population). Intentionally diverges from wash.py's count ranking.
    tops = store.db.execute(store.q(
        f"SELECT seller, COUNT(*) c, "
        f"SUM(CASE WHEN payer=seller THEN 1 ELSE 0 END) FROM settlements "
        f"WHERE {scope} GROUP BY seller ORDER BY COALESCE(SUM(amount),0) DESC "
        f"LIMIT ?"), (*sargs, top)).fetchall()
    covered = sum(t[1] for t in tops)

    flagged: set = set()
    graph_hits = 0
    for seller, cnt, self_pay in tops:
        payers = {p for (p,) in store.db.execute(store.q(
            "SELECT DISTINCT payer FROM settlements WHERE chain=? AND seller=? "
            "AND block_number >= ?"), (CHAIN, seller, wb)).fetchall()}
        recips = graph.get(seller)            # None => no funding coverage
        if recips is not None:
            graph_hits += 1
        is_flagged, _sr, _fr = flag_seller(
            tx_count=cnt, self_pay=self_pay, payers=payers,
            funded_recipients=recips, is_recip=seller in reciprocal)
        if is_flagged:
            flagged.add(seller)

    # wash v3: cycle-detected sellers (depth-unbounded; caught what the
    # depth-2 funded-loop/reciprocal checks above cannot). Recorded ungated
    # in wash.run_wash so scores cap them even when this clean path is off;
    # here they also subtract from the clean number.
    if extra_flagged:
        flagged |= set(extra_flagged)

    excl = list(flagged)
    if excl:
        eph = ",".join(["?"] * len(excl))
        ex_n, ex_v = store.db.execute(store.q(
            f"SELECT COUNT(*), COALESCE(SUM(amount),0) FROM settlements "
            f"WHERE {scope} AND seller IN ({eph})"), (*sargs, *excl)).fetchone()
    else:
        ex_n, ex_v = 0, 0
    sp_n, sp_v = store.db.execute(store.q(
        f"SELECT COUNT(*), COALESCE(SUM(amount),0) FROM settlements "
        f"WHERE {scope} AND payer=seller "
        + (f"AND seller NOT IN ({eph})" if excl else "")),
        (*sargs, *excl) if excl else sargs).fetchone()

    clean_n = int(total) - int(ex_n) - int(sp_n)
    clean_v = int(vol) - int(ex_v) - int(sp_v)
    metrics = {
        "scoped_settlements": int(total),
        "scoped_volume_usd": round(int(vol) / 1e6, 2),
        "flagged_sellers": len(excl),
        "excluded_settlements": int(ex_n) + int(sp_n),
        "clean_settlements": clean_n,
        "clean_volume_usd": round(clean_v / 1e6, 2),
        "coverage_note": (f"x402-scoped ({len(rel)} solana relayers), witnessed "
                          f"regime (slot >= {wb}); off-rail funding graph covers "
                          f"{graph_hits}/{len(tops)} of top-{top} sellers by volume "
                          f"({covered:,} settlements); self-pay excluded globally"
                          + cycle_note),
    }
    print(f"[wash:solana] scoped {int(total):,} / ${int(vol)/1e6:,.2f}  ->  "
          f"clean {clean_n:,} / ${clean_v/1e6:,.2f}  "
          f"(flagged {len(excl)} sellers, graph covered {graph_hits}/{len(tops)})")
    if write:
        store.record_clean_metrics(date, CHAIN, metrics,
                                   datetime.now(timezone.utc).isoformat())
        store.db.commit()
        print("[wash:solana] clean_metrics row WRITTEN")
    else:
        print("[wash:solana] dry-run (no clean_metrics written; pass --write to publish)")
    return metrics


def dump_scoped_sellers(store, path: str, top: int) -> int:
    """Write the top-N scoped/witnessed merchant sellers (by volume) — the exact
    population compute_clean_solana evaluates — one per line, for
    funding_solana.py --sellers. This is how the funding walk is aimed at the
    right sellers instead of the archive-wide top-by-volume set."""
    rel = solana_relayers()
    if not rel:
        print("[wash:solana] no registry relayers — cannot dump", file=sys.stderr)
        return 0
    wb = wash._witnessed_floor(store, CHAIN)
    rph = ",".join(["?"] * len(rel))
    scope = (f"chain=? AND facilitator IN ({rph}) AND block_number >= ? "
             f"AND seller NOT IN ({rph})")
    rows = store.db.execute(store.q(
        f"SELECT seller FROM settlements WHERE {scope} GROUP BY seller "
        f"ORDER BY COALESCE(SUM(amount),0) DESC LIMIT ?"),
        (CHAIN, *rel, wb, *rel, top)).fetchall()
    Path(path).write_text("".join(f"{r[0]}\n" for r in rows))
    print(f"[wash:solana] wrote {len(rows)} scoped sellers -> {path}")
    return len(rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--funding", help="path to funding_solana.csv.gz")
    ap.add_argument("--dump-sellers", metavar="PATH",
                    help="write the scoped top-N sellers to PATH and exit "
                    "(feed to funding_solana.py --sellers)")
    ap.add_argument("--date", default=datetime.now(timezone.utc)
                    .strftime("%Y-%m-%d"))
    ap.add_argument("--top", type=int, default=SOLANA_TOP)
    ap.add_argument("--write", action="store_true",
                    help="publish the clean_metrics row (default: dry-run)")
    a = ap.parse_args()
    store = open_store(init_schema=False)
    try:
        if a.dump_sellers:
            dump_scoped_sellers(store, a.dump_sellers, a.top)
            return 0
        if not a.funding:
            print("[wash:solana] need --funding (or --dump-sellers)", file=sys.stderr)
            return 2
        graph = load_funding_graph(a.funding)
        print(f"[wash:solana] funding graph: {len(graph):,} sellers with edges")
        compute_clean_solana(store, a.date, graph, top=a.top, write=a.write)
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
