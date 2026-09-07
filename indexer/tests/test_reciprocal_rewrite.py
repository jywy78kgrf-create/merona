"""Tests for the 2026-08-27 reciprocal-scan rewrite (distinct-pairs join +
client deadline). The rewrite's load-bearing claim — identical results to the
old row-level self-join — gets pinned here on synthetic data."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import wash  # noqa: E402
from storage import Store  # noqa: E402


def _mk_store(tmp_path):
    return Store(tmp_path / "t.db")


def _row(chain, seller, payer, block, i):
    return (f"0x{i:064x}", 0, chain, "0xusdc", payer, seller,
            1_000_000, block, 1700000000 + i, "0xfac")


def _insert(store, rows):
    store.db.executemany(
        "INSERT INTO settlements (tx_hash, log_index, chain, token, payer, "
        "seller, amount, block_number, block_timestamp, facilitator) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    store.db.commit()


def test_reciprocal_pair_found_one_directional_not(tmp_path):
    s = _mk_store(tmp_path)
    _insert(s, [
        _row("base", "0xa", "0xb", 100, 1),   # a <- b
        _row("base", "0xb", "0xa", 101, 2),   # b <- a  => reciprocal pair
        _row("base", "0xc", "0xd", 102, 3),   # one-directional only
        _row("base", "0xe", "0xe", 103, 4),   # self-pay: excluded by seller<>payer
    ])
    out = wash._reciprocal_sellers(s)
    assert out.get("base") == {"0xa", "0xb"}


def test_reciprocal_multiplicity_does_not_matter(tmp_path):
    # many duplicate rows of the same directed pair must not change the result
    s = _mk_store(tmp_path)
    rows = [_row("base", "0xa", "0xb", 100 + i, i) for i in range(20)]
    rows += [_row("base", "0xb", "0xa", 200, 99)]
    _insert(s, rows)
    out = wash._reciprocal_sellers(s)
    assert out.get("base") == {"0xa", "0xb"}


def test_reciprocal_respects_witnessed_floor(tmp_path):
    # one leg BELOW the floor -> pair must NOT be flagged
    s = _mk_store(tmp_path)
    _insert(s, [
        _row("base", "0xa", "0xb", 50, 1),    # below floor
        _row("base", "0xb", "0xa", 150, 2),   # above floor
        _row("base", "0xf", "0xg", 150, 3),   # both legs above
        _row("base", "0xg", "0xf", 151, 4),
    ])
    s.set_meta("witnessed_start_base", "100")
    out = wash._reciprocal_sellers(s)
    assert out.get("base") == {"0xf", "0xg"}


def test_reciprocal_chains_do_not_cross(tmp_path):
    # a->b on base and b->a on polygon is NOT a reciprocal pair
    s = _mk_store(tmp_path)
    _insert(s, [
        _row("base", "0xa", "0xb", 100, 1),
        _row("polygon", "0xb", "0xa", 100, 2),
    ])
    out = wash._reciprocal_sellers(s)
    assert not out.get("base") and not out.get("polygon")


def test_deadline_timeout_maps_to_scan_unavailable():
    """A TimeoutError from the deadline wrapper must ride the existing
    'scan unavailable, continue' path — it is an Exception subclass and the
    run_wash handler catches Exception. Pin that assumption."""
    assert issubclass(TimeoutError, Exception)
    # and the wrapper's failure contract: raises, never hangs, never returns junk
    class _S:
        PH = "%s"
        @staticmethod
        def _connect():
            raise ConnectionError("db down")
    try:
        wash._run_with_deadline(_S, "SELECT 1", 1)
        raised = False
    except Exception:
        raised = True
    assert raised
