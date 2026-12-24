"""Build us_symbol_catalog in the canonical DB (192.168.0.201/market_data).

One-time GROUP BY over the big shared hypertables so the API can serve
symbol lists / ranges / counts via a tiny index-backed table.
Idempotent (ON CONFLICT upsert). Prints per-dataset timing.
"""
import time

from us_dbconn import connect

TABLE = """
CREATE TABLE IF NOT EXISTS us_symbol_catalog (
    dataset  text NOT NULL,
    symbol   text NOT NULL,
    first_ts timestamptz NOT NULL,
    last_ts  timestamptz NOT NULL,
    rows     bigint NOT NULL,
    PRIMARY KEY (dataset, symbol)
)"""

JOBS = [
    ("equity", "INSERT INTO us_symbol_catalog "
               "SELECT 'equity', symbol, min(time), max(time), count(*) "
               "FROM us_equity_ohlcv GROUP BY symbol"),
    ("options", "INSERT INTO us_symbol_catalog "
                "SELECT 'options', symbol, min(time), max(time), count(*) "
                "FROM us_options_ohlcv GROUP BY symbol"),
    ("futures_ohlcv", "INSERT INTO us_symbol_catalog "
                      "SELECT 'futures_ohlcv', symbol, min(time), max(time), count(*) "
                      "FROM us_futures_ohlcv GROUP BY symbol"),
    ("futures_tick", "INSERT INTO us_symbol_catalog "
                     "SELECT 'futures_tick', symbol, min(time), max(time), count(*) "
                     "FROM us_futures_tick GROUP BY symbol"),
]

UPSERT = " ON CONFLICT (dataset, symbol) DO UPDATE SET " \
         "first_ts=EXCLUDED.first_ts, last_ts=EXCLUDED.last_ts, rows=EXCLUDED.rows"

conn = connect()
conn.autocommit = True
cur = conn.cursor()
cur.execute(TABLE)

total = time.time()
for name, sql in JOBS:
    t0 = time.time()
    cur.execute(sql + UPSERT)
    n = cur.rowcount
    print(f"[catalog] {name}: {n} symbols in {(time.time()-t0)/60:.1f} min", flush=True)

cur.execute("SELECT dataset, count(*), min(first_ts), max(last_ts) "
            "FROM us_symbol_catalog GROUP BY dataset ORDER BY dataset")
for r in cur.fetchall():
    print(f"[catalog] {r[0]}: {r[1]} symbols, {r[2]} .. {r[3]}", flush=True)
conn.close()
print(f"[catalog] DONE total {(time.time()-total)/60:.1f} min", flush=True)
