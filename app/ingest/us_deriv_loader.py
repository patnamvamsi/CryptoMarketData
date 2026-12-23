"""
us_deriv_loader.py — Seed loader for the h0d4r1 historical-market-data dataset.

Categories (local Parquet snapshot → market_data):
  options    options/1m/<SYM>/<YEAR>.parquet                → us_options_ohlcv
  futures1m  futures/1m/<SYM>.parquet (ES/GC/NQ/SI)         → us_futures_ohlcv
  tick       futures/tick/<SYM>/*.parquet                   → us_futures_tick
  aggtrades  futures/crypto_perp_aggtrades/<SYM>/*.parquet  → crypto_perp_aggtrades
  stocks     stocks/1m/<SYM>/<SYM>.parquet                  → us_equity_ohlcv (source='h0d4r1')
  indices    indices/1m/<SYM>.parquet                       → us_equity_ohlcv (exchange='index')

Design (docs/US_DERIVATIVES_PROPOSAL.md):
  - COPY fast path (pandas to_csv → copy_expert), one transaction per file,
    so a crash never leaves partial files behind (rollback is atomic).
  - Resumable: progress file marks committed files (atomic save, done-immediately-after-commit).
  - Oldest-first file order.
  - NUMERIC OHLCV, exchange tags per house convention, source='h0d4r1'.

Usage:
  python app/ingest/us_deriv_loader.py --category all
  python app/ingest/us_deriv_loader.py --category options --limit-files 2   # smoke
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import logging
import os
import sys
import time

import pandas as pd
import pyarrow.parquet as pq
import psycopg2

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("us_deriv_loader")

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROGRESS_FILE = os.path.join(REPO_ROOT, "us_deriv_loader_progress.json")

DATA_ROOT = os.path.expanduser(
    "~/.cache/huggingface/hub/datasets--h0d4r1--historical-market-data"
    "/snapshots/b753968d50ce4284f79aa29dc962ca0adfd98c1a/data"
)

SOURCE_TAG = "h0d4r1"
BATCH_ROWS = 100_000  # pandas chunk size for the COPY stream


# ---------------------------------------------------------------------------
# Category → (table, COPY column list, source parquet columns, constants)
# ---------------------------------------------------------------------------
CATEGORIES: dict[str, dict] = {
    "options": {
        "root": "options/1m",
        "table": "us_options_ohlcv",
        "copy_cols": ["time", "exchange", "symbol", "interval",
                      "expiry", "right", "strike",
                      "open", "high", "low", "close", "volume", "source"],
        "src_map": {  # target col → source parquet col
            "time": "ts", "symbol": "underlying", "expiry": "expiry",
            "right": "right", "strike": "strike",
            "open": "open", "high": "high", "low": "low",
            "close": "close", "volume": "volume",
        },
        "constants": {"exchange": "us_option", "interval": "1m", "source": SOURCE_TAG},
    },
    "futures1m": {
        "root": "futures/1m",
        "table": "us_futures_ohlcv",
        "copy_cols": ["time", "exchange", "symbol", "interval",
                      "open", "high", "low", "close", "volume", "source"],
        "src_map": {"time": "ts", "symbol": "symbol",
                    "open": "open", "high": "high", "low": "low",
                    "close": "close", "volume": "volume"},
        "constants": {"exchange": "us_futures", "interval": "1m", "source": SOURCE_TAG},
    },
    "tick": {
        "root": "futures/tick",
        "table": "us_futures_tick",
        "copy_cols": ["time", "exchange", "symbol", "price", "volume", "ask", "source"],
        "src_map": {"time": "ts", "symbol": "symbol",
                    "price": "price", "volume": "volume", "ask": "ask"},
        "constants": {"exchange": "us_futures", "source": SOURCE_TAG},
    },
    "aggtrades": {
        "root": "futures/crypto_perp_aggtrades",
        "table": "crypto_perp_aggtrades",
        "copy_cols": ["time", "symbol", "agg_trade_id", "price", "quantity",
                      "first_trade_id", "last_trade_id", "is_buyer_maker", "source"],
        "src_map": {"time": "ts", "agg_trade_id": "agg_trade_id",
                    "price": "price", "quantity": "quantity",
                    "first_trade_id": "first_trade_id", "last_trade_id": "last_trade_id",
                    "is_buyer_maker": "is_buyer_maker"},
        # symbol comes from the parent directory name (e.g. BTCUSDT)
        "constants": {"source": SOURCE_TAG},
    },
    "stocks": {
        "root": "stocks/1m",
        "table": "us_equity_ohlcv",
        "copy_cols": ["time", "exchange", "symbol", "interval",
                      "open", "high", "low", "close", "volume", "source"],
        "src_map": {"time": "ts", "symbol": "symbol",
                    "open": "open", "high": "high", "low": "low",
                    "close": "close", "volume": "volume"},
        "constants": {"exchange": "us_equity", "interval": "1m", "source": SOURCE_TAG},
    },
    "indices": {
        "root": "indices/1m",
        "table": "us_equity_ohlcv",
        "copy_cols": ["time", "exchange", "symbol", "interval",
                      "open", "high", "low", "close", "volume", "source"],
        "src_map": {"time": "ts", "symbol": "symbol",
                    "open": "open", "high": "high", "low": "low",
                    "close": "close", "volume": "volume"},
        "constants": {"exchange": "index", "interval": "1m", "source": SOURCE_TAG},
    },
}

# copy order of categories for 'all' (biggest first so progress is visible early)
CATEGORY_ORDER = ["options", "stocks", "aggtrades", "tick", "futures1m", "indices"]


# ---------------------------------------------------------------------------
# Progress file
# ---------------------------------------------------------------------------
def load_progress(path: str = PROGRESS_FILE) -> dict:
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {"files_done": {}, "rows_done": {}}


def save_progress(prog: dict, path: str = PROGRESS_FILE) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(prog, f)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# File discovery
# ---------------------------------------------------------------------------
def discover(category: str, data_root: str) -> list[str]:
    """All parquet files for a category, oldest-first."""
    root = CATEGORIES[category]["root"]
    base = os.path.join(data_root, root)
    files: list[str] = []
    for dirpath, _dirnames, filenames in os.walk(base):
        for fn in filenames:
            if fn.endswith(".parquet"):
                files.append(os.path.join(dirpath, fn))
    # oldest-first: symbol, then filename (year/date embedded in name)
    files.sort(key=lambda p: (os.path.basename(os.path.dirname(p)), os.path.basename(p)))
    return files


# ---------------------------------------------------------------------------
# COPY streaming
# ---------------------------------------------------------------------------
class _GenStream(io.RawIOBase):
    """Adapts a text generator to the read() interface psycopg2 copy_expert needs."""

    def __init__(self, gen):
        self._gen = iter(gen)
        self._buf = ""

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if size == -1:
            parts = [self._buf]
            for chunk in self._gen:
                parts.append(chunk)
            self._buf = ""
            return "".join(parts).encode("utf-8")
        while len(self._buf) < size:
            try:
                self._buf += next(self._gen)
            except StopIteration:
                break
        out, self._buf = self._buf[:size], self._buf[size:]
        return out.encode("utf-8")


def copy_file(cur, path: str, category: str) -> int:
    """COPY one parquet file into the category table. Returns rows written.

    Single transaction: commit happens by the caller after this returns
    (atomic per file — a crash rolls the whole file back).
    """
    cat = CATEGORIES[category]
    table = cat["table"]
    copy_cols = cat["copy_cols"]
    src_map = cat["src_map"]
    constants = cat["constants"]

    pf = pq.ParquetFile(path)
    n_rows = pf.metadata.num_rows

    def text_gen():
        dir_symbol = os.path.basename(os.path.dirname(path))
        for batch in pf.iter_batches(batch_size=BATCH_ROWS):
            df = batch.to_pandas()
            parts: list = []
            for col in copy_cols:
                if col in src_map:
                    parts.append(df[src_map[col]])
                elif col == "symbol":
                    # symbol encoded in directory name (crypto_perp_aggtrades)
                    parts.append(pd.Series([dir_symbol] * len(df), index=df.index))
                else:
                    parts.append(pd.Series([constants[col]] * len(df), index=df.index))
            out = pd.concat(parts, axis=1)
            out.columns = copy_cols
            buf = io.StringIO()
            out.to_csv(buf, sep="\t", header=False, index=False,
                       quoting=csv.QUOTE_MINIMAL, na_rep="\\N")  # NaN -> NULL (COPY \N)
            yield buf.getvalue()

    quoted = ", ".join(f'"{c}"' if c == "right" else c for c in copy_cols)
    sql = f"COPY {table} ({quoted}) FROM STDIN"
    cur.copy_expert(sql, _GenStream(text_gen()))
    return n_rows


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--category", default="all",
                    choices=["all", *CATEGORY_ORDER])
    ap.add_argument("--limit-files", type=int, default=0,
                    help="stop after N files per category (smoke test)")
    ap.add_argument("--data-root", default=DATA_ROOT)
    ap.add_argument("--progress-file", default=PROGRESS_FILE,
                    help="separate progress file per parallel worker")
    ap.add_argument("--shard", default=None,
                    help="i/n: process only files where md5(path) %% n == i (parallel workers)")
    args = ap.parse_args()

    def keep_shard(path: str) -> bool:
        if not args.shard:
            return True
        i, n = (int(x) for x in args.shard.split("/"))
        h = int.from_bytes(hashlib.md5(path.encode()).digest()[:4], "big")
        return h % n == i

    cats = CATEGORY_ORDER if args.category == "all" else [args.category]

    env = {}
    for line in open(os.path.join(REPO_ROOT, "..", ".env")):
        line = line.strip()
        if line.startswith("TIMESCALE_") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip("'\"")
    kw = dict(host=env.get("TIMESCALE_HOST", "192.168.0.201"),
              port=int(env.get("TIMESCALE_PORT", 5432)),
              dbname="market_data",
              user=env.get("TIMESCALE_USER", "postgres"), connect_timeout=10)
    kw["password"] = env.get("TIMESCALE_PASSWORD")

    conn = psycopg2.connect(**kw)
    conn.autocommit = False
    cur = conn.cursor()
    # Bulk-load mode: load is resumable + idempotent-per-file, skip WAL fsync on commit.
    cur.execute("SET SESSION synchronous_commit = 'off'")

    prog = load_progress(args.progress_file)
    t_start = time.time()
    total_rows = 0
    total_files = 0

    try:
        for category in cats:
            files = discover(category, args.data_root)
            todo = [f for f in files
                    if f not in prog["files_done"] and keep_shard(f)]
            if args.limit_files:
                todo = todo[:args.limit_files]
            log.info("[%s] files total=%d todo=%d", category, len(files), len(todo))
            t_cat = time.time()
            for i, path in enumerate(todo):
                t0 = time.time()
                rows = copy_file(cur, path, category)
                conn.commit()
                prog["files_done"][path] = {
                    "rows": rows,
                    "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
                prog["rows_done"][category] = prog["rows_done"].get(category, 0) + rows
                save_progress(prog, args.progress_file)
                total_rows += rows
                total_files += 1
                if (i + 1) % 10 == 0 or i + 1 == len(todo):
                    rate = (i + 1) / max(time.time() - t_cat, 0.01)
                    log.info("[%s] %d/%d files  %s rows so far  %.1f files/min  "
                             "elapsed %s",
                             category, i + 1, len(todo),
                             f"{prog['rows_done'].get(category, 0):,}", rate * 60,
                             f"{time.time() - t_start:.0f}s")
            log.info("[%s] DONE in %.0fs — %s rows (this category)",
                     category, time.time() - t_cat,
                     f"{prog['rows_done'].get(category, 0):,}")
    except KeyboardInterrupt:
        conn.rollback()
        save_progress(prog, args.progress_file)
        log.warning("interrupted — progress saved; %d files, %s rows committed so far",
                    total_files, f"{total_rows:,}")
        return 130
    finally:
        conn.close()

    log.info("ALL DONE: %d files, %s rows in %.0fs",
             total_files, f"{total_rows:,}", time.time() - t_start)
    return 0


if __name__ == "__main__":
    sys.exit(main())
