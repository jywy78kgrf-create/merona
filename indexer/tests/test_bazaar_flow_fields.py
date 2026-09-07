"""Tests for the 2026-08-27 declared payment-flow capture. merona already
crawled every Bazaar accepts leg but discarded the scheme name and the
settlement-flow keys the spec reserves in each leg's `extra` object
(paymentFlow / captureMode / assetTransferMethod, plus the legacy autoCapture
selector). This pins that they are now: parsed (with a top-level fallback and
stringified verbatim), persisted, round-tripped, and that an old bazaar_census
table gains the columns additively — forward-only, no published number moves."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import instrumentation as I  # noqa: E402
from storage import Store  # noqa: E402


class _Resp:
    def __init__(self, items):
        self._body = {"items": items, "pagination": {"total": len(items)}}

    def raise_for_status(self):
        pass

    def json(self):
        return self._body


class _Sess:
    """One page of items, then empty — matches fetch_bazaar_resources' paging."""
    def __init__(self, items):
        self._items, self._served = items, False

    def get(self, url, params=None, timeout=None):
        if self._served:
            return _Resp([])
        self._served = True
        return _Resp(self._items)


def _fetch(monkeypatch, items):
    monkeypatch.setattr(I.requests, "Session", lambda: _Sess(items))
    out, _ = I.fetch_bazaar_resources(max_pages=2)
    return out


def test_flow_fields_read_from_extra(monkeypatch):
    items = [{"resource": "https://api.ex.com/a", "serviceName": "svc",
              "accepts": [{"payTo": "0xaaa", "network": "base", "asset": "USDC",
                           "amount": "1000000", "scheme": "exact",
                           "extra": {"paymentFlow": "authorization",
                                     "captureMode": "deferred",
                                     "assetTransferMethod": "transferWithAuthorization"}}]}]
    out = _fetch(monkeypatch, items)
    assert len(out) == 1
    r = out[0]
    assert r["scheme"] == "exact"
    assert r["payment_flow"] == "authorization"
    assert r["capture_mode"] == "deferred"
    assert r["asset_transfer_method"] == "transferWithAuthorization"
    assert r["auto_capture"] is None            # absent -> NULL, not ""


def test_flow_fields_top_level_fallback_and_stringify(monkeypatch):
    # some early listings put the keys at the leg top level, not under `extra`;
    # and a non-string value (bool) must be recorded verbatim as a string.
    items = [{"resource": "https://api.ex.com/b",
              "accepts": [{"payTo": "0xbbb", "network": "base",
                           "paymentFlow": "direct", "autoCapture": True}]}]
    r = _fetch(monkeypatch, items)[0]
    assert r["payment_flow"] == "direct"
    assert r["auto_capture"] == "True"
    assert r["scheme"] is None                  # no scheme key -> NULL


def test_absent_flow_fields_are_null(monkeypatch):
    items = [{"resource": "https://api.ex.com/c",
              "accepts": [{"payTo": "0xccc", "network": "base"}]}]
    r = _fetch(monkeypatch, items)[0]
    for k in ("scheme", "payment_flow", "capture_mode", "auto_capture",
              "asset_transfer_method"):
        assert r[k] is None


def test_roundtrip_persist_and_read_back(tmp_path):
    s = Store(tmp_path / "t.sqlite")
    resources = [{"resource": "https://api.ex.com/a", "accept_index": 0,
                  "domain": "api.ex.com", "network": "eip155:8453",
                  "asset": "USDC", "amount_raw": "1000000", "amount_usd": 1.0,
                  "seller_wallet": "0xaaa", "service": "svc",
                  "scheme": "exact", "payment_flow": "authorization",
                  "capture_mode": "deferred", "auto_capture": None,
                  "asset_transfer_method": "transferWithAuthorization"}]
    I.record_bazaar_census(s, "2026-08-27", resources)
    row = s.db.execute(
        "SELECT scheme,payment_flow,capture_mode,auto_capture,"
        "asset_transfer_method FROM bazaar_census "
        "WHERE measured_date='2026-08-27'").fetchone()
    assert tuple(row) == ("exact", "authorization", "deferred", None,
                          "transferWithAuthorization")
    s.close()


def test_adoption_counter_logged_not_stored(tmp_path, capsys):
    """The nightly summary reports declared-scheme and declared-flow adoption
    (derived, recomputable — logged, never persisted as its own metric)."""
    s = Store(tmp_path / "t.sqlite")
    base = {"accept_index": 0, "domain": "d", "network": "base", "asset": "USDC",
            "amount_raw": None, "amount_usd": None, "seller_wallet": "0x1",
            "service": "s", "scheme": None, "payment_flow": None,
            "capture_mode": None, "auto_capture": None,
            "asset_transfer_method": None}
    resources = [
        {**base, "resource": "https://a", "scheme": "exact"},                # scheme only
        {**base, "resource": "https://b", "scheme": "exact",
         "payment_flow": "authorization"},                                   # scheme + flow
        {**base, "resource": "https://c"},                                   # neither
    ]
    I.record_bazaar_census(s, "2026-08-27", resources)
    out = capsys.readouterr().out
    assert "2 declare a scheme" in out
    assert "1 declare a payment-flow field" in out
    s.close()


def test_flow_signal_fires_once_and_stamps_first_seen(tmp_path, capsys):
    """The night declared flow first crosses zero: a loud DECLARED-FLOW SIGNAL
    banner + a one-time first-seen stamp. Subsequent nights: standing line, no
    re-stamp, date preserved. At zero: no banner at all."""
    s = Store(tmp_path / "t.sqlite")
    base = {"accept_index": 0, "domain": "d", "network": "base", "asset": "USDC",
            "amount_raw": None, "amount_usd": None, "seller_wallet": "0x1",
            "service": "s", "scheme": None, "payment_flow": None,
            "capture_mode": None, "auto_capture": None,
            "asset_transfer_method": None}

    # night 1: nobody declares flow -> no signal, no stamp
    I.record_bazaar_census(s, "2026-08-27", [{**base, "resource": "https://a"}])
    assert "DECLARED-FLOW SIGNAL" not in capsys.readouterr().out
    assert s.get_meta("declared_flow_first_seen") is None

    # night 2: one leg declares flow -> loud first-crossing banner + stamp
    I.record_bazaar_census(s, "2026-08-28", [
        {**base, "resource": "https://a"},
        {**base, "resource": "https://b", "payment_flow": "authorization"}])
    out = capsys.readouterr().out
    assert "DECLARED-FLOW SIGNAL — first observed 2026-08-28" in out
    assert s.get_meta("declared_flow_first_seen") == "2026-08-28"

    # night 3: still non-zero -> standing line, first-seen date unchanged
    I.record_bazaar_census(s, "2026-08-29", [
        {**base, "resource": "https://b", "payment_flow": "authorization"}])
    out = capsys.readouterr().out
    assert "DECLARED-FLOW SIGNAL standing" in out
    assert "first observed" not in out
    assert s.get_meta("declared_flow_first_seen") == "2026-08-28"
    s.close()


def test_additive_migration_on_old_table(tmp_path):
    """A bazaar_census created before the flow columns existed must gain them
    on open, without touching existing rows or the published counts."""
    db = tmp_path / "old.sqlite"
    s = Store(db)
    # simulate a pre-migration table: drop the new columns by rebuilding
    # without them, then reopen and confirm the migration re-adds them.
    s.db.execute("DROP TABLE bazaar_census")
    s.db.execute(
        "CREATE TABLE bazaar_census ("
        "measured_date TEXT NOT NULL, resource TEXT NOT NULL, "
        "accept_index INTEGER NOT NULL DEFAULT 0, domain TEXT, network TEXT, "
        "asset TEXT, amount_raw TEXT, amount_usd REAL, seller_wallet TEXT, "
        "service TEXT, PRIMARY KEY (measured_date, resource, accept_index))")
    s.db.execute(
        "INSERT INTO bazaar_census(measured_date,resource,accept_index,"
        "seller_wallet) VALUES('2026-08-01','https://api.old.com/x',0,'0xold')")
    s.db.commit()
    cols = {r[1] for r in s.db.execute("PRAGMA table_info(bazaar_census)")}
    assert "payment_flow" not in cols
    s.close()

    # reopen: _init_schema runs the additive migration
    s2 = Store(db)
    cols2 = {r[1] for r in s2.db.execute("PRAGMA table_info(bazaar_census)")}
    for c in ("scheme", "payment_flow", "capture_mode", "auto_capture",
              "asset_transfer_method"):
        assert c in cols2
    # existing row preserved, new columns default NULL
    row = s2.db.execute(
        "SELECT seller_wallet, payment_flow FROM bazaar_census "
        "WHERE resource='https://api.old.com/x'").fetchone()
    assert row[0] == "0xold" and row[1] is None
    s2.close()
