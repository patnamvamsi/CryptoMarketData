# US Historical Data Capture Plan (Options, Futures, Gaps)

> Created: 2026-12-20 | Status: **DRAFT — pending design approval**

Companion to `US_EQUITIES_PROPOSAL.md` (equity 1-min seed, **in progress**). This plan adds the
historical data the equity seed does **not** cover — **US options 1-min, futures 1-min, index
1-min, and equity gap-fill** — using the free sources surveyed in
[`Free_1-Minute_OHLC_Data_Sources.html`](Free_1-Minute_OHLC_Data_Sources.html) (saved in this
folder). Everything here is **additive and idempotent**: new tables, new loaders, no existing
table altered, nothing currently shipping touched.

Ongoing/top-up design lives in the sibling doc [`US_DATA_FRESHNESS_PLAN.md`](US_DATA_FRESHNESS_PLAN.md).

---

## 1. Executive summary

- **Anchor (equities) is loading right now:** `us_equity_ohlcv`, 1992 → present, 1-min,
  NUMERIC, `exchange='us_equity'`, `interval='1m'`. As of writing: **4.57B rows in, 1992-01 →
  2016-02**, ~70% of files done, zero errors. Full dataset: **7.69B rows, 81,306 tickers,
  1992-01 → 2026-03** (pinned snapshot, 411 monthly Parquet files, 87.7 GB).
- **What's missing from the anchor:** US options 1-min, US futures 1-min, index 1-min
  (SPX/NDX), and any equity symbols the anchor happens not to carry.
- **Chosen approach:** one bulk bulk-free seed per asset class —
  **Syncster `h0d4r1/historical-market-data`** for options (2.39B rows, 2014–2026) and futures
  (ES/NQ/GC/SI, 8.0M rows, 2016–2026); **Databento's one-time $125 credit** as the optional
  provenance-grade top-up for futures depth (CME since 2010) or selected OPRA underlyings;
  **HF Data Library (IEX)** as the clean-rights **validation** source for recent equities.
- **The load-bearing constraint:** disk. The `market_data` DB already holds **~1.1 TB**
  (almost all of it the anchor). The options seed alone adds an estimated **0.5–0.9 TB**.
  Confirm headroom on `192.168.0.201` before Phase H1 (§8).
- **Licensing:** every bulk source here is **research/personal-use only** (no clear
  redistribution rights). Fine for this store; not a basis for a commercial product.

**Decisions needed from you** are isolated in §10.

---

## 2. Goals & non-goals

**Goals**
- Store US **options 1-min** trade bars (underlying/expiry/right/strike + OHLCV) for 2014–2026.
- Store US **futures 1-min** (ES, NQ, GC, SI; optionally CL/NG) for 2016–2026 (+ deeper if
  Databento credit is spent).
- Optionally store **index 1-min** (SPX/NDX) where a free source exists.
- **Gap-fill the equity anchor** where the anchor is missing symbols/years (Syncster equity
  release, 12,050 symbols, 2003–2026) — only what's missing, not a parallel copy.
- **Validate** the anchor against a documented source (HF Data Library / IEX, 2022+) and
  cross-check derivatives in-platform (QuantConnect) before anything is trusted for strategy.

**Non-goals (this phase)**
- Tick data, NBBO/quote bars, Greeks/IV/open-interest history (free sources don't deliver these;
  the existing `options_iv` table pattern could be extended later for US EOD OI snapshots).
- Any non-US market, any paid subscription beyond the one-time Databento credit.
- Redistribution of any of this data (licensing — §10.6).
- Altering `crypto_ohlcv` / `zerodha_ohlcv` / the anchor `us_equity_ohlcv` (all additive here).

---

## 3. Current-state analysis (what we're building on)

- **Runtime:** Postgres + TimescaleDB (hypertables) on `192.168.0.201`, DB `market_data`.
  FastAPI service (`app/main.py`) with per-pipeline `BackgroundScheduler` cron jobs, gated by
  `ENABLE_*` config flags; `manage.py` CLI; unified writer in `app/db/db_writer.py`.
- **Authoritative schema layer:** `app/db/schema.py` (applied via `manage.py db schema`):
  `crypto_ohlcv`, `zerodha_ohlcv`, `us_equity_ohlcv` (new, anchor), `corporate_events`,
  `fii_dii_fo`, `global_signals`, `fundamentals*`, `options_iv`, `nse_*_daily`. The legacy
  per-symbol tables (`binance_*_kline_1m`) are stale — we ignore them.
- **Patterns we reuse (verbatim):**
  - `app/ingest/us_seed_loader.py` — pyarrow `iter_batches` → `execute_values` (100k) →
    per-file commit → JSON progress file → `ON CONFLICT DO NOTHING`. The options/futures loaders
    are this file with a different column mapping.
  - `app/db/schema.py` — table + hypertable + `(symbol, time DESC)` index + compression policy
    (`add_compression_policy(..., '7 days')`) blocks.
  - `options_iv` — already models `symbol/expiry/strike/option_type/underlying`, so the options
    table below is a natural sibling.
- **Live DB state (verified 2026-12-20):** `us_equity_ohlcv` = 4,573,557,538 rows
  (1992-01-02 → 2016-02-03, oldest-first load in progress); DB total **~1.1 TB**; anchor ETA
  a few more hours, then it is done and the host is free for the next loads.

---

## 4. Source assessment (from the saved research report)

| Asset class | Primary free source | Coverage | Size | Caveats |
|---|---|---|---|---|
| **Options 1-min** | **Syncster `h0d4r1/historical-market-data`** | 5,995 underlyings, **2.39B rows**, 2014-06 → 2026-10 | 24.2 GB Parquet | Trade bars only (no NBBO/Greeks/IV/OI); licence "research/education, as-is"; provenance/adjustment undocumented; expired-contract completeness unverified |
| **Futures 1-min** | **Syncster (same release)** | ES, NQ, GC, SI continuous, **8.0M rows**, 2016-05 → 2026-10 | small (few MB–GB) | Only 4 roots; roll/adjustment method undocumented |
| **Futures deep / provenance** | **Databento $125 one-time credit** | CME Globex since **2010-06-06**; OPRA since ~2013 | usage-priced | One-time credit (6-month expiry); cost-estimator first; CBBO-1m is far cheaper per GB than OHLCV-1m |
| **Equity gap-fill** | **Syncster equities (same release)** | 12,050 symbols, 3.24B rows, 2003-09 → 2026-10 | 39.3 GB Parquet | Index groups are **current-constituent** (survivorship-biased); unadjusted |
| **Equity validation** | **HF Data Library (IEX HIST)** | ~1.25k tickers, **2022-03 → present**, daily updates | modest | IEX-only (~2–3% of volume); CC BY 4.0 academic; split-adjustment convention changed 2026-10-06 (don't mix old/new downloads) |
| **Equity (alternative seed)** | Anchor `mito0o852/OHLCV-1m` (loading now) | 81,306 tickers, 7.69B rows, 1992–2026 | 87.7 GB | Unadjusted; Finnhub-sourced per card; no licence on card |

**Deliberately not used:** IEX HIST raw pcap (~17.5 TB, DIY binary parsing — overkill),
Kaggle NQ 1-min (weak provenance, overlaps Syncster), HistData (CFD proxies, not CME),
DoltHub options (EOD only), Finnhub/Alpha Vantage/FMP/EODHD free tiers (no historical candles),
Nasdaq Data Link (catalogue now premium).

---

## 5. Proposed DB design (additive)

### 5.1 Principles
1. **One table per asset class**, mirroring the existing `time + exchange + symbol + interval +
   OHLCV` convention so writer/API/scheduler patterns carry over unchanged.
2. **NUMERIC** everywhere (consistency decision #2 from the anchor work).
3. **A `source` column** on the new tables records which free set a row came from
   (`syncster`, `databento`, `alpaca`, `massive`) — the anchor table was created before we knew
   we'd need it; the new tables get it from day one.
4. **Idempotent by construction** — per-class unique index `(exchange, symbol[, expiry, right,
   strike], interval, time)` + `ON CONFLICT DO NOTHING`, so re-runs never duplicate.

### 5.2 New table DDL

```sql
-- Options 1-min trade bars (Syncster schema: ts, underlying, expiry, right, strike, OHLCV)
CREATE TABLE IF NOT EXISTS us_option_ohlcv (
    time        TIMESTAMPTZ    NOT NULL,   -- candle open time, UTC
    exchange    TEXT           NOT NULL,   -- 'us_option'
    underlying  TEXT           NOT NULL,   -- SPY, AAPL, SPX, ...
    symbol      TEXT           NOT NULL,   -- contract id: UNDERLYING-YYYYMM-RRR-STRIKE (or source-native)
    expiry      DATE,
    right       TEXT,                      -- 'C' | 'P'
    strike      NUMERIC,
    interval    TEXT           NOT NULL DEFAULT '1m',
    open        NUMERIC, high NUMERIC, low NUMERIC, close NUMERIC,
    volume      NUMERIC,
    source      TEXT,                      -- 'syncster' | 'databento' | 'massive' | 'alpaca'
    created_at  TIMESTAMPTZ    NOT NULL DEFAULT NOW()
);
SELECT create_hypertable('us_option_ohlcv', 'time', chunk_time_interval => INTERVAL '1 month', if_not_exists => TRUE);
CREATE UNIQUE INDEX IF NOT EXISTS idx_us_opt_pk
    ON us_option_ohlcv (exchange, symbol, interval, time);
CREATE INDEX IF NOT EXISTS idx_us_opt_underlying_time ON us_option_ohlcv (underlying, time DESC);
ALTER TABLE us_option_ohlcv SET (timescaledb.compress,
    timescaledb.compress_segmentby = 'underlying',
    timescaledb.compress_orderby = 'time DESC, underlying DESC');
SELECT add_compression_policy('us_option_ohlcv', INTERVAL '7 days', if_not_exists => TRUE);

-- Futures 1-min (continuous roots + individual contracts)
CREATE TABLE IF NOT EXISTS us_futures_ohlcv (
    time        TIMESTAMPTZ    NOT NULL,
    exchange    TEXT           NOT NULL,   -- 'us_futures'
    symbol      TEXT           NOT NULL,   -- 'ES' | 'ESU26' | 'SPX' (index rows, if chosen)
    root        TEXT,                      -- ES / NQ / GC / SI / CL
    asset_class TEXT,                      -- 'futures' | 'index'
    interval    TEXT           NOT NULL DEFAULT '1m',
    open        NUMERIC, high NUMERIC, low NUMERIC, close NUMERIC,
    volume      NUMERIC,
    source      TEXT,                      -- 'syncster' | 'databento' | 'massive' | 'yahoo'
    created_at  TIMESTAMPTZ    NOT NULL DEFAULT NOW()
);
SELECT create_hypertable('us_futures_ohlcv', 'time', chunk_time_interval => INTERVAL '1 month', if_not_exists => TRUE);
CREATE UNIQUE INDEX IF NOT EXISTS idx_us_fut_pk
    ON us_futures_ohlcv (exchange, symbol, interval, time);
CREATE INDEX IF NOT EXISTS idx_us_fut_root_time ON us_futures_ohlcv (root, time DESC);
ALTER TABLE us_futures_ohlcv SET (timescaledb.compress,
    timescaledb.compress_segmentby = 'symbol',
    timescaledb.compress_orderby = 'time DESC, symbol DESC');
SELECT add_compression_policy('us_futures_ohlcv', INTERVAL '7 days', if_not_exists => TRUE);
```

`market_data_source` registrations (idempotent): `us_option`, `us_futures`, `syncster`,
`databento`, `hf_data_library`.

### 5.3 Alternatives considered

| Option | Idea | Verdict |
|---|---|---|
| **A — one table per asset class (chosen)** | `us_option_ohlcv` + `us_futures_ohlcv` | ✅ Matches house convention; options have extra dimensions (underlying/expiry/right/strike) that don't belong in a futures table; clean compression segment-by |
| **B — single `us_derivatives_ohlcv` with `class` column** | options+futures+index in one table | ❌ Options columns (expiry/right/strike) would be NULL for all futures rows; mixed segment-by hurts compression |
| **C — reuse `options_iv` for option bars** | add OHLCV columns to the NSE IV table | ❌ `options_iv` is NSE-shaped (Greeks/OI-centric, no `symbol`=contract); altering a shipping table is out of scope for an additive plan |
| **D — Databento only for everything** | buy all history with the $125 credit | ❌ Credit is one-time and sized for *targeted* pulls (e.g. a few CME roots since 2010 or OPRA CBBO for a few underlyings), not whole-market options (whole-market 1-min would exhaust it) |

---

## 6. Load design

### 6.1 Options seed — `app/ingest/us_option_seed_loader.py`

- **Input:** `h0d4r1/historical-market-data` options Parquet (one file per underlying/expiry-year;
  columns `ts, underlying, expiry, right, strike, OHLCV`), downloaded via the HF CLI into a
  configurable `US_OPTIONS_DATA_ROOT`.
- **Mapping:** `ts→time`, `underlying`, contract id composed as
  `UNDERLYING-YYYYMM-CP-STRIKE` (kept stable and sortable), `expiry`, `right`, `strike`,
  OHLCV passthrough, `exchange='us_option'`, `interval='1m'`, `source='syncster'`.
- **Mechanics:** identical to `us_seed_loader.py` — `iter_batches` (100k), per-file commit,
  progress JSON `us_option_seed_progress.json`, `--limit-files/--dry-run/--symbols` flags,
  `ON CONFLICT DO NOTHING` against `idx_us_opt_pk`.
- **Universe control:** `--underlyings SPY,QQQ,IWM,AAPL,NVDA,TSLA,...` so Phase H1 can start
  with a curated set and widen later without a re-download.

### 6.2 Futures seed — `app/ingest/us_futures_seed_loader.py`

- **Input:** Syncster futures Parquet (per root: ES/NQ/GC/SI) + optionally a Databento pull
  (`databento CLI` → Parquet/IBD → loader), `source` tagged per file.
- **Mapping:** `symbol=root` for continuous series (or contract symbol if the file is
  per-contract), `root`, `asset_class='futures'`, rest identical.
- Same loader mechanics; futures are tiny (8.0M rows total) — completes in minutes.

### 6.3 Equity gap-fill — `app/ingest/us_equity_gapfill.py`

- **Input:** Syncster equity Parquet (per symbol).
- **Logic (gap-fill, not copy):** for each candidate symbol, query the anchor's
  `min(time)/max(time)` and per-year row counts, then load **only the symbol-months the anchor
  lacks** (or has <X% of expected bars for) — `INSERT ... ON CONFLICT DO NOTHING` into
  `us_equity_ohlcv` with `source` tagging *not possible today* (the anchor table has no
  `source` column) → **decision §10.5**: either tag via `symbols.metadata`, or accept untagged
  gap-fill rows (they're indistinguishable from anchor rows — acceptable for a seed, not for
  attribution).
- This is a **post-anchor** job (needs the anchor complete to know what's missing).

### 6.4 Validation — `app/ingest/us_data_validation.py` + reports

- **Equities:** pull the same (symbol, month) from **HF Data Library** (IEX, 2022+) for a sample
  of 20 liquid names × 3 months; compare close/volume (expect volume divergence — IEX is 2–3% of
  tape; close should track within split-adjustment tolerance). Report pass/fail per symbol.
- **Derivatives:** in-platform cross-check via **QuantConnect free cloud** (minute equities
  1998+, OPRA options 2012+, futures 2009+) — backtest a trivial strategy on the same bars and
  compare fills/returns; no data export needed.
- **Invariants (all tables):** `high ≥ max(open, close)`, `low ≤ min(open, close)`,
  `close ≥ 0`, `volume ≥ 0`, no duplicate (symbol, time) — run as a report script before any
  phase is marked done.

### 6.5 Scheduler / service hook-up

None of the seeds are scheduled — they are one-off CLI jobs (`manage.py ingest us-options-seed`,
`us-futures-seed`, `us-equity-gapfill`). The **ongoing** top-up (daily/weekly) is the
`US_DATA_FRESHNESS_PLAN.md` design. The service only gains the new tables' read endpoints
(`/us/options/*`, `/us/futures/*`), mirroring the existing `/zerodha/*` shape.

---

## 7. Phased plan (gated on approval + anchor completion)

| Phase | Scope | Acceptance criteria |
|---|---|---|
| **H0. Anchor done** | Wait for the running seed to finish 411/411 files | Progress file complete; row count ≈ 7.69B; zero failed files; `max(time)` ≥ 2026-03 |
| **H1. Schema** | Add both tables to `app/db/schema.py`; `manage.py db schema` applies cleanly | Tables + unique indexes + compression present; existing tables untouched; DDL idempotent on re-apply |
| **H2. Options seed** | Download h0d4r1 options (24 GB); loader; curated underlyings first (SPY/QQQ/IWM + top 10 names), then widen | Rows loaded = source row count for the chosen underlyings; invariants green; re-run is a no-op |
| **H3. Futures seed** | Syncster ES/NQ/GC/SI + optional Databento top-up | 8.0M Syncster rows in; Databento rows tagged `source='databento'` if spent; roll-jump sanity check (no 100%+ daily moves) |
| **H4. Equity gap-fill** | Diff anchor vs Syncster universe; load missing symbol-months only | Gap report shows <2% missing after; anchor row count grows by exactly the loaded delta |
| **H5. Validation** | IEX cross-check + QuantConnect in-platform + invariant reports | Written validation report in `docs/`; sign-off on data trust level per asset class |

**Rollback (any phase):**
```sql
DROP TABLE IF EXISTS us_option_ohlcv;
DROP TABLE IF EXISTS us_futures_ohlcv;
DELETE FROM market_data_source WHERE source IN ('us_option','us_futures','syncster','databento','hf_data_library');
```
(For H4, gap-fill rows are not separately removable — they're flagged in the gap report, which is
why H4 runs last and only after you've accepted §10.5.)

---

## 8. Storage & cost analysis

| Item | Rows (est.) | Parquet (compressed) | Live DB footprint (NUMERIC, measured anchor rate ≈ 220 B/row) |
|---|---|---|---|
| Anchor (loading now) | 7.69B | 87.7 GB | **~1.7 TB** (1.1 TB already in at 4.57B rows) |
| Options (Syncster) | 2.39B | 24.2 GB | **~0.5–0.9 TB** |
| Futures (Syncster) | 8.0M | ≪1 GB | ~2 GB |
| Equity gap-fill | ≤ a few % of anchor | 39.3 GB (source) | ~0.05–0.3 TB (only missing symbol-months) |
| **Total after all phases** | ~10.1B | ~150 GB | **~2.4–2.9 TB** |

- **Current DB: ~1.1 TB** (verified today). You confirmed "enough room" for the anchor; the
  options phase is the one that doubles it — **re-confirm free disk ≥ 2 TB before H2** (§10.6).
- **API costs:** all free. Databento credit = $0 (one-time $125 grant; unused balance expires in
  6 months). No subscriptions in this plan.

---

## 9. Data quality & validation

- **OHLC invariants** on every loader (reject + quarantine file, never silently skip a row).
- **Dedup guarantee:** real unique index + `ON CONFLICT DO NOTHING` per new table (the anchor's
  `ON CONFLICT DO NOTHING` currently has **no unique index behind it** — safe today only because
  the progress file prevents re-runs; see §10.4).
- **Survivorship caveat:** Syncster index groups are constituents *as of Oct 2026* — treat any
  "S&P 500 history" from it as survivorship-biased; the anchor (81,306 tickers incl. delistings)
  is the survivorship-safe equity set.
- **Trade-only option bars:** sparse on illiquid contracts; not executable-price truth (no
  NBBO). Flag in the validation report; do not use for fill modeling without a quote source.
- **Roll method unknown (Syncster futures):** validate continuity at each roll window
  (±2 sessions) before trusting continuous-series backtests.

---

## 10. Decisions needed from you

1. **Options seed source** — approve **Syncster h0d4r1** (2.39B rows, 2014–2026, research-only
   licence) as the options seed? (Recommended.)
2. **Databento $125 credit** — spend it? Suggested targets (pick): (a) ES/NQ/CL/GC OHLCV-1m
   since 2010, (b) OPRA CBBO-1m for SPX/SPY/QQQ (quote-quality option fills), (c) don't spend.
   (Recommended: (a) — best provenance/price for the four roots we'd otherwise only have 2016+.)
3. **Futures universe** — just Syncster's four roots (ES/NQ/GC/SI), or add CL/NG via Databento?
4. **Index 1-min (SPX/NDX)** — include (rows into `us_futures_ohlcv` with `asset_class='index'`,
   source Yahoo/HistData as proxy), or skip? (Recommended: include SPX only; it's the benchmark.)
5. **Equity gap-fill tagging** — anchor table has no `source` column: (a) accept untagged
   gap-fill rows (recommended, simplest), (b) `ALTER TABLE us_equity_ohlcv ADD COLUMN source
   TEXT` after the anchor completes (clean but touches the running table once, post-load),
   (c) skip gap-fill entirely (anchor stays as-is).
6. **Disk** — confirm ≥ 2 TB free on `192.168.0.201` for phases H2–H4 (§8).
7. **Licence acceptance** — confirm all of this is **research/personal use only** (no
   redistribution), per each source's terms.

---

## 11. Risks & mitigations

| Risk | Mitigation |
|---|---|
| Options seed doubles DB size | §8 sizing; disk re-confirm gate before H2; compression policy from day one |
| Syncster provenance/roll undocumented | H5 validation (QuantConnect in-platform + roll-window checks) before trust; `source` column keeps it separable |
| Databento credit expires (6 months) unspent | Decision §10.2 made at approval; pull immediately in H3 if approved |
| Survivorship-biased "index history" | Anchor (incl. delisted names) is the reference set; Syncster index groups flagged, not used for constituent history |
| Gap-fill pollutes anchor attribution | §10.5 decision; gap report documents exactly what was added |
| Loader dies mid-run | Progress file + per-file commit + unique index → clean resume, no dupes (new tables) |
| IEX-only validation skews volume expectations | Validation compares *close* for equity truth; volume divergence expected and documented |

---

## 12. File change list (estimated)

| File | Action |
|---|---|
| `app/db/schema.py` | **add** `us_option_ohlcv` + `us_futures_ohlcv` DDL, hypertables, unique indexes, compression |
| `app/ingest/us_option_seed_loader.py` | **new** — Syncster options Parquet loader (mirrors `us_seed_loader.py`) |
| `app/ingest/us_futures_seed_loader.py` | **new** — Syncster + Databento futures loader |
| `app/ingest/us_equity_gapfill.py` | **new** — anchor-vs-Syncster diff + missing-symbol-month loader |
| `app/ingest/us_data_validation.py` | **new** — invariants, IEX cross-check, gap/roll reports |
| `manage.py` | **add** `ingest us-options-seed`, `us-futures-seed`, `us-equity-gapfill`, `us-validate` |
| `app/config/config.py` + `.env.example` | **add** `US_OPTIONS_DATA_ROOT`, `US_FUTURES_DATA_ROOT`, `US_GAPFILL_DATA_ROOT` |
| `docs/` | **add** this plan + `US_DATA_FRESHNESS_PLAN.md` + (already saved) the research report HTML |
