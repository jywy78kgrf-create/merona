"""M3 (2026-09-02): CF-Connecting-IP is honoured only when the real peer is a
Cloudflare address; D1: the Polygon weekly knob is opt-in."""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent.parent / "serving"))

import stats_server                                            # noqa: E402
import trust_api                                               # noqa: E402


def _ranges(tmp_path, monkeypatch, mod):
    f = tmp_path / "cf.txt"
    f.write_text("103.21.244.0/22\n2400:cb00::/32\n")
    monkeypatch.setattr(mod, "CF_RANGES_FILE", str(f))
    monkeypatch.setattr(mod, "_CF_NETS", {"loaded": False, "nets": []})
    monkeypatch.setattr(mod, "EDGE_CF", True)


def test_cf_header_only_from_cloudflare_peer(tmp_path, monkeypatch):
    for mod in (stats_server, trust_api):
        _ranges(tmp_path, monkeypatch, mod)
        via_cf = {"X-Forwarded-For": "1.2.3.4, 103.21.244.9", "CF-Connecting-IP": "9.9.9.9"}
        assert mod._forwarded_client(via_cf, "127.0.0.1") == "9.9.9.9"
        direct = {"X-Forwarded-For": "203.0.113.7", "CF-Connecting-IP": "9.9.9.9"}
        assert mod._forwarded_client(direct, "127.0.0.1") == "203.0.113.7"   # spoof ignored
        assert mod._forwarded_client({}, "127.0.0.1") == "127.0.0.1"


def test_no_ranges_file_means_no_cf_trust(tmp_path, monkeypatch):
    for mod in (stats_server, trust_api):
        monkeypatch.setattr(mod, "CF_RANGES_FILE", str(tmp_path / "missing.txt"))
        monkeypatch.setattr(mod, "_CF_NETS", {"loaded": False, "nets": []})
        monkeypatch.setattr(mod, "EDGE_CF", True)
        h = {"X-Forwarded-For": "103.21.244.9", "CF-Connecting-IP": "9.9.9.9"}
        assert mod._forwarded_client(h, "127.0.0.1") == "103.21.244.9"


def test_edge_cf_off_ignores_header(tmp_path, monkeypatch):
    _ranges(tmp_path, monkeypatch, stats_server)
    monkeypatch.setattr(stats_server, "EDGE_CF", False)
    h = {"X-Forwarded-For": "103.21.244.9", "CF-Connecting-IP": "9.9.9.9"}
    assert stats_server._forwarded_client(h, "127.0.0.1") == "103.21.244.9"


def test_polygon_weekly_knob_is_opt_in(monkeypatch):
    import daily_snapshot as ds
    monkeypatch.delenv("X402_POLYGON_WEEKDAY", raising=False)
    assert ds._skip_polygon_tonight() is False
    monkeypatch.setenv("X402_POLYGON_WEEKDAY", "garbage")
    assert ds._skip_polygon_tonight() is False
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).weekday()
    monkeypatch.setenv("X402_POLYGON_WEEKDAY", str(today))
    assert ds._skip_polygon_tonight() is False
    monkeypatch.setenv("X402_POLYGON_WEEKDAY", str((today + 1) % 7))
    assert ds._skip_polygon_tonight() is True
