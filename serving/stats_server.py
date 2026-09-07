"""Live stats service for the merona dashboard.

Serves the dashboard page AND a same-origin /stats.json computed from the live
index (the same Supabase the nightly job writes). It runs the exact
build_x402_scoped the daily snapshot uses — read-only, never mutates anything —
on a background timer, so page loads are instant and the DB is queried at most
once per refresh regardless of how many viewers are open.

Run on the box (reuses the venv + /etc/x402-index.env):
  STATS_PORT=8088 .venv/bin/python serving/stats_server.py
View via an SSH tunnel (ssh -L 8088:localhost:8088 …) or behind your own proxy.
The dashboard falls back to its seeded values if this service is unreachable.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
import time
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "indexer"))
from storage import open_store                      # noqa: E402
from daily_snapshot import (build_dashboard_metrics, SNAP_DIR,  # noqa: E402
                            DASHBOARD_METRICS_KEY)
from index_base import DB_PATH                       # noqa: E402
import verdict_pages                                 # noqa: E402 (serving/verdict_pages.py)
import vocabulary                                     # noqa: E402 (serving/vocabulary.py)

PAGE = ROOT / "dashboard" / "index.html"
MERONA_BASE = os.environ.get("MERONA_PUBLIC_BASE", "https://merona.io")

# Reuse terms + disclaimer carried IN every published data feed, so that when a
# number is scraped or cited the license and the "not advice" notice travel with
# it — the data can't leave the site stripped of its terms (the X-Merona-Notice
# header only rides the HTTP response, not the saved JSON). real-seller-index
# already carried the license; these constants normalise it across all feeds.
FEED_LICENSE = "CC BY 4.0 — free to cite and reuse with attribution to merona"
FEED_TERMS = ("Recorded facts as of a date — informational only, not financial, "
              "legal, or investment advice; a signal to weigh, not a decision to "
              "delegate; may be incomplete, delayed, or inaccurate. Verify before "
              "acting. Use of this data is acceptance of https://merona.io/terms")
# Refresh at a calm cadence — the index moves daily, not by the second, and the
# aggregate queries are heavy — so we don't pile load on the DB. The last good
# result is persisted to disk so a restart (or a busy DB) still serves real
# numbers immediately instead of blanking to the page's seed values.
REFRESH = int(os.environ.get("STATS_REFRESH_S", "300"))
CYCLE_UTC = os.environ.get("CYCLE_UTC", "02:17")


def _deployed_version():
    """The git commit this process is running from — the source of truth for
    'what is actually deployed on the box'. Computed once at import (the running
    code can't change without a restart, and a restart re-imports). Lets the
    morning check compute the deploy gap (origin/dev HEAD vs this) so the
    operator always knows what's committed-but-not-yet-deployed. Best-effort:
    'unknown' if git isn't available."""
    import subprocess
    out = {"commit": "unknown", "committed_at": None, "subject": None}
    try:
        # -c safe.directory: since 2026-09-02 the dashboard runs as x402-web
        # while the checkout is owned by x402; git refuses "dubious
        # ownership" otherwise and version.json went "unknown".
        r = subprocess.run(
            ["git", "-c", f"safe.directory={ROOT}", "-C", str(ROOT), "show",
             "-s", "--format=%H%n%cI%n%s", "HEAD"],
            capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            parts = r.stdout.strip().split("\n", 2)
            out["commit"] = parts[0]
            if len(parts) > 1:
                out["committed_at"] = parts[1]
            if len(parts) > 2:
                out["subject"] = parts[2]
            return out
    except Exception:
        pass
    # no git, or git refused: read .git/HEAD directly — the commit alone is
    # still the fact the morning deploy-gap check needs
    try:
        git_dir = ROOT / ".git"
        head = (git_dir / "HEAD").read_text().strip()
        if head.startswith("ref:"):
            ref = head.split(None, 1)[1]
            p = git_dir / ref
            sha = p.read_text().strip() if p.exists() else None
            if sha is None:
                for line in (git_dir / "packed-refs").read_text().splitlines():
                    if line.endswith(" " + ref):
                        sha = line.split()[0]
                        break
        else:
            sha = head
        if sha:
            out["commit"] = sha
    except Exception:
        pass
    return out


_DEPLOYED = _deployed_version()
_STARTED_AT = __import__("datetime").datetime.now(
    __import__("datetime").timezone.utc).isoformat()
CACHE = ROOT / "serving" / ".stats_cache.json"
_state = {"data": None, "err": None, "ts": 0}

# Bind to loopback by default — a reverse proxy (Caddy) terminates TLS and is the
# only thing that should talk to this process. Override STATS_HOST=0.0.0.0 only
# for a firewalled dev box.  (Security audit LB-2.)
BIND_HOST = os.environ.get("STATS_HOST", "127.0.0.1")
# Trust X-Forwarded-For only when the peer is the local reverse proxy.
TRUST_PROXY = os.environ.get("STATS_TRUST_PROXY", "1") == "1"
# Set EDGE_CF=1 ONLY once Cloudflare fronts Caddy AND the origin firewall admits
# only Cloudflare IPs (deploy/CLOUDFLARE.md): behind CF the real client is
# CF-Connecting-IP, and XFF is either a CF edge IP or client-spoofable.
EDGE_CF = os.environ.get("EDGE_CF", "0") == "1"
# Prefer the read-only serving DSN when configured (audit LB-4); open_store
# falls back to X402_DB_URL when unset.
DB_URL_RO = os.environ.get("X402_DB_URL_RO") or None


class _Bucket:
    """Per-client-IP token bucket — defense-in-depth behind the edge; the real
    rate limiting belongs at Cloudflare/Caddy (audit LB-7)."""
    def __init__(self, rpm, burst):
        self.rate = rpm / 60.0
        self.burst = burst
        self.b = {}
        self.lock = threading.Lock()

    def take(self, ip):
        now = time.monotonic()
        with self.lock:
            if len(self.b) > 20000:                      # prune unconditionally
                cut = now - 3600
                self.b = {k: v for k, v in self.b.items() if v[1] > cut}
                if len(self.b) > 20000:
                    # sub-hour flood of fresh IPs: age prune removed nothing —
                    # hard-cap by keeping the most recently seen half
                    keep = sorted(self.b.items(), key=lambda kv: kv[1][1])
                    self.b = dict(keep[len(keep) // 2:])
            tok, ts = self.b.get(ip, (self.burst, now))
            tok = min(self.burst, tok + (now - ts) * self.rate)
            if tok >= 1.0:
                self.b[ip] = (tok - 1.0, now)
                return True
            self.b[ip] = (tok, now)
            return False


_FEED_PATH = ROOT / "data" / "indexer" / "payto_mismatches.json"
_FEED_CACHE = {"mtime": None, "feed": None}
_FEED_LOCK = threading.Lock()


def _load_feed():
    """Parsed mismatch feed, cached on file mtime — /check answers hundreds
    of lookups per parse instead of re-reading a few hundred KB per query.
    None when the nightly hasn't generated the file yet."""
    try:
        m = _FEED_PATH.stat().st_mtime
    except OSError:
        return None
    with _FEED_LOCK:
        if _FEED_CACHE["mtime"] != m:
            try:
                _FEED_CACHE["feed"] = json.loads(_FEED_PATH.read_text())
                _FEED_CACHE["mtime"] = m
            except Exception:
                return _FEED_CACHE["feed"]   # keep serving last good parse
        return _FEED_CACHE["feed"]


_CHECK_RL = _Bucket(float(os.environ.get("CHECK_RPM", "60")),
                    int(os.environ.get("CHECK_BURST", "10")))

# --- privacy-safe usage counters for the FREE endpoints --------------------
# Route + UTC-day counts ONLY — no IPs, no queries, nothing per-visitor.
# Deliberate: the free check is anonymous by design, so usage must be
# provable without being surveillable. Flushed by the refresher thread;
# read by the nightly health digest. 30-day window.
# Lives in serving/, NOT data/indexer/, on purpose. The unit runs with
# ProtectSystem=strict and grants ReadWritePaths=serving only — data/indexer
# holds published evidence (wash flags, the mismatch feed, snapshots) and the
# internet-facing service must not be able to rewrite it. An index whose whole
# claim is "recompute this yourself" cannot have its web server holding a pen
# over the exhibits. This counter is serving telemetry, so it belongs here.
_USE_PATH = ROOT / "serving" / "free_usage.json"
_USE_LOCK = threading.Lock()
_USE = {"days": None, "dirty": False, "warned": False}


_HEAD_TLS = threading.local()    # set while a HEAD is being served (L2)


def _use_bump(route: str) -> None:
    if getattr(_HEAD_TLS, "active", False):
        return                   # a HEAD from an uptime monitor is not usage
    try:
        with _USE_LOCK:
            if _USE["days"] is None:
                try:
                    _USE["days"] = json.loads(_USE_PATH.read_text())
                except Exception:
                    _USE["days"] = {}
            day = datetime.now(timezone.utc).date().isoformat()
            d = _USE["days"].setdefault(day, {})
            d[route] = d.get(route, 0) + 1
            _USE["dirty"] = True
    except Exception:
        pass                     # counting must never break serving


def _use_flush() -> None:
    # Failures used to be swallowed silently, which cost an evening: the file
    # simply never appeared and there was nothing anywhere to say why. Serving
    # still must never break on a counter, so we keep catching — but we say so
    # once, and we say where we were trying to write.
    try:
        with _USE_LOCK:
            if not _USE["dirty"] or _USE["days"] is None:
                return
            _USE["days"] = dict(sorted(_USE["days"].items())[-30:])
            tmp = _USE_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(_USE["days"], indent=1, sort_keys=True))
            tmp.replace(_USE_PATH)
            _USE["dirty"] = False
            _USE["warned"] = False
    except Exception as e:
        if not _USE.get("warned"):
            _USE["warned"] = True
            print(f"[stats] usage counters NOT persisting to {_USE_PATH}: "
                  f"{type(e).__name__}: {e}", flush=True)
_PROBE_RL = _Bucket(float(os.environ.get("PROBE_RPM", "30")),
                    float(os.environ.get("PROBE_BURST", "10")))
# --- findings: the public record ------------------------------------------
# Slug -> repo path, FIXED map (request paths never reach the filesystem).
# Only documents that ship in the public repo may appear here — this is the
# same set the public-release allowlist publishes.
_DOC_SLUGS = {
    "headline":       "docs/report/headline_finding.md",
    "coverage":       "docs/report/cross_chain_coverage_2026-08.md",
    "census-gap":     "docs/report/census_gap.md",
    "claims":         "docs/report/claims_vs_chains.md",
    "service-census": "docs/report/service_census_2026-07.md",
    "tempo":          "docs/report/tempo_measured.md",
    "wash-spec":      "docs/WASH_V3_SPEC.md",
    "revisions":      "docs/SCORE_REVISIONS.md",
}

# Curated feed entries for /feed.xml (slug, ISO date, kind, title, summary).
# Mismatch items are appended live from the nightly feed at request time.
    # 2026-08-12: the "$143,926 -> ~$1" Polygon correction item was removed
    # here to match d81e1a9 (which pulled the narrative from findings/docs
    # but missed this list): its doc was deleted, its link 404'd, and the
    # ~$1 figure itself was later superseded ($32,765 after the
    # wash_scores_once restatement) — the feed was republishing a retracted
    # number nightly.
_FINDINGS = [
    ("headline", "2026-07-28", "FINDING",
     "The ~100x mirage: raw feed vs what actually settles",
     "On Base in July the raw EIP-3009 stream ran $64.5M against ~$332K of "
     "clean x402 settlement."),
    ("coverage", "2026-08-03", "AUDIT",
     "Cross-chain coverage: Arbitrum, Avalanche, Optimism",
     "What merona can and cannot attribute on the unattributed chains, and "
     "why they are watched but unscored."),
    ("census-gap", "2026-07-13", "FINDING",
     "The census gap: listed vs settling",
     "Most cataloged x402 endpoints have never seen a real payment."),
    ("wash-spec", "2026-08-02", "METHOD",
     "Wash detection v3: cycles of any length",
     "SCC decomposition plus net-flow balance — how funded loops get "
     "flagged, and what earlier filters could not see."),
    ("revisions", "2026-08-05", "METHOD",
     "Score revisions: every rubric change, dated",
     "Including evidence-tiered letter grades: unrated below 7 observed "
     "days, provisional to 14, verified beyond."),
    # A full page (dashboard/delivery.html), not a /docs/*.md reader entry —
    # no data-slug card interception, no _DOC_SLUGS mapping. The 6th tuple
    # element overrides the default findings#slug link with the real page.
    ("delivery-audit", "2026-08-14", "AUDIT",
     "The paid delivery audit — settled is not delivered",
     "merona pays catalog endpoints their listed price with a real wallet "
     "and publishes the mechanical outcome: a 402 challenge proves a "
     "paywall, only payment proves delivery.",
     "https://merona.io/delivery"),
]


def _xml(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _rfc822(iso_day: str) -> str:
    try:
        d = datetime.strptime(iso_day[:10], "%Y-%m-%d")
        return d.strftime("%a, %d %b %Y 00:00:00 GMT")
    except Exception:
        return "Thu, 01 Jan 2026 00:00:00 GMT"


def _build_rss() -> bytes:
    items = []
    for entry in _FINDINGS:
        slug, day, kind, title, summary = entry[:5]
        # optional 6th element: a real page instead of the default
        # findings#slug in-page reader link (see delivery-audit above)
        link = entry[5] if len(entry) > 5 else f"https://merona.io/findings#{slug}"
        items.append((day, f"""  <item>
    <title>[{_xml(kind)}] {_xml(title)}</title>
    <link>{_xml(link)}</link>
    <guid isPermaLink="false">merona-finding-{_xml(slug)}</guid>
    <pubDate>{_rfc822(day)}</pubDate>
    <description>{_xml(summary)}</description>
  </item>"""))
    # live payTo mismatches from the nightly feed (recorded facts, not
    # accusations — same in-band framing as the JSON)
    try:
        feed = json.loads((ROOT / "data" / "indexer" /
                           "payto_mismatches.json").read_text())
        for e in (feed.get("catalog_vs_live") or [])[:50]:
            res = str(e.get("resource") or "")[:200]
            day = str(e.get("probe_date") or "")[:10]
            adv = str(e.get("advertised_payto") or "")[:64]
            live = ", ".join(str(x)[:64] for x in
                             (e.get("live_paytos") or [])[:4])
            items.append((day, f"""  <item>
    <title>payTo mismatch: {_xml(res)}</title>
    <link>https://merona.io/mismatches</link>
    <guid isPermaLink="false">merona-mismatch-{_xml(res)}-{_xml(adv)}</guid>
    <pubDate>{_rfc822(day)}</pubDate>
    <description>Catalog advertises {_xml(adv)}; endpoint is asking {_xml(live)}. Recorded facts, not accusations — payout-address integrity is one signal, not a guarantee.</description>
  </item>"""))
    except Exception:
        pass
    items.sort(key=lambda x: x[0], reverse=True)
    body = "\n".join(x[1] for x in items)
    rss = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
<channel>
  <title>merona — x402 settlement index</title>
  <link>https://merona.io/findings</link>
  <description>Findings, corrections and payTo-integrity mismatches from the independent x402 settlement index. Recorded facts, not accusations.</description>
  <language>en</language>
{body}
</channel>
</rss>
"""
    return rss.encode()


# In-memory page cache (mtime-checked) so we don't re-read 130KB per request.
_page_cache = {"bytes": None, "mtime": 0}


def _page_bytes():
    try:
        m = PAGE.stat().st_mtime
        if _page_cache["bytes"] is None or m != _page_cache["mtime"]:
            _page_cache["bytes"] = PAGE.read_bytes()
            _page_cache["mtime"] = m
        return _page_cache["bytes"]
    except Exception:
        return b"dashboard/index.html not found"



# M3 (2026-09-02 red-team): with EDGE_CF=1, CF-Connecting-IP was trusted for
# ANY loopback-forwarded request — a direct-to-origin client could rotate it
# and exhaust nothing. Caddy appends the REAL peer as the last XFF entry, so
# the header is honoured only when that peer sits inside the Cloudflare
# ranges (CF_RANGES_FILE, written by deploy/firewall.sh --cf-only). No file →
# no CF trust (fall back to the real peer), never the other way round.
CF_RANGES_FILE = os.environ.get("CF_RANGES_FILE", "/etc/x402-cf-ranges.txt")
_CF_NETS: dict = {"loaded": False, "nets": []}


def _cf_nets():
    if not _CF_NETS["loaded"]:
        _CF_NETS["loaded"] = True
        try:
            import ipaddress
            nets = []
            for ln in open(CF_RANGES_FILE).read().split():
                try:
                    nets.append(ipaddress.ip_network(ln.strip(), strict=False))
                except ValueError:
                    pass
            _CF_NETS["nets"] = nets
        except Exception:
            _CF_NETS["nets"] = []
    return _CF_NETS["nets"]


def _peer_is_cloudflare(addr: str) -> bool:
    try:
        import ipaddress
        ip = ipaddress.ip_address(addr.strip())
    except Exception:
        return False
    return any(ip in n for n in _cf_nets())


def _forwarded_client(headers, peer: str) -> str:
    """Client IP behind the trusted local proxy: CF-Connecting-IP only when
    EDGE_CF is on AND the real peer (rightmost XFF hop) is a Cloudflare
    address; otherwise that rightmost hop; otherwise the socket peer."""
    xff = headers.get("X-Forwarded-For")
    real = xff.split(",")[-1].strip()[:45] if xff else peer
    if EDGE_CF:
        cf = headers.get("CF-Connecting-IP")
        if cf and _peer_is_cloudflare(real):
            return cf.strip()[:45]
    return real

def _client_ip(handler):
    peer = handler.client_address[0]
    if TRUST_PROXY and peer in ("127.0.0.1", "::1"):
        return _forwarded_client(handler.headers, peer)
    return peer


def _fmt_date(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).strftime("%d %b")
    except Exception:
        try:
            return datetime.strptime(s[:10], "%Y-%m-%d").strftime("%d %b")
        except Exception:
            return None


def _db_metrics(store):
    """The DB-heavy half of the payload: prefer the blob the nightly run
    precomputed into meta (instant, no scan). Only if it's missing do we run the
    aggregates live — bounded by a statement timeout so a busy DB fails fast to
    the last-good cache instead of hanging every viewer."""
    stored = store.get_meta(DASHBOARD_METRICS_KEY)
    if stored:
        try:
            return json.loads(stored) if isinstance(stored, str) else stored
        except Exception:
            pass
    try:
        if store.PH == "%s":
            store.db.execute("SET statement_timeout='90000'")   # generous but bounded
            store.db.commit()
    except Exception:
        pass
    return build_dashboard_metrics(store)


def _pulse_age_seconds():
    """Seconds since the newest per-chain live-pulse tick, or None when the
    pulse file is absent/unparseable on this host."""
    try:
        lp = ROOT / "serving" / "live_pulse.json"
        if not lp.exists():
            return None
        data = json.loads(lp.read_text())
        newest = None
        for v in data.values():
            if isinstance(v, dict) and v.get("updated"):
                try:
                    t = datetime.fromisoformat(
                        str(v["updated"]).replace("Z", "+00:00"))
                    if t.tzinfo is None:
                        t = t.replace(tzinfo=timezone.utc)
                    ts = t.timestamp()
                    newest = ts if newest is None else max(newest, ts)
                except Exception:
                    pass
        if newest is None:
            return None
        return max(0, int(datetime.now(timezone.utc).timestamp() - newest))
    except Exception:
        return None


def compute():
    store = open_store(url=DB_URL_RO, init_schema=False)
    try:
        m = _db_metrics(store)
        chains = m["chains"]
        # serve the raw ISO since-dates; the front-end (fmtSince) renders them
        # as "04 July 2026". Do NOT _fmt_date here — that produced "04 Jul" (no
        # year), which the front-end can't reparse, so it flashed the correct
        # date then reverted to the short string.
        since = m.get("since", {})

        # snapshot identity for the homepage ("snapshot #N (date)"): the COUNT
        # of COMPLETED snapshots — dirs carrying snapshot_meta.json, the
        # completion marker daily_snapshot writes last. A missed night must
        # never inflate the number, and neither may a FAILED one: 2026-08-22's
        # disk-full run left a truncated CSV in a meta-less dir, and counting
        # bare dirs published it as snapshot #47.
        dates = sorted(p.name for p in SNAP_DIR.iterdir()
                       if p.is_dir() and (p / "snapshot_meta.json").exists()
                       ) if SNAP_DIR.exists() else []
        last = dates[-1] if dates else None
        snapshots = {"count": len(dates), "latest": last}
        fresh = True
        if last:
            try:
                fresh = datetime.strptime(last, "%Y-%m-%d").date() >= (
                    datetime.now(timezone.utc).date() - timedelta(days=1))
            except Exception:
                fresh = True
        cycle = {"snapshot_count": len(dates), "next": CYCLE_UTC,
                 "last_date": (f"{_fmt_date(last)} {CYCLE_UTC} UTC" if last else None)}

        enr_ok = all(chains[c]["enriched"] > 0.9 for c in chains
                     if chains[c].get("scopable") and "settlements" in chains[c])
        # database light = the metrics blob the site is actually serving is
        # recent (the nightly wrote it within 36h). rpc light = the live-pulse
        # tick (which reads the chain RPCs) is recent. Both used to be the
        # literal string "good" — a dead light, not a measurement.
        db_light = "warn"
        try:
            _ma = m.get("generated_at")
            if _ma:
                _t = datetime.fromisoformat(str(_ma).replace("Z", "+00:00"))
                if _t.tzinfo is None:
                    _t = _t.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) - _t <= timedelta(hours=36):
                    db_light = "good"
        except Exception:
            db_light = "warn"
        _pa = _pulse_age_seconds()
        rpc_light = ("unknown" if _pa is None
                     else ("good" if _pa <= 3 * 3600 else "warn"))
        health = {"database": db_light, "rpc": rpc_light,
                  "enrichment": "good" if enr_ok else "warn",
                  "indexer": "good" if fresh else "warn",
                  "timer": "good" if fresh else "warn",
                  "db_size": m.get("db_size")}
        # Box disk, self-reported. The morning IT agent audits outside-in
        # (no SSH) and had NO way to see the disk — which is how the box hit
        # 100% on 2026-08-22 and truncated a snapshot while IT called the
        # morning green. This server runs ON the box, so it publishes the one
        # number nobody could watch. IT reds at >=92%, yellows at >=85%.
        try:
            _du = shutil.disk_usage("/")
            health["box_disk_pct"] = round(_du.used / _du.total * 100, 1)
            health["box_disk_free_gb"] = round(_du.free / 1e9, 1)
        except Exception:
            pass
        # exact archive counts recorded by analytics/verify_shards.sh — the
        # dashboard's historical-ledger line renders these when present and
        # falls back to its static (anchored) numbers when absent
        ledger = None
        try:
            lp = ROOT / "data" / "indexer" / "archive_ledger.json"
            if lp.exists():
                ledger = json.loads(lp.read_text())
        except Exception:
            ledger = None
        # Tempo is a dated whole-chain MEASUREMENT (a band), not a live meter.
        # The page carries Finding No 002's numbers as static fallback; this
        # file, written by a future re-measurement run, moves the date forward.
        tempo = None
        try:
            tp = ROOT / "data" / "indexer" / "tempo_measured.json"
            if tp.exists():
                tempo = json.loads(tp.read_text())
        except Exception:
            tempo = None
        # In-band basis labels for the raw-vs-scoped split. A chain merona
        # can't scope yet publishes ONLY superset_* fields — the raw EIP-3009
        # transfer superset, which dwarfs scoped x402 volume (Arbitrum's raw
        # superset is ~$2.4B against a ~$1.9M scoped total). Without a label
        # in the JSON itself, an outside reader — or our own marketing agent,
        # which is how this was caught on 2026-08-21 — mistakes superset for
        # chain volume and the figures read as corrupted. Label every row so
        # the number can never travel without its meaning.
        for _ch, _row in chains.items():
            if not isinstance(_row, dict) or _row.get("unavailable"):
                continue
            if "volume_usd" in _row:
                _row.setdefault("basis", "x402_scoped")
            elif "superset_volume_usd" in _row:
                _row.setdefault("basis", "eip3009_superset_raw")
                _row.setdefault("note", "raw EIP-3009 transfer superset — "
                                "not x402-scoped; excluded from all totals")
        return {"generated_at": datetime.now(timezone.utc).isoformat(),
                "metrics_at": m.get("generated_at"),
                "chains": chains,
                "chains_note": "rows with basis=eip3009_superset_raw are the "
                               "raw transfer superset for chains merona does "
                               "not yet scope to x402; totals sum scoped "
                               "chains only",
                "since": since, "snapshots": snapshots,
                "totals": m.get("totals", {}),
                "instr": m.get("instr") or {},
                # Real Seller Index — the nightly precompute's per-chain tier
                # ladder (see daily_snapshot.build_seller_index). This dict is
                # hand-curated (not `**m`), so a new blob key is silently
                # dropped unless surfaced here explicitly; None when the
                # nightly hasn't regenerated it yet, and the dashboard hides
                # the section on a missing key.
                "seller_index": m.get("seller_index"),
                "ledger": ledger, "tempo": tempo,
                "cycle": cycle, "health": health,
                "license": FEED_LICENSE, "terms": FEED_TERMS}
    finally:
        store.close()


def build_seller_index_feed(stats: dict) -> dict | None:
    """Maps the cached stats blob (compute()'s return shape) to the public,
    citable Real Seller Index feed served at /real-seller-index.json — the
    machine twin of the /real-seller-index page. Pure dict-in/dict-out on
    purpose (no DB, no filesystem, no clock): unit-testable on a synthetic
    blob, and the exact function GET /real-seller-index.json calls on the
    live cache.

    WHY this exists: a number gets cited when it is stable (a fixed shape),
    fresh (dated), named (methodology attached), and checkable (links to a
    verifier). A dashboard accordion chip is none of those to an outside
    reader — a journalist or an aggregator (DefiLlama, x402scan) can't link
    to a chip. This is the linkable, machine-consumable form of the same
    number.

    Returns None when the blob carries no seller_index at all — the nightly
    hasn't produced one yet, or its precompute failed (see
    daily_snapshot.build_seller_index, which is best-effort and non-fatal) —
    so the route answers 503 instead of ever inventing numbers.
    """
    if not isinstance(stats, dict):
        return None
    si = stats.get("seller_index")
    if not isinstance(si, dict):
        return None
    tiers_by_chain = si.get("tiers")
    if not isinstance(tiers_by_chain, dict):
        return None

    # Prefer the nightly's own as-of timestamp (metrics_at, set once per
    # precompute) over generated_at (this process's last refresh) — the
    # citation should date the DATA, not the last time this box happened to
    # poll it.
    as_of = stats.get("metrics_at") or stats.get("generated_at")
    as_of_date = (as_of[:10] if isinstance(as_of, str) and len(as_of) >= 10
                  else (as_of or "unknown"))

    def _n(v):
        try:
            return f"{int(v):,}"
        except Exception:
            return "—"                     # em dash: number unavailable

    # Base is the primary chain (see daily_snapshot._SELLER_INDEX_CHAINS);
    # the headline citation quotes its "active"/"any" tiers specifically,
    # same two numbers the dashboard's accordion headline+caption already
    # lead with (applySellerIndex in dashboard/index.html).
    base_tiers = tiers_by_chain.get("base") or []
    by_tier = {t.get("tier"): t for t in base_tiers if isinstance(t, dict)}
    active_n = (by_tier.get("active") or {}).get("sellers")
    any_n = (by_tier.get("any") or {}).get("sellers")

    citation = (f"merona Real Seller Index, {as_of_date}: {_n(active_n)} "
                f"active x402 sellers on Base ({_n(any_n)} addresses ever "
                f"paid). merona.io/real-seller-index")

    return {
        "name": "merona Real Seller Index",
        "version": "1",
        "as_of": as_of,
        "scope": ("x402-scoped: settlements via registered x402 "
                  "facilitators only; distinct external payers exclude "
                  "self-pay; lifetime USDC volume"),
        # Only chains actually present in the blob — a new blob key (or a
        # chain the nightly hasn't scored yet) is never silently invented
        # here, same discipline compute() uses for the blob itself.
        "chains": {ch: {"tiers": t} for ch, t in tiers_by_chain.items()},
        "citation": citation,
        "license": FEED_LICENSE,
        "terms": FEED_TERMS,
        "links": {
            "page": "https://merona.io/real-seller-index",
            "methodology": "https://merona.io/real-seller-index#method",
            "dashboard": "https://merona.io",
            "anchors": "https://github.com/jywy78kgrf-create/merona-anchors",
            "verify": "https://github.com/jywy78kgrf-create/merona/tree/main/conformance",
        },
    }


# ---- probe: live, indexed lookups only ------------------------------------
# Address/tx/seller lookups are bounded index seeks (PK on tx_hash; the
# (chain,seller) / (chain,facilitator) covering indexes). The substring
# search over endpoint_url / domain is a LIKE '%q%', which needs the pg_trgm
# GIN indexes (ix_*_trgm, from deploy/migrations/2026-07-19-probe-trgm.sql) to
# be an index seek rather than a scan. statement_timeout (set on the probe
# connection) is the backstop so a query that still goes wide is cancelled
# fast instead of hanging.
REGISTRY = ROOT / "data" / "indexer" / "relayer_registry.json"


def _status_payload():
    """Self-audit metrics for the public /status page. Every field is read from
    a real source on this host, or reported null with a note — this function
    NEVER fabricates a number (that would be the exact opposite of the page's
    point). Fields: paid-probe spend + count (attest/payprobe receipts ledger),
    completed nightly snapshots (a missed night shows as a gap), live-pulse age,
    root-disk headroom (the 2026-08-22 incident metric), and privacy-safe free-
    endpoint usage."""
    import shutil
    now = time.time()
    out = {"generated": int(now), "fields": {}}

    def _f(name, value, unit=None, note=None):
        out["fields"][name] = {"value": value, "unit": unit, "note": note}

    # paid delivery probes: sum amount_base_units on paid rows (see attest/payprobe.py)
    try:
        led = ROOT / "data" / "indexer" / "payprobe" / "receipts.jsonl"
        if led.exists():
            paid_units, paid_n, last_ts = 0, 0, None
            for line in led.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if row.get("paid"):
                    paid_units += int(row.get("amount_base_units") or 0)
                    paid_n += 1
                    if row.get("ts"):
                        last_ts = row.get("ts")
            _f("probe_spend_usdc", round(paid_units / 1_000_000, 4), "USDC",
               "settled paid delivery probes, all-time, from the receipts ledger")
            _f("probes_paid", paid_n, "count",
               ("last %s" % last_ts) if last_ts else None)
        else:
            _f("probe_spend_usdc", None, "USDC", "no receipts ledger on this host")
            _f("probes_paid", None, "count", None)
    except Exception:
        _f("probe_spend_usdc", None, "USDC", "unavailable")
        _f("probes_paid", None, "count", "unavailable")

    # completed nightly snapshots (same completion marker the homepage counts)
    try:
        dates = sorted(p.name for p in SNAP_DIR.iterdir()
                       if p.is_dir() and (p / "snapshot_meta.json").exists()
                       ) if SNAP_DIR.exists() else []
        _f("snapshots_completed", len(dates), "count",
           ("latest %s" % dates[-1]) if dates else "none yet")
    except Exception:
        _f("snapshots_completed", None, "count", "unavailable")

    # live-pulse freshness — per-chain "updated" ISO timestamps (base/polygon)
    try:
        lp = ROOT / "serving" / "live_pulse.json"
        if lp.exists():
            data = json.loads(lp.read_text())
            from datetime import datetime
            newest = None
            for v in data.values():
                if isinstance(v, dict) and v.get("updated"):
                    try:
                        t = datetime.fromisoformat(v["updated"]).timestamp()
                        newest = t if newest is None else max(newest, t)
                    except Exception:
                        pass
            age = int(now - newest) if newest is not None else None
            _f("pulse_age_seconds", age, "s",
               "since the most recent per-chain live-pulse tick" if age is not None
               else "pulse file present, no parseable timestamp")
        else:
            _f("pulse_age_seconds", None, "s", "no pulse file on this host")
    except Exception:
        _f("pulse_age_seconds", None, "s", "unavailable")

    # root disk headroom — a full disk truncated snapshot #47 on 2026-08-22
    try:
        du = shutil.disk_usage("/")
        _f("disk_used_pct", round(du.used / du.total * 100, 1), "%",
           "root filesystem; a full disk truncated a snapshot on 2026-08-22")
    except Exception:
        _f("disk_used_pct", None, "%", "unavailable")

    # privacy-safe free-endpoint usage counters
    try:
        fu = ROOT / "serving" / "free_usage.json"
        if fu.exists():
            _f("free_usage", json.loads(fu.read_text()), None,
               "privacy-safe counts of free-endpoint hits")
        else:
            _f("free_usage", None, None, "no usage counters on this host")
    except Exception:
        _f("free_usage", None, None, "unavailable")

    return out


# --- verdict permalinks: cached group-by-wallet over the delivery audit ------
_DELIV_PATH = ROOT / "serving" / "delivery_audit.json"
_deliv_cache: dict = {"mtime": None, "groups": None, "as_of": None}


def _delivery_groups():
    """(groups, as_of) from serving/delivery_audit.json, cached by mtime.
    (None, None) when the audit is absent/unreadable — routes then 404/503
    instead of inventing pages. Never fabricates."""
    try:
        st = _DELIV_PATH.stat()
    except OSError:
        return None, None
    if _deliv_cache["mtime"] != st.st_mtime:
        try:
            audit = json.loads(_DELIV_PATH.read_text())
        except Exception:
            return None, None
        as_of = str(audit.get("generated_at") or "")[:10] or "unknown"
        _deliv_cache.update(mtime=st.st_mtime,
                            groups=verdict_pages.group_by_wallet(audit),
                            as_of=as_of)
    return _deliv_cache["groups"], _deliv_cache["as_of"]


PROBE_CHAINS = ("base", "polygon", "solana", "avalanche", "optimism", "arbitrum")
_probe = {"store": None, "lock": threading.Lock(), "registry": None}

_HEX_TX = re.compile(r"^0x[0-9a-fA-F]{64}$")
_HEX_ADDR = re.compile(r"^0x[0-9a-fA-F]{40}$")
_B58 = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


def _registry():
    if _probe["registry"] is None:
        try:
            r = json.loads(REGISTRY.read_text())
            # curated facilitators are already merged into `facilitators` by the
            # registry builder; `curated_facilitators` is just the list of names.
            fac = dict(r.get("facilitators") or {})
            cur = r.get("curated_facilitators")
            if isinstance(cur, dict):
                fac.update(cur)
            _probe["registry"] = fac
        except Exception:
            _probe["registry"] = {}
    return _probe["registry"]


def _probe_store():
    if _probe["store"] is None:
        s = open_store(url=DB_URL_RO, init_schema=False)
        try:
            if s.PH == "%s":
                # Autocommit: the probe issues read-only SELECTs. Without it the
                # connection sits idle *inside an open transaction* between
                # probes; the server (Supabase) then kills it on
                # idle_in_transaction_session_timeout, so the NEXT probe hits a
                # dead connection and fails fast. Autocommit means no dangling
                # txn — each SELECT stands alone.
                s.db.autocommit = True
                # Bounded so a pathological query can't hold the shared
                # connection: a probe answers fast or not at all (the client
                # falls back gracefully). Low enough that the user sees the
                # fallback in ~2.5s instead of hanging for 10s.
                s.db.execute("SET statement_timeout='2500'")
        except Exception:
            pass
        _probe["store"] = s
    return _probe["store"]


def _usd(v):
    try:
        return f"${int(v) / 1e6:,.2f}"
    except Exception:
        return "$?"


def _short(a, n=6):
    return a if len(a) <= 13 else f"{a[:n]}…{a[-4:]}"


def _trust_of(s, chain, addr):
    """Latest payment-grounded trust score for a (chain, seller), or None."""
    try:
        r = s.db.execute(s.q(
            "SELECT score, grade, provisional FROM seller_scores "
            "WHERE seller=? AND chain=? ORDER BY measured_date DESC LIMIT 1"),
            (addr, chain)).fetchone()
        if r and r[0] is not None:
            return f"trust {r[1]} {r[0]:.0f}" + ("*" if r[2] else "")
    except Exception:
        pass
    return None


def _seller_rows(s, addr):
    out = []
    for ch in PROBE_CHAINS:
        r = s.db.execute(s.q(
            "SELECT COUNT(*), COALESCE(SUM(amount),0), MIN(block_timestamp), "
            "MAX(block_timestamp) FROM settlements WHERE chain=? AND seller=?"),
            (ch, addr)).fetchone()
        if r and r[0]:
            first = datetime.fromtimestamp(r[2], timezone.utc).strftime("%d %b") if r[2] else "?"
            last = datetime.fromtimestamp(r[3], timezone.utc).strftime("%d %b") if r[3] else "?"
            trust = _trust_of(s, ch, addr)
            out.append({"label": _short(addr), "tag": f"seller · {ch}",
                        "amt": f"{r[0]:,} setts · {_usd(r[1])} · {first}–{last}"
                               + (f" · {trust}" if trust else "")})
    return out


def _fac_totals(s):
    """Nightly-precomputed facilitator totals (probe_facilitator_totals meta).
    The probe must NEVER live-aggregate a facilitator's settlement rows — a big
    relayer (Coinbase on base: 8M+ rows) blows the statement timeout. Cached in
    process for 15 min."""
    now = time.monotonic()
    cached = _probe.get("fac_totals")
    if cached and now - cached[0] < 900:
        return cached[1]
    data = {"by_facilitator": {}, "by_address": {}}
    try:
        raw = s.get_meta("probe_facilitator_totals")
        if raw:
            data = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        pass
    _probe["fac_totals"] = (now, data)
    return data


def _tempo_bundle():
    """Combined Tempo index payload for the /tempo page — band + headline +
    overview + extras + recent daily series, read from tempo/results/ (the
    box-written outputs of tempo/analyze_tempo.py + tempo/band.py). Cached by
    the newest file mtime, so a fresh box run shows without a restart. Any
    missing file becomes null, never a fabricated section. Presentation-separate
    from the x402 index by design (tempo/BRIEF.md QUARANTINE RULE): different
    methodology, never summed with the x402 figures."""
    base = ROOT / "tempo" / "results"
    files = {"band": "band.json", "headline": "headline.json",
             "overview": "overview.json", "extras": "tempo_extras.json",
             "daily": "daily_active_agents.json"}
    try:
        mtime = max((base / f).stat().st_mtime
                    for f in files.values() if (base / f).exists())
    except ValueError:
        mtime = 0.0
    cached = _probe.get("tempo_bundle")
    if cached and cached[0] == mtime:
        return cached[1]
    out = {}
    for key, fn in files.items():
        try:
            out[key] = json.loads((base / fn).read_text())
        except Exception:
            out[key] = None
    # keep the payload light: only the most recent stretch of the daily series
    if isinstance(out.get("daily"), list):
        out["daily"] = out["daily"][-180:]
    _probe["tempo_bundle"] = (mtime, out)
    return out


def _leaderboard_payload():
    """The wash-adjusted facilitator leaderboard, aggregated from the nightly
    'facilitator_leaderboard' meta (indexer/wash.py build_facilitator_board).
    Each facilitator's clean volume is summed across chains, ranked by clean
    volume, with clean_ratio = clean / x402-scoped. Cached 15 min in-process.
    Returns an empty facilitators list (never a fabricated one) if the nightly
    hasn't produced the meta yet."""
    now = time.monotonic()
    cached = _probe.get("leaderboard")
    if cached and now - cached[0] < 900:
        return cached[1]
    out = {"as_of": None, "method_version": None, "regime": None,
           "chains": [], "facilitators": [],
           "license": FEED_LICENSE, "terms": FEED_TERMS,
           "note": ("Ranked by CLEAN (wash-adjusted) settlement volume: "
                    "flagged sellers, single-payer concentration, and self-pay "
                    "removed. clean_ratio = clean / x402-scoped. Recorded facts "
                    "as of the date, recomputable from public data. A "
                    "measurement of who moves real settlement, not a "
                    "recommendation or a warning about anyone.")}
    try:
        # Under the probe lock: the shared connection's error path in probe()
        # closes and nulls it, and unlocked lazy-init can race a duplicate
        # connection (2026-08-27 review). Behind a 15-min cache, contention
        # is negligible; correctness isn't.
        with _probe["lock"]:
            s = _probe_store()
            raw = s.get_meta("facilitator_leaderboard")   # wash.FACILITATOR_BOARD_KEY
        meta = (json.loads(raw) if isinstance(raw, str) else raw) if raw else None
        if meta:
            rows = []
            for name, chains in (meta.get("by_facilitator") or {}).items():
                cv = round(sum(c.get("clean_volume_usd", 0)
                               for c in chains.values()), 2)
                cn = sum(c.get("clean_settlements", 0) for c in chains.values())
                sv = round(sum(c.get("scoped_volume_usd", 0)
                               for c in chains.values()), 2)
                sn = sum(c.get("scoped_settlements", 0) for c in chains.values())
                rows.append({
                    "facilitator": name,
                    "clean_volume_usd": cv, "clean_settlements": cn,
                    "scoped_volume_usd": sv, "scoped_settlements": sn,
                    "clean_ratio": (round(cv / sv, 4) if sv > 0 else None),
                    "by_chain": chains})
            rows.sort(key=lambda r: (r["clean_volume_usd"],
                                     r["clean_settlements"]), reverse=True)
            out.update({"as_of": meta.get("date"),
                        "method_version": meta.get("method_version"),
                        "regime": meta.get("regime"),
                        "chains": meta.get("chains") or [],
                        "facilitators": rows})
    except Exception:
        pass
    _probe["leaderboard"] = (now, out)
    return out


def _facilitator_rows(s, addr):
    out = []
    by_addr = _fac_totals(s).get("by_address") or {}
    for ch in PROBE_CHAINS:
        # registry relayers come from the precompute (constant-time; the live
        # aggregate below would time out on the big ones)
        hit = (by_addr.get(ch) or {}).get(addr if ch == "solana" else addr.lower())
        if hit:
            out.append({"label": _short(addr), "tag": f"relayer · {ch}",
                        "amt": f"{hit[0]:,} setts relayed · {_usd(hit[1])}"})
            continue
        # non-registry address: live lookup, cheap unless it relayed millions —
        # then statement_timeout cancels it and the caller's isolation keeps
        # the rest of the probe response intact
        r = s.db.execute(s.q(
            "SELECT COUNT(*), COALESCE(SUM(amount),0) FROM settlements "
            "WHERE chain=? AND facilitator=?"), (ch, addr)).fetchone()
        if r and r[0]:
            out.append({"label": _short(addr), "tag": f"relayer · {ch}",
                        "amt": f"{r[0]:,} setts relayed · {_usd(r[1])}"})
    return out


def _tx_rows(s, txh):
    rows = s.db.execute(s.q(
        "SELECT chain, seller, payer, amount, block_number, facilitator "
        "FROM settlements WHERE tx_hash=?"), (txh,)).fetchall()
    return [{"label": _short(txh, 8), "tag": f"tx · {r[0]} · block {r[4]:,}",
             "amt": f"{_short(r[2] or '?')} → {_short(r[1] or '?')} · {_usd(r[3])}"
                    + (f" · via {_short(r[5])}" if r[5] else "")}
            for r in rows]


def _name_rows(s, q):
    out = []
    by_fac = _fac_totals(s).get("by_facilitator") or {}
    for name, chains in _registry().items():
        if q not in name.lower():
            continue
        n_addr = sum(len(lst) for lst in chains.values() if isinstance(lst, list))
        # totals come ONLY from the nightly precompute — a live COUNT+SUM here
        # was the probe's original timeout bug ("base" matches coinbase -> 8M-row
        # aggregate). Missing precompute degrades to the relayer count, never a
        # live scan.
        parts = [f"{ch} {n:,}·{_usd(vol)}"
                 for ch, (n, vol) in sorted((by_fac.get(name) or {}).items())]
        out.append({"label": name, "tag": f"facilitator · {n_addr} relayers",
                    "amt": " / ".join(parts) if parts else "no settlements indexed"})
        if len(out) >= 4:
            break
    return out


def _domain_rows(s, q):
    out = []
    d = s.db.execute("SELECT MAX(measured_date) FROM endpoint_liveness").fetchone()[0]
    if not d:
        return out
    # L3: q is a user string; LIKE metacharacters must be literal so `%%%`
    # can't force a full scan per call (the probe path is serialised behind
    # one lock). ESCAPE '\\' is stated explicitly: SQLite has NO default
    # escape character, Postgres does — the same pattern must mean the same.
    like = "%" + (q.replace("\\", "\\\\").replace("%", "\\%")
                  .replace("_", "\\_")) + "%"
    # per-origin reliability grades (latest scoring day), joined onto matches
    grades = {}
    try:
        gd = s.db.execute(
            "SELECT MAX(measured_date) FROM endpoint_scores").fetchone()[0]
        if gd:
            grades = dict(s.db.execute(s.q(
                "SELECT origin, grade FROM endpoint_scores WHERE measured_date=?"),
                (gd,)).fetchall())
    except Exception:
        pass
    from urllib.parse import urlparse as _up
    for url, status, lat, v402, wallet in s.db.execute(s.q(
            "SELECT endpoint_url, http_status, latency_ms, valid_402, seller_wallet "
            "FROM endpoint_liveness WHERE measured_date=? AND endpoint_url LIKE ? ESCAPE '\\' "
            "LIMIT 4"), (d, like)).fetchall():
        state = ("live" if status else "unreachable") + (f" · {status}" if status else "")
        p = _up(url)
        g = grades.get(f"{p.scheme}://{p.netloc}") if p.hostname else None
        out.append({"label": url[:52], "tag": f"endpoint · {state}"
                           + (f" · grade {g}" if g else ""),
                    "amt": (f"{lat}ms" if lat else "—")
                           + (" · valid 402" if v402 else "")
                           + (f" · pays {_short(wallet)}" if wallet else "")})
        if wallet and _HEX_ADDR.match(wallet or ""):
            out.extend(_seller_rows(s, wallet.lower())[:1])
    di = s.db.execute("SELECT MAX(measured_date) FROM domain_intel").fetchone()[0]
    if di:
        for dom, created, issuer, cage in s.db.execute(s.q(
                "SELECT domain, whois_created, cert_issuer, cert_age_days "
                "FROM domain_intel WHERE measured_date=? AND domain LIKE ? ESCAPE '\\' LIMIT 3"),
                (di, like)).fetchall():
            age = ""
            try:
                dt = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
                days = (datetime.now(timezone.utc) - dt.replace(tzinfo=dt.tzinfo or timezone.utc)).days
                age = f"domain {days / 365:.1f}y" if days >= 365 else f"domain {days}d"
            except Exception:
                pass
            out.append({"label": dom, "tag": "domain intel",
                        "amt": " · ".join(x for x in (age, issuer and f"cert {issuer}",
                                                      cage is not None and f"cert {cage}d") if x)})
    return out


def probe(q: str) -> dict:
    q = (q or "").strip()[:200]      # bounded: q feeds LIKE patterns + echo
    if len(q) < 3:
        return {"query": q, "results": []}
    with _probe["lock"]:
        try:
            s = _probe_store()

            def part(fn, *a):
                """One probe section. A section-level failure (e.g. a
                statement timeout on one lookup) degrades that section to
                empty instead of erroring the whole probe — but a DEAD
                connection re-raises so the outer handler reconnects."""
                try:
                    return fn(s, *a)
                except Exception as pe:
                    try:
                        s.db.execute("SELECT 1").fetchone()   # still alive?
                    except Exception:
                        raise pe                              # dead -> outer
                    print(f"[stats] probe section {fn.__name__} failed "
                          f"(isolated): {type(pe).__name__}: {str(pe)[:80]}",
                          file=sys.stderr, flush=True)
                    return []

            ql = q.lower()
            res = []
            if _HEX_TX.match(q):
                res = part(_tx_rows, ql)
            elif _HEX_ADDR.match(q):
                res = part(_seller_rows, ql) + part(_facilitator_rows, ql)
            elif _B58.match(q):
                res = part(_seller_rows, q) + part(_facilitator_rows, q)
            else:
                res = part(_name_rows, ql)
                if "." in q or len(res) < 2:
                    res += part(_domain_rows, ql)
            return {"query": q, "results": res[:8]}
        except Exception as e:
            # drop the connection so the next probe reconnects cleanly
            try:
                _probe["store"].close()
            except Exception:
                pass
            _probe["store"] = None
            # static body only — don't leak the exception class to clients (LB-5)
            print(f"[stats] probe error: {type(e).__name__}: {e}",
                  file=sys.stderr, flush=True)
            return {"query": q, "results": [], "error": "probe unavailable"}


def _load_cache():
    try:
        return json.loads(CACHE.read_text())
    except Exception:
        return None


def _save_cache(data):
    try:
        CACHE.write_text(json.dumps(data))
    except Exception:
        pass


def refresher():
    # Serve the last persisted compute immediately so the dashboard shows real
    # numbers from the first request, even before a fresh compute lands (or if the
    # DB is currently too busy to answer).
    if _state["data"] is None:
        cached = _load_cache()
        if cached:
            _state["data"] = cached
            print("[stats] seeded from cached compute", flush=True)
    while True:
        _use_flush()             # persist free-tier counters (route+day only)
        try:
            _state["data"] = compute()
            _state["err"] = None
            _state["ts"] = time.time()
            _save_cache(_state["data"])          # persist last-good across restarts
        except Exception as e:
            _state["err"] = f"{type(e).__name__}: {e}"
            # Reflect the outage in the SERVED copy so the dashboard doesn't sit
            # all-green while the DB is down (audit: hardcoded-green health). A
            # subsequent successful compute replaces the whole blob and recovers.
            # Copy-on-write: request threads may be serializing the current dict.
            data = _state.get("data")
            if isinstance(data, dict) and isinstance(data.get("health"), dict):
                _state["data"] = {**data, "health": {
                    **data["health"], "database": "crit", "stale": True}}
            print("[stats] compute failed; keeping last good data:", _state["err"], flush=True)
        time.sleep(REFRESH)


# Under serving/, NOT data/: the unit runs ProtectSystem=strict with
# ReadWritePaths limited to serving/ (deliberately — the web server holds no
# pen over data/). The original data/ path made every production signup fail
# with EROFS → 503 (2026-08-27 review); serving/ is the one place this
# process can legitimately write.
_WAITLIST_PATH = ROOT / "serving" / "fleet_waitlist.jsonl"
_WAITLIST_RL = _Bucket(6, 3)  # opt-in demand-sizing form; light bucket


def _append_waitlist(rec: dict) -> bool:
    """Append one opt-in fleet-waitlist record (PII the user volunteered) to a
    local JSONL. Returns False on any I/O failure — the caller then tells the
    user to email instead, never loses the intent silently."""
    try:
        _WAITLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(_WAITLIST_PATH, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
        return True
    except Exception as e:
        print(f"[stats] waitlist append failed: {e}", file=sys.stderr, flush=True)
        return False


class Handler(BaseHTTPRequestHandler):
    server_version = "merona-stats/1.0"
    sys_version = ""                              # don't advertise the Python version
    protocol_version = "HTTP/1.1"                 # keep-alive under load
    timeout = 30          # slowloris backstop: a stalled peer frees its thread

    def _send(self, code, body, ctype, cache="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        # Machine-readable notice on every surface (browser, API, MCP relay).
        # This is the API-side analogue of the sitewide "by using this you agree"
        # assent line: conspicuous notice + a use-is-acceptance statement, plus the
        # point-of-consumption disclaimer stack (see ops/legal-exposure-review.md §A).
        self.send_header("X-Merona-Terms", MERONA_BASE + "/terms")
        self.send_header(
            "X-Merona-Notice",
            "Informational only; recorded facts as of a date, not advice; "
            "a signal to weigh, not a decision to delegate; may be incomplete, "
            "delayed, or inaccurate. Use of this data is acceptance of the Terms.")
        body = body or b""
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":   # HEAD: headers only
            self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/probe":
            if not _PROBE_RL.take(_client_ip(self)):
                return self._send(429, json.dumps({"error": "rate limited"}).encode(),
                                  "application/json")
            q = (parse_qs(urlparse(self.path).query).get("q") or [""])[0]
            # short edge cache: identical probes coalesce, but results still refresh
            self._send(200, json.dumps(probe(q)).encode(), "application/json",
                       cache="public, max-age=15")
        elif path == "/stats.json":
            if _state["data"]:
                # TTL must exceed the client poll interval or the edge can never
                # hit: the dashboard polls every 60s, so a 30s TTL guaranteed a
                # miss every single time and every poll reached this box to hand
                # back bytes it had already served. The payload itself only
                # changes every REFRESH (300s), so 120s costs nothing real.
                self._send(200, json.dumps(_state["data"]).encode(),
                           "application/json", cache="public, max-age=120")
            else:
                # never echo _state["err"] (raw backend/DB text) to clients (audit LB-5)
                self._send(503, json.dumps({"error": "warming up"}).encode(),
                           "application/json")
        elif path == "/version.json":
            # What code the live box is actually running — the deploy source of
            # truth. The morning IT check fetches this and diffs it against the
            # dev branch HEAD to tell the operator what's committed-but-not-yet-
            # deployed, so the box can never silently drift behind.
            self._send(200, json.dumps({
                **_DEPLOYED,
                "started_at": _STARTED_AT,
                # no hardcoded branch fallback: after a branch rename/merge a
                # box without MERONA_BRANCH set would MISREPORT its branch to
                # the morning deploy-gap check — "unknown" is honest and the
                # check can flag it instead of silently diffing the wrong ref
                "branch": os.environ.get("MERONA_BRANCH", "unknown"),
            }).encode(), "application/json", cache="no-store")
        elif path == "/status.json":
            # Self-audit metrics for the public /status page — read live from
            # real host sources, or null-with-note; never fabricated.
            try:
                self._send(200, json.dumps(_status_payload()).encode(),
                           "application/json", cache="public, max-age=120")
            except Exception:
                self._send(503, json.dumps(
                    {"error": "status unavailable"}).encode(), "application/json")
        elif path == "/standard":
            # the open delivery-outcome vocabulary (versioned spec, HTML)
            self._send(200, vocabulary.render_standard_page().encode(),
                       "text/html; charset=utf-8", cache="public, max-age=3600")
        elif path == "/standard.json":
            self._send(200, json.dumps(vocabulary.standard_json()).encode(),
                       "application/json", cache="public, max-age=3600")
        elif path == "/verdicts":
            # citable index of per-seller delivery verdicts (one per paid wallet)
            groups, as_of = _delivery_groups()
            if groups:
                self._send(200, verdict_pages.render_index(groups, as_of).encode(),
                           "text/html; charset=utf-8", cache="public, max-age=1800")
            else:
                self._send(503, b"verdict index not available yet", "text/plain")
        elif path == "/sitemap.xml":
            groups, _ = _delivery_groups()
            wallets = sorted(groups) if groups else []
            xml = verdict_pages.render_sitemap(
                wallets, MERONA_BASE,
                ["/", "/verdicts", "/delivery", "/findings", "/real-seller-index",
                 "/accountability", "/whats-free", "/status", "/terms", "/privacy",
                 "/accessibility"])
            self._send(200, xml.encode(), "application/xml",
                       cache="public, max-age=3600")
        elif path.startswith("/v/"):
            # verdict permalink: /v/<wallet> (html) or /v/<wallet>/card.svg (OG)
            rest = path[len("/v/"):]
            is_card = rest.endswith("/card.svg")
            wallet = (rest[:-len("/card.svg")] if is_card else rest).lower()
            if not _HEX_ADDR.match(wallet):
                return self._send(404, b"not found", "text/plain")
            groups, as_of = _delivery_groups()
            g = groups.get(wallet) if groups else None
            if not g:
                return self._send(
                    404, b"no settled paid probe on record for this wallet",
                    "text/plain")
            if is_card:
                self._send(200, verdict_pages.render_card_svg(wallet, g).encode(),
                           "image/svg+xml; charset=utf-8", cache="public, max-age=3600")
            else:
                self._send(200, verdict_pages.render_permalink(
                    wallet, g, as_of, MERONA_BASE).encode(),
                    "text/html; charset=utf-8", cache="public, max-age=1800")
        elif path == "/.well-known/security.txt":
            try:
                body = (ROOT / "dashboard" / ".well-known" /
                        "security.txt").read_bytes()
                self._send(200, body, "text/plain; charset=utf-8",
                           cache="public, max-age=3600")
            except Exception:
                self._send(404, b"not found", "text/plain")
        elif path == "/real-seller-index.json":
            # The citable machine feed for the Real Seller Index page — built
            # from the same cached blob /stats.json serves (no extra DB
            # touch), so it shares that endpoint's freshness and TTL. 503,
            # never a fabricated body, when the nightly hasn't produced a
            # seller_index yet (see build_seller_index_feed's docstring).
            feed = build_seller_index_feed(_state["data"]) if _state["data"] else None
            if feed is not None:
                self._send(200, json.dumps(feed).encode(),
                           "application/json", cache="public, max-age=120")
            else:
                self._send(503, json.dumps(
                    {"error": "seller index not yet available"}).encode(),
                    "application/json")
        elif path == "/delivery.json":
            # The public paid-delivery audit (attest/delivery_audit.py,
            # run on the box against attest/payprobe.py's real receipts
            # ledger). Static file, same read-and-serve shape as /live.json:
            # a longer TTL is fine — this is a dated export, not a live poll.
            try:
                body = (ROOT / "serving" / "delivery_audit.json").read_bytes()
                self._send(200, body, "application/json",
                           cache="public, max-age=3600")
            except OSError:
                # deliberately uncached: the moment the first export lands,
                # the page should see it — an hour-cached 404 would hide a
                # fresh publish behind the CDN.
                self._send(404, json.dumps(
                    {"error": "no delivery audit published yet"}).encode(),
                    "application/json")
        elif path == "/leaderboard.json":
            # The wash-adjusted facilitator leaderboard: a per-facilitator
            # decomposition of the clean number (indexer/wash.py
            # build_facilitator_board, meta 'facilitator_leaderboard'). Cached
            # 15 min in-process; short CDN TTL so a fresh nightly shows quickly.
            self._send(200, json.dumps(_leaderboard_payload()).encode(),
                       "application/json", cache="public, max-age=300")
        elif path == "/mismatches":
            # human-readable viewer for the free feed (renders /mismatches.json
            # client-side) — the dashboard's floating card lands here
            try:
                body = (ROOT / "dashboard" / "mismatches.html").read_bytes()
                _use_bump("viewer")
                # static shell; the feed it renders is written once a night
                self._send(200, body, "text/html; charset=utf-8",
                           cache="public, max-age=900")
            except Exception:
                self._send(404, b"not found", "text/plain")
        elif path.startswith("/docs/") and path.endswith(".md"):
            # Findings reader source: slug -> file via a FIXED map. The request
            # path selects a dictionary key only — it never reaches the
            # filesystem, so there is no traversal surface. Slugs mirror the
            # public-release allowlist: only docs that ship in the public repo
            # are servable here.
            doc = _DOC_SLUGS.get(path[len("/docs/"):-len(".md")])
            if not doc:
                return self._send(404, b"not found", "text/plain")
            try:
                body = (ROOT / doc).read_bytes()
                self._send(200, body, "text/markdown; charset=utf-8",
                           cache="public, max-age=900")
            except Exception:
                self._send(404, b"not found", "text/plain")
        elif path == "/feed.xml":
            # RSS: findings/corrections (curated) + current payTo mismatches
            # (from the nightly feed). Everything XML-escaped; feed content is
            # recorded facts only, same disclaimer as the JSON.
            try:
                self._send(200, _build_rss(), "application/rss+xml; charset=utf-8",
                           cache="public, max-age=900")
            except Exception:
                self._send(503, b"feed unavailable", "text/plain")
        elif path in ("/privacy", "/editorial", "/findings",
                      "/real-seller-index", "/delivery", "/dashboard", "/terms",
                      "/accountability", "/whats-free", "/status", "/fleet",
                      "/digest", "/leaderboard", "/tempo", "/agents",
                      "/accessibility"):
            # Static pages. Named from a fixed whitelist, never from the
            # request path — the mapping is the only thing that can reach disk.
            try:
                name = {"/privacy": "privacy.html",
                        "/editorial": "editorial.html",
                        "/findings": "findings.html",
                        "/real-seller-index": "real-seller-index.html",
                        "/delivery": "delivery.html",
                        # the full data observatory (the original dashboard,
                        # kept whole when the porcelain homepage replaced /)
                        "/dashboard": "dashboard.html",
                        "/terms": "terms.html",
                        "/accountability": "accountability.html",
                        "/whats-free": "whats-free.html",
                        "/status": "status.html",
                        "/fleet": "fleet.html",
                        "/digest": "digest.html",
                        "/leaderboard": "leaderboard.html",
                        "/tempo": "tempo.html",
                        "/agents": "agents.html",
                        "/accessibility": "accessibility.html"}[path]
                body = (ROOT / "dashboard" / name).read_bytes()
                self._send(200, body, "text/html; charset=utf-8",
                           cache="public, max-age=3600")
            except Exception:
                self._send(404, b"not found", "text/plain")
        elif path == "/tempo.json":
            # The Tempo band (tempo/band.py) — measured on demand, not
            # nightly. Static read of the last published bracket; the file
            # carries its own window/provenance, and the dashboard labels it
            # measured-on-demand. 404, never a fabricated band, when absent.
            try:
                body = (ROOT / "tempo" / "results" / "band.json").read_bytes()
                self._send(200, body, "application/json",
                           cache="public, max-age=3600")
            except OSError:
                self._send(404, json.dumps(
                    {"error": "no tempo band published yet"}).encode(),
                    "application/json")
        elif path == "/tempo/index.json":
            # Combined Tempo index payload for the /tempo page: band + headline
            # + overview + extras + recent daily series (tempo/results/,
            # box-written by the Tempo runbook). Presentation-SEPARATE from the
            # x402 figures — different methodology (all stablecoin settlement on
            # a payments chain, not facilitator-scoped agentic commerce). Empty
            # sections, never fabricated, when a result file is absent.
            self._send(200, json.dumps(_tempo_bundle()).encode(),
                       "application/json", cache="public, max-age=1800")
        elif path == "/live.json":
            # live settlement pulse (indexer/live_pulse.py, ~10-min timer):
            # measured deltas since the nightly anchor. Short TTL — this file
            # is the one thing on the site that moves between cycles.
            try:
                body = (ROOT / "serving" / "live_pulse.json").read_bytes()
                self._send(200, body, "application/json",
                           cache="public, max-age=60")
            except OSError:
                self._send(404, json.dumps({"error": "no pulse yet"}).encode(),
                           "application/json", cache="public, max-age=60")
        elif path == "/mismatches.json":
            # FREE public payTo-integrity feed (indexer/payto_watch.py writes
            # it nightly, atomically). Static read, edge-cacheable; the
            # disclaimer travels inside the JSON itself.
            try:
                body = (ROOT / "data" / "indexer" /
                        "payto_mismatches.json").read_bytes()
                _use_bump("bulk")
                # regenerated once a night — a 5-min TTL bought nothing at this
                # request rate (arrivals are spaced wider than the TTL, so every
                # one missed). 15 min still surfaces a nightly rewrite promptly.
                self._send(200, body, "application/json",
                           cache="public, max-age=900")
            except Exception:
                self._send(404, json.dumps(
                    {"error": "feed not yet generated"}).encode(),
                    "application/json")
        elif path == "/check":
            # FREE single lookup over the same feed: /check?q=<payto|url>.
            # Answers from the cached feed file only — no DB, no key; rate
            # limited like /probe. The agent pre-pay convenience path.
            if not _CHECK_RL.take(_client_ip(self)):
                return self._send(429, json.dumps({"error": "rate limited"}).encode(),
                                  "application/json")
            q = (parse_qs(urlparse(self.path).query).get("q") or [""])[0].strip()
            if not q or len(q) > 256:
                return self._send(400, json.dumps(
                    {"error": "pass ?q=<payTo address or endpoint URL>"}).encode(),
                    "application/json")
            feed = _load_feed()
            if feed is None:
                return self._send(404, json.dumps(
                    {"error": "feed not yet generated"}).encode(),
                    "application/json")
            import payto_watch
            _use_bump("check")
            # derived from the same nightly feed: the answer for a given q is
            # stable all day, so repeat lookups of a hot wallet coalesce at the
            # edge instead of recomputing here. Anonymity is unaffected — the
            # q= never lands in a log either way (deploy/Caddyfile).
            self._send(200, json.dumps(payto_watch.search_feed(feed, q)).encode(),
                       "application/json", cache="public, max-age=900")
        elif path in ("/", "/index.html"):
            # static between deploys; kept short so a push shows up quickly
            self._send(200, _page_bytes(), "text/html; charset=utf-8",
                       cache="public, max-age=120")
        elif path in ("/favicon.png", "/favicon.ico", "/apple-touch-icon.png"):
            # real files: Safari ignores data-URI favicons. .ico requests get
            # the PNG too — every modern browser sniffs content-type.
            name = "apple-touch-icon.png" if "apple" in path else "favicon.png"
            try:
                body = (ROOT / "dashboard" / name).read_bytes()
                self._send(200, body, "image/png", cache="public, max-age=86400")
            except Exception:
                self._send(404, b"not found", "text/plain")
        elif path == "/healthz":
            self._send(200, b"ok", "text/plain")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        path = self.path.split("?")[0]
        if path != "/v1/fleet-waitlist":
            return self._send(404, json.dumps({"error": "not found"}).encode(),
                              "application/json")
        if not _WAITLIST_RL.take(_client_ip(self)):
            return self._send(429, json.dumps({"error": "rate limited"}).encode(),
                              "application/json")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 8192:
            return self._send(400, json.dumps(
                {"error": "empty or oversized body"}).encode(), "application/json")
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError
        except Exception:
            return self._send(400, json.dumps(
                {"error": "expected a JSON object"}).encode(), "application/json")
        email = str(body.get("email") or "").strip()
        if "@" not in email[1:] or " " in email or len(email) > 254:
            return self._send(400, json.dumps(
                {"error": "a valid email is required"}).encode(), "application/json")
        from datetime import datetime, timezone
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "email": email[:254],
            "org": str(body.get("org") or "")[:200],
            "volume": str(body.get("volume") or "")[:60],
            "use_case": str(body.get("use_case") or "")[:1000],
        }
        if _append_waitlist(rec):
            self._send(200, json.dumps({
                "ok": True,
                "message": "You're on the fleet waitlist — we'll email you when the lane opens.",
            }).encode(), "application/json")
        else:
            self._send(503, json.dumps({
                "error": "couldn't record right now — email hello@merona.io",
            }).encode(), "application/json")

    def do_HEAD(self):       # noqa: N802
        # uptime monitors probe with HEAD — served like GET, never counted
        # as usage (L2)
        _HEAD_TLS.active = True
        try:
            return self.do_GET()
        finally:
            _HEAD_TLS.active = False

    def log_message(self, *a):
        pass


def main():
    threading.Thread(target=refresher, daemon=True).start()
    for _ in range(60):                       # let the first compute land before serving
        if _state["data"] or _state["err"]:
            break
        time.sleep(0.5)
    port = int(os.environ.get("STATS_PORT", "8088"))
    print(f"[stats] serving dashboard + /stats.json on {BIND_HOST}:{port} "
          f"(refresh {REFRESH}s)", flush=True)
    ThreadingHTTPServer((BIND_HOST, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
