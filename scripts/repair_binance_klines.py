#!/usr/bin/env python3
"""Compare stored Binance 1m klines with Binance's public API and repair differences.

  scan     read the database and the API; write a plan file. Changes nothing.
  apply    carry out a plan: overwrite changed rows, insert missing ones and,
           with --delete-extra, delete rows Binance does not have.
  restore  undo an applied plan.

The plan holds the previous value of every row it touches, so keep it as the backup.
Database settings come from TIMESCALE_HOST/PORT/USER/PASSWORD/DB.
"""
import argparse
import gzip
import json
import math
import os
import sys
import time
from datetime import datetime, timezone

import psycopg2
import requests
from psycopg2.extras import execute_values

API = "https://api.binance.com/api/v3/klines"
MINUTE_MS = 60_000
PAGE = 1000
MAX_USED_WEIGHT = 3000  # per minute; leaves room for the running service
COLUMNS = ["open_time", "open", "high", "low", "close", "volume", "close_time", "quote_asset_volume",
           "trades", "taker_buy_base_asset_volume", "taker_buy_quote_asset_volume", "ignore"]
# compared fields: every column except open_time (the key) and ignore (meaningless)
COMPARED = range(1, 11)
TEMPLATE = "(to_timestamp(%s::numeric/1000), %s, %s, %s, %s, %s, to_timestamp(%s::numeric/1000), %s, %s, %s, %s, %s)"


def connect():
    con = psycopg2.connect(host=os.environ["TIMESCALE_HOST"], port=os.environ.get("TIMESCALE_PORT", "5432"),
                           user=os.environ["TIMESCALE_USER"], password=os.environ["TIMESCALE_PASSWORD"],
                           dbname=os.environ["TIMESCALE_DB"])
    with con.cursor() as cur:
        cur.execute("SET timezone = 'UTC'")
    con.commit()
    return con


def table_for(symbol):
    if not symbol.isalnum():
        raise ValueError("unexpected symbol " + symbol)
    return f"binance_{symbol.lower()}_kline_1m"


def fetch(http, symbol, start_ms):
    """One page of candles from start_ms, respecting Binance rate limits."""
    for attempt in range(8):
        try:
            r = http.get(API, params={"symbol": symbol, "interval": "1m", "startTime": start_ms, "limit": PAGE},
                         timeout=30)
        except requests.RequestException:
            time.sleep(2 ** attempt)
            continue
        if r.status_code in (418, 429):
            time.sleep(int(r.headers.get("Retry-After", 60)) + 1)
            continue
        if r.status_code >= 500:
            time.sleep(2 ** attempt)
            continue
        r.raise_for_status()
        if int(r.headers.get("x-mbx-used-weight-1m", 0)) > MAX_USED_WEIGHT:
            time.sleep(61 - time.time() % 60)
        return r.json()
    raise RuntimeError(f"Binance unavailable for {symbol} at {start_ms}")


def stored_rows(con, table, start_ms, end_ms):
    with con.cursor() as cur:
        cur.execute(f"""SELECT (extract(epoch FROM open_time) * 1000)::bigint, open, high, low, close, volume,
                               (extract(epoch FROM close_time) * 1000)::bigint, quote_asset_volume, trades,
                               taker_buy_base_asset_volume, taker_buy_quote_asset_volume, ignore
                        FROM {table}
                        WHERE open_time >= to_timestamp(%s::numeric/1000)
                          AND open_time < to_timestamp(%s::numeric/1000)""", (start_ms, end_ms))
        rows = cur.fetchall()
    con.commit()
    return {int(r[0]): [int(r[0])] + [None if v is None else str(v) for v in r[1:]] for r in rows}


def differs(old, new):
    for i in COMPARED:
        if old[i] is None:
            return True
        a, b = float(old[i]), float(new[i])
        if i == 6:
            if abs(a - b) > 2:  # milliseconds
                return True
        elif not math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12):
            return True
    return False


def compare(stored, candles):
    """Plan entries for one window. Both inputs are keyed by open time in ms."""
    entries = []
    for t, new in candles.items():
        old = stored.get(t)
        if old is None:
            entries.append({"kind": "missing", "old": None, "new": new})
        elif differs(old, new):
            entries.append({"kind": "changed", "old": old, "new": new})
    entries += [{"kind": "extra", "old": old, "new": None} for t, old in stored.items() if t not in candles]
    return entries


def scan_symbol(con, http, symbol, end_ms, out):
    table = table_for(symbol)
    # stop on a minute boundary, so the last window holds only candles that have closed
    end_ms -= end_ms % MINUTE_MS
    with con.cursor() as cur:
        cur.execute(f"SELECT (extract(epoch FROM min(open_time)) * 1000)::bigint FROM {table}")
        cursor_ms = cur.fetchone()[0]
    con.commit()
    counts = {"checked": 0, "changed": 0, "missing": 0, "extra": 0}
    pages = 0
    while cursor_ms is not None and cursor_ms < end_ms:
        page = fetch(http, symbol, cursor_ms)
        candles = {int(k[0]): [int(k[0])] + list(k[1:12]) for k in page if int(k[6]) < end_ms}
        window_end = max(candles) + MINUTE_MS if candles else end_ms
        stored = stored_rows(con, table, cursor_ms, window_end)
        counts["checked"] += len(stored)
        for entry in compare(stored, candles):
            counts[entry["kind"]] += 1
            out.write(json.dumps(dict(entry, symbol=symbol)) + "\n")
        pages += 1
        if pages % 250 == 0:
            at = datetime.fromtimestamp(window_end / 1000, timezone.utc).date()
            print(f"{symbol} up to {at}: {counts}", flush=True)
        cursor_ms = window_end
    print(f"{symbol} done: {counts}", flush=True)
    return counts


def upsert(cur, table, rows):
    values = COLUMNS[1:]
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in values)
    execute_values(cur, f"INSERT INTO {table} ({', '.join(COLUMNS)}) VALUES %s "
                        f"ON CONFLICT (open_time) DO UPDATE SET {updates}", rows, template=TEMPLATE, page_size=1000)


def delete(cur, table, times):
    execute_values(cur, f"DELETE FROM {table} WHERE open_time IN (SELECT to_timestamp(v.t::numeric/1000) "
                        f"FROM (VALUES %s) AS v(t))", [(t,) for t in times], page_size=1000)


def read_plan(path):
    with gzip.open(path, "rt") as f:
        for line in f:
            yield json.loads(line)


def run_plan(con, path, restore=False, delete_extra=False):
    batches = {}
    totals = {"written": 0, "deleted": 0}

    def flush(symbol):
        writes, deletes = batches.pop(symbol)
        with con.cursor() as cur:
            if writes:
                upsert(cur, table_for(symbol), writes)
            if deletes:
                delete(cur, table_for(symbol), deletes)
        con.commit()
        totals["written"] += len(writes)
        totals["deleted"] += len(deletes)

    for e in read_plan(path):
        writes, deletes = batches.setdefault(e["symbol"], ([], []))
        if restore:
            if e["old"] is not None:
                if e["kind"] == "changed" or delete_extra:
                    writes.append(e["old"])
            else:
                deletes.append(e["new"][0])
        elif e["new"] is not None:
            writes.append(e["new"])
        elif delete_extra:
            deletes.append(e["old"][0])
        if len(writes) + len(deletes) >= 5000:
            flush(e["symbol"])
    for symbol in list(batches):
        flush(symbol)
    return totals


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    scan = sub.add_parser("scan")
    scan.add_argument("symbols", nargs="+")
    scan.add_argument("--plan", required=True)
    for name in ("apply", "restore"):
        p = sub.add_parser(name)
        p.add_argument("--plan", required=True)
        p.add_argument("--delete-extra", action="store_true",
                       help="apply: delete rows Binance does not have (restore: put them back)")
    args = parser.parse_args(argv)
    con = connect()
    if args.command == "scan":
        end_ms = int(time.time() * 1000) - 2 * MINUTE_MS
        with gzip.open(args.plan, "xt") as out, requests.Session() as http:
            for symbol in args.symbols:
                scan_symbol(con, http, symbol.upper(), end_ms, out)
    else:
        print(run_plan(con, args.plan, restore=args.command == "restore", delete_extra=args.delete_extra))
    return 0


if __name__ == "__main__":
    sys.exit(main())
