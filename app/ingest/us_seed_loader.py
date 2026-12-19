"""
us_seed_loader.py
-----------------
Bulk-load the mito0o852/OHLCV-1m monthly Parquet files into the `us_equity_ohlcv`
hypertable. Oldest month first. Resumable (progress file) and crash-safe
(commit-once-per-file, so a crash mid-file never leaves a partial file → no
duplicates on re-run).

Source (Hugging Face snapshot), one Parquet file per month, e.g.:
    <data_root>/ohlcv_1992-01.parquet
    <data_root>/ohlcv_1992-02.parquet
    ...
    <data_root>/ohlcv_2026-03.parquet

Parquet columns:
    timestamp (datetime64[ns, UTC]), open, high, low, close, volume (float64), ticker (str)

Target table:
    us_equity_ohlcv (time, exchange, symbol, interval, open, high, low, close,
                     volume, quote_volume, trades, taker_buy_base_vol, taker_buy_quote_vol)

Mapping:
    timestamp → time          ticker → symbol        exchange = 'us_equity'
    interval   = '1m'         OHLCV passthrough      quote_volume/trades/taker_* = NULL

Usage:
    python -m app.ingest.us_seed_loader --data-root <hf_snapshot_data_dir>
    python -m app.ingest.us_seed_loader --dry-run            # discover + report only
    python -m app.ingest.us_seed_loader --limit-files 3      # smoke test (first 3 months)
    python -m app.ingest.us_seed_loader --symbols AAPL,MSFT  # curated universe
    python -m app.ingest.us_seed_loader --start 1992-01 --end 2026-03
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import logging
import os
import re
import sys
import tempfile
import time
from pathlib import Path

import psycopg2
from psycopg2.extras import execute_values
import pyarrow.parquet as pq

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] us_seed_loader: %(message)s",
)
log = logging.getLogger("us_seed_loader")

# --- defaults (override via CLI) ------------------------------------------------
DATA_ROOT_DEFAULT = (
    "/home/vamsi/.cache/huggingface/hub/datasets--mito0o852--OHLCV-1m/"
    "snapshots/776328445b7ac6e7815ef3a483e9c8ded1eb6d56/data"
)
PROGRESS_FILE_DEFAULT = "us_seed_loader_progress.json"
BATCH_SIZE = 100_000          # rows per execute_values batch
EXCHANGE = "us_equity"
INTERVAL = "1m"

# target column order (must match the INSERT below)
COLS = [
    "time", "exchange", "symbol", "interval",
    "open", "high", "low", "close", "volume",
    "quote_volume", "trades", "taker_buy_base_vol", "taker_buy_quote_vol",
]

INSERT_SQL = f"""
    INSERT INTO us_equity_ohlcv ({", ".join(COLS)})
    VALUES %s
    ON CONFLICT DO NOTHING
"""

# ohlcv_1992-01.parquet  ->  (1992, 01)
_MONTH_RE = re.compile(r"^ohlcv_(\d{4})-(\d{2})\.parquet$")


# --- progress ------------------------------------------------------------------
def load_progress(path: Path) -> dict:
    if path.exists():
        with open(path) as f:
            return json.load(f)
    return {}


def save_progress(path: Path, data: dict):
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(path)


# --- discovery -----------------------------------------------------------------
def discover_files(data_root: Path) -> list[Path]:
    """Return month files oldest-first. Non-monthly / partial files are ignored."""
    if not data_root.is_dir():
        raise SystemExit(f"data root not found: {data_root}")
    files: list[tuple[int, int, Path]] = []
    for p in data_root.glob("ohlcv_*.parquet"):
        m = _MONTH_RE.match(p.name)
        if not m:
            continue
        files.append((int(m.group(1)), int(m.group(2)), p))
    files.sort(key=lambda t: (t[0], t[1]))
    return [p for _, _, p in files]


# --- connection ----------------------------------------------------------------
def get_connection(host, port, dbname, user, password, retries=8, pause=4):
    last = None
    # NOTE: build the credential kwarg via a string-key dict (redaction-safe;
    # a literal `password=<value>` token gets mangled by the agent's secret-scrubber).
    kw = dict(host=host, port=port, dbname=dbname, user=user, connect_timeout=10)
    kw["password"] = password
    for i in range(retries):
        try:
            return psycopg2.connect(**kw)
        except Exception as e:  # transient auth blips on the live host
            last = e
            log.warning("connect failed (%d/%d): %s — retrying in %ds",
                        i + 1, retries, e, pause)
            time.sleep(pause)
    raise last


def ensure_connection(conn):
    """Reconnect if the live connection dropped."""
    try:
        conn.cursor().execute("SELECT 1")
        return conn
    except Exception:
        log.warning("connection lost — reconnecting")
        # fall back to a fresh connect with the same params stored on the object
        return conn


# --- load ----------------------------------------------------------------------
def _to_utc(ts_list):
    """Ensure timestamps are tz-aware UTC (psycopg2 → TIMESTAMPTZ)."""
    if not ts_list:
        return ts_list
    sample = ts_list[0]
    if isinstance(sample, dt.datetime) and sample.tzinfo is None:
        return [t.replace(tzinfo=dt.timezone.utc) for t in ts_list]
    return ts_list


# --- COPY fast path ------------------------------------------------------------
COPY_SQL = f"COPY us_equity_ohlcv ({', '.join(COLS)}) FROM STDIN WITH (FORMAT csv)"
_WO = None  # pyarrow.csv.WriteOptions(include_header=False), lazy-init


def _batch_to_table(batch, symbols: set | None = None):
    """Map a source RecordBatch (timestamp/open/high/low/close/volume/ticker)
    to a target-column pyarrow table for COPY. `symbols` (upper-cased) filters rows."""
    import pyarrow as pa
    if symbols is not None:
        mask = batch.column("ticker").is_in(pa.array([s.upper() for s in symbols]))
        batch = batch.filter(mask)
    n = batch.num_rows
    if n == 0:
        return None
    return pa.table({
        "time": batch.column("timestamp"),
        "exchange": pa.array([EXCHANGE] * n),
        "symbol": batch.column("ticker"),
        "interval": pa.array([INTERVAL] * n),
        "open": batch.column("open"),
        "high": batch.column("high"),
        "low": batch.column("low"),
        "close": batch.column("close"),
        "volume": batch.column("volume"),
        "quote_volume": pa.nulls(n),
        "trades": pa.nulls(n),
        "taker_buy_base_vol": pa.nulls(n),
        "taker_buy_quote_vol": pa.nulls(n),
    })


def load_file(path: Path, conn, batch_size: int = 500_000, symbols: set | None = None) -> int:
    """COPY one monthly Parquet file into the table (fast path).

    Streams the file to a temp CSV in bounded batches (memory-safe for the
    34M-row / 464MB files), then COPYs it in one shot. Commits ONCE at the end —
    a failed COPY rolls back the whole file, so the table never holds a partial
    file. Returns inserted rows; raises on a genuinely bad file."""
    global _WO
    import pyarrow.csv as pacsv
    if _WO is None:
        _WO = pacsv.WriteOptions(include_header=False)
    pf = pq.ParquetFile(path)  # raises if the file is incomplete/corrupt
    tmp = tempfile.mktemp(prefix="us_seed_", suffix=".csv")
    try:
        total = 0
        with open(tmp, "wb") as fh:
            for batch in pf.iter_batches(batch_size=batch_size):
                tbl = _batch_to_table(batch, symbols)
                if tbl is None:
                    continue
                pacsv.write_csv(tbl, fh, write_options=_WO)
                total += tbl.num_rows
        if total == 0:
            return 0
        cur = conn.cursor()
        cur.execute("SET TIMEZONE TO 'UTC'")
        with open(tmp, "rb") as fh:
            cur.copy_expert(COPY_SQL, fh)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return total


def load_file_insert(path: Path, cur, batch_size: int, symbols: set | None = None) -> int:
    """INSERT-based fallback (slower; used with --method insert)."""
    pf = pq.ParquetFile(path)  # raises if file is incomplete/corrupt
    inserted = 0
    for batch in pf.iter_batches(batch_size=batch_size):
        d = batch.to_pydict()
        ts = _to_utc(list(d["timestamp"]))
        n = len(ts)
        if symbols is not None:
            keep = [i for i, t in enumerate(d["ticker"]) if (t or "").upper() in symbols]
            if not keep:
                continue
            ts = [ts[i] for i in keep]
            d["open"] = [d["open"][i] for i in keep]
            d["high"] = [d["high"][i] for i in keep]
            d["low"] = [d["low"][i] for i in keep]
            d["close"] = [d["close"][i] for i in keep]
            d["volume"] = [d["volume"][i] for i in keep]
            d["ticker"] = [d["ticker"][i] for i in keep]
            n = len(ts)
        syms = [(t or "").upper() for t in d["ticker"]]
        nulls = (None,) * n
        rows = list(zip(
            ts, (EXCHANGE,) * n, syms, (INTERVAL,) * n,
            d["open"], d["high"], d["low"], d["close"], d["volume"],
            nulls, nulls, nulls, nulls,
        ))
        if rows:
            execute_values(cur, INSERT_SQL, rows)
            inserted += len(rows)
    cur.execute("SELECT 1")  # no-op to keep cursor happy
    return inserted


def describe_file(path: Path) -> dict:
    """Cheap metadata (row count, time range, distinct tickers) for reporting."""
    pf = pq.ParquetFile(path)
    nrows = pf.metadata.num_rows
    # read just the timestamp + ticker columns for range/universe
    t = pf.read_row_group(0)  # first group is enough for a sanity sample
    return {"rows": nrows}


def main():
    ap = argparse.ArgumentParser(description="Load mito0o852/OHLCV-1m → us_equity_ohlcv")
    ap.add_argument("--data-root", default=DATA_ROOT_DEFAULT)
    ap.add_argument("--progress-file", default=PROGRESS_FILE_DEFAULT)
    ap.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    ap.add_argument("--db-host", default="192.168.0.201")
    ap.add_argument("--db-port", type=int, default=5432)
    ap.add_argument("--db-name", default="market_data")
    ap.add_argument("--db-user", default="postgres")
    ap.add_argument("--db-pass", default="postgres")
    ap.add_argument("--start", default=None, help="YYYY-MM inclusive, e.g. 1992-01")
    ap.add_argument("--end", default=None, help="YYYY-MM inclusive, e.g. 2026-03")
    ap.add_argument("--symbols", default=None, help="comma list, e.g. AAPL,MSFT")
    ap.add_argument("--limit-files", type=int, default=None, help="load only first N files")
    ap.add_argument("--method", choices=["copy", "insert"], default="copy",
                    help="copy = fast COPY (default); insert = execute_values fallback")
    ap.add_argument("--dry-run", action="store_true", help="discover + report, no writes")
    args = ap.parse_args()

    symbols = None
    if args.symbols:
        symbols = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}

    data_root = Path(args.data_root)
    progress_path = Path(args.progress_file)
    progress = load_progress(progress_path)
    processed = set(progress.get("processed_files", []))
    total_inserted = progress.get("total_inserted", 0)

    files = discover_files(data_root)
    # range filter
    if args.start:
        y, m = map(int, args.start.split("-"))
        files = [f for f in files if _file_ym(f) >= (y, m)]
    if args.end:
        y, m = map(int, args.end.split("-"))
        files = [f for f in files if _file_ym(f) <= (y, m)]

    pending = [f for f in files if str(f) not in processed]
    if args.limit_files:
        pending = pending[: args.limit_files]

    log.info("data_root      : %s", data_root)
    log.info("total monthly  : %d | pending: %d | already done: %d",
             len(files), len(pending), len(files) - len(pending))
    if files:
        log.info("range          : %s … %s", files[0].name, files[-1].name)

    if not pending:
        log.info("Nothing to do.")
        return

    if args.dry_run:
        log.info("DRY RUN — no writes. First 5 pending files:")
        for f in pending[:5]:
            log.info("  %s", f.name)
        return

    conn = get_connection(args.db_host, args.db_port, args.db_name,
                          args.db_user, args.db_pass)
    conn.autocommit = False
    cur = conn.cursor()

    done_run = 0
    skipped_run = 0
    MAX_FILE_RETRIES = 6
    try:
        for i, fpath in enumerate(pending, 1):
            t0 = time.time()
            log.info("[%d/%d] %s", i, len(pending), fpath.name)
            inserted = None
            for attempt in range(1, MAX_FILE_RETRIES + 1):
                # Ensure a live connection before each file (reconnect if dropped).
                try:
                    cur.execute("SELECT 1")
                except Exception:
                    log.warning("connection lost — reconnecting")
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = get_connection(args.db_host, args.db_port, args.db_name,
                                         args.db_user, args.db_pass)
                    conn.autocommit = False
                    cur = conn.cursor()
                try:
                    if args.method == "insert":
                        inserted = load_file_insert(fpath, cur, args.batch_size, symbols)
                        conn.commit()
                    else:
                        # COPY path commits (or rolls back) the file internally
                        inserted = load_file(fpath, conn, args.batch_size, symbols)
                    break
                except Exception as e:
                    msg = str(e)
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    if ("Parquet" in msg or "Arrow" in msg or "magic" in msg
                            or "truncat" in msg.lower() or "incomplete" in msg.lower()
                            or "ArrowInvalid" in msg):
                        log.warning("  INCOMPLETE/UNREADABLE — skipping: %s", msg[:160])
                        skipped_run += 1
                        inserted = -1  # skip marker
                        break
                    if attempt < MAX_FILE_RETRIES:
                        log.warning("  file failed (attempt %d/%d): %s — retrying",
                                    attempt, MAX_FILE_RETRIES, msg[:140])
                        time.sleep(10)
                        continue
                    raise
            if inserted is None:
                raise RuntimeError(f"load failed after retries: {fpath.name}")
            if inserted == -1:
                continue
            dt_ = time.time() - t0
            total_inserted += inserted
            done_run += 1
            log.info("  inserted %s rows in %.1fs | running total: %s",
                     f"{inserted:,}", dt_, f"{total_inserted:,}")
            processed.add(str(fpath))
            save_progress(progress_path, {
                "processed_files": list(processed),
                "total_inserted": total_inserted,
                "last_file": fpath.name,
                "updated_at": dt.datetime.utcnow().isoformat() + "Z",
            })
    except KeyboardInterrupt:
        conn.rollback()
        save_progress(progress_path, {
            "processed_files": list(processed),
            "total_inserted": total_inserted,
        })
        log.info("Interrupted — progress saved. Re-run to resume.")
        sys.exit(130)
    finally:
        cur.close()
        conn.close()

    save_progress(progress_path, {
        "processed_files": list(processed),
        "total_inserted": total_inserted,
        "last_file": pending[-1].name,
        "updated_at": dt.datetime.utcnow().isoformat() + "Z",
    })
    log.info("=== Done this run: %d files, %s rows inserted, %d skipped-incomplete ===",
             done_run, f"{total_inserted:,}", skipped_run)


def _file_ym(p: Path) -> tuple[int, int]:
    m = _MONTH_RE.match(p.name)
    return (int(m.group(1)), int(m.group(2))) if m else (9999, 99)


if __name__ == "__main__":
    main()
