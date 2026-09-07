"""Census writer (pipeline/pull_bazaar.to_processed) must durably retain the
actuarial substrate — category, name, and the description TEXT — not just
description_len. The rich text lives only in gitignored box-local raw pages
that get offloaded/deleted, and each refresh overwrites the committed CSV, so
these columns are the only permanent record of a seller's category at the time
it was observed. Data not recorded today is unrecoverable forever; this test
is the tripwire against a silent regression back to length-only.
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))


def _read(monkeypatch, tmp_path, items):
    import lib
    monkeypatch.setattr(lib, "PROCESSED_DIR", tmp_path)
    import pull_bazaar
    monkeypatch.setattr(pull_bazaar, "PROCESSED_DIR", tmp_path)
    pull_bazaar.to_processed(items)
    with open(tmp_path / "bazaar_resources.csv") as f:
        return list(csv.DictReader(f))


def test_category_name_description_text_retained(monkeypatch, tmp_path):
    rows = _read(monkeypatch, tmp_path, [{
        "resource": "https://seller.example/api",
        "type": "api", "category": "finance", "name": "Risk Scores",
        "description": "Supplier risk scoring for agentic procurement.",
        "accepts": [{"network": "base", "asset": "0xusdc",
                     "amount": "1000", "payTo": "0xabc"}],
    }])
    assert len(rows) == 1
    r = rows[0]
    # the three previously-unrecorded, now-durable fields
    assert r["category"] == "finance"
    assert r["name"] == "Risk Scores"
    assert r["description"] == "Supplier risk scoring for agentic procurement."
    # length column preserved for backward compatibility
    assert r["description_len"] == str(len(r["description"]))


def test_category_falls_back_to_type_when_absent(monkeypatch, tmp_path):
    rows = _read(monkeypatch, tmp_path, [{
        "resource": "https://x.example", "type": "data",
        "description": "d", "accepts": [{}],
    }])
    assert rows[0]["category"] == "data"      # no explicit category -> type


def test_description_capped_but_length_is_full(monkeypatch, tmp_path):
    long = "x" * 900
    rows = _read(monkeypatch, tmp_path, [{
        "resource": "https://x.example", "type": "t",
        "description": long, "accepts": [{}],
    }])
    assert len(rows[0]["description"]) == 500          # capped text
    assert rows[0]["description_len"] == "900"         # true length retained


def test_columns_appended_not_reordered(monkeypatch, tmp_path):
    # old positional/DictReader consumers must be unaffected: the pre-existing
    # columns keep their order and the new ones come strictly after.
    rows = _read(monkeypatch, tmp_path, [{
        "resource": "https://x.example", "type": "t", "description": "d",
        "accepts": [{"network": "base"}],
    }])
    header = list(rows[0].keys())
    assert header[:12] == [
        "resource_url", "resource_type", "x402_version", "last_updated",
        "accept_index", "network", "asset", "amount_base_units",
        "pay_to", "scheme", "max_timeout_seconds", "description_len"]
    assert header[12:] == [
        "category", "name", "description",
        "payment_flow", "capture_mode", "auto_capture", "asset_transfer_method"]


def test_declared_flow_fields_captured(monkeypatch, tmp_path):
    """The x402 declared payment-flow fields are read from each accepts leg's
    `extra` object, with a top-level fallback for early listings, and recorded
    verbatim (stringified). Absent -> empty string, never dropped."""
    rows = _read(monkeypatch, tmp_path, [{
        "resource": "https://a.example", "type": "t", "description": "d",
        "accepts": [
            {"network": "base", "scheme": "exact",
             "extra": {"paymentFlow": "authorization", "captureMode": "deferred",
                       "assetTransferMethod": "transferWithAuthorization"}},
            {"network": "base", "paymentFlow": "direct", "autoCapture": True},
        ],
    }])
    a, b = rows[0], rows[1]
    assert a["payment_flow"] == "authorization"
    assert a["capture_mode"] == "deferred"
    assert a["asset_transfer_method"] == "transferWithAuthorization"
    assert a["auto_capture"] == ""                 # absent -> empty, not dropped
    assert b["payment_flow"] == "direct"           # top-level fallback
    assert b["auto_capture"] == "True"             # non-string stringified
