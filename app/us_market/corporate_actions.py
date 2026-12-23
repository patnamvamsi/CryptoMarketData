"""US splits and dividends from Yahoo Finance (yfinance), into ``us_corporate_actions``.

The bar sources (mito0o852, h0d4r1) are not adjusted and carry no corporate actions; the
service already uses yfinance for NSE corporate events. Yahoo only knows symbols that trade
today, so the refresh covers *active* symbols: catalog equities with a bar within
``ACTIVE_DAYS`` of the newest bar. Delisted symbols get nothing here; consumers fall back to
inferring splits from overnight gaps.

Resumable: ``us_corporate_actions_fetch`` records each symbol's last fetch, and a refresh
skips symbols fetched within ``max_age_days``.

    python -m app.us_market.corporate_actions --symbols AAPL,NVDA
    python -m app.us_market.corporate_actions --all --max-age-days 7
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, List, Optional, Tuple

from psycopg2.extras import execute_values

from app.us_market import db

log = logging.getLogger("us_corporate_actions")

ACTIVE_DAYS = 45
REQUEST_DELAY_S = 0.4
SOURCE = "yahoo"


def parse_actions(raw) -> List[Tuple[date, str, Optional[float], Optional[float]]]:
    """yahoo_fetch rows [[iso_date, action, ratio, amount]] -> typed tuples; bad rows dropped."""
    out = []
    for day, action, ratio, amount in raw or []:
        if action == "split" and ratio and math.isfinite(ratio) and ratio > 0 and ratio != 1:
            out.append((date.fromisoformat(day), "split", float(ratio), None))
        elif action == "dividend" and amount and math.isfinite(amount) and amount > 0:
            out.append((date.fromisoformat(day), "dividend", None, float(amount)))
    return out


def yf_python() -> str:
    """The interpreter with yfinance: YF_PYTHON, the image's /opt/yf venv, or this one."""
    for candidate in (os.getenv("YF_PYTHON"), "/opt/yf/bin/python"):
        if candidate and os.path.exists(candidate):
            return candidate
    return sys.executable


class YahooFetcher:
    """One long-lived yahoo_fetch.py process: a ticker in, a JSON line out."""

    def __init__(self):
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "yahoo_fetch.py")
        self.proc = subprocess.Popen([yf_python(), "-u", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, bufsize=1)

    def fetch(self, symbol: str):
        return parse_actions(self.fetch_raw(yahoo_ticker(symbol)))

    def fetch_raw(self, ticker: str) -> list:
        """Rows [[iso_date, action, ratio, amount]] for an exact Yahoo ticker (e.g. RELIANCE.NS)."""
        self.proc.stdin.write(ticker + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("yahoo fetcher exited (is yfinance installed for YF_PYTHON?)")
        msg = json.loads(line)
        if "error" in msg:
            raise RuntimeError(msg["error"])
        return msg["actions"]

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


def active_symbols(conn, active_days: int = ACTIVE_DAYS) -> List[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT max(last_ts) FROM us_symbol_catalog WHERE dataset = 'equity'")
        newest = cur.fetchone()[0]
        if newest is None:
            return []
        cur.execute("SELECT symbol FROM us_symbol_catalog WHERE dataset = 'equity' AND last_ts >= %s "
                    "ORDER BY rows DESC", (newest - timedelta(days=active_days),))
        return [r[0] for r in cur.fetchall()]


def _due(conn, symbols: List[str], max_age_days: float) -> List[str]:
    if max_age_days <= 0:
        return symbols
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
    with conn.cursor() as cur:
        cur.execute("SELECT symbol FROM us_corporate_actions_fetch WHERE fetched_at >= %s AND status <> 'error'",
                    (cutoff,))
        fresh = {r[0] for r in cur.fetchall()}
    return [s for s in symbols if s not in fresh]


def store(conn, symbol: str, rows, status: str, error: Optional[str] = None) -> None:
    """Replace a symbol's Yahoo actions with ``rows`` and record the fetch (one transaction)."""
    now = datetime.now(timezone.utc)
    with conn.cursor() as cur:
        if status != "error":
            cur.execute("DELETE FROM us_corporate_actions WHERE symbol = %s AND source = %s", (symbol, SOURCE))
            if rows:
                execute_values(cur, "INSERT INTO us_corporate_actions (symbol, ex_date, action, ratio, amount, "
                                    "source, fetched_at) VALUES %s ON CONFLICT (symbol, ex_date, action) DO UPDATE "
                                    "SET ratio = EXCLUDED.ratio, amount = EXCLUDED.amount, source = EXCLUDED.source, "
                                    "fetched_at = EXCLUDED.fetched_at",
                               [(symbol, d, a, r, amt, SOURCE, now) for d, a, r, amt in rows])
        cur.execute("INSERT INTO us_corporate_actions_fetch (symbol, fetched_at, status, n_actions, error) "
                    "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (symbol) DO UPDATE SET fetched_at = EXCLUDED.fetched_at, "
                    "status = EXCLUDED.status, n_actions = EXCLUDED.n_actions, error = EXCLUDED.error",
                    (symbol, now, status, len(rows or []), (error or "")[:500] or None))
    conn.commit()


def yahoo_ticker(symbol: str) -> str:
    """Catalog ticker -> Yahoo ticker (share classes: BRK.B -> BRK-B)."""
    return symbol.replace(".", "-").replace("/", "-")


def refresh(symbols: Optional[Iterable[str]] = None, max_age_days: float = 7, limit: int = 0,
            delay_s: float = REQUEST_DELAY_S, stop=None) -> dict:
    """Fetch actions for ``symbols`` (default: active catalog equities) not fetched within
    ``max_age_days``. ``stop()`` returning True ends the run early (shutdown)."""
    conn = db.connect_bulk()
    done = errors = n_actions = 0
    fetcher = None
    try:
        todo = list(symbols) if symbols else active_symbols(conn)
        todo = _due(conn, [s.upper() for s in todo], max_age_days)
        if limit:
            todo = todo[:limit]
        log.info("corporate actions: %d symbols to fetch", len(todo))
        for i, sym in enumerate(todo):
            if stop and stop():
                break
            try:
                if fetcher is None or fetcher.proc.poll() is not None:
                    fetcher = YahooFetcher()
                rows = fetcher.fetch(sym)
                store(conn, sym, rows, "ok" if rows else "empty")
                n_actions += len(rows)
            except Exception as e:      # one bad symbol never stops the run
                conn.rollback()
                errors += 1
                store(conn, sym, [], "error", f"{type(e).__name__}: {e}")
            done += 1
            if (i + 1) % 200 == 0:
                log.info("corporate actions: %d/%d symbols, %d actions, %d errors", i + 1, len(todo), n_actions, errors)
            time.sleep(delay_s)
    finally:
        if fetcher is not None:
            fetcher.close()
        conn.close()
    return {"symbols": done, "actions": n_actions, "errors": errors}


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbols", help="comma-separated tickers (default with --all: active catalog equities)")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--max-age-days", type=float, default=7)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    if not args.symbols and not args.all:
        ap.error("give --symbols or --all")
    symbols = [s.strip() for s in args.symbols.split(",")] if args.symbols else None
    print(refresh(symbols, args.max_age_days, args.limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
