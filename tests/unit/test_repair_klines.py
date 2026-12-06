"""Repair tool: difference detection, apply and restore."""
import gzip
import importlib.util
import json
import os
from pathlib import Path

import psycopg2
import pytest

from app.db.timescaledb import crud

spec = importlib.util.spec_from_file_location(
    "repair", Path(__file__).resolve().parents[2] / "scripts" / "repair_binance_klines.py")
repair = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repair)

T0 = 1_700_000_040_000
TABLE = "binance_cccusdt_kline_1m"


def api(i, close="10.00000000"):
    t = T0 + i * 60_000
    return [t, "9.1", "11", "8", close, "5.5", t + 59_999, "50.25", 7, "2", "20", "0"]


def test_compare_classifies_rows():
    same = [T0, "9.1", "11", "8", "10", "5.5", T0 + 59_999, "50.25", "7", "2", "20", "0"]
    partial = [T0 + 60_000, "9.1", "11", "8", "10", "0.1", T0 + 119_999, "1", "1", "0", "0", "0"]
    junk = [T0 + 180_000] + same[1:]
    entries = repair.compare({same[0]: same, partial[0]: partial, junk[0]: junk},
                             {a[0]: a for a in (api(0), api(1), api(2))})
    assert sorted((e["kind"], (e["new"] or e["old"])[0] - T0) for e in entries) == [
        ("changed", 60_000), ("extra", 180_000), ("missing", 120_000)]


def test_candle_still_open_at_the_scan_end_is_not_called_extra(monkeypatch):
    class Connection:
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, *args):
            pass

        def fetchone(self):
            return (T0,)

        def commit(self):
            pass

    rows = {a[0]: a for a in (api(0), api(1))}
    monkeypatch.setattr(repair, "fetch", lambda http, symbol, start: [a for t, a in rows.items() if t >= start])
    monkeypatch.setattr(repair, "stored_rows",
                        lambda con, table, start, end: {t: a for t, a in rows.items() if start <= t < end})
    # the scan ends halfway through the second candle
    counts = repair.scan_symbol(Connection(), None, "CCCUSDT", T0 + 90_000, None)
    assert counts == {"checked": 1, "changed": 0, "missing": 0, "extra": 0}


def test_apply_then_restore(tmp_path):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    con = psycopg2.connect(url)
    with con.cursor() as cur:
        cur.execute("SET timezone = 'UTC'")
        cur.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")
        cur.execute(f"DROP TABLE IF EXISTS {TABLE}")
        cur.execute(crud.create_kline_binance_table("CCCUSDT", "1m")[0])
        repair.upsert(cur, TABLE, [api(0), api(1, close="99"), api(3)])
    con.commit()

    def snapshot():
        return repair.stored_rows(con, TABLE, T0, T0 + 600_000)

    before = snapshot()
    truth = {a[0]: a for a in (api(0), api(1), api(2))}
    plan = tmp_path / "plan.gz"
    with gzip.open(plan, "wt") as f:
        for e in repair.compare(before, truth):
            f.write(json.dumps(dict(e, symbol="CCCUSDT")) + "\n")

    assert repair.run_plan(con, plan) == {"written": 2, "deleted": 0}
    assert [e["kind"] for e in repair.compare(snapshot(), truth)] == ["extra"]
    assert repair.run_plan(con, plan, delete_extra=True) == {"written": 2, "deleted": 1}
    assert repair.compare(snapshot(), truth) == []
    repair.run_plan(con, plan, restore=True, delete_extra=True)
    assert snapshot() == before
    con.close()
