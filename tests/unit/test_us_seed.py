"""US seed loader, corporate actions and US DB helpers (no database needed)."""
import json
import os
from datetime import date

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.us_market import corporate_actions as ca
from app.us_market import db
from app.us_market import seed


# ---------------------------------------------------------------- file routing

@pytest.mark.parametrize("path,source,cat", [
    ("data/ohlcv_2024-06.parquet", seed.MITO, "equity"),
    ("data/stocks/1m/A/AAPL.parquet", seed.H0D4R1, "stocks"),
    ("data/indices/1m/SPX500USD.parquet", seed.H0D4R1, "indices"),
    ("data/options/1m/A/2026.parquet", seed.H0D4R1, "options"),
    ("data/futures/1m/ES.parquet", seed.H0D4R1, "futures1m"),
    ("data/fed_rate/daily/US3M.parquet", seed.H0D4R1, "rates"),
    ("data/futures/tick/ES/ES_tick_20260830_20260901.parquet", seed.H0D4R1, "tick"),
    ("data/futures/crypto_perp_aggtrades/ETHUSDT/ETHUSDT_aggtrades_2025-12-16.parquet", seed.H0D4R1, "aggtrades"),
])
def test_category_routing(path, source, cat):
    import re
    assert re.match(source.file_re, path)
    assert seed.category_of(source, path).name == cat


def test_unused_categories_are_not_matched():
    import re
    for path in ("data/crypto/1m/BTC.parquet", "data/macro/cpi.parquet", "data/vix/1m/VIX.parquet"):
        assert not re.match(seed.H0D4R1.file_re, path)


def test_stocks_load_after_futures_and_indices_but_gap_fill_only():
    names = [c.name for c in seed.H0D4R1.categories]
    assert names.index("stocks") > names.index("indices")
    stocks = seed.category_of(seed.H0D4R1, "data/stocks/1m/A/AAPL.parquet")
    assert stocks.gap_fill and stocks.table == "us_equity_ohlcv"
    assert not seed.MITO.categories[0].gap_fill


def test_indices_are_catalogued_apart_from_equities():
    idx = seed.category_of(seed.H0D4R1, "data/indices/1m/SPX500USD.parquet")
    assert idx.dataset == "index" and idx.constants["exchange"] == "index"


# ---------------------------------------------------------------- parquet -> COPY rows

def _write(tmp_path, rel, table: pa.Table) -> str:
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, p)
    return str(p)


def test_frames_map_options_columns(tmp_path):
    ts = pd.Timestamp("2026-01-05 14:31", tz="UTC")
    path = _write(tmp_path, "data/options/1m/A/2026.parquet", pa.table({
        "ts": [ts], "underlying": [" aapl "], "expiry": [date(2026, 1, 16)], "right": ["C"],
        "strike": [200.0], "open": [1.0], "high": [1.2], "low": [0.9], "close": [1.1], "volume": [5.0]}))
    cat = seed.category_of(seed.H0D4R1, "data/options/1m/A/2026.parquet")
    df = next(seed._frames(path, cat))
    assert list(df.columns) == list(cat.copy_cols)
    row = df.iloc[0]
    assert row["symbol"] == "AAPL" and row["exchange"] == "us_option" and row["source"] == "h0d4r1"
    assert row["right"] == "C" and row["strike"] == 200.0


def test_frames_take_aggtrade_symbol_from_directory(tmp_path):
    rel = "data/futures/crypto_perp_aggtrades/ETHUSDT/ETHUSDT_aggtrades_2025-12-16.parquet"
    path = _write(tmp_path, rel, pa.table({
        "agg_trade_id": [1], "price": [3000.0], "quantity": [0.5], "first_trade_id": [10], "last_trade_id": [11],
        "transact_time": [0], "is_buyer_maker": [True], "ts": [pd.Timestamp("2025-12-16", tz="UTC")]}))
    df = next(seed._frames(path, seed.category_of(seed.H0D4R1, rel)))
    assert df.iloc[0]["symbol"] == "ETHUSDT" and bool(df.iloc[0]["is_buyer_maker"]) is True


def test_tsv_stream_and_coverage(tmp_path):
    t0, t1 = pd.Timestamp("2024-06-03 13:30", tz="UTC"), pd.Timestamp("2024-06-03 13:31", tz="UTC")
    path = _write(tmp_path, "data/ohlcv_2024-06.parquet", pa.table({
        "timestamp": [t0, t1, t0], "ticker": ["AAPL", "AAPL", "MSFT"],
        "open": [1.0, 2.0, 3.0], "high": [1.0, 2.0, 3.0], "low": [1.0, 2.0, 3.0], "close": [1.0, 2.0, 3.0],
        "volume": [10.0, None, 30.0]}))
    cov = seed._Coverage()
    stream = seed._GenStream(seed._tsv(seed._frames(path, seed.MITO.categories[0]), cov))
    text = stream.read().decode()
    lines = text.strip().split("\n")
    assert len(lines) == 3 and all(len(l.split("\t")) == len(seed.MITO.categories[0].copy_cols) for l in lines)
    assert "\\N" in lines[1]                      # missing volume -> NULL
    assert cov.stats["AAPL"][2] == 2 and cov.stats["AAPL"][0] == t0 and cov.stats["AAPL"][1] == t1


def test_sort_key_orders_by_symbol_then_name():
    paths = ["data/options/1m/B/2025.parquet", "data/options/1m/A/2026.parquet", "data/options/1m/A/2025.parquet"]
    assert sorted(paths, key=seed.sort_key)[0] == "data/options/1m/A/2025.parquet"


# ---------------------------------------------------------------- adopt-progress

class _FakeCursor:
    def __init__(self, sink):
        self.sink = sink

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sink.append((sql, params))


class _FakeConn:
    def __init__(self):
        self.rows = []

    def cursor(self):
        return _FakeCursor(self.rows)

    def commit(self):
        pass

    def close(self):
        pass


def test_adopt_progress_maps_host_paths_to_repo_paths(tmp_path, monkeypatch):
    mito = tmp_path / "us_seed_loader_progress.json"
    mito.write_text(json.dumps({"processed_files": ["/mnt/x/OHLCV-1m/data/ohlcv_2024-06.parquet"]}))
    deriv = tmp_path / "us_deriv_loader_progress.json"
    deriv.write_text(json.dumps({"files_done": {
        "/home/u/.cache/hf/snapshots/rev/data/options/1m/A/2026.parquet": {"rows": 42},
        "/home/u/.cache/hf/snapshots/rev/data/futures/1m/ES.parquet": {"rows": 7},
        "/home/u/.cache/hf/snapshots/rev/data/indices/1m/SPX500USD.parquet": {"rows": 9}}}))
    conn = _FakeConn()
    captured = []
    monkeypatch.setattr(db, "connect_bulk", lambda: conn)
    import psycopg2.extras
    monkeypatch.setattr(psycopg2.extras, "execute_values", lambda cur, sql, rows: captured.extend(rows))
    counts = seed.adopt_progress([str(mito), str(deriv)])
    assert counts == {"mito0o852": 1, "h0d4r1": 3}
    moved = [p for sql, p in conn.rows if "DELETE FROM us_symbol_catalog" in sql]
    assert moved == [(["SPX500USD"],)]
    by_path = {r[1]: r for r in captured}
    assert by_path["data/ohlcv_2024-06.parquet"][2] == "equity"
    assert by_path["data/options/1m/A/2026.parquet"][3] == 42


# ---------------------------------------------------------------- corporate actions

def test_parse_actions_filters_noise():
    rows = ca.parse_actions([["2020-08-31", "split", 4.0, None], ["2020-08-07", "dividend", None, 0.82],
                             ["2021-01-01", "split", 1.0, None], ["2021-02-01", "dividend", None, 0.0],
                             ["2022-01-01", "split", float("nan"), None]])
    assert rows == [(date(2020, 8, 31), "split", 4.0, None), (date(2020, 8, 7), "dividend", None, 0.82)]


def test_yahoo_ticker_share_classes():
    assert ca.yahoo_ticker("BRK.B") == "BRK-B" and ca.yahoo_ticker("AAPL") == "AAPL"


def test_yahoo_fetch_script_has_no_app_imports():
    src = open(os.path.join(os.path.dirname(ca.__file__), "yahoo_fetch.py")).read()
    assert "from app" not in src and "import app" not in src


# ---------------------------------------------------------------- credentials

def test_resolve_uses_service_environment_without_platform_env(monkeypatch, tmp_path):
    for k in list(os.environ):
        if k.startswith(("US_DB_", "TIMESCALE_")):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(db, "CANDIDATE_ENV_FILES", [str(tmp_path / "missing.env")])
    monkeypatch.setenv("TIMESCALE_HOST", "dbhost")
    monkeypatch.setenv("TIMESCALE_MARKET_DATA_DB", "market_data")
    monkeypatch.setenv("TIMESCALE_USERNAME", "svc")
    monkeypatch.setenv("TIMESCALE_PASSWORD", "x")
    p = db.resolve_us_db()
    assert (p["host"], p["dbname"], p["user"], p["port"]) == ("dbhost", "market_data", "svc", 5432)


def test_resolve_reads_quoted_env_file_with_spaces(monkeypatch, tmp_path):
    for k in list(os.environ):
        if k.startswith(("US_DB_", "TIMESCALE_")):
            monkeypatch.delenv(k, raising=False)
    f = tmp_path / ".env"
    f.write_text("# c\nTIMESCALE_HOST = '10.0.0.1'\nTIMESCALE_MARKET_DATA_DB = \"market_data\"\n"
                 "TIMESCALE_PASSWORD = 'pw'\nTIMESCALE_PORT = 5433\n")
    monkeypatch.setattr(db, "CANDIDATE_ENV_FILES", [str(f)])
    p = db.resolve_us_db()
    assert (p["host"], p["dbname"], p["port"], p["user"]) == ("10.0.0.1", "market_data", 5433, "postgres")


def test_platform_env_file_wins_over_process_environment(monkeypatch, tmp_path):
    for k in list(os.environ):
        if k.startswith("US_DB_"):
            monkeypatch.delenv(k, raising=False)
    f = tmp_path / ".env"
    f.write_text("TIMESCALE_HOST = 'canonical'\nTIMESCALE_MARKET_DATA_DB = 'market_data'\nTIMESCALE_PASSWORD = 'pw'\n")
    monkeypatch.setattr(db, "CANDIDATE_ENV_FILES", [str(f)])
    monkeypatch.setenv("TIMESCALE_HOST", "devhost")
    monkeypatch.setenv("TIMESCALE_MARKET_DATA_DB", "market_data_dev1")
    monkeypatch.setenv("TIMESCALE_PASSWORD", "x")
    assert db.resolve_us_db()["host"] == "canonical"


def test_resolve_raises_without_credentials(monkeypatch, tmp_path):
    for k in list(os.environ):
        if k.startswith(("US_DB_", "TIMESCALE_")):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(db, "CANDIDATE_ENV_FILES", [str(tmp_path / "none")])
    with pytest.raises(RuntimeError):
        db.resolve_us_db()


# ---------------------------------------------------------------- schema

def test_frames_take_rate_symbol_from_file_name(tmp_path):
    rel = "data/fed_rate/daily/US3M.parquet"
    path = _write(tmp_path, rel, pa.table({
        "open": [5.2], "high": [5.2], "low": [5.2], "close": [5.21], "volume": [0.0],
        "ts": [pd.Timestamp("2024-03-11 13:30", tz="UTC")]}))
    cat = seed.category_of(seed.H0D4R1, rel)
    df = next(seed._frames(path, cat))
    assert list(df.columns) == ["time", "symbol", "close", "source"]
    assert df.iloc[0]["symbol"] == "US3M" and df.iloc[0]["close"] == 5.21
    assert cat.gap_fill and cat.table == "us_rates"     # duplicate dates in the file are dropped


class _Cur:
    def __init__(self, rows):
        self.rows, self.inserted = rows, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        pass

    def fetchall(self):
        return [(p,) for p in self.rows]


class _Conn:
    def __init__(self, rows):
        self.cur = _Cur(rows)

    def cursor(self):
        return self.cur

    def commit(self):
        pass


def test_manifest_relisted_when_a_category_is_missing(monkeypatch):
    """A stored listing from before the rates category existed must be listed again."""
    old = ["data/futures/1m/ES.parquet", "data/stocks/1m/A/AAPL.parquet"]
    listed = old + ["data/fed_rate/daily/US3M.parquet"]
    import huggingface_hub
    monkeypatch.setattr(huggingface_hub.HfApi, "list_repo_files", lambda self, *a, **k: listed)
    import psycopg2.extras
    monkeypatch.setattr(psycopg2.extras, "execute_values", lambda cur, sql, rows: cur.inserted.extend(rows))
    conn = _Conn(old)
    out = seed.list_files(conn, seed.H0D4R1)
    assert "data/fed_rate/daily/US3M.parquet" in out and set(old) <= set(out)
    assert ("h0d4r1", "data/fed_rate/daily/US3M.parquet") in conn.cur.inserted


def test_manifest_used_as_is_when_every_category_is_present(monkeypatch):
    stored = [c.prefix + "X.parquet" for c in seed.H0D4R1.categories]
    import huggingface_hub
    monkeypatch.setattr(huggingface_hub.HfApi, "list_repo_files",
                        lambda self, *a, **k: pytest.fail("must not list the Hub"))
    assert set(seed.list_files(_Conn(stored), seed.H0D4R1)) == set(stored)


def test_schema_has_seed_tables_and_source_column():
    from app.db import schema
    assert "source" in schema.CREATE_TABLE_STATEMENTS["us_equity_ohlcv"]
    for t in ("us_symbol_catalog", "us_corporate_actions", "us_corporate_actions_fetch", "us_seed_files"):
        assert t in schema.CREATE_TABLE_STATEMENTS
    assert set(seed.US_TABLES) <= set(schema.CREATE_TABLE_STATEMENTS)
