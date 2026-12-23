"""US market data API router.

Serves the shared us_* hypertables (canonical market_data DB):
  us_equity_ohlcv   - 8.7B rows, 1m bars, all US symbols
  us_options_ohlcv  - 2.4B rows, options (symbol=underlying + expiry/right/strike)
  us_futures_ohlcv  - futures 1m bars (ES, NQ, ...)
  us_futures_tick   - futures ticks

Design notes:
  - Symbol lists/ranges/counts come from us_symbol_catalog when present
    (built once by us_build_catalog.py); falls back to indexed scans.
  - All queries hit the (symbol, time) index; hard row caps protect the DB.
  - POST /us/equity/{symbol}/ingest is the live-update hook: it inserts only
    (symbol, time) pairs that do not already exist (dedup-safe by construction).
"""
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.us_market import db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/us", tags=["us-market-data"])

MAX_LIMIT = 50000
DEFAULT_LIMIT = 5000

DATASET_TABLES = {
    "equity": "us_equity_ohlcv",
    "index": "us_equity_ohlcv",          # h0d4r1 indices (exchange 'index'), catalogued apart
    "options": "us_options_ohlcv",
    "futures_ohlcv": "us_futures_ohlcv",
    "futures_tick": "us_futures_tick",
}

EQUITY_COLUMNS = (
    "time, open, high, low, close, volume, quote_volume, trades, source"
)
OPTION_COLUMNS = (
    "time, open, high, low, close, volume, expiry, \"right\", strike, source"
)
FUT_OHLCV_COLUMNS = "time, open, high, low, close, volume, source"
TICK_COLUMNS = "time, price, volume, ask, source"


# ---------------------------------------------------------------- helpers

def _j(v: Any) -> Any:
    """Make a DB value JSON-safe (Decimal -> float, datetime -> ISO)."""
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, datetime):
        return v.isoformat()
    return v


def _dicts(rows, cols: List[str]) -> List[Dict[str, Any]]:
    return [{c: _j(v) for c, v in zip(cols, r)} for r in rows]


def _parse_ts(value: Optional[str], field: str):
    if value is None:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        raise HTTPException(status_code=422, detail=f"{field} must be ISO-8601 (e.g. 2026-01-01 or 2026-01-01T09:30:00Z)")


def _norm_symbol(symbol: str) -> str:
    s = symbol.strip().upper()
    if not s:
        raise HTTPException(status_code=422, detail="symbol must not be empty")
    return s


def _clamp_limit(limit: Optional[int]) -> int:
    if limit is None:
        return DEFAULT_LIMIT
    if limit <= 0:
        raise HTTPException(status_code=422, detail="limit must be > 0")
    return min(limit, MAX_LIMIT)


def _query(sql: str, params: tuple, cols: str):
    """Run a SELECT via the US pool; returns a list of JSON-safe dicts."""
    col_list = [c.strip().strip('"') for c in cols.split(",")]
    conn = db.get_conn()
    try:
        cur = conn.cursor()
        cur.execute(sql, params)
        rows = cur.fetchall()
        cur.close()
        return _dicts(rows, col_list)
    except Exception:
        logger.exception("US query failed")
        raise HTTPException(status_code=500, detail="query failed (see service log)")
    finally:
        db.put_conn(conn)


# ---------------------------------------------------------------- models

class BarIn(BaseModel):
    time: str = Field(..., description="ISO-8601 UTC timestamp")
    open: float
    high: float
    low: float
    close: float
    volume: Optional[float] = None
    quote_volume: Optional[float] = None
    trades: Optional[float] = None
    source: str = "live_upsert"


class IngestBody(BaseModel):
    bars: List[BarIn] = Field(..., max_length=MAX_LIMIT)
    dry_run: bool = False


# ---------------------------------------------------------------- endpoints

@router.get("/health")
def us_health():
    """Public: US data DB connectivity + catalog state."""
    # Public endpoint: reports state only, never database coordinates or error text.
    info: Dict[str, Any] = {"status": "healthy", "service": "us-market-data"}
    try:
        conn = db.get_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchone()
            cur.execute(
                "SELECT to_regclass('public.us_equity_ohlcv') IS NOT NULL, "
                "to_regclass('public.us_symbol_catalog') IS NOT NULL"
            )
            has_table, has_catalog = cur.fetchone()
            info["us_equity_ohlcv_present"] = bool(has_table)
            if has_catalog:
                cur.execute("SELECT dataset, count(*) FROM us_symbol_catalog GROUP BY dataset ORDER BY 1")
                info["catalog"] = {r[0]: r[1] for r in cur.fetchall()}
            else:
                info["catalog"] = None
            cur.close()
        finally:
            db.put_conn(conn)
    except Exception:
        logger.exception("US health check failed")
        info["status"] = "unhealthy"
    return info


@router.get("/symbols")
def us_symbols(
    dataset: str = Query("equity", description="equity | index | options | futures_ohlcv | futures_tick"),
    prefix: Optional[str] = Query(None, description="case-insensitive prefix filter"),
    limit: Optional[int] = Query(100, ge=1, le=5000),
    offset: int = Query(0, ge=0),
):
    """List symbols (from us_symbol_catalog when available)."""
    table = DATASET_TABLES.get(dataset)
    if table is None:
        raise HTTPException(status_code=422, detail=f"dataset must be one of {list(DATASET_TABLES)}")
    conn = db.get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT to_regclass('public.us_symbol_catalog')")
        has_catalog = cur.fetchone()[0] is not None
        if has_catalog:
            if prefix:
                sql = ("SELECT symbol, first_ts, last_ts, rows FROM us_symbol_catalog "
                       "WHERE dataset=%s AND symbol LIKE %s ORDER BY symbol LIMIT %s OFFSET %s")
                params = (dataset, prefix.upper() + "%", limit, offset)
            else:
                sql = ("SELECT symbol, first_ts, last_ts, rows FROM us_symbol_catalog "
                       "WHERE dataset=%s ORDER BY symbol LIMIT %s OFFSET %s")
                params = (dataset, limit, offset)
            cur.execute(sql, params)
            rows = cur.fetchall()
            cur.execute("SELECT count(*) FROM us_symbol_catalog WHERE dataset=%s", (dataset,))
            total = cur.fetchone()[0]
            cur.close()
        else:
            # Fallback: slow, but works before the catalog is built
            if prefix:
                sql = (f"SELECT DISTINCT symbol FROM {table} "
                       "WHERE symbol LIKE %s ORDER BY symbol LIMIT %s")
                cur.execute(sql, (prefix.upper() + "%", min(limit, 500)))
                rows = cur.fetchall()
                total = None
            else:
                sql = f"SELECT DISTINCT symbol FROM {table} ORDER BY symbol LIMIT %s"
                cur.execute(sql, (min(limit, 200),))
                rows = cur.fetchall()
                total = None
            cur.close()
        if has_catalog:
            symbols = [{"symbol": r[0], "first_ts": _j(r[1]), "last_ts": _j(r[2]), "rows": int(r[3])}
                       for r in rows]
        else:   # fallback rows carry the symbol only
            symbols = [{"symbol": r[0], "first_ts": None, "last_ts": None, "rows": None} for r in rows]
        return {"dataset": dataset, "symbols": symbols, "count": len(rows), "total": total}
    except HTTPException:
        raise
    except Exception:
        logger.exception("US symbol query failed")
        raise HTTPException(status_code=500, detail="symbol query failed (see service log)")
    finally:
        db.put_conn(conn)


@router.get("/equity/{symbol}")
def us_equity_bars(
    symbol: str,
    start: Optional[str] = Query(None, description="ISO-8601 inclusive lower bound"),
    end: Optional[str] = Query(None, description="ISO-8601 exclusive upper bound"),
    limit: Optional[int] = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    order: str = Query("asc", pattern="^(asc|desc)$"),
):
    """1m equity bars for a symbol (e.g. AAPL) as stored, extended hours included. start/end optional.

    Each row carries its ``source``: mito0o852 and live_upsert rows are raw (as traded);
    h0d4r1 rows are split-adjusted (through 2026-10-23). Consumers that build bars should take
    one source per session and adjust for /us/corporate-actions (the TA engine and web server do)."""
    sym = _norm_symbol(symbol)
    t0 = _parse_ts(start, "start")
    t1 = _parse_ts(end, "end")
    sql = f"SELECT {EQUITY_COLUMNS} FROM us_equity_ohlcv WHERE symbol=%s"
    params: List[Any] = [sym]
    if t0 is not None:
        sql += " AND time>=%s"
        params.append(t0)
    if t1 is not None:
        sql += " AND time<%s"
        params.append(t1)
    sql += f" ORDER BY time {'DESC' if order == 'desc' else 'ASC'} LIMIT %s"
    params.append(_clamp_limit(limit))
    bars = _query(sql, tuple(params), EQUITY_COLUMNS)
    return {"symbol": sym, "interval": "1m", "count": len(bars), "bars": bars}


@router.get("/equity/{symbol}/latest")
def us_equity_latest(symbol: str):
    """Most recent bar for a symbol (index-backed, cacheable)."""
    sym = _norm_symbol(symbol)
    rows = _query(
        f"SELECT {EQUITY_COLUMNS} FROM us_equity_ohlcv WHERE symbol=%s "
        "ORDER BY time DESC LIMIT 1",
        (sym,), EQUITY_COLUMNS,
    )
    return {"symbol": sym, "bar": rows[0] if rows else None}


@router.get("/equity/{symbol}/range")
def us_equity_range(symbol: str):
    """Coverage window + row count for a symbol (catalog-first)."""
    sym = _norm_symbol(symbol)
    conn = db.get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT first_ts, last_ts, rows FROM us_symbol_catalog "
                    "WHERE dataset='equity' AND symbol=%s", (sym,))
        r = cur.fetchone()
        cur.close()
        if r is not None:
            return {"symbol": sym, "first_ts": _j(r[0]), "last_ts": _j(r[1]),
                    "rows": int(r[2]), "source": "catalog"}
    except Exception:
        pass
    finally:
        db.put_conn(conn)
    rows = _query(
        "SELECT min(time), max(time), count(*) FROM us_equity_ohlcv WHERE symbol=%s",
        (sym,), "first_ts,last_ts,rows",
    )
    if not rows or not rows[0]["rows"]:
        raise HTTPException(status_code=404, detail=f"no data for symbol {sym}")
    return {"symbol": sym, "first_ts": rows[0]["first_ts"], "last_ts": rows[0]["last_ts"],
            "rows": int(rows[0]["rows"]), "source": "scan"}


@router.get("/options/{symbol}")
def us_options_bars(
    symbol: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
    expiry: Optional[str] = Query(None, description="e.g. 2026-03-20"),
    right: Optional[str] = Query(None, pattern="^(C|P|c|p)$"),
    strike: Optional[float] = None,
    limit: Optional[int] = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    order: str = Query("asc", pattern="^(asc|desc)$"),
):
    """Option bars. symbol = underlying (e.g. DIA); optional contract filters."""
    sym = _norm_symbol(symbol)
    t0 = _parse_ts(start, "start")
    t1 = _parse_ts(end, "end")
    sql = f"SELECT {OPTION_COLUMNS} FROM us_options_ohlcv WHERE symbol=%s"
    params: List[Any] = [sym]
    if t0 is not None:
        sql += " AND time>=%s"
        params.append(t0)
    if t1 is not None:
        sql += " AND time<%s"
        params.append(t1)
    if expiry:
        e = _parse_ts(expiry, "expiry")
        sql += " AND expiry = %s::date"
        params.append(e.date())
    if right:
        sql += ' AND "right"=%s'
        params.append(right.upper())
    if strike is not None:
        sql += " AND strike=%s"
        params.append(strike)
    sql += f" ORDER BY time {'DESC' if order == 'desc' else 'ASC'} LIMIT %s"
    params.append(_clamp_limit(limit))
    bars = _query(sql, tuple(params), OPTION_COLUMNS)
    return {"symbol": sym, "count": len(bars), "bars": bars}


@router.get("/futures/{symbol}")
def us_futures(
    symbol: str,
    instrument: str = Query("ohlcv", pattern="^(ohlcv|tick)$"),
    start: Optional[str] = None,
    end: Optional[str] = None,
    limit: Optional[int] = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    order: str = Query("asc", pattern="^(asc|desc)$"),
):
    """Futures bars (ohlcv) or ticks (price/volume/ask) for ES/NQ/... symbols."""
    sym = _norm_symbol(symbol)
    t0 = _parse_ts(start, "start")
    t1 = _parse_ts(end, "end")
    if instrument == "tick":
        table, cols = "us_futures_tick", TICK_COLUMNS
    else:
        table, cols = "us_futures_ohlcv", FUT_OHLCV_COLUMNS
    sql = f"SELECT {cols} FROM {table} WHERE symbol=%s"
    params: List[Any] = [sym]
    if t0 is not None:
        sql += " AND time>=%s"
        params.append(t0)
    if t1 is not None:
        sql += " AND time<%s"
        params.append(t1)
    sql += f" ORDER BY time {'DESC' if order == 'desc' else 'ASC'} LIMIT %s"
    params.append(_clamp_limit(limit))
    return {"symbol": sym, "instrument": instrument, "bars": _query(sql, tuple(params), cols)}


@router.post("/equity/{symbol}/ingest")
def us_equity_ingest(symbol: str, body: IngestBody):
    """Live-update hook: insert 1m bars for a symbol.

    Dedup-safe: only (symbol, time) pairs not already present are inserted;
    existing rows are never modified. Returns inserted/skipped counts.
    """
    sym = _norm_symbol(symbol)
    parsed = []
    for b in body.bars:
        t = _parse_ts(b.time, "bar.time")
        parsed.append((t, b.open, b.high, b.low, b.close, b.volume,
                       b.quote_volume, b.trades, b.source))
    if not parsed:
        return {"symbol": sym, "received": 0, "inserted": 0, "skipped_existing": 0,
                "dry_run": body.dry_run}

    unique = list({p[0]: p for p in parsed}.values())      # last bar wins within one request
    times = [p[0] for p in unique]
    conn = db.get_conn()
    try:
        cur = conn.cursor()
        # Serialise ingests of one symbol: the existence check and the insert are one unit
        # (there is no unique constraint on (symbol, time) to fall back on).
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('us_equity_ingest:' || %s))", (sym,))
        cur.execute("SELECT time FROM us_equity_ohlcv WHERE symbol=%s AND time = ANY(%s)",
                    (sym, times))
        existing = {r[0] for r in cur.fetchall()}
        to_insert = [p for p in unique if p[0] not in existing]
        if not body.dry_run and to_insert:
            cur.executemany(
                "INSERT INTO us_equity_ohlcv "
                "(time, exchange, symbol, interval, open, high, low, close, "
                "volume, quote_volume, trades, source) "
                "VALUES (%s,'us_equity',%s,'1m',%s,%s,%s,%s,%s,%s,%s,%s)",
                [(t, sym, o, h, l, c, v, qv, tr, src) for (t, o, h, l, c, v, qv, tr, src) in to_insert],
            )
            new_times = [p[0] for p in to_insert]
            cur.execute(
                "INSERT INTO us_symbol_catalog (dataset, symbol, first_ts, last_ts, rows) "
                "VALUES ('equity', %s, %s, %s, %s) ON CONFLICT (dataset, symbol) DO UPDATE SET "
                "first_ts = LEAST(us_symbol_catalog.first_ts, EXCLUDED.first_ts), "
                "last_ts = GREATEST(us_symbol_catalog.last_ts, EXCLUDED.last_ts), "
                "rows = us_symbol_catalog.rows + EXCLUDED.rows",
                (sym, min(new_times), max(new_times), len(new_times)))
            conn.commit()
        else:
            conn.rollback()
        cur.close()
        return {
            "symbol": sym,
            "received": len(parsed),
            "inserted": 0 if body.dry_run else len(to_insert),
            "skipped_existing": len(unique) - len(to_insert),
            "duplicates_in_request": len(parsed) - len(unique),
            "dry_run": body.dry_run,
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("US ingest failed for %s", sym)
        raise HTTPException(status_code=500, detail="ingest failed (see service log)")
    finally:
        db.put_conn(conn)


# ---------------------------------------------------------------- seed and corporate actions

@router.get("/seed/status")
def us_seed_status():
    """Clean-install seed progress per source, catalog sizes, corporate-action coverage."""
    from app.us_market import seed
    try:
        return seed.status()
    except Exception:
        logger.exception("US seed status failed")
        raise HTTPException(status_code=500, detail="seed status unavailable (run the schema step first?)")


@router.post("/seed/run")
def us_seed_run(prune: bool = False, corporate_actions: bool = True):
    """Start the clean-install seed (schema, downloads, loads, indexes, corporate actions) in the
    background. Idempotent: finished files are skipped; a second concurrent run is refused."""
    from app.us_market import seed
    started = seed.start_background(prune=prune, corporate_actions=corporate_actions)
    return {"started": started, "detail": "running" if started else "a seed run is already active in this process"}


@router.get("/corporate-actions/{symbol}")
def us_corporate_actions(symbol: str):
    """Splits and dividends for a symbol (Yahoo via yfinance; empty for delisted symbols)."""
    sym = _norm_symbol(symbol)
    with db.conn_ctx() as conn:
        cur = conn.cursor()
        cur.execute("SELECT ex_date, action, ratio, amount, source FROM us_corporate_actions WHERE symbol = %s "
                    "ORDER BY ex_date", (sym,))
        rows = cur.fetchall()
        cur.execute("SELECT fetched_at, status FROM us_corporate_actions_fetch WHERE symbol = %s", (sym,))
        fetched = cur.fetchone()
    return {"symbol": sym,
            "fetched_at": _j(fetched[0]) if fetched else None, "status": fetched[1] if fetched else "never",
            "actions": [{"ex_date": r[0].isoformat(), "action": r[1], "ratio": _j(r[2]), "amount": _j(r[3]),
                         "source": r[4]} for r in rows]}
