# US Equities — Storage & Ingestion Proposal

> Created: 2026-12-20 | Status: **DRAFT — pending design approval** (loading is gated on approval, per request)

This proposal covers three things, in order:

1. **Start storing US market data** in the existing `market_data` Postgres/TimescaleDB service.
2. **DB design changes** to accommodate US equities alongside the existing crypto (`crypto_ohlcv`) and Zerodha/NSE tables.
3. **A phased build-out** that seeds the store from the public Hugging Face dataset
   [`mito0o852/OHLCV-1m`](https://huggingface.co/datasets/mito0o852/OHLCV-1m), then adds a
   live daily ingestion path.

Everything here is **additive and idempotent** — no existing table is altered, and no existing
loader is touched, so nothing currently shipping is at risk.

---

## 1. Executive summary

- Add a new hypertable **`us_equity_ohlcv`** that follows the *exact* shape and conventions of
  `crypto_ohlcv` / `zerodha_ohlcv` (a `time` + `exchange` + `symbol` + `interval` + OHLCV layout),
  so the whole existing writer/API/Parquet-fallback stack reuses without changes.
- Register **`us_equity`** in the existing `market_data_source` and `symbols` tables.
- Ship a **seed loader** (`app/ingest/us_seed_loader.py`) that mirrors the proven
  `crypto_csv_loader.py`: monthly Parquet → `execute_values` (100k batches) → progress-file
  resumption → `ON CONFLICT DO NOTHING` — except with a real **unique index** so re-runs are safe.
- Add a **live adapter** (`app/exchanges/us_equity_adapter.py`, yfinance-backed) registered in
  `ExchangeFactory`, a `manage.py ingest us` CLI, a daily gap-fill scheduler, and a `/us-equity/*`
  REST surface mirroring the existing `/zerodha/*` endpoints.
- The seed dataset is **large (87.7 GB, 1-minute bars, 1992–2026, Finnhub-sourced)**. We therefore
  stage the load: a **curated-universe seed first** (small, immediately useful), then the **full
  87.7 GB** as a resumable background job once storage is confirmed.

**Decisions I need from you** are isolated in §10.

---

## 2. Goals & non-goals

**Goals**
- Store US equity OHLCV in the same `market_data` DB as crypto/Zerodha.
- Reuse the existing unified writer, Parquet fallback, REST, and scheduler patterns.
- Support multiple resolutions via the `interval` column (1m seed + future 5m/15m/1h/1d).
- Provide a safe, resumable, dry-run-able seed load from the HF dataset.
- Provide a live daily ingestion path (yfinance) that gap-fills each trading day.

**Non-goals (this phase)**
- Options chains, short interest, fundamentals, or news/sentiment for US names (the existing
  `fundamentals*`, `options_iv`, `gdelt_sentiment` tables already model these generically and can
  be extended later without touching this design).
- Sub-second / tick data. The source is 1-minute candles.
- Altering or migrating the existing `crypto_ohlcv` / `zerodha_ohlcv` tables (a follow-up cleanup
  item is noted in §9).

---

## 3. Current-state analysis (what we're building on)

### 3.1 Runtime architecture

Postgres + TimescaleDB (hypertables) is the system of record. `app/db/db_writer.py::DataWriter` is
the unified write path: it writes to the DB and, on failure or when `ENABLE_PARQUET_FALLBACK` is
set, mirrors rows to Parquet (`data_root/{exchange}/{symbol}/{interval}.parquet`). Bulk loaders
(`app/ingest/crypto_csv_loader.py`) write directly with `psycopg2.extras.execute_values` at
`BATCH_SIZE = 100_000` with a JSON **progress file** for resumption. `manage.py` is the CLI;
`app/main.py` (FastAPI) serves REST + `AsyncIOScheduler` jobs per pipeline (zerodha, nse, corp,
gdelt, opts, fiidii).

### 3.2 The two schema generations (important context)

The repo contains **two** DB layers from different eras:

| Layer | Location | Tables | Status |
|-------|----------|--------|--------|
| **Legacy per-symbol** | `app/db/timescaledb/`, `docs/CLAUDE.md` | `temp_kline_binance/zerodha`, per-symbol `{exchange}_{sym}_kline_{interval}`, `binance_symbols`, `symbols`, `market_data_source` | Partially superseded |
| **Current unified** | `app/db/schema.py`, `manage.py db schema` | `crypto_ohlcv`, `zerodha_ohlcv`, `corporate_events`, `fii_dii_fo`, `global_signals`, `fundamentals*`, `options_iv`, `nse_*_daily` | **Authoritative on master** |

`app/db/schema.py` is what `manage.py db schema` applies today and what the active loaders write
to. **The proposal builds on the current unified layer.** The unified `symbols` table
(exchange-agnostic, `UNIQUE(exchange, symbol)`, JSONB `metadata`) already exists and is the right
place to register US tickers.

> Note: `docs/CLAUDE.md` and `docs/PROJECT_STRUCTURE.md` still describe the *legacy* per-symbol
> table model and an old DB host. They are stale relative to `schema.py`. Recommend updating them
> as a separate docs task.

### 3.3 Branch inventory (all local + remote, after `git fetch --prune`)

| Branch | vs master | Purpose (from commit subjects) |
|--------|-----------|--------------------------------|
| `master` (HEAD `39a01fd`) | — | Shipped: Binance candles/funding, Zerodha OHLCV, NSE bhavcopy/FO/index, options IV, FII/DII, GDELT, Kafka |
| `origin/master` | master is **+1 commit ahead** (unpushed: `feat(binance): store perpetual funding rates`) | Upstream |
| `feature/zerodha-historical-ingest` (`6164cd1`) | merged (PR #11) | Zerodha historical ingest — already in master |
| `kafka_integration` (`e2b41d0`) | remote gone | Kafka broker-survival fix — already in master |
| `vp-fix-bootstrap-issues` (`13993b3`) | remote gone | Bootstrap fixes — already in master |
| `vp/replace_files_with_DB` (`58820f9`) | remote gone | File→DB migration — already in master |
| `vp/zerodha_integration` (`4e8d170`) | remote gone | Original Zerodha integration — already in master |

**Conclusion:** all feature work has already merged into `master`; the five non-master branches are
dead/merged and can be deleted once confirmed. `master` is the base for this proposal. There is one
unpushed commit — flagging so it's not lost.

### 3.4 Patterns we will reuse directly

- `DataWriter` (`app/db/db_writer.py`) — add a `us_equity_ohlcv` insert path (or reuse the generic
  exchange dispatch).
- `crypto_csv_loader.py` — the seed loader's template (batches, progress file, dry-run, `--data-root`).
- `ExchangeFactory` + `BaseExchange` (`app/exchanges/`) — add `us_equity` adapter.
- `/zerodha/*` endpoints + `nse_scheduler`-style `add_job` in `app/main.py` — copy the shape for
  `/us-equity/*` and a daily gap-fill job.
- `symbols` + `market_data_source` — register the new universe.

---

## 4. Seed data source assessment

**Dataset:** `mito0o852/OHLCV-1m` — "US Stock Market Minute-Level Candlestick Data (1992–2026)",
sourced from **Finnhub.io**, per the dataset card.

**Schema (confirmed from the HF viewer):**

| Column    | Type                  | Notes |
|-----------|-----------------------|-------|
| `timestamp` | `datetime64[ns, UTC]` | candle open time, **UTC** |
| `open`    | `float64`             | |
| `high`    | `float64`             | |
| `low`     | `float64`             | |
| `close`   | `float64`             | |
| `volume`  | `float64`             | |
| `ticker`  | `string`              | e.g. `AAPL`, `MSFT` (also includes OTC/ADR/foreign-listed names) |

**Layout:** one Parquet file per month — `data/ohlcv_1992-01.parquet` … `data/ohlcv_2026-03.parquet`
(~410 files). **Total size: 87.7 GB.**

**Caveats / risks**
- **Size & scope.** 87.7 GB of 1-minute bars across 34 years and a very wide ticker universe
  (including OTC/ADR/foreign names). This is not a "download and `COPY`" job — it must be streamed,
  batched, resumable, and disk-bounded. Exact row count to be measured in Phase 0 (a Parquet
  metadata scan, no full download).
- **No `exchange`/venue** field — only `ticker`. We infer the market; venue (NASDAQ/NYSE/OTC) is
  best-effort and optional.
- **No `quote_volume`, `trades`, or taker fields** — these will be `NULL` in the seed.
- **Provenance.** Third-party dataset, "sourced from Finnhub." We treat it as a **seed/backfill
  source only** and validate against a live source (yfinance) in §8 before trusting it for analysis.
- **HF viewer can't render the full split** (mixed split formats) — but the raw Parquet files are
  directly downloadable, which is all the loader needs.

---

## 5. Proposed DB design

### 5.1 Design principles

1. **Follow the existing unified pattern** — one table per market, `time`+`exchange`+`symbol`+`interval`.
   Minimal new concepts, full reuse of writer/API/Parquet-fallback.
2. **Idempotent by construction** — a real **unique index** makes `ON CONFLICT DO NOTHING` actually
   deduplicate, so the seed is safe to re-run (fixes a latent gap in the current crypto/zerodha
   loaders, which rely only on the progress file).
3. **Right-sized types for volume** — `DOUBLE PRECISION` for the high-volume intraday table (the
   source is `float64`; ~10⁹ rows make `NUMERIC` disproportionately expensive). Deliberate, scoped
   deviation from the `NUMERIC` convention used on the low-volume tables.
4. **Additive only** — new table + new rows in `symbols`/`market_data_source`; nothing existing changes.

### 5.2 New table DDL

```sql
-- 1) Register the market + source (idempotent)
INSERT INTO market_data_source (source) VALUES ('us_equity') ON CONFLICT (source) DO NOTHING;
INSERT INTO market_data_source (source) VALUES ('finnhub')   ON CONFLICT (source) DO NOTHING;

-- 2) The OHLCV store
CREATE TABLE IF NOT EXISTS us_equity_ohlcv (
    time         TIMESTAMPTZ     NOT NULL,  -- candle open time, UTC
    exchange     TEXT            NOT NULL,  -- 'us_equity'
    symbol       TEXT            NOT NULL,  -- ticker (AAPL, MSFT, ...)
    interval     TEXT            NOT NULL,  -- '1m','5m','15m','1h','1d'
    open         DOUBLE PRECISION,
    high         DOUBLE PRECISION,
    low          DOUBLE PRECISION,
    close        DOUBLE PRECISION,
    volume       DOUBLE PRECISION,
    quote_volume DOUBLE PRECISION,          -- NULL for Finnhub seed
    trades       INTEGER,                   -- NULL for Finnhub seed
    venue        TEXT,                      -- optional: NASDAQ / NYSE / OTC, where known
    created_at   TIMESTAMPTZ     NOT NULL DEFAULT NOW()
);

-- 3) Timescale hypertable (chunking tuned after Phase 0 measurement)
SELECT create_hypertable('us_equity_ohlcv', 'time',
    chunk_time_interval => INTERVAL '1 month',
    if_not_exists => TRUE);

-- 4) Idempotent load + fast per-symbol reads
CREATE UNIQUE INDEX IF NOT EXISTS idx_us_ohlcv_pk
    ON us_equity_ohlcv (exchange, symbol, interval, time);
CREATE INDEX IF NOT EXISTS idx_us_ohlcv_symbol_time
    ON us_equity_ohlcv (symbol, time DESC);

-- 5) Compression (mirror crypto/zerodha policy)
ALTER TABLE us_equity_ohlcv SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'symbol',
    timescaledb.compress_orderby   = 'time DESC, symbol DESC'
);
SELECT add_compression_policy('us_equity_ohlcv', compress_after => INTERVAL '30 days');
```

**Why `exchange = 'us_equity'`** (a market value, not a venue): the source has no venue column and
`crypto_ohlcv`/`zerodha_ohlcv` already use an exchange-name value (`BINANCE`, `zerodha`). Venue is
captured separately in the optional `venue` column so we never mis-state it.

### 5.3 Symbols registration

US tickers go into the **existing** unified `symbols` table (no new table needed):

```sql
-- example; bulk-seeded from the dataset's distinct ticker list in Phase 2
INSERT INTO symbols (exchange, symbol, status, active, metadata, last_updated)
VALUES ('us_equity', 'AAPL', 'TRADING', TRUE,
        '{"venue":"NASDAQ","class":"equity"}'::jsonb, NOW())
ON CONFLICT (exchange, symbol) DO UPDATE
  SET metadata = symbols.metadata || EXCLUDED.metadata, last_updated = NOW();
```

### 5.4 Alternatives considered

| Option | Idea | Verdict |
|--------|------|---------|
| **A — unified per-market intraday table (chosen)** | `us_equity_ohlcv` with `interval` column | ✅ Consistent with `crypto_ohlcv`/`zerodha_ohlcv`; one table holds 1m seed + all future resolutions; one writer/compression path |
| **B — split intraday vs daily (NSE-style)** | `us_equity_intraday` + `us_equity_daily` | ❌ Splits the data; the seed is 1m so a daily table adds a second pipeline with no near-term benefit |
| **C — one global `ohlcv` table for all markets** | merge crypto + zerodha + US into one | ❌ Bigger refactor, touches shipping tables, higher risk; can be a later consolidation |

---

## 6. Ingestion design

### 6.1 Seed loader — `app/ingest/us_seed_loader.py`

Mirrors `crypto_csv_loader.py` (batches, progress file, dry-run, `--data-root`) with US specifics:

- **Input:** `data/ohlcv_YYYY-MM.parquet` (downloaded from HF, cached under a configurable
  `US_DATA_ROOT`, default `/media/vboxuser/test/US_Data/`).
- **Row mapping:** `timestamp→time`, `ticker→symbol`, `exchange='us_equity'`, `interval='1m'`,
  `OHLCV` passthrough; `quote_volume/trades/venue = NULL`.
- **Memory safety:** read each Parquet with `pyarrow` `iter_batches` (never a whole month into RAM),
  `execute_values` at 100k rows/batch.
- **Resumption:** progress file `US_DATA_ROOT/us_seed_loader_progress.json`
  (per-file `status`/`rows_loaded`/`last_time`), exactly like the crypto loader.
- **Idempotency:** `ON CONFLICT DO NOTHING` against `idx_us_ohlcv_pk` → safe to re-run any file.
- **Scoping flags:** `--start 1995-01`, `--end 2026-03`, `--symbols AAPL,MSFT,...`,
  `--data-root`, `--dry-run`, `--max-files`.
- **CLI:** `python manage.py ingest us-seed --start 2015-01-01` (registered in `manage.py`).

> **Loader sketch (final code in Phase 1):**
> ```python
> for month_file in discover(data_root):                      # sorted ohlcv_YYYY-MM.parquet
>     if month_file in progress["done"]: continue
>     pf = pq.ParquetFile(month_file)
>     for batch in pf.iter_batches(batch_size=BATCH):         # bounded memory
>         rows = map_to_db(batch)                              # ticker→symbol, exchange='us_equity'
>         execute_values(cur, INSERT_SQL, rows, page_size=100_000)
>     conn.commit(); progress["done"].add(month_file); save(progress)
> ```

### 6.2 Live adapter — `app/exchanges/us_equity_adapter.py`

- Subclasses `BaseExchange`; **yfinance-backed** (already a dependency, used by `yfinance_db_loader.py`).
- `get_exchange()` → `'us_equity'`; `get_klines(symbol, start, end, interval)` → `list[Kline]`
  (reuse the existing `Kline` model / `Kline.from_dict()`); `get_current_price` → latest close.
- `ExchangeFactory` registers it: `ExchangeFactory.register('us_equity', USEquityAdapter)`.
- Rate-limit aware (yfinance is unofficial; batch requests, back off on throttling).

### 6.3 REST + scheduler (mirror `/zerodha/*`)

| Endpoint | Mirrors | Purpose |
|----------|---------|---------|
| `GET /us-equity/symbols` | `/zerodha/symbols` | List registered US symbols |
| `GET /us-equity/active-symbols` | `/zerodha/active-symbols` | Active set |
| `POST /us-equity/activatesymbol/{symbol}/{priority}/{state}` | `/zerodha/activatesymbol/...` | Toggle |
| `GET /us-equity/update/marketdata/{symbol}` | `/zerodha/update/marketdata/{symbol}` | Gap-fill one symbol |
| `GET /us-equity/historicalgapdata` | `/zerodha/historicalgapdata` | All gaps |
| `GET /us-equity/live-price/{symbol}` | `/zerodha/live-price/{symbol}` | Latest close |

Plus a daily `us_scheduler.add_job(update_us_market_data, cron hour='16' min='30' tz='America/New_York')`
gap-filler (post-market) in `app/main.py`, guarded by `ENABLE_US_EQUITY_SCHEDULER`.

### 6.4 Config additions (`app/config/config.py` + `.env`)

```
ENABLE_US_EQUITY_SCHEDULER   = False      # master switch
DEFAULT_US_SYMBOLS           = []         # starter universe (comma-separated)
US_DATA_ROOT                 = /media/vboxuser/test/US_Data
US_SEED_START                = 1995-01-01 # optional default lower bound
```

---

## 7. Phased build-out plan

Gating: **Phase 1 (schema) ships on design approval. Phases 2–3 (loads) and 4–5 (live) follow.**

| Phase | Scope | Acceptance criteria |
|-------|-------|---------------------|
| **0. Measure & decide** | Parquet metadata scan (exact rows, per-year size); confirm disk headroom; finalize universe & `DOUBLE` vs `NUMERIC` | Written row/size numbers; disk plan; you sign off §10 |
| **1. Schema** | Add `us_equity_ohlcv` DDL to `app/db/schema.py`; register source; `manage.py db schema` applies cleanly | Table + indexes + compression present; existing tables untouched; dry-run idempotent |
| **2. Seed — curated** | Loader + `manage.py ingest us-seed`; load **starter universe** (e.g. S&P 500 or your list) full history | Rows loaded match source row counts; spot-checks vs yfinance pass; re-run is a no-op |
| **3. Seed — full** | Load the **full 87.7 GB** as a resumable background job (all tickers) | Progress file resumes after kill; disk within plan; compression policy runs |
| **4. Live ingest** | `us_equity_adapter` + `ExchangeFactory` + daily gap-fill scheduler | One trading day gap-fills end-to-end; token/None handling; no crash if a symbol is delisted |
| **5. API + quality** | `/us-equity/*` REST; gap-detection; data-quality report | Endpoints return correct data; invariant checks green; docs updated |

**Rollback (any phase):** `DROP TABLE us_equity_ohlcv; DELETE FROM symbols WHERE exchange='us_equity';`
— fully reversible, nothing else depends on it.

---

## 8. Storage & cost analysis

- **Seed raw size:** 87.7 GB (Parquet, already compressed).
- **Live Postgres footprint:** expect **several× the Parquet size** once materialized as rows
  (even with `DOUBLE PRECISION` + Timescale compression). **Plan for 250 GB–500 GB+ of free disk**
  on the `market_data` host before Phase 3; confirm exact figure in Phase 0.
- **Load time:** dominated by network + `execute_values` throughput. With 100k-row batches and the
  resumable progress file, a full load is a **multi-hour to multi-day** background job — not a
  foreground one. The curated-universe seed (Phase 2) is a fraction of that and completes quickly.
- **Bandwidth:** 87.7 GB one-time download; cached under `US_DATA_ROOT` so it's fetched once.

> The 87.7 GB figure is the hard constraint that drives the staged (curated → full) load strategy in
> §7. It's the single most important fact in this proposal.

---

## 9. Data quality & validation

- **OHLC invariants** on load: `high ≥ max(open,close)`, `low ≤ min(open,close)`, `close ≥ 0`,
  `volume ≥ 0`; reject/quarantine rows that fail.
- **Gap detection** (mirror Zerodha's `get_historical_gap_data`): expected trading calendar vs
  stored bars → surface missing days/minutes per symbol.
- **Reconciliation:** spot-check a sample of symbols/days against a live source (yfinance) to
  validate the Finnhub-sourced seed before it's trusted for analysis.
- **Dedup guarantee:** the unique index + `ON CONFLICT DO NOTHING` makes the loader idempotent.
- **Delisting handling:** symbols with no recent data are retained (historical value) but marked
  `active=FALSE` in `symbols`.

**Follow-up cleanup (separate task, not in this proposal):** the current `crypto_ohlcv` /
`zerodha_ohlcv` loaders use `ON CONFLICT DO NOTHING` **without** a unique index, so re-running them
can insert duplicates (today protected only by the progress file). Recommend adding the same unique
index to both once US work proves the pattern.

---

## 10. Decisions needed from you

1. **Starter universe** for Phase 2 — S&P 500, a fixed list you provide, or all "large-cap" names?
2. **`DOUBLE PRECISION` vs `NUMERIC`** — approve the scoped `DOUBLE` deviation for the 1m table
   (recommended for size/speed), or keep `NUMERIC` for strict consistency?
3. **Exchange value** — `us_equity` (market) as proposed, or a venue like `nasdaq`/`nyse`?
4. **Time origin / depth** — full 1992–2026, or a bounded start (e.g. 2000+ / 2010+) to keep the
   curated seed small?
5. **Storage** — confirm free-disk headroom on the `market_data` host (192.168.0.189) for Phase 3,
   and approve the 87.7 GB download.
6. **Push the unpushed commit** (`feat(binance): store perpetual funding rates`) to `origin/master`
   before we branch?

---

## 11. Risks & mitigations

| Risk | Mitigation |
|------|------------|
| 87.7 GB exceeds available disk | Phase 0 measurement; staged curated→full load; compression policy |
| Load job dies mid-run | Progress file + per-file granularity + idempotent `ON CONFLICT` → resume cleanly |
| Memory blow-up reading a month file | `pyarrow.iter_batches` streaming, never whole-file into RAM |
| Seed data inaccurate (3rd-party) | §9 reconciliation vs live source before trusting |
| yfinance rate limits (live) | Batching + backoff; scheduler runs once post-market |
| Schema drift from the 2-generation mess | Build only on `schema.py`; add unique index; note stale docs |
| Accidental impact on shipping tables | All changes additive; explicit rollback in §7 |

---

## 12. File change list (estimated)

| File | Action |
|------|--------|
| `app/db/schema.py` | **add** `us_equity_ohlcv` DDL + source insert |
| `app/ingest/us_seed_loader.py` | **new** — HF Parquet seed loader |
| `app/exchanges/us_equity_adapter.py` | **new** — yfinance live adapter |
| `app/exchanges/exchange_factory.py` | **add** `register('us_equity', USEquityAdapter)` |
| `app/config/config.py` + `.env.example` | **add** `ENABLE_US_EQUITY_SCHEDULER`, `DEFAULT_US_SYMBOLS`, `US_DATA_ROOT` |
| `manage.py` | **add** `ingest us-seed`, `update us`, `update us-symbols` |
| `app/main.py` | **add** `/us-equity/*` endpoints + daily gap-fill scheduler |
| `tests/` | **new** loader/adapter/gap-detection tests |
| `docs/CLAUDE.md`, `docs/PROJECT_STRUCTURE.md` | **update** (stale) + add `US_EQUITIES_PROPOSAL.md` status |

---

## Appendix A — row-mapping (HF → `us_equity_ohlcv`)

| HF column | → DB column | Transform |
|-----------|-------------|-----------|
| `timestamp` | `time` | ensure UTC |
| `ticker` | `symbol` | trim, upper-case |
| — | `exchange` | literal `'us_equity'` |
| — | `interval` | literal `'1m'` |
| `open/high/low/close/volume` | same | passthrough |
| — | `quote_volume/trades` | `NULL` |
| — | `venue` | optional inferred (NASDAQ/NYSE/OTC) |
