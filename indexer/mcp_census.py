"""MCP x402 census — turn the raw discovery JSONL into feed-ready records.

collectors/mcp_endpoints.py writes one JSONL row per x402-gated tool it found
behind an MCP server (data/collectors/mcp_endpoints/YYYY-MM-DD.jsonl). This
module reads the newest such file and shapes it into the `mcp_x402` section of
the free payTo-integrity feed (indexer/payto_watch.py) — the same
recorded-fact framing as the Bazaar catalog_vs_live section:

  * advertised_payto — the payout wallet the tool's SCHEMA/description claims
    (free tools/list), or None.
  * live_payto — the wallet the tool actually asked for in its UNPAID accepts
    (one free tools/call), or None.
  * mismatch — True only when BOTH are present and differ. A wallet the
    catalog advertised vs the wallet the endpoint itself demands: exactly the
    Bazaar catalog_vs_live signal, sourced from MCP instead.

Discipline (this feeds a public feed): every entry is a recorded fact with a
probe date and both wallets — never an accusation. Absence of a mismatch is
not a clearance (only ~half the endpoints reveal a live payTo to an empty-args
probe; the rest keep their wallet behind input validation until a paid probe).

Pure + fail-soft: a missing dir, an unreadable file, or a malformed line
yields an empty section, never an exception — the rest of the feed must build
even when the MCP discovery pass has never run.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MCP_DIR = ROOT / "data" / "collectors" / "mcp_endpoints"


def _norm(a):
    """Pipeline address rule: EVM lowercased, base58 preserved as-is."""
    if not a or not isinstance(a, str):
        return None
    a = a.strip()
    if not a:
        return None
    return a.lower() if a.startswith(("0x", "0X")) else a


def load_latest(mcp_dir: Path | None = None) -> tuple[list[dict], str | None]:
    """Read the newest YYYY-MM-DD.jsonl in `mcp_dir`. Returns (rows, date) —
    ([], None) if the dir/file is missing or unreadable. Malformed lines are
    skipped individually (one bad line never sinks the file). Defaults to the
    module-level MCP_DIR resolved AT CALL TIME (so a monkeypatch of MCP_DIR,
    and the real path, both take effect)."""
    if mcp_dir is None:
        mcp_dir = MCP_DIR
    try:
        files = sorted(p for p in mcp_dir.glob("*.jsonl") if p.is_file())
    except OSError:
        return [], None
    if not files:
        return [], None
    newest = files[-1]
    rows = []
    try:
        text = newest.read_text()
    except OSError:
        return [], None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows, newest.stem


def build_mcp_section(rows: list[dict]) -> tuple[list[dict], set]:
    """Shape discovery rows into feed entries + the set of wallets to enrich.

    One entry per (endpoint_url, tool_name) gated tool (deduped, newest
    probe wins). Returns (entries, wallets) — wallets is every advertised/live
    payTo, for the caller's seen_onchain enrichment. Error rows and non-gated
    rows are dropped here (they carry no payout fact to publish)."""
    by_key: dict = {}
    for r in rows:
        if not isinstance(r, dict) or not r.get("is_payment_gated"):
            continue
        url = r.get("endpoint_url")
        tool = r.get("tool_name")
        if not url or not tool:
            continue
        key = (url, tool)
        prev = by_key.get(key)
        # newest probe_at wins on duplicate (endpoint, tool)
        if prev is None or str(r.get("probed_at") or "") >= str(
                prev.get("probed_at") or ""):
            by_key[key] = r

    entries, wallets = [], set()
    for (url, tool), r in sorted(by_key.items()):
        adv = _norm(r.get("advertised_payto"))
        live = _norm(r.get("live_payto"))
        if adv:
            wallets.add(adv)
        if live:
            wallets.add(live)
        entries.append({
            "server_name": r.get("server_name"),
            "endpoint_url": url,
            "tool_name": tool,
            "advertised_payto": adv,
            "live_payto": live,
            # a divergence is only a fact when BOTH sides are known
            "mismatch": bool(adv and live and adv != live),
            "network": r.get("network"),
            "price_usd": r.get("price_usd"),
            "markers": r.get("markers") or [],
            "probe_date": r.get("probed_at"),
        })
    # mismatches first (the actionable rows), then the rest by server name
    entries.sort(key=lambda e: (not e["mismatch"],
                                str(e.get("server_name") or "")))
    return entries, wallets
