# US Derivatives & Indices — Storage & Load Proposal

> Created: 2026-12-20 | Status: **APPROVED — design + load in progress** (user: "Yes design and load it")

Extends the `us_equity_ohlcv` seed (mito0o852/OHLCV-1m, 7.69B rows, loaded 2026-12-20)
with the public Hugging Face dataset [`h0d4r1/historical-market-data`](https://huggingface.co/datasets/h0d4r1/historical-market-data):
US equity **options** 1m, US **futures** (ES/GC/NQ/SI) 1m + ticks, **crypto perp aggtrades**,
extra **stock** 1m (second feed), and **global indices** 1m.

Everything is **additive and idempotent** — four new tables, one new `source` column,
no existing rows touched.

---

## 1. Executive summary

- **Load-bearing constraint: disk.** The DB is **1,754 GB**; the new dataset is
  **~7.2B rows ≈ 1.5 TB** (uncompressed Postgres estimate, 215 B/row benchmarked off
  `us_equity_ohlcv`). Only **329 GB free**. The fix: `us_equity_ohlcv` is the one big
  table that is **uncompressed** (1,653.8 GB, 1,787 chunks) — enabling the house
  7-day compression policy + compressing existing chunks frees ~1.2 TB, which fits the load.
- Four new hypertables: **`us_options_ohlcv`**, **`us_futures_ohlcv`**, **`us_futures_tick`**,
  **`crypto_perp_aggtrades`** — all house-shaped (`time` + `exchange` + `symbol` + `interval`
  where applicable + NUMERIC OHLCV + `source`).
- **Stocks + indices load into the existing `us_equity_ohlcv`** tagged with the new
  `source` column (`'h0d4r1'` vs existing `'mito0o852'`) — the house multi-feed pattern
  (auditable, swappable). Indices get `exchange='index'`.
- One resumable loader: `app/ingest/us_deriv_loader.py` (COPY fast path, per-file commits,
  progress file, oldest-first) — same skeleton as the proven `us_seed_loader.py`.

## 2. Goals / non-goals

**Goals**
- Store all four h0d4r1 asset classes in `market_data` with the house schema conventions.
- Keep `us_equity_ohlcv` the single canonical US-equity 1m table (multi-feed, source-tagged).
- Resumable, crash-safe load; verify row counts per category against Parquet metadata.
- Free disk by compressing the existing seed (standard Timescale practice, reversible).

**Non-goals**
- No dedup/merge between the two equity feeds (source tag is the mechanism; pruning is a later decision).
- No live ingestion path in this pass (seed only).
- No schema changes to shipping tables other than the additive `source` column.

## 3. Current state (what we build on)

- `market_data` @ 192.168.0.201, Postgres 14.2 + TimescaleDB **2.6.0**. DB size **1,754 GB**.
- `us_equity_ohlcv`: 7,686,275,524 rows (1992-01-02 → 2026-03-31), 1,653.8 GB,
  **not compressed**, 3 btree indexes, 1,787 chunks (7-day).
- Disk: 1.8 TB total, **329 GB free** (81% used).
- House conventions (from `crypto_ohlcv`/`zerodha_ohlcv` DDL in `app/db/schema.py`):
  `time TIMESTAMPTZ` + `exchange` + `symbol` + `interval` + NUMERIC OHLCV;
  hypertable on `time` (1-week chunks); `(symbol, time DESC)` index; 7-day compression.
- Chunks live in `_timescaledb_internal`; TSDB 2.6 chunk view column is `is_compressed`
  (not `compression_status`).

## 4. Source dataset assessment (measured)

Local snapshot: `~/.cache/huggingface/hub/datasets--h0d4r1--historical-market-data/snapshots/b753968d50ce4284f79aa29dc962ca0adfd98c1a/data`

| Category | Layout | Files | Parquet | Rows (metadata) | Schema |
|---|---|---|---|---|---|
| `options/1m/<SYM>/<YEAR>` | per-underlying, per-year | 24,427 | 24.2 GB | **2,391,937,063** | `ts, underlying, expiry(date), right(C/P), strike, OHLCV` |
| `futures/1m/<SYM>` | ES, GC, NQ, SI | 4 | ~1 GB | ~8–10M | `ts, symbol, OHLCV` |
| `futures/tick/<SYM>/` | ES (+others) | 245 | 1.5 GB | ~80M | `ts, symbol, price, volume, ask` |
| `futures/crypto_perp_aggtrades/<SYM>/` | daily files | 738 | 11.0 GB | **~1.55B** | `agg_trade_id, price, quantity, first/last_trade_id, transact_time(ms), is_buyer_maker, ts` |
| `stocks/1m/<SYM>/<SYM>` | per-symbol | 12,049 | 39.3 GB | **3,242,198,632** | `ts, symbol, OHLCV` |
| `indices/1m/<SYM>` | AU200AUD, CH20CHF, CN50USD… | 19 | 78 MB | 6,293,121 | `ts, symbol, OHLCV` |
| **Total** | | **37,482** | **~76.9 GB** | **~7.2B** | |

Caveats:
- Options have **no contract symbol** — `underlying` is the only identity; strike/expiry/right
  disambiguate the contract. (Stored accordingly; `symbol` := underlying.)
- `crypto_perp_aggtrades` `transact_time` is epoch **milliseconds** (int64) — convert to TIMESTAMPTZ.
- Stocks feed overlaps heavily with the mito universe (2016 → 2026-03) — kept separate by `source`.

## 5. Proposed design

### 5.1 New tables (all additive)

```sql
CREATE TABLE IF NOT EXISTS us_options_ohlcv (
    time    TIMESTAMPTZ NOT NULL,
    exchange TEXT       NOT NULL,   -- 'us_option'
    symbol  TEXT        NOT NULL,   -- underlying ticker
    interval TEXT       NOT NULL,   -- '1m'
    expiry  DATE,
    right   TEXT,                  -- 'C' / 'P'
    strike  NUMERIC,
    open    NUMERIC, high NUMERIC, low NUMERIC, close NUMERIC, volume NUMERIC,
    source  TEXT                  -- 'h0d4r1'
);

CREATE TABLE IF NOT EXISTS us_futures_ohlcv (
    time    TIMESTAMPTZ NOT NULL,
    exchange TEXT       NOT NULL,   -- 'us_futures'
    symbol  TEXT        NOT NULL,   -- ES/GC/NQ/SI
    interval TEXT       NOT NULL,   -- '1m'
    open    NUMERIC, high NUMERIC, low NUMERIC, close NUMERIC, volume NUMERIC,
    source  TEXT
);

CREATE TABLE IF NOT EXISTS us_futures_tick (
    time    TIMESTAMPTZ NOT NULL,
    exchange TEXT       NOT NULL,   -- 'us_futures'
    symbol  TEXT        NOT NULL,
    price   NUMERIC, volume NUMERIC, ask NUMERIC,
    source  TEXT
);

CREATE TABLE IF NOT EXISTS crypto_perp_aggtrades (
    time           TIMESTAMPTZ NOT NULL,  -- transact_time (epoch ms → tz)
    symbol         TEXT        NOT NULL,  -- e.g. BTCUSDT
    agg_trade_id   BIGINT,
    price          NUMERIC,
    quantity       NUMERIC,
    first_trade_id BIGINT,
    last_trade_id  BIGINT,
    is_buyer_maker BOOLEAN,
    source         TEXT
);
```

Per-table: hypertable on `time` (1-week chunks), `(symbol, time DESC)` index
(plus `(symbol, expiry, right, strike)` on `us_options_ohlcv` for chain lookups),
`segmentby (symbol)`, `orderby (time DESC)`, 7-day compression policy.

### 5.2 Existing table — one additive column

```sql
ALTER TABLE us_equity_ohlcv ADD COLUMN IF NOT EXISTS source TEXT DEFAULT 'mito0o852';
```
Postgres 11+ semantics: existing 7.69B rows **read** as `'mito0o852'` with **no rewrite**;
h0d4r1 stock rows insert with `source='h0d4r1'`, index rows `exchange='index'`.

### 5.3 Alternatives considered

- **Single unified `us_derivatives` table with a `kind` column** — rejected: option-chain
  columns (expiry/right/strike) would be NULL on 95% of rows; mixed grain (bars vs trades)
  hurts compression and query shape. Four typed tables match the house per-market pattern.
- **Separate `us_equity_ohlcv_h0d4r1` table for the second stock feed** — rejected: breaks
  the "one canonical US-equity table" invariant; the house multi-feed convention (source
  column, e.g. `crypto_ohlcv`) is the established answer to two feeds of the same market.
- **Dedup the two equity feeds into one** — rejected for now: no unique constraint on a
  10.9B-row hypertable (hundreds of GB of index); feed choice stays a query-time decision.

## 6. Build design

- `app/db/schema.py`: add the four DDL blocks + indexes + hypertable/compression statements
  (additive section; existing blocks untouched).
- `app/ingest/us_deriv_loader.py`: single CLI, `--category {options,futures,stocks,indices,aggtrades,tick,all}`,
  COPY fast path (Parquet → temp CSV → `COPY ... FROM STDIN`), one commit per file
  (crash → whole file rolls back → no partials), progress file
  (`us_deriv_loader_progress.json`), oldest-first order, `--limit-files` smoke mode.
- Mapping: `ts → time`; `underlying → symbol`; `transact_time(ms) → time`;
  constants per table as above; NUMERIC passthrough (pyarrow double → Postgres numeric).

## 7. Phased plan

| Phase | Step | Acceptance |
|---|---|---|
| 0 | DDL applied to `market_data` | 4 tables + `source` column exist, empty |
| 1 | **Compress `us_equity_ohlcv`** (enable policy + `compress_chunk` all 1,787 chunks, background) | Free disk ≥ ~1.4 TB; row count unchanged (7,686,275,524) |
| 2 | Smoke: `--limit-files 2` per category | Rows in DB == Parquet metadata rows per file |
| 3 | Full load (background, resumable) | Per-category DB rows == metadata rows (±0) |
| 4 | Verify + compress new tables' oldest chunks | Spot-value checks; `pg_database_size` consistent |

Phase 1 runs before 3 (frees the space). Phases 2→3 are one script, two flags.

## 8. Storage / cost analysis

- Benchmark: `us_equity_ohlcv` = 1,653.8 GB / 7.69B rows = **215 B/row** (data+indexes, uncompressed).
- New load (uncompressed): options 2.39B ≈ 575 GB · stocks 3.24B ≈ 700 GB ·
  aggtrades 1.55B ≈ 150–250 GB · tick+indices+futures-1m ≈ 20 GB → **≈ 1.5 TB**.
- Free now: 329 GB → **short by ~1.2 TB**.
- Phase 1 compression: 1,653.8 GB → est. 300–500 GB (OHLCV compresses 5–10× with
  `segmentby symbol`; per-chunk btree indexes also drop) → **frees ~1.2 TB**.
- Net after full load: DB ≈ 1.2–1.5 TB on the 1.8 TB disk (65–85% used) — workable;
  the 7-day compression policy keeps the *new* tables compact over time.

## 9. Data quality & validation

- Per-file: Parquet metadata row count == DB rows inserted (loader asserts before marking done).
- Per-category totals cross-checked against the measured metadata sums (Section 4).
- Spot-value check per category (first/last row time, a mid-range close value).
- `is_compressed` audit after Phase 4 (new tables: recent chunks uncompressed, older compressed).

## 10. Risks & mitigations

- **Disk over-run mid-load** → Phase 1 completes first; loader commits per file, so stop-at-any-file leaves a consistent DB; monitor free space between categories.
- **Compression load on the live box** → sequential, background, local NVMe; live writers
  (binance/zerodha) are on other hypertables — no lock contention on `us_equity_ohlcv` (seed-only table, no live writer).
- **`compress_chunk` on 1,787 chunks is slow** → run as one background job; each chunk is independent and resumable (skip already-compressed).
- **Options universe gaps / bad strikes** → out of scope; raw seed as published, source-tagged.

## 11. Decisions needed from the user

1. **Stock-feed overlap:** h0d4r1 stocks (12,049 symbols, 2016→2026) overlap the mito
   universe. Default: load both, `source`-tagged (≈700 GB). Alternative: skip the h0d4r1
   stock category to save ~700 GB. **(Default is load-all unless you say otherwise.)**
2. **Compression of the existing 7.69B-row seed** (Phase 1) — required to make room;
   reversible (`decompress_chunk`), data unchanged. Proceeding as part of "design and load it".

## 12. File change list

- `app/db/schema.py` — additive: 4 table DDLs + indexes + hypertable/compression statements.
- `app/ingest/us_deriv_loader.py` — new loader (resumable, COPY path).
- `docs/US_DERIVATIVES_PROPOSAL.md` — this doc.
- `us_deriv_loader_progress.json`, `us_deriv_loader_run.log` — runtime artifacts (repo root, as with the equity seed).

## 13. Rollback (proves additivity)

```sql
DROP TABLE IF EXISTS us_options_ohlcv, us_futures_ohlcv, us_futures_tick, crypto_perp_aggtrades;
ALTER TABLE us_equity_ohlcv DROP COLUMN IF EXISTS source;
DELETE FROM us_equity_ohlcv WHERE exchange = 'index';  -- index rows (6.3M only)
```
No other table is touched at any point; the mito seed is untouched in all phases.
