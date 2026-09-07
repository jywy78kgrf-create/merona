"""Independent Solana x402 settlement indexer.

Per facilitator relayer: fetch signatures newer than the stored cursor, decode
each tx's USDC settlements, insert idempotently, then advance the cursor — but
ONLY after the batch commits, so a crash re-does the batch rather than skipping
it. Sellers are self-discovered as transfer recipients' owners.

Correctness posture mirrors the Base indexer:
- idempotent inserts keyed on (signature, instruction_index);
- per-relayer cursor advanced only post-commit (no silent skip);
- `until`=cursor guarantees no gap above the cursor within a run;
- reorg-safe by indexing finalized data (getTransaction returns finalized).

Usage:
  python index_solana.py --to-head     # all relayers, newer-than-cursor
  python index_solana.py --status
"""

from __future__ import annotations

import argparse
import os
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from decode_solana import decode_solana_settlements
from solana_chain import SolanaClient, SolAuthError
from storage import Store, open_store
import poison

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "indexer" / "base_settlements.sqlite"  # shared DB
REGISTRY = ROOT / "data" / "indexer" / "relayer_registry.json"
# The free public endpoint 429-throttles under sustained load — fine for
# spot checks, NOT for bulk indexing. Point --rpc / X402_SOLANA_RPC at a keyed
# free-tier endpoint (Helius / Triton / QuickNode) for real operation.
DEFAULT_RPC = os.environ.get("X402_SOLANA_RPC", "https://api.mainnet-beta.solana.com")
CHAIN = "solana"
# Per-tx getTransaction is the whole cost on Solana. Fetch each relayer's backlog
# through a bounded pool (a keyed RPC handles it) instead of one-at-a-time — the
# serial fetch made one busy relayer take ~50 min and blow the run timeout.
SOLANA_WORKERS = int(os.environ.get("SOLANA_WORKERS", "10"))
SOLANA_CHUNK = int(os.environ.get("SOLANA_CHUNK", "400"))
# Deep-backlog streaming backfill: a relayer more than this many signatures
# behind is drained in windows of this size, oldest-first, one window resident
# at a time — so a multi-day (or cold) backlog uses FLAT memory instead of
# materializing the whole history (the ~1 GB OOM on the 2 GB box, 2026-08-29).
SOLANA_MAX_WINDOW = int(os.environ.get("SOLANA_MAX_WINDOW", "5000"))
# Budgets keep one high-volume relayer from starving the other 24: cap wall-time
# per relayer, and total Solana time per run. Cursors persist, so a cut relayer
# resumes next run exactly where it stopped.
# Per-relayer cap raised 240 -> 600 (2026-08-28): a busy relayer needs ~5 min to
# process a full day of its own volume; at 240s it fell behind a little every run
# even when caught up. 600s still sits inside RUN_BUDGET_S, so total Solana time
# per nightly is unchanged — the furthest-behind relayer (now served first) just
# gets a bigger slice of the same envelope.
# M9 (2026-09-02 red-team): anyone can reference a relayer pubkey in their own
# tx, so a relayer's signature stream is attacker-writable. The fee-payer
# filter (H5a) drops such rows, but each still costs a getTransaction. If the
# dropped share of a run is large, say so loudly in the journal.
SOLANA_SPAM_ALERT_MIN = int(os.environ.get("SOLANA_SPAM_ALERT_MIN", "200"))
SOLANA_SPAM_ALERT_RATIO = float(os.environ.get("SOLANA_SPAM_ALERT_RATIO", "0.5"))
RELAYER_BUDGET_S = float(os.environ.get("SOLANA_RELAYER_BUDGET_S", "600"))
RUN_BUDGET_S = float(os.environ.get("SOLANA_RUN_BUDGET_S", "2400"))


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def relayers() -> list[str]:
    return json.load(open(REGISTRY))["solana_relayers"]


def _process_sigs(client: SolanaClient, store: Store,
                  sigs_chrono: list[dict], deadline: float | None,
                  relayer_deadline: float,
                  relayer: str | None = None) -> tuple[int, bool, tuple]:
    """Fetch + decode + commit a CHRONOLOGICAL list of lite sigs
    ({signature, slot, err}) in SOLANA_CHUNK sub-batches. Txs fetch concurrently
    but commit strictly in order; stop at the first unavailable tx so we resume
    from exactly there (no gap, no skip). Only SOLANA_CHUNK txs are ever resident
    — memory stays flat regardless of how many sigs the window holds.

    Returns (written, complete, last_ok) where `complete` is True only if the
    WHOLE list committed (no unavailable tx, no budget cut) and `last_ok` is the
    (sig, slot) of the last committed signature."""
    written = 0
    last_ok: tuple = (None, None)
    dropped = kept = 0               # M9 spam accounting (see _spam_alert)
    for i in range(0, len(sigs_chrono), SOLANA_CHUNK):
        if time.monotonic() > relayer_deadline:
            return written, False, last_ok
        if deadline is not None and time.monotonic() > deadline:
            return written, False, last_ok
        chunk = sigs_chrono[i:i + SOLANA_CHUNK]
        need = [s["signature"] for s in chunk if s.get("err") is None]
        fetched: dict = {}
        with ThreadPoolExecutor(max_workers=SOLANA_WORKERS) as ex:
            futs = {ex.submit(client.get_transaction, sig): sig for sig in need}
            for fut in as_completed(futs):
                sig = futs[fut]
                try:
                    fetched[sig] = fut.result()
                except SolAuthError:
                    raise                 # one key serves all — abort up to run()
                except Exception:
                    fetched[sig] = None   # transient — treat as not-yet-available
        for s in chunk:
            sig = s["signature"]
            if s.get("err") is None:
                tx = fetched.get(sig)
                if tx is None:
                    # M9: a tx that stays unavailable used to stop this relayer
                    # at the same signature EVERY run, silently, forever (the
                    # frozen-relayer shape). Count it; after POISON_AFTER runs
                    # record it, say so, and step past it so the relayer
                    # un-freezes. Cursor/anchor semantics are unchanged: it is
                    # treated as processed-with-no-rows.
                    label = f"solana:{relayer or '?'}"
                    poison.note(store, label, sig, "unavailable tx (null getTransaction)")
                    if poison.misses(store, label, sig) >= poison.POISON_AFTER:
                        print(f"[sol] POISON {(relayer or '?')[:10]}… sig {sig[:14]}… "
                              f"unavailable for {poison.POISON_AFTER}+ runs — skipping it "
                              "so the relayer un-freezes (recorded in meta)", flush=True)
                        last_ok = (sig, s.get("slot"))
                        continue
                    return written, False, last_ok   # unavailable — stop here
                rows = decode_solana_settlements(tx, sig)
                if rows and relayer:
                    # H5(a) (2026-09-02 red-team): getSignaturesForAddress
                    # returns every tx that merely REFERENCES the relayer
                    # pubkey — including an attacker's tx listing it as a
                    # read-only account, which decoded with the attacker as
                    # facilitator and was inserted as a settlement. Keep a
                    # row only when the tx's fee payer IS the relayer being
                    # walked — the rule backfill_extract_solana.py already
                    # enforces (its dedup line).
                    before = len(rows)
                    rows = [r for r in rows if r.get("facilitator") == relayer]
                    if before and not rows:
                        dropped += 1
                    elif rows:
                        kept += 1
                if rows:
                    written += store.commit_solana_batch(rows)
            last_ok = (sig, s.get("slot"))
    _spam_alert(relayer, dropped, kept)
    return written, True, last_ok


def _spam_alert(relayer, dropped: int, kept: int) -> None:
    """M9: a large share of non-fee-payer txs in a relayer's stream is someone
    spamming its pubkey (budget burn) — make it visible in the journal."""
    total = dropped + kept
    if dropped >= SOLANA_SPAM_ALERT_MIN and total and dropped / total >= SOLANA_SPAM_ALERT_RATIO:
        print(f"[sol] SPAM? {(relayer or '?')[:10]}…: {dropped:,} of {total:,} txs this run "
              f"were not fee-paid by the relayer ({100*dropped//total}%) — someone is "
              "referencing its pubkey; rows dropped, RPC budget spent", flush=True)


def index_relayer(client: SolanaClient, store: Store, relayer: str,
                  bootstrap_pages: int = 1, deadline: float | None = None) -> int:
    """Index one relayer's settlements newer than its cursor, in bounded windows.

    Common case (caught up / small delta): fetch the delta above the cursor in a
    single window and advance the cursor — same behavior as before. Deep-backlog
    case (a relayer days behind): switch to STREAMING BACKFILL — descend from the
    chain head toward the cursor in windows of SOLANA_MAX_WINDOW, one resident at
    a time, holding the descending anchor in solana_cursors so it resumes across
    runs and uses flat memory. The live cursor advances to the head-at-start only
    when the drain reaches the old frontier (collapse). All inserts are
    idempotent, so window order and top/backfill overlap are safe."""
    last_sig, _ = store.get_solana_cursor(relayer)
    bf_before, bf_top = store.get_solana_backfill(relayer)
    start = time.monotonic()
    rdl = start + RELAYER_BUDGET_S           # per-relayer wall-clock deadline
    written = 0

    # FRESH relayer: forward-bootstrap from now (only the most recent page(s),
    # not the whole history) — unchanged. Full history is an explicit backfill.
    if last_sig is None and bf_before is None and bf_top is None:
        recent = client._call("getSignaturesForAddress",
                              [relayer, {"limit": 1000 * bootstrap_pages}])
        if not recent:
            return 0
        chrono = [{"signature": s["signature"], "slot": s.get("slot"),
                   "err": s.get("err")} for s in reversed(recent)]
        w, _ok, last = _process_sigs(client, store, chrono, deadline, rdl, relayer)
        if last[0]:
            store.set_solana_cursor(relayer, last[0], last[1], utcnow())
        return w

    # Not already backfilling: probe the delta above the cursor with one window.
    if bf_before is None and bf_top is None:
        window = client.signatures_window(relayer, until_sig=last_sig,
                                          max_sigs=SOLANA_MAX_WINDOW)
        if not window:
            return 0
        if len(window) < SOLANA_MAX_WINDOW:
            # Whole backlog fits in one window — incremental path (like before).
            chrono = list(reversed(window))
            w, _ok, last = _process_sigs(client, store, chrono, deadline, rdl, relayer)
            if last[0]:
                store.set_solana_cursor(relayer, last[0], last[1], utcnow())
            return w
        # Deep backlog: `window` is the newest SOLANA_MAX_WINDOW sigs = the head
        # slice. Remember its top as the eventual collapse target for last_sig.
        bf_top = {"sig": window[0]["signature"], "slot": window[0]["slot"]}
        w, ok, _last = _process_sigs(client, store,
                                     list(reversed(window)), deadline, rdl, relayer)
        written += w
        # Advance the descending anchor only if the whole window committed;
        # otherwise leave before=None so this window is retried next run.
        bf_before = {"sig": window[-1]["signature"],
                     "slot": window[-1]["slot"]} if ok else None
        store.set_solana_backfill(relayer, bf_before, bf_top, utcnow())

    # Descend toward the old frontier, one bounded window per iteration.
    while time.monotonic() < rdl and (deadline is None
                                      or time.monotonic() < deadline):
        before_sig = bf_before["sig"] if bf_before else None
        window = client.signatures_window(relayer, until_sig=last_sig,
                                          before=before_sig,
                                          max_sigs=SOLANA_MAX_WINDOW)
        short = len(window) < SOLANA_MAX_WINDOW
        if window:
            w, ok, _last = _process_sigs(client, store,
                                         list(reversed(window)), deadline, rdl, relayer)
            written += w
            if not ok:
                break                    # retry this window next run (anchor kept)
        if short:
            # Reached the old frontier — collapse: advance the live cursor to the
            # head-at-start and clear the backfill state.
            store.set_solana_cursor(relayer, bf_top["sig"], bf_top["slot"],
                                    utcnow())
            store.clear_solana_backfill(relayer)
            break
        bf_before = {"sig": window[-1]["signature"], "slot": window[-1]["slot"]}
        store.set_solana_backfill(relayer, bf_before, bf_top, utcnow())
    return written


def run(client: SolanaClient, store: Store) -> None:
    rels = relayers()
    # Attack the MOST-BEHIND relayers first. "Behind" = cursor SLOT far below the
    # chain head, NOT stale updated_at: a high-volume relayer (Dexter/PayAI) gets
    # its cursor touched every run yet stays weeks behind in slot, so sorting by
    # updated_at made it always look fresh and it was never prioritized — it fell
    # 30 days behind while low-volume relayers stayed current (2026-08-28 audit).
    # Sort by last_slot ascending (fresh/absent cursor -> 0, served first).
    slots = dict(store.db.execute(
        "SELECT relayer, last_slot FROM solana_cursors").fetchall())
    rels = sorted(rels, key=lambda r: slots.get(r) or 0)
    print(f"[sol] indexing {len(rels)} relayers (concurrency {SOLANA_WORKERS})")
    deadline = time.monotonic() + RUN_BUDGET_S
    total = 0
    for i, r in enumerate(rels):
        if time.monotonic() > deadline:
            print(f"[sol] run budget {RUN_BUDGET_S:.0f}s reached; {len(rels) - i} "
                  f"relayers deferred to next run (cursors preserved)")
            break
        try:
            n = index_relayer(client, store, r, deadline=deadline)
        except SolAuthError as e:
            # one key serves every relayer — a rejected key can't succeed for
            # the next one, so stop the sweep instead of burning 25 retry loops
            print(f"[sol] ABORT: RPC rejected the API key ({e}). Fix "
                  f"X402_SOLANA_RPC; all cursors preserved, next run resumes.")
            break
        except Exception as e:
            print(f"[sol] relayer {r[:10]} FAILED: {e} (cursor preserved; "
                  f"will resume next run)")
            continue
        total += n
        if n:
            print(f"[sol] {i+1}/{len(rels)} {r[:10]}… +{n} settlements")
    print(f"[sol] done: {total} settlements this run")
    _stamp_coverage_start(store)


def _stamp_coverage_start(store: Store) -> None:
    """Record WHEN Solana entered the dataset + its earliest indexed slot, once.

    Solana was bootstrapped forward at deploy (no prior history), so a snapshot
    showing `solana: 0` before this date means NOT-YET-COVERED, not no-activity.
    This stamp makes that unambiguous for any future aggregate. Idempotent: set
    only on the first run that has Solana rows."""
    if store.get_meta("solana_coverage_start_slot") is not None:
        return
    mn = store.chain_min_block("solana")
    if mn is None:
        return
    store.set_meta("solana_coverage_start_slot", str(mn))
    store.set_meta("solana_coverage_start_date",
                   datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    print(f"[sol] coverage-start stamped: slot {mn} "
          f"@ {datetime.now(timezone.utc).strftime('%Y-%m-%d')}")


def cmd_status(store: Store) -> None:
    st = store.stats(CHAIN)
    cursors = store.db.execute(
        "SELECT relayer,last_slot,updated_at,backfill_before,backfill_top "
        "FROM solana_cursors ORDER BY updated_at DESC").fetchall()
    backfilling = sum(1 for c in cursors if c[3] or c[4])
    print(json.dumps({**st, "relayers_with_cursor": len(cursors),
                      "relayers_backfilling": backfilling}, indent=2))
    for r, slot, ts, bf_before, bf_top in cursors[:12]:
        line = f"  {r[:12]}… slot={slot} @ {ts}"
        if bf_before or bf_top:
            top = json.loads(bf_top) if bf_top else {}
            bef = json.loads(bf_before) if bf_before else {}
            # progress: draining from top slot down toward the frontier (slot)
            line += (f"  [BACKFILL top={top.get('slot')} "
                     f"→ at={bef.get('slot') or 'head'}]")
        print(line)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rpc", default=DEFAULT_RPC)
    ap.add_argument("--to-head", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--db", default=str(DB_PATH))
    args = ap.parse_args()
    store = open_store(Path(args.db))
    if args.status:
        cmd_status(store)
        store.close()
        return
    if args.to_head:
        run(SolanaClient(args.rpc), store)
    else:
        print("specify --to-head or --status")
    store.close()


if __name__ == "__main__":
    main()
