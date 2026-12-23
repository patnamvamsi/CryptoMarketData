"""Seed the US market data tables from the Hugging Face bulk datasets (clean install).

Sources (pinned revisions, so a clean install loads exactly what this service was built on):
  mito0o852  mito0o852/OHLCV-1m             monthly 1m equity bars, 1992-2026-03 (~88 GB)
  h0d4r1     h0d4r1/historical-market-data  stocks, indices, options, futures 1m + tick,
                                            crypto perp aggTrades (~72 GB of the categories used)

Steps (``all`` runs them in order; each is idempotent and resumable):
  schema             tables, hypertables, compression, additive ALTERs (indexes too on empty tables)
  load mito0o852     COPY each month into us_equity_ohlcv (source 'mito0o852')
  load h0d4r1        futures, indices, stocks, options, ticks, aggTrades. Stock minutes are
                     inserted only where no bar exists yet: mito0o852 wins on overlap (the
                     rule the original dedup applied)
  indexes            the (symbol, time) indexes, built per chunk
  corporate-actions  US splits and dividends from Yahoo for active symbols

Exactly once: a file's rows, its catalog update and its ``us_seed_files`` row commit in one
transaction, so a crash never leaves half a file and a re-run skips finished files. Files are
downloaded one at a time into the Hugging Face cache under US_SEED_DIR (files already there are
not downloaded again); ``--prune`` deletes each file after it is loaded.

    python -m app.us_market.seed status
    python -m app.us_market.seed all                      # clean install, end to end
    python -m app.us_market.seed load --source h0d4r1 --categories futures1m --limit-files 1
    python -m app.us_market.seed adopt-progress           # mark an existing load as done

In the container: ``docker exec vritti-market-data python -m app.us_market.seed all``, or set
US_SEED_ON_STARTUP=true to run ``all`` in the background when the service starts.
"""
from __future__ import annotations

import argparse
import csv
import glob
import io
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from app.us_market import db

log = logging.getLogger("us_seed")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")   # one log line per 20 files instead

SEED_DIR = os.getenv("US_SEED_DIR", os.path.expanduser("~/.cache/huggingface/hub"))
BATCH_ROWS = 200_000
LOCK_KEY = 0x55535345          # pg advisory lock: one seed run at a time
US_TABLES = ["us_equity_ohlcv", "us_options_ohlcv", "us_futures_ohlcv", "us_futures_tick",
             "crypto_perp_aggtrades", "us_symbol_catalog", "us_corporate_actions",
             "us_corporate_actions_fetch", "us_seed_files", "us_seed_manifest", "us_rates"]


@dataclass(frozen=True)
class Category:
    name: str
    prefix: str                      # path prefix inside the dataset repo
    table: str
    copy_cols: tuple
    src_map: dict                    # target column -> parquet column
    constants: dict
    dataset: Optional[str]           # us_symbol_catalog dataset (None: not catalogued)
    gap_fill: bool = False           # insert only (symbol, time) pairs not already present
    symbol_from_file: bool = False   # symbol = file name stem (fed_rate/daily/US3M.parquet -> US3M)


@dataclass(frozen=True)
class Source:
    name: str
    repo_id: str
    revision: str
    categories: tuple                # load order
    file_re: str = r".*\.parquet$"


_OHLCV = ("open", "high", "low", "close", "volume")
MITO = Source(
    "mito0o852", "mito0o852/OHLCV-1m", "776328445b7ac6e7815ef3a483e9c8ded1eb6d56",
    (Category("equity", "data/ohlcv_", "us_equity_ohlcv",
              ("time", "exchange", "symbol", "interval") + _OHLCV + ("source",),
              {"time": "timestamp", "symbol": "ticker", **{c: c for c in _OHLCV}},
              {"exchange": "us_equity", "interval": "1m", "source": "mito0o852"}, "equity"),),
    r"^data/ohlcv_\d{4}-\d{2}\.parquet$")
H0 = "h0d4r1"
H0D4R1 = Source(
    H0, "h0d4r1/historical-market-data", "b753968d50ce4284f79aa29dc962ca0adfd98c1a",
    (Category("rates", "data/fed_rate/daily/", "us_rates",
              ("time", "symbol", "close", "source"),
              {"time": "ts", "close": "close"},
              {"source": H0}, "rates", gap_fill=True, symbol_from_file=True),
     Category("futures1m", "data/futures/1m/", "us_futures_ohlcv",
              ("time", "exchange", "symbol", "interval") + _OHLCV + ("source",),
              {"time": "ts", "symbol": "symbol", **{c: c for c in _OHLCV}},
              {"exchange": "us_futures", "interval": "1m", "source": H0}, "futures_ohlcv"),
     Category("indices", "data/indices/1m/", "us_equity_ohlcv",
              ("time", "exchange", "symbol", "interval") + _OHLCV + ("source",),
              {"time": "ts", "symbol": "symbol", **{c: c for c in _OHLCV}},
              {"exchange": "index", "interval": "1m", "source": H0}, "index"),
     Category("stocks", "data/stocks/1m/", "us_equity_ohlcv",
              ("time", "exchange", "symbol", "interval") + _OHLCV + ("source",),
              {"time": "ts", "symbol": "symbol", **{c: c for c in _OHLCV}},
              {"exchange": "us_equity", "interval": "1m", "source": H0}, "equity", gap_fill=True),
     Category("options", "data/options/1m/", "us_options_ohlcv",
              ("time", "exchange", "symbol", "interval", "expiry", "right", "strike") + _OHLCV + ("source",),
              {"time": "ts", "symbol": "underlying", "expiry": "expiry", "right": "right", "strike": "strike",
               **{c: c for c in _OHLCV}},
              {"exchange": "us_option", "interval": "1m", "source": H0}, "options"),
     Category("tick", "data/futures/tick/", "us_futures_tick",
              ("time", "exchange", "symbol", "price", "volume", "ask", "source"),
              {"time": "ts", "symbol": "symbol", "price": "price", "volume": "volume", "ask": "ask"},
              {"exchange": "us_futures", "source": H0}, "futures_tick"),
     Category("aggtrades", "data/futures/crypto_perp_aggtrades/", "crypto_perp_aggtrades",
              ("time", "symbol", "agg_trade_id", "price", "quantity", "first_trade_id", "last_trade_id",
               "is_buyer_maker", "source"),
              {"time": "ts", "agg_trade_id": "agg_trade_id", "price": "price", "quantity": "quantity",
               "first_trade_id": "first_trade_id", "last_trade_id": "last_trade_id",
               "is_buyer_maker": "is_buyer_maker"},
              {"source": H0}, None)),
    r"^data/(fed_rate/daily|stocks/1m|indices/1m|options/1m|futures/1m|futures/tick|"
    r"futures/crypto_perp_aggtrades)/.*\.parquet$")
SOURCES: Dict[str, Source] = {MITO.name: MITO, H0D4R1.name: H0D4R1}


def category_of(source: Source, path: str) -> Optional[Category]:
    for cat in source.categories:
        if path.startswith(cat.prefix):
            return cat
    return None


def sort_key(path: str):
    """Oldest first: symbol directory, then file name (years and months are in the names)."""
    return os.path.basename(os.path.dirname(path)), os.path.basename(path)


# ------------------------------------------------------------------ files

def snapshot_dir(source: Source, seed_dir: str = None) -> str:
    owner, name = source.repo_id.split("/")
    return os.path.join(seed_dir or SEED_DIR, f"datasets--{owner}--{name}", "snapshots", source.revision)


def list_files(conn, source: Source, seed_dir: str = None, refresh: bool = False) -> List[str]:
    """Repo-relative parquet paths of a source, from the stored manifest, the Hub, or (offline)
    the local snapshot. The Hub listing is stored so status and resumes need no network."""
    with conn.cursor() as cur:
        cur.execute("SELECT path FROM us_seed_manifest WHERE source = %s", (source.name,))
        stored = [r[0] for r in cur.fetchall()]
    stored = [p for p in stored if re.match(source.file_re, p) and category_of(source, p)]
    covered = {category_of(source, p).name for p in stored}
    if stored and not refresh and covered >= {c.name for c in source.categories}:
        return sorted(stored, key=sort_key)
    # no listing yet, or a category added since it was stored: list again (adds only)
    paths: List[str] = []
    try:
        from huggingface_hub import HfApi
        paths = HfApi().list_repo_files(source.repo_id, repo_type="dataset", revision=source.revision)
    except Exception as e:
        log.warning("%s: Hub listing failed (%s); using the local snapshot", source.name, e)
        root = snapshot_dir(source, seed_dir)
        paths = [os.path.relpath(p, root) for p in glob.glob(os.path.join(root, "data", "**", "*.parquet"),
                                                              recursive=True)]
    paths = sorted({p for p in list(paths) + stored if re.match(source.file_re, p) and category_of(source, p)},
                   key=sort_key)
    if paths:
        from psycopg2.extras import execute_values
        with conn.cursor() as cur:
            execute_values(cur, "INSERT INTO us_seed_manifest (source, path) VALUES %s ON CONFLICT DO NOTHING",
                           [(source.name, p) for p in paths])
        conn.commit()
    return paths


def local_file(source: Source, path: str, seed_dir: str = None) -> str:
    """The file in the local snapshot, downloading it into the Hugging Face cache if missing."""
    local = os.path.join(snapshot_dir(source, seed_dir), path)
    if os.path.exists(local):
        return local
    from huggingface_hub import hf_hub_download
    return hf_hub_download(source.repo_id, path, repo_type="dataset", revision=source.revision,
                           cache_dir=seed_dir or SEED_DIR)


def prune_file(local: str) -> None:
    """Delete a loaded file from the cache (the snapshot entry and the blob it points to)."""
    try:
        blob = os.path.realpath(local)
        os.remove(local)
        if blob != local and os.path.exists(blob):
            os.remove(blob)
    except OSError as e:
        log.warning("prune failed for %s: %s", local, e)


# ------------------------------------------------------------------ loading

class _GenStream(io.RawIOBase):
    """A text generator as the file-like object psycopg2's copy_expert reads."""

    def __init__(self, gen):
        self._gen, self._buf = iter(gen), b""

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        while len(self._buf) < len(b):
            try:
                self._buf += next(self._gen).encode("utf-8")
            except StopIteration:
                break
        n = min(len(b), len(self._buf))
        b[:n], self._buf = self._buf[:n], self._buf[n:]
        return n


@dataclass
class _Coverage:
    """Per-symbol first/last/count, accumulated while streaming a file."""
    stats: dict = field(default_factory=dict)

    def add(self, df) -> None:
        if df.empty:
            return
        g = df.groupby("symbol")["time"].agg(["min", "max", "count"])
        for sym, row in g.iterrows():
            lo, hi, n = self.stats.get(sym, (row["min"], row["max"], 0))
            self.stats[sym] = (min(lo, row["min"]), max(hi, row["max"]), n + int(row["count"]))


def _frames(path: str, cat: Category):
    """Parquet batches mapped to the category's COPY columns."""
    import pandas as pd
    import pyarrow.parquet as pq
    dir_symbol = os.path.basename(os.path.dirname(path))
    file_symbol = os.path.splitext(os.path.basename(path))[0]
    pf = pq.ParquetFile(path)
    present = set(pf.schema_arrow.names)
    wanted = sorted(set(cat.src_map.values()) & present)
    for batch in pf.iter_batches(batch_size=BATCH_ROWS, columns=wanted):
        df = batch.to_pandas()
        out = pd.DataFrame(index=df.index)
        for col in cat.copy_cols:
            if col in cat.src_map:
                src = cat.src_map[col]
                out[col] = df[src] if src in df else None      # optional columns may be absent
            elif col == "symbol":
                # aggTrades: the directory name; rates: the file name
                out[col] = file_symbol if cat.symbol_from_file else dir_symbol
            else:
                out[col] = cat.constants[col]
        if "symbol" in out:
            out["symbol"] = out["symbol"].astype(str).str.strip().str.upper()
        yield out


def _tsv(frames, coverage: Optional[_Coverage]):
    for df in frames:
        if coverage is not None:
            coverage.add(df)
        buf = io.StringIO()
        df.to_csv(buf, sep="\t", header=False, index=False, quoting=csv.QUOTE_MINIMAL, na_rep="\\N")
        yield buf.getvalue()


def _quoted(cols) -> str:
    return ", ".join(f'"{c}"' if c == "right" else c for c in cols)


_CATALOG_UPSERT = ("ON CONFLICT (dataset, symbol) DO UPDATE SET "
                   "first_ts = LEAST(us_symbol_catalog.first_ts, EXCLUDED.first_ts), "
                   "last_ts = GREATEST(us_symbol_catalog.last_ts, EXCLUDED.last_ts), "
                   "rows = us_symbol_catalog.rows + EXCLUDED.rows")


def load_file(conn, source: Source, cat: Category, rel_path: str, local: str) -> int:
    """One file in one transaction: rows, catalog, us_seed_files. Returns rows inserted."""
    cols = _quoted(cat.copy_cols)
    with conn.cursor() as cur:
        if cat.gap_fill:
            cur.execute(f"CREATE TEMP TABLE _seed_stage (LIKE {cat.table} INCLUDING DEFAULTS) ON COMMIT DROP")
            cur.copy_expert(f"COPY _seed_stage ({cols}) FROM STDIN", _GenStream(_tsv(_frames(local, cat), None)))
            # mito0o852 wins on overlap: only minutes without a bar are inserted.
            cur.execute(f"""
                WITH ins AS (
                    INSERT INTO {cat.table} ({cols})
                    SELECT DISTINCT ON (s.symbol, s.time) {", ".join("s." + c for c in cat.copy_cols)}
                    FROM _seed_stage s
                    WHERE NOT EXISTS (SELECT 1 FROM {cat.table} t WHERE t.symbol = s.symbol AND t.time = s.time)
                    ORDER BY s.symbol, s.time
                    RETURNING symbol, time),
                cat AS (
                    INSERT INTO us_symbol_catalog (dataset, symbol, first_ts, last_ts, rows)
                    SELECT %s, symbol, min(time), max(time), count(*) FROM ins GROUP BY symbol
                    {_CATALOG_UPSERT}
                    RETURNING 1)
                SELECT count(*) FROM ins""", (cat.dataset,))
            rows = cur.fetchone()[0]
        else:
            coverage = _Coverage() if cat.dataset else None
            cur.copy_expert(f"COPY {cat.table} ({cols}) FROM STDIN", _GenStream(_tsv(_frames(local, cat), coverage)))
            rows = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else \
                sum(n for _, _, n in (coverage.stats.values() if coverage else []))
            if coverage and coverage.stats:
                from psycopg2.extras import execute_values
                execute_values(cur, "INSERT INTO us_symbol_catalog (dataset, symbol, first_ts, last_ts, rows) VALUES %s "
                                    + _CATALOG_UPSERT,
                               [(cat.dataset, s, lo.to_pydatetime(), hi.to_pydatetime(), n)
                                for s, (lo, hi, n) in coverage.stats.items()])
        cur.execute("INSERT INTO us_seed_files (source, path, category, rows) VALUES (%s, %s, %s, %s)",
                    (source.name, rel_path, cat.name, int(rows)))
    conn.commit()
    return int(rows)


def loaded(conn, source: Source) -> set:
    with conn.cursor() as cur:
        cur.execute("SELECT path FROM us_seed_files WHERE source = %s", (source.name,))
        return {r[0] for r in cur.fetchall()}


def load_source(source: Source, categories: Optional[List[str]] = None, limit_files: int = 0,
                prune: bool = False, seed_dir: str = None, stop: Callable[[], bool] = None) -> dict:
    conn = db.connect_bulk()
    try:
        with conn.cursor() as cur:
            cur.execute("SET synchronous_commit = off")   # each file is atomic and re-runnable
        conn.commit()
        if source.name == H0 and (not categories or "stocks" in categories):
            todo_mito = [p for p in list_files(conn, MITO, seed_dir) if p not in loaded(conn, MITO)]
            if todo_mito:
                raise RuntimeError(f"h0d4r1 stocks fill gaps after mito0o852; {len(todo_mito)} mito0o852 files "
                                   "are not loaded yet (run: load --source mito0o852)")
        files, done = list_files(conn, source, seed_dir), loaded(conn, source)
        order = {c.name: i for i, c in enumerate(source.categories)}
        todo = [p for p in files if p not in done and (not categories or category_of(source, p).name in categories)]
        todo.sort(key=lambda p: (order[category_of(source, p).name], sort_key(p)))
        if limit_files:
            todo = todo[:limit_files]
        log.info("%s: %d files listed, %d loaded, %d to load", source.name, len(files), len(done), len(todo))
        total, started = 0, time.time()
        for i, rel in enumerate(todo):
            if stop and stop():
                log.info("%s: stopping (shutdown requested)", source.name)
                break
            cat = category_of(source, rel)
            local = local_file(source, rel, seed_dir)
            try:
                total += load_file(conn, source, cat, rel, local)
            except Exception:
                conn.rollback()
                raise
            if prune:
                prune_file(local)
            if (i + 1) % 20 == 0 or i + 1 == len(todo):
                log.info("%s: %d/%d files, %s rows, %.0f s", source.name, i + 1, len(todo), f"{total:,}",
                         time.time() - started)
        return {"source": source.name, "files": len(todo), "rows": total}
    finally:
        conn.close()


# ------------------------------------------------------------------ schema, indexes, adoption

def apply_us_schema(indexes: Optional[bool] = None) -> None:
    """Tables, hypertables, compression and ALTERs. Indexes are built here only when the bar
    tables are empty (a clean install); on loaded tables use the ``indexes`` step."""
    from app.db.schema import apply_compression, apply_schema
    conn = db.connect_bulk()
    try:
        if indexes is None:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass('public.us_options_ohlcv') IS NOT NULL")
                indexes = True
                if cur.fetchone()[0]:
                    cur.execute("SELECT NOT EXISTS (SELECT 1 FROM us_options_ohlcv LIMIT 1)")
                    indexes = bool(cur.fetchone()[0])
            conn.commit()
        apply_schema(conn, US_TABLES, indexes=indexes)
        apply_compression(conn, [t for t in US_TABLES if t.startswith(("us_equity", "us_options", "us_futures",
                                                                         "crypto_perp"))])
    finally:
        conn.close()


def ensure_indexes(tables: Optional[List[str]] = None) -> None:
    """The (symbol, time) indexes, one transaction per chunk (no long table lock). Slow on a
    loaded options table (hours); idempotent."""
    from app.db.schema import INDEX_STATEMENTS
    conn = db.connect_bulk()
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            for table in tables or [t for t in US_TABLES if t in INDEX_STATEMENTS]:
                for stmt in INDEX_STATEMENTS[table]:
                    name = re.search(r"IF NOT EXISTS (\w+)", stmt).group(1)
                    cur.execute("SELECT 1 FROM pg_indexes WHERE indexname = %s", (name,))
                    if cur.fetchone():
                        continue
                    sql = stmt
                    cur.execute("SELECT 1 FROM timescaledb_information.hypertables WHERE hypertable_name = %s",
                                (table,))
                    if cur.fetchone():
                        sql = stmt + " WITH (timescaledb.transaction_per_chunk)"
                    log.info("building index %s", name)
                    started = time.time()
                    cur.execute(sql)
                    log.info("built %s in %.0f s", name, time.time() - started)
    finally:
        conn.close()


def adopt_progress(paths: List[str]) -> dict:
    """Mark files recorded by the original loaders' progress JSON as loaded (their rows are
    already in the tables), so ``all`` does not load them again."""
    conn = db.connect_bulk()
    counts = {}
    try:
        from psycopg2.extras import execute_values
        rows = []
        for path in paths:
            data = json.load(open(path))
            if "processed_files" in data:                       # us_seed_loader (mito0o852)
                src, entries = MITO, {p: None for p in data["processed_files"]}
            else:                                               # us_deriv_loader (h0d4r1)
                src, entries = H0D4R1, {p: (v or {}).get("rows") for p, v in data.get("files_done", {}).items()}
            for p, n in entries.items():
                rel = "data/" + p.split("/data/", 1)[1] if "/data/" in p else p
                cat = category_of(src, rel)
                if cat:
                    rows.append((src.name, rel, cat.name, int(n or 0), f"adopted from {os.path.basename(path)}"))
        uniq = {(r[0], r[1]): r for r in rows}
        execute_values(conn.cursor(), "INSERT INTO us_seed_files (source, path, category, rows, note) VALUES %s "
                                      "ON CONFLICT DO NOTHING", list(uniq.values()))
        # The original catalog build counted index series as equities; list them as 'index'
        # like the seed does (their rows stay as loaded: compressed chunks cannot be updated).
        indices = sorted({os.path.splitext(os.path.basename(rel))[0].upper() for (_s, rel), r in uniq.items()
                          if r[2] == "indices"})
        if indices:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO us_symbol_catalog (dataset, symbol, first_ts, last_ts, rows) "
                            "SELECT 'index', symbol, first_ts, last_ts, rows FROM us_symbol_catalog "
                            "WHERE dataset = 'equity' AND symbol = ANY(%s) ON CONFLICT DO NOTHING", (indices,))
                cur.execute("DELETE FROM us_symbol_catalog WHERE dataset = 'equity' AND symbol = ANY(%s)", (indices,))
        conn.commit()
        for src, _rel in uniq:
            counts[src] = counts.get(src, 0) + 1
    finally:
        conn.close()
    return counts


def status() -> dict:
    conn = db.connect_bulk()
    try:
        out = {}
        with conn.cursor() as cur:
            for src in SOURCES.values():
                cur.execute("SELECT count(*) FROM us_seed_manifest WHERE source = %s", (src.name,))
                listed = cur.fetchone()[0]
                cur.execute("SELECT category, count(*), coalesce(sum(rows), 0), max(loaded_at) FROM us_seed_files "
                            "WHERE source = %s GROUP BY category", (src.name,))
                cats = {r[0]: {"files": r[1], "rows": int(r[2]), "last_loaded": r[3].isoformat() if r[3] else None}
                        for r in cur.fetchall()}
                files = sum(c["files"] for c in cats.values())
                out[src.name] = {"repo": src.repo_id, "revision": src.revision, "files_listed": listed or None,
                                 "files_loaded": files,
                                 "complete": bool(listed) and files >= listed, "categories": cats}
            cur.execute("SELECT dataset, count(*) FROM us_symbol_catalog GROUP BY dataset")
            out["catalog"] = {r[0]: r[1] for r in cur.fetchall()}
            cur.execute("SELECT status, count(*) FROM us_corporate_actions_fetch GROUP BY status")
            out["corporate_actions_fetch"] = {r[0]: r[1] for r in cur.fetchall()}
            cur.execute("SELECT action, count(*) FROM us_corporate_actions GROUP BY action")
            out["corporate_actions"] = {r[0]: r[1] for r in cur.fetchall()}
        out["running"] = _RUN["thread"] is not None and _RUN["thread"].is_alive()
        out["last_run"] = _RUN["last"]
        return out
    finally:
        conn.close()


# ------------------------------------------------------------------ orchestration

_RUN = {"thread": None, "last": None}


def run_all(prune: bool = False, seed_dir: str = None, stop: Callable[[], bool] = None,
            corporate_actions: bool = True) -> dict:
    """Clean install end to end. Holds an advisory lock so only one run works at a time."""
    lock_conn = db.connect_bulk()
    lock_conn.autocommit = True
    with lock_conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,))
        if not cur.fetchone()[0]:
            lock_conn.close()
            return {"skipped": "another seed run holds the lock"}
    try:
        result = {"started": time.strftime("%Y-%m-%dT%H:%M:%S")}
        apply_us_schema()
        result["mito0o852"] = load_source(MITO, prune=prune, seed_dir=seed_dir, stop=stop)
        if not (stop and stop()):
            result["h0d4r1"] = load_source(H0D4R1, prune=prune, seed_dir=seed_dir, stop=stop)
        if not (stop and stop()):
            ensure_indexes()
        if corporate_actions and not (stop and stop()):
            from app.us_market.corporate_actions import refresh
            result["corporate_actions"] = refresh(max_age_days=7, stop=stop)
        result["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        return result
    finally:
        lock_conn.close()


def start_background(**kw) -> bool:
    """Run ``run_all`` in a daemon thread unless one is already running here."""
    if _RUN["thread"] is not None and _RUN["thread"].is_alive():
        return False

    def target():
        try:
            _RUN["last"] = {"state": "running", "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
            _RUN["last"] = {"state": "done", **run_all(**kw)}
        except Exception as e:
            log.exception("US seed run failed")
            _RUN["last"] = {"state": "failed", "error": f"{type(e).__name__}: {e}",
                            "at": time.strftime("%Y-%m-%dT%H:%M:%S")}

    _RUN["thread"] = threading.Thread(target=target, name="USSeed", daemon=True)
    _RUN["thread"].start()
    return True


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("schema")
    p_all = sub.add_parser("all")
    p_all.add_argument("--prune", action="store_true")
    p_all.add_argument("--seed-dir")
    p_all.add_argument("--no-corporate-actions", action="store_true")
    p_load = sub.add_parser("load")
    p_load.add_argument("--source", choices=list(SOURCES), required=True)
    p_load.add_argument("--categories", help="comma-separated category names")
    p_load.add_argument("--limit-files", type=int, default=0)
    p_load.add_argument("--prune", action="store_true")
    p_load.add_argument("--seed-dir")
    p_idx = sub.add_parser("indexes")
    p_idx.add_argument("--tables", nargs="*")
    p_adopt = sub.add_parser("adopt-progress")
    p_adopt.add_argument("files", nargs="*", help="progress JSON files (default: the repo's)")
    sub.add_parser("corporate-actions")
    args = ap.parse_args()

    if args.cmd == "status":
        print(json.dumps(status(), indent=2, default=str))
    elif args.cmd == "schema":
        apply_us_schema()
    elif args.cmd == "all":
        print(json.dumps(run_all(prune=args.prune, seed_dir=args.seed_dir,
                                 corporate_actions=not args.no_corporate_actions), indent=2, default=str))
    elif args.cmd == "load":
        apply_us_schema()
        cats = [c.strip() for c in args.categories.split(",")] if args.categories else None
        print(load_source(SOURCES[args.source], cats, args.limit_files, args.prune, args.seed_dir))
    elif args.cmd == "indexes":
        ensure_indexes(args.tables)
    elif args.cmd == "adopt-progress":
        apply_us_schema()
        files = args.files or sorted(glob.glob(os.path.join(db.REPO_ROOT, "us_*loader_progress*.json")))
        print(adopt_progress(files))
    elif args.cmd == "corporate-actions":
        apply_us_schema()
        from app.us_market.corporate_actions import refresh
        print(refresh(max_age_days=7))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
