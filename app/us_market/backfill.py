"""US live top-up: Yahoo Finance 1-minute bars for the gap the static h0d4r1 dataset leaves.

The h0d4r1 dataset ends 2026-10-24 (built 2026-10-30), so bars after that date come from
Yahoo.  Yahoo keeps only ~30 days of 1-minute data and allows at most 8 days per request,
so a run fills a window of <=7-day chunks and records each completed chunk in
``us_seed_files`` (source='yahoo', path='yahoo/<SYMBOL>/<start>..<end>').  Re-runs are
exactly-once (recorded chunks are skipped) and the gap-fill insert only adds (symbol, time)
pairs not already present, so overlapping windows and concurrent runs are safe.

Like ``yahoo_fetch.py`` it runs under the yfinance interpreter (``YF_PYTHON`` or the
image's ``/opt/yf`` venv):

    /opt/yf/bin/python -m app.us_market.backfill run  --start 2026-11-24 --end 2026-12-24 --universe-top 4000
    /opt/yf/bin/python -m app.us_market.backfill run  --symbols AAPL,MSFT --start 2026-12-15 --end 2026-12-24 --dry-run
    /opt/yf/bin/python -m app.us_market.backfill status

Daily top-up (weekdays, after the 16:00 ET close):

    /opt/yf/bin/python -m app.us_market.backfill run --start "$(date -u -d 'yesterday' +%F)" \
        --end "$(date -u -d 'tomorrow' +%F)" --universe-top 4000
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import io
import itertools
import json
import logging
import os
import queue
import random
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

log = logging.getLogger("us_backfill")

TABLE = "us_equity_ohlcv"
COLS = ("time", "exchange", "symbol", "interval", "open", "high", "low", "close", "volume", "source")
CONSTANTS = {"exchange": "us_equity", "interval": "1m", "source": "yahoo"}
CATALOG_DATASET = "equity"
CHUNK_DAYS = 7                       # Yahoo allows 8 days of 1m per request; stay inside
MAX_ATTEMPTS = 4                    # transient-error retries per chunk
STATE_DIR = os.getenv("US_BACKFILL_STATE") or os.path.expanduser("~/.cache/us_backfill")
CATALOG_UPSERT = ("ON CONFLICT (dataset, symbol) DO UPDATE SET "
                  "first_ts = LEAST(us_symbol_catalog.first_ts, EXCLUDED.first_ts), "
                  "last_ts = GREATEST(us_symbol_catalog.last_ts, EXCLUDED.last_ts), "
                  "rows = us_symbol_catalog.rows + EXCLUDED.rows")

# ------------------------------------------------------------------ db


def _us_db():
    """app/us_market/db.py loaded by path: it is self-contained (stdlib + psycopg2), and
    loading it directly keeps ``app/__init__.py`` (the full app stack) out of the yfinance venv."""
    import importlib.util
    path = os.path.abspath(os.path.join(os.path.dirname(__file__), "db.py"))
    spec = importlib.util.spec_from_file_location("us_market_db", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ------------------------------------------------------------------ universe


def universe(conn, top: int = 0, since: Optional[dt.date] = None,
             universe_file: str = None, symbols: Optional[str] = None) -> List[str]:
    """The symbols to top up: an explicit list, a file (one per line), or the catalog —
    liquid equities active recently (top ``top`` by total rows)."""
    if symbols:
        return [s.strip().upper() for s in symbols.split(",") if s.strip()]
    if universe_file:
        with open(universe_file) as f:
            return [ln.strip().upper() for ln in f if ln.strip()]
    if not top:
        raise SystemExit("universe: pass --symbols, --universe FILE, or --universe-top N")
    since = since or (dt.date.today() - dt.timedelta(days=120))
    with conn.cursor() as cur:
        cur.execute("SELECT symbol FROM us_symbol_catalog WHERE dataset=%s AND last_ts >= %s "
                    "ORDER BY rows DESC LIMIT %s", (CATALOG_DATASET, since, top))
        return [r[0] for r in cur.fetchall()]


def chunk_paths(symbols: List[str], start: dt.date, end: dt.date) -> List[str]:
    out = []
    for s in symbols:
        cur = start
        while cur < end:
            nxt = min(cur + dt.timedelta(days=CHUNK_DAYS), end)
            out.append(f"yahoo/{s}/{cur.isoformat()}..{nxt.isoformat()}")
            cur = nxt
    return out


def chunk_window(path: str) -> Tuple[dt.date, dt.date]:
    _, sym, rng = path.split("/", 2)
    a, b = rng.split("..")
    return dt.date.fromisoformat(a), dt.date.fromisoformat(b)


# ------------------------------------------------------------------ fetch


class TransientFetch(Exception):
    pass


def fetch_chunk(symbol: str, start: dt.date, end: dt.date):
    """1m bars for [start, end) from Yahoo, or None (no data / unavailable).

    Raises TransientFetch for retryable failures and a bare Exception for permanent ones.
    """
    import yfinance as yf
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            df = yf.Ticker(symbol).history(start=start.isoformat(), end=end.isoformat(),
                                           interval="1m", auto_adjust=False)
            if df is None:
                return None
            df = df.dropna(subset=["Open", "High", "Low", "Close"])
            return df if len(df) else None
        except Exception as e:                       # yfinance raises many specific types
            msg = str(e)
            if "last 30 days" in msg:
                return None                          # older than Yahoo's 1m horizon: not retryable
            if "8 days" in msg:                      # our chunks are <= 7 days; shouldn't happen
                raise
            if attempt < MAX_ATTEMPTS:
                sleep = 5 * (2 ** (attempt - 1)) + random.uniform(0, 3)
                log.debug("%s: attempt %d failed (%s); retrying in %.0f s", symbol, attempt, msg[:80], sleep)
                time.sleep(sleep)
                continue
            raise TransientFetch(msg[:200]) from e


# ------------------------------------------------------------------ store


def _rows(symbol: str, df) -> List[tuple]:
    """(time UTC, exchange, symbol, interval, open, high, low, close, volume, source) tuples."""
    out = []
    idx = df.index
    for i in range(len(df)):
        ts = idx[i].to_pydatetime().astimezone(dt.timezone.utc)
        o, h, l, c = (float(df.iloc[i, j]) for j in range(4))
        v = df.iloc[i, 4]
        out.append((ts, CONSTANTS["exchange"], symbol, CONSTANTS["interval"],
                    round(o, 6), round(h, 6), round(l, 6), round(c, 6),
                    int(v) if v == v else 0, CONSTANTS["source"]))
    return out


def _stream(rows: List[tuple]):
    def gen():
        yield "\n".join("\t".join(_cell(c) for c in r) for r in rows)
    return gen()


class _GenStream(io.RawIOBase):
    """Adapts a text generator to the read() interface psycopg2's copy_expert needs (mirrors seed.py)."""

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


def _cell(v):
    if v is None:
        return "\\N"
    if isinstance(v, float):
        return repr(v)
    return str(v)


def store_chunk(conn, symbol: str, df, path: str) -> int:
    """One (symbol, chunk) in one transaction: gap-fill insert + catalog + us_seed_files.

    Gap-fill is chunk-prunable: this TimescaleDB build has NO usable (symbol, time) index
    (chunk children were never built), so a NOT EXISTS anti-join is a full 8.7B-row scan.
    Instead the existence check is time-bounded — the time predicate prunes hypertable
    chunks, scanning only the few relevant ones — dups are filtered in Python and the rest
    COPY'd in.  Per-symbol advisory lock serializes concurrent runs of the same symbol."""
    rows = _rows(symbol, df)
    t_min, t_max = df.index.min(), df.index.max()
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"uslive:{symbol}",))
        cur.execute(f"SELECT time FROM {TABLE} WHERE symbol = %s AND time >= %s AND time <= %s",
                    (symbol, t_min, t_max))
        existing = {r[0] for r in cur.fetchall()}
        if existing:
            rows = [r for r in rows if r[0] not in existing]
        if not rows:
            conn.commit()
            return 0
        cur.execute(f"CREATE TEMP TABLE _backfill_stage (LIKE {TABLE} INCLUDING DEFAULTS) ON COMMIT DROP")
        cur.copy_expert(f"COPY _backfill_stage ({', '.join(COLS)}) FROM STDIN", _GenStream(_stream(rows)))
        cols = ", ".join(COLS)
        sel = ", ".join(f"s.{c}" for c in COLS)
        cur.execute(f"INSERT INTO {TABLE} ({cols}) SELECT {sel} FROM _backfill_stage s")
        inserted = cur.rowcount
        cur.execute(f"""
            INSERT INTO us_symbol_catalog (dataset, symbol, first_ts, last_ts, rows)
            SELECT %s, %s, min(time), max(time), %s FROM _backfill_stage
            {CATALOG_UPSERT}""", (CATALOG_DATASET, symbol, int(inserted)))
        cur.execute("INSERT INTO us_seed_files (source, path, category, rows) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT DO NOTHING", ("yahoo", path, "stocks", int(inserted)))
    conn.commit()
    return int(inserted)


def loaded_paths(conn, paths: List[str]) -> set:
    if not paths:
        return set()
    with conn.cursor() as cur:
        cur.execute("SELECT path FROM us_seed_files WHERE source='yahoo' AND path = ANY(%s)", (paths,))
        return {r[0] for r in cur.fetchall()}


# ------------------------------------------------------------------ run


@dataclass
class Progress:
    done: int = 0
    inserted: int = 0
    fetched: int = 0
    existing: int = 0
    failed: List[str] = field(default_factory=list)
    skipped: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)


def _record(p: Progress, fetched: int, inserted: int):
    with p.lock:
        p.done += 1
        p.fetched += fetched
        p.inserted += inserted
        p.existing += max(0, fetched - inserted)


def _worker(name: str, q: "queue.Queue", p: Progress, state: dict, stop: threading.Event) -> None:
    db = _us_db()
    conn = db.connect_bulk()
    try:
        with conn.cursor() as cur:
            cur.execute("SET synchronous_commit = off")
        conn.commit()
        while not stop.is_set():
            try:
                path = q.get_nowait()
            except queue.Empty:
                return
            try:
                symbol, (start, end) = path
                key = f"yahoo/{symbol}/{start.isoformat()}..{end.isoformat()}"
                df = fetch_chunk(symbol, start, end)
                if df is None:
                    with p.lock:
                        p.done += 1
                        state[key] = {"status": "empty", "ts": int(time.time())}
                else:
                    inserted = store_chunk(conn, symbol, df, key)
                    _record(p, len(df), inserted)
                    with p.lock:
                        state[key] = {"status": "ok", "rows": inserted, "ts": int(time.time())}
                    log.info("%s: %d bars, %d new, %d existing", symbol, len(df), inserted, len(df) - inserted)
            except Exception as e:
                conn.rollback()
                with p.lock:
                    p.done += 1
                    p.failed.append(f"{path[0]}: {e!r}"[:160])
                    state[f"yahoo/{path[0]}/{path[1][0]}..{path[1][1]}"] = {"status": "failed", "err": str(e)[:200],
                                                                                "ts": int(time.time())}
                log.warning("%s failed: %r", path[0], str(e)[:120])
            finally:
                q.task_done()
    finally:
        conn.close()


def run(start: dt.date, end: dt.date, top: int = 0, universe_file: str = None,
        symbols: Optional[str] = None, workers: int = 3, dry_run: bool = False,
        force: bool = False, limit: int = 0) -> dict:
    """Fill [start, end) with Yahoo 1m bars for the universe. Returns a summary dict."""
    if not (start < end):
        raise SystemExit("--start must be before --end")
    if (end - start).days > 60:
        log.warning("window is %d days; Yahoo 1m data older than ~30 days is unavailable and will be skipped",
                    (end - start).days)

    db = _us_db()
    conn = db.connect_bulk()
    try:
        univ = universe(conn, top=top, universe_file=universe_file, symbols=symbols)
        if limit:
            univ = univ[:limit]
        if not univ:
            raise SystemExit("empty universe — nothing to do")
        todos: List[Tuple[str, Tuple[dt.date, dt.date]]] = []
        for s in univ:
            cur = start
            while cur < end:
                nxt = min(cur + dt.timedelta(days=CHUNK_DAYS), end)
                todos.append((s, (cur, nxt)))
                cur = nxt
        if not force:
            have = loaded_paths(conn, [f"yahoo/{s}/{a}..{b}" for s, (a, b) in todos])
            kept = [t for t in todos if f"yahoo/{t[0]}/{t[1][0]}..{t[1][1]}" not in have]
            p0 = Progress(skipped=len(todos) - len(kept))
            log.info("%d chunks total, %d already recorded (skipped), %d to fetch",
                     len(todos), p0.skipped, len(kept))
            todos = kept
        if dry_run:
            _dry(univ, start, end, p0)
            return _summary(p0, dry_run=True)
        return _run_workers(todos, workers)
    finally:
        conn.close()


def _dry(univ: List[str], start: dt.date, end: dt.date, p0: Progress) -> None:
    total = 0
    for s in univ[:10]:
        cur, n = start, 0
        while cur < end:
            nxt = min(cur + dt.timedelta(days=CHUNK_DAYS), end)
            df = fetch_chunk(s, cur, nxt)
            n += 0 if df is None else len(df)
            cur = nxt
        total += n
        log.info("dry-run %s: %d bars", s, n)
    log.info("dry-run: 10 symbols -> %d bars; full run estimated ~%d", total, total * len(univ) // 10)


def _run_workers(todos: List[Tuple[str, Tuple[dt.date, dt.date]]], workers: int) -> dict:
    q: "queue.Queue" = queue.Queue()
    for t in todos:
        q.put(t)
    os.makedirs(STATE_DIR, exist_ok=True)
    state_path = os.path.join(STATE_DIR, "state.json")
    state: dict = {}
    with contextlib.suppress(OSError, ValueError):
        with open(state_path) as f:
            state = json.load(f)
    p = Progress()
    stop = threading.Event()
    ths = [threading.Thread(target=_worker, args=(f"bf-{i}", q, p, state, stop), daemon=True)
           for i in range(max(1, workers))]
    for t in ths:
        t.start()
    started = time.time()
    while any(t.is_alive() for t in ths):
        time.sleep(30)
        log.info("progress: %d/%d chunks, %s inserted, %s fetched, %d failed, %.0f min",
                 p.done, q.qsize() + p.done, f"{p.inserted:,}", f"{p.fetched:,}", len(p.failed),
                 (time.time() - started) / 60)
    for t in ths:
        t.join()
    with open(state_path, "w") as f:
        json.dump(state, f)
    return _summary(p)


def _summary(p: Progress, dry_run: bool = False) -> dict:
    s = {"chunks": p.done, "bars_fetched": p.fetched, "bars_inserted": p.inserted,
         "bars_existing": p.existing, "skipped_recorded": p.skipped,
         "failed": len(p.failed), "failed_samples": p.failed[:10], "dry_run": dry_run}
    log.info("SUMMARY %s", json.dumps(s))
    return s


def status() -> dict:
    db = _us_db()
    conn = db.connect_bulk()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*), coalesce(sum(rows), 0), min(rows), max(rows) "
                        "FROM us_seed_files WHERE source='yahoo'")
            chunks, rows, lo, hi = cur.fetchone()
            cur.execute("SELECT max(time) FROM us_equity_ohlcv WHERE source='yahoo'")
            latest = cur.fetchone()[0]
        return {"yahoo_chunks_recorded": chunks, "yahoo_rows_inserted": int(rows or 0),
                "yahoo_latest_bar": str(latest) if latest else None,
                "chunk_rows_min_max": [int(lo or 0), int(hi or 0)]}
    finally:
        conn.close()


# ------------------------------------------------------------------ CLI


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="fill the gap window with Yahoo 1m bars")
    r.add_argument("--start", required=True, type=dt.date.fromisoformat)
    r.add_argument("--end", required=True, type=dt.date.fromisoformat)
    r.add_argument("--universe-top", type=int, default=0,
                   help="liquid active equities from us_symbol_catalog (e.g. 4000)")
    r.add_argument("--universe", metavar="FILE", help="symbols file, one per line")
    r.add_argument("--symbols", metavar="A,B,C", help="explicit symbol list")
    r.add_argument("--workers", type=int, default=3)
    r.add_argument("--limit", type=int, default=0, help="only the first N universe symbols (testing)")
    r.add_argument("--dry-run", action="store_true", help="fetch a sample, count bars, write nothing")
    r.add_argument("--force", action="store_true", help="re-fetch chunks already recorded in us_seed_files")

    sub.add_parser("status", help="what the yahoo top-up has so far")

    args = ap.parse_args(argv)
    logging.basicConfig(level=os.getenv("US_BACKFILL_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    if args.cmd == "status":
        print(json.dumps(status(), indent=2, default=str))
        return 0
    res = run(start=args.start, end=args.end, top=args.universe_top, universe_file=args.universe,
              symbols=args.symbols, workers=args.workers, dry_run=args.dry_run,
              force=args.force, limit=args.limit)
    return 0 if not res["failed"] else 2


if __name__ == "__main__":
    sys.exit(main())
