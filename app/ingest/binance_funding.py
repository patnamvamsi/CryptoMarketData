"""Binance USD-M perpetual funding rates (8-hourly) into ``external_series_daily``.

Data package D-05 (TA Engine spec 17). Public endpoint, no key: GET /fapi/v1/fundingRate.
One row per funding event: ``series_id`` = ``binance:funding_8h:<SYMBOL>``, ``ts`` =
``available_at`` = the funding time (UTC), ``close`` = the rate as a fraction (0.0001 =
0.01% of notional; positive = longs pay shorts). Rates are final when published, so
re-ingest never changes a row (ON CONFLICT DO NOTHING).
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

import requests
from sqlalchemy import text

logger = logging.getLogger(__name__)

URL = "https://fapi.binance.com/fapi/v1/fundingRate"
SOURCE = "binance:fapi/v1/fundingRate"
PAGE = 1000
# startTime=0 makes the endpoint return only the latest rows, so paging starts here
# (before the first USD-M perpetual listing, BTCUSDT 2019-09-10).
EARLIEST_MS = int(datetime(2019, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
PAUSE_S = 0.25

DDL = """
CREATE TABLE IF NOT EXISTS external_series_daily (
  series_id TEXT NOT NULL, ts TIMESTAMP NOT NULL,
  open DOUBLE PRECISION, high DOUBLE PRECISION, low DOUBLE PRECISION, close DOUBLE PRECISION NOT NULL,
  available_at TIMESTAMP NOT NULL, source TEXT NOT NULL,
  PRIMARY KEY (series_id, ts))
"""

INSERT = text("""
INSERT INTO external_series_daily (series_id, ts, close, available_at, source)
VALUES (:series_id, :ts, :close, :available_at, :source)
ON CONFLICT (series_id, ts) DO NOTHING
""")


def series_id(symbol: str) -> str:
    return f"binance:funding_8h:{symbol.upper()}"


def ensure_table(session) -> None:
    session.execute(text(DDL))
    session.commit()


def _to_dt(ms: int) -> datetime:
    # Binance stamps a few events a couple of ms late (e.g. ...600002); keep the stamp as given
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).replace(tzinfo=None)


def fetch_page(symbol: str, start_ms: int, http: Callable = requests.get) -> list:
    response = http(URL, params={"symbol": symbol.upper(), "startTime": int(start_ms), "limit": PAGE},
                    timeout=20)
    response.raise_for_status()
    return response.json()


def last_ts(session, symbol: str) -> Optional[datetime]:
    return session.execute(text("SELECT max(ts) FROM external_series_daily WHERE series_id = :s"),
                           {"s": series_id(symbol)}).scalar()


def update_symbol(session, symbol: str, http: Callable = requests.get, sleep: Callable = time.sleep) -> dict:
    """Fetch every funding event after the last stored one. Returns counts."""
    ensure_table(session)
    latest = last_ts(session, symbol)
    if latest is not None and isinstance(latest, str):
        latest = datetime.fromisoformat(latest)
    start = EARLIEST_MS if latest is None else int(latest.replace(tzinfo=timezone.utc).timestamp() * 1000) + 1
    fetched = inserted = 0
    while True:
        rows = fetch_page(symbol, start, http)
        if not rows:
            break
        for row in rows:
            ts = _to_dt(int(row["fundingTime"]))
            result = session.execute(INSERT, {"series_id": series_id(symbol), "ts": ts,
                                              "close": float(row["fundingRate"]), "available_at": ts,
                                              "source": SOURCE})
            inserted += result.rowcount or 0
        session.commit()
        fetched += len(rows)
        start = int(rows[-1]["fundingTime"]) + 1
        if len(rows) < PAGE:
            break
        sleep(PAUSE_S)
    logger.info("funding %s: fetched %d, inserted %d", symbol, fetched, inserted)
    return {"symbol": symbol.upper(), "fetched": fetched, "inserted": inserted,
            "last": str(last_ts(session, symbol))}


def update_all(session, symbols: Iterable[str], http: Callable = requests.get,
               sleep: Callable = time.sleep) -> list:
    out = []
    for symbol in symbols:
        try:
            out.append(update_symbol(session, symbol, http, sleep))
        except Exception as exc:          # one symbol (e.g. no perpetual) must not stop the rest
            session.rollback()
            logger.error("funding %s failed: %s", symbol, exc)
            out.append({"symbol": symbol.upper(), "error": f"{type(exc).__name__}: {exc}"})
    return out
