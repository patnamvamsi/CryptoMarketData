# US Data Freshness Plan (Ongoing Top-Up via Multiple Free Sources)

> Created: 2026-12-20 | Status: **DRAFT — pending design approval**

Companion to [`US_EQUITY_PROPOSAL.md`](US_EQUITY_PROPOSAL.md) (seed),
[`US_HISTORICAL_DATA_PLAN.md`](US_HISTORICAL_DATA_PLAN.md) (derivatives seed), and the saved
source survey [`Free_1-Minute_OHLC_Data_Sources.html`](Free_1-Minute_OHLC_Data_Sources.html).

**Goal:** once the one-off loads are done, the marketdata service keeps the US store **current on
its own** — a scheduled, multi-source top-up that targets *different symbols per source* so free
rate limits are never the bottleneck, detects gaps, backfills them, and reports its own health.

Everything additive: new adapters, new scheduler jobs, new config flags. No existing table,
loader, or scheduler is modified.

---

## 1. Executive summary

- **Three free sources, three jobs, no source is asked for what it's bad at:**
  - **Alpaca Basic** (200 calls/min, SIP 1-min equities back to 2016, 15-min delay) → **equity
    daily bars, Tier-1 universe (~600 symbols)**.
  - **Massive** (ex-Polygon, free: 5 calls/min, 2 years) → **options + futures daily bars** for a
    curated set (underlyings / roots), where its depth is acceptable.
  - **Yahoo (yfinance, no key)** → **rolling 30-day harvest** as the continuity backstop
    (continuous futures ES=F/NQ=F/CL=F/GC=F, SPX/NDX proxy) and a second opinion on equities.
  - **HF Data Library (IEX, 2022+)** is *not* a top-up source (IEX-only volumes); it is the
    **cross-check** used by the validation job.
- **Cadence:** after each US close (16:30 ET M–F) the service fetches the *previous* session for
  the active universe, inserts **strictly forward** of each symbol's stored `max(time)`
  (duplicate-safe even on the unique-index-less anchor table), then runs a **gap audit** that
  reports and backfills any hole. Weekly: the Yahoo rolling harvest. All jobs idempotent,
  resumable, progress-logged, gated by one config flag.
- **Budget check (worst case day):** Alpaca ~600 calls ≈ **3 min**; Massive ~600 calls ≈
  **2 h** (the one long job — runs overnight, inside the free tier); Yahoo ~60 calls. No source
  comes close to its limit; no paid tier needed for this universe.
- **Growth:** Tier-1 equities ≈ **60M rows/yr (~15 GB)**, options ≈ 10–20M rows/yr, futures ≈
  4M rows/yr — trivial against the ~2.5 TB store.

**Decisions needed** are isolated in §9.

---

## 2. Goals & non-goals

**Goals**
1. **Continuous equity 1-min** for a defined universe (default Tier-1: S&P 500 + major ETFs),
   closed-day bars captured the same night, gaps auto-backfilled.
2. **Continuous options 1-min** trade bars for a curated underlying set (default 11 names),
   active contracts, current + prior sessions.
3. **Continuous futures 1-min** for ES/NQ/GC/SI (+ optionally CL/MNQ/MES), front-month/continuous.
4. **Gap detection + backfill** across all three (expected-calendar vs stored bars), with a
   health report endpoint.
5. **Multi-source resilience:** each asset class has a *primary* and a *backstop* source, so a
   single vendor change (these free tiers change often) degrades but never stops the store.

**Non-goals**
- Real-time / sub-15-minute streaming (Alpaca free blocks the last 15 min; that's fine — we are a
  historical store, bars arrive complete after close).
- Live options quotes (NBBO), Greeks, IV, open interest (no free source; separate future plan if
  ever wanted).
- Whole-market options sweeps (thousands of contracts) — beyond every free tier; covered instead
  by the bulk historical seed in the sibling plan.
- Non-US markets.

---

## 3. Current-state analysis

- **Scheduler pattern (authoritative):** `app/main.py` runs one `BackgroundScheduler` per
  pipeline (e.g. `zerodha_scheduler`, `equity_scheduler`), each with `add_job(..., CronTrigger)`,
  each gated by an `ENABLE_*` flag from `app/config/config.py`. **We add `us_scheduler` +
  `ENABLE_US_DATA_SCHEDULER` — no existing job touched.**
- **Adapter pattern:** `app/exchanges/base_exchange.py` + `ExchangeFactory`. yfinance is already a
  dependency (`app/exchanges/yfinance_exchange.py`) — the Yahoo backstop reuses it.
- **Writer pattern:** `app/db/db_writer.py` (upsert, `ON CONFLICT DO NOTHING`, batched,
  retry-with-backoff) — reused as-is for all new tables.
- **Target tables:** `us_equity_ohlcv` (anchor; **no unique index** → forward-only inserts),
  `us_option_ohlcv` + `us_futures_ohlcv` (from the historical plan; **unique PK** → true
  `ON CONFLICT DO NOTHING` dedupe).
- **Timing note:** the anchor dataset's last month is **2026-03**. The top-up jobs therefore
  **backfill 2026-04 → present on first run** (each job fetches from `max(time)+1m`), then
  switch to daily mode. This is exactly the gap-fill path working as designed.

---

## 4. Source & role assignment (who does what)

| Asset class | Primary | Backstop | Cross-check | Why this split |
|---|---|---|---|---|
| **Equities 1-min** | **Alpaca Basic** — SIP, back to 2016, 200 calls/min, 10k points/request, 15-min delay | **Yahoo** 30-day rolling (weekly harvest) | **HF Data Library** (IEX, 2022+) — close-price cross-check | Alpaca is the only free *consolidated* equity API with depth + headroom; Yahoo is keyless insurance; IEX is the documented-truth reference (IEX-only volumes expected to differ) |
| **Options 1-min** | **Massive** (ex-Polygon) — all US option tickers, minute aggregates, 2 yrs, 5 calls/min | **Alpaca options** (bars since 2024-02, 200 calls/min, last 15 min blocked free) | QuantConnect in-platform (OPRA since 2012) | Massive is the only free API with whole-universe option *minute* access (slow, so curated underlyings); Alpaca covers recent bars at speed if Massive is down |
| **Futures 1-min** | **Massive** — CME/CBOT/NYMEX/COMEX, 2 yrs, 5 calls/min | **Yahoo** continuous (ES=F/NQ=F/CL=F/GC=F) 30-day rolling | Databento historical (if credit spent) / NinjaTrader-2006+ if a brokerage account exists | No free whole-market futures API is deep; curated roots + rolling harvest keeps it current |
| **Index 1-min (SPX/NDX)** | **Yahoo** SPX/NDX (if chosen in §9.4) | HistData CFD proxy (SPX500/NSXUSD — *not* CME; flagged `source`) | — | Index proxies are cheap insurance, clearly tagged |

**Deliberately not used for top-up:** Tiingo (50 req/hr — too slow), Twelve Data (8 credits/min
+ non-display licence), Schwab (~10–35 days depth + 7-day reauth pain), IBKR (expired-contract
gaps), Finnhub/Alpha Vantage/FMP/EODHD/Marketstack (free tiers have no historical candles),
Nasdaq Data Link (catalogue now premium). (Rationale in the saved research report.)

---

## 5. Universe & rate-limit budget

### 5.1 Tiers (equity)

| Tier | Universe | Cadence | Est. calls/day (Alpaca, 1 call = 1 symbol-day ≤ 10k bars) |
|---|---|---|---|
| **T1 (default on)** | S&P 500 + ~50 major ETFs (SPY, QQQ, IWM, EEM, GLD, TLT, …) ≈ **600 symbols** | daily after close | **~600** ≈ 3 min at 200/min |
| **T2 (off by default)** | top ~1,500 by 30-day average volume (computed from the store itself, refreshed monthly) | daily, after T1 | ~1,500 ≈ 8 min at 200/min — still fine |
| **T3** | everything else (anchor has ~81k tickers) | **on demand only** via `/us/update/marketdata/{symbol}` | per request |

Alpaca's 200 calls/min makes T1+T2 (~2,100 calls, ~11 min) comfortably inside the free tier —
the equity budget is *not* the constraint anywhere near this universe.

### 5.2 Options (Massive, 5 calls/min = the tight budget)

- **Default underlying set (11):** SPY, QQQ, IWM, AAPL, MSFT, NVDA, TSLA, AMZN, META, GOOGL, AMD.
- Per underlying: active contracts across ≤3 nearest expiries ≈ 40–90 contracts.
- 11 × ~60 = **~660 calls ≈ 2.2 h** — scheduled **overnight** (23:30 ET) so the 5/min cap costs
  nothing in latency. If the set is widened, the job auto-pauses at the cap and resumes next slot
  (progress file), never hammers.

### 5.3 Futures (Massive)

- Roots: ES, NQ, GC, SI (default) + optional CL, MNQ, MES.
- ~7 roots × 1–2 calls/day ≈ **15 calls** — trivial.

### 5.4 Yahoo backstop (keyless)

- Weekly (Sunday 02:00 ET): last 30 days of ES=F/NQ=F/CL=F/GC=F + SPX/NDX + a 50-symbol equity
  sample → ~60–110 calls, unthrottled in practice. Tagged `source='yahoo'` so it's auditable
  which source a row came from (new tables only; see §5.5).

### 5.5 Source tagging

`us_option_ohlcv` / `us_futures_ohlcv` have a `source` column (historical plan §5.2) — top-up
rows are attributable. **`us_equity_ohlcv` has none** (anchor table, fixed schema): equity top-up
rows are indistinguishable from seed rows. Acceptable (one canonical series per symbol is the
point); decision §9.6 if you want the column added post-anchor.

---

## 6. Design

### 6.1 New components (all additive)

| Component | File(s) | Notes |
|---|---|---|
| Alpaca adapter | `app/exchanges/us_alpaca.py` | REST: `GET /v2/stocks/{sym}/bars?adjust=raw&session=all&limit=...`; token auth; 200/min limiter; 429 → backoff+retry (writer already retries; limiter is new) |
| Massive adapter | `app/exchanges/us_massive.py` | REST: `/v2/aggs/ticker/...` (stocks/options/futures); 5/min limiter; 2-year depth clamp (auto-shift window to ≤2y if the ask is older) |
| Rate limiter | `app/ingest/rate_limiter.py` | small token-bucket (calls/min) shared by both adapters; pause-on-429 with `Retry-After` |
| Top-up orchestrator | `app/ingest/us_daily_topup.py` | per asset class: resolve universe → per symbol `max(time)` → fetch `[last+1m, now]` → writer upsert → progress JSON (`us_topup_progress.json`) |
| Gap auditor | `app/ingest/us_gap_audit.py` | expected trading calendar (NYSE sessions) vs stored bars per (symbol, day); missing-day report; auto-backfill of detected holes (same fetch path); weekly deep audit |
| Yahoo harvest | `app/ingest/us_yahoo_harvest.py` | reuses `yfinance_exchange.py`; 30-day rolling windows; writes futures/index rows only (equity rows only if primary sources missing the day) |
| Scheduler wiring | `app/main.py` (new `us_scheduler` block) | jobs below; gated by `ENABLE_US_DATA_SCHEDULER` |
| Config | `app/config/config.py` + `.env.example` | keys, universe sets, flags below |
| API | `app/main.py` routes | on-demand endpoints below |
| CLI | `manage.py` | `ingest us-topup {equity,options,futures}`, `us-audit`, `us-harvest` |

### 6.2 Scheduler jobs (new `us_scheduler`, US/Eastern)

| Job | Trigger | What it does |
|---|---|---|
| `us_equity_daily_topup` | **16:30 ET, M–F** | Previous session, T1 (±T2) via Alpaca; forward-only inserts into `us_equity_ohlcv` |
| `us_options_daily_topup` | **23:30 ET, M–F** (overnight, Massive 5/min) | Active contracts for the 11 underlyings → `us_option_ohlcv` |
| `us_futures_daily_topup` | **17:00 ET, M–F** | Roots → `us_futures_ohlcv` (Massive primary; Yahoo backstop fills any miss) |
| `us_gap_audit` | **17:30 ET, M–F** | Calendar-vs-stored check for the day; backfill holes; emit `/us/status` report |
| `us_yahoo_harvest` | **02:00 ET, Sun** | 30-day rolling backstop for futures/indices + 50-symbol equity sample |
| `us_universe_refresh` | **01:00 ET, 1st Mon of month** | Recompute T2 (top-volume) from the store itself |

All jobs: idempotent (forward-only / unique-PK upsert), progress-file resumable, log to the
existing `app.log` + per-job JSON, never block other pipelines (separate scheduler instance,
same as `zerodha_scheduler`).

### 6.3 Duplicate-safety (the important subtlety)

- `us_option_ohlcv` / `us_futures_ohlcv`: real unique PK + `ON CONFLICT DO NOTHING` → re-runs
  are true no-ops.
- `us_equity_ohlcv`: **no unique index** (house pattern; adding one over 7.7B rows costs
  hundreds of GB) → the equity top-up is **strictly forward-only**: `fetch from
  max(time)+1 minute`, never re-fetch stored ranges. Gap backfill uses explicit
  `[hole_start, hole_end]` windows that the auditor has verified are empty in the store.
- First run backfills `anchor max(time) → present` (≈ 2026-03 → 2026-12) via the same path —
  a few thousand Alpaca calls, ~15 min.

### 6.4 Failure & health model

- Any job failure: exponential backoff (writer-level) → then skip + **record in
  `us_topup_progress.json` with `last_error`**; next scheduled run retries (forward-only means a
  skipped day is re-covered automatically by the next run's `[last+1m, now]` window).
- `GET /us/status/marketdata` returns: last-success timestamp per asset class, rows added (day/
  week), open gaps per tier, per-source error counts. (Feasible alerting hook for later: the
  progress JSON is the webhook's input — decision §9.7.)
- **Vendor-change tripwire:** the audit job compares each day's row counts against the 30-day
  median per symbol; a systematic drop (e.g. a free tier quietly shrinking) shows up as a mass
  gap row and is logged as `SOURCE_SUSPECT` — this is how we notice when "free" changes.

### 6.5 Config additions

```env
ENABLE_US_DATA_SCHEDULER=false
US_ALPACA_API_KEY_ID=
US_ALPACA_API_SECRET=
US_MASSIVE_API_KEY=
US_EQUITY_TIER1_FILE=data/us_tier1_symbols.txt        # ~600 symbols
US_EQUITY_TIER2_ENABLE=false
US_OPTIONS_UNDERLYINGS=SPY,QQQ,IWM,AAPL,MSFT,NVDA,TSLA,AMZN,META,GOOGL,AMD
US_FUTURES_ROOTS=ES,NQ,GC,SI
US_SESSION=rth                                       # rth | all (incl. pre/post)
US_YAHOO_SAMPLE_SIZE=50
```

### 6.6 API additions (mirror existing patterns)

| Method | Path | Purpose |
|---|---|---|
| GET | `/us/data/marketdata/{symbol}?start=&end=` | equity bars from the store (new read path over `us_equity_ohlcv`) |
| POST | `/us/update/marketdata/{symbol}` | on-demand T3 top-up (Alpaca→Massive fallback) |
| POST | `/us/options/fill/{underlying}` | on-demand option contract top-up |
| POST | `/us/futures/fill/{root}` | on-demand futures top-up |
| GET | `/us/gapdata/marketdata/{symbol}` | gap report for one symbol |
| GET | `/us/status/marketdata` | health per asset class (§6.4) |

---

## 7. Phased plan

| Phase | Scope | Acceptance criteria |
|---|---|---|
| **F1. Adapters + limiter** | Alpaca + Massive REST clients, token-bucket limiter, unit-level smoke (1 symbol) | 1 symbol-day fetched via each adapter, written, dedupe-safe on re-run |
| **F2. Equity top-up** | T1 daily job + first-run backfill (2026-04 → present) + gap audit for equities | 12 consecutive trading days auto-captured, zero dupes, audit reports 0 open gaps for T1 |
| **F3. Options + futures top-up** | overnight options job; futures job + Yahoo backstop | 12 days auto-captured for the 11 underlyings / 4 roots; `source` column populated |
| **F4. Yahoo backstop + health** | Sunday harvest, `/us/status/marketdata`, SOURCE_SUSPECT tripwire | One simulated outage (disabled primary) recovered by backstop next run; status endpoint truthful |
| **F5. Soak + report** | 4 weeks running unattended | Weekly report: rows/day, gaps found/fixed, per-source error rate; sign-off |

**Rollback (any phase):**
```
ENABLE_US_DATA_SCHEDULER=false        # stop all jobs
DELETE FROM us_option_ohlcv  WHERE source IN ('alpaca','massive','yahoo');
DELETE FROM us_futures_ohlcv WHERE source IN ('alpaca','massive','yahoo');
-- equity rows (no source tag): forward-only design means top-up rows are always the newest
-- per symbol; if needed, DELETE WHERE time >= '<first top-up day>' per affected symbol list
```

---

## 8. Storage & cost

- **Growth:** T1 equities ≈ 600 × 390 × 252 ≈ **59M rows/yr ≈ 13–20 GB/yr**; options ≈ 660
  contracts × 390 × 252 ≈ **65M rows/yr ≈ 15 GB/yr** (decays as contracts expire); futures ≈
  7 × 2520 × 252 ≈ **4.5M rows/yr ≈ 1 GB/yr**. Compression policy (7 days) keeps the live set
  small.
- **API cost:** **$0** — Alpaca Basic, Massive Basic, Yahoo keyless, HF Data Library free.
- **Accounts needed:** Alpaca (KYC), Massive (email + key). Yahoo needs nothing.

---

## 9. Decisions needed from you

1. **Alpaca account** — sign up / do you already have one (KYC required; key goes in `.env`)?
   (Recommended: yes — it's the equity primary.)
2. **Massive account** — sign up (free, key only)? (Recommended: yes — options + futures primary.)
3. **Equity T1 universe** — approve S&P 500 + ~50 major ETFs (~600 symbols) as the daily set?
   (Enable T2 top-1,500 too? Recommended: start T1-only, enable T2 after F5 soak.)
4. **Options underlyings (daily)** — approve the default 11 (SPY, QQQ, IWM, AAPL, MSFT, NVDA,
   TSLA, AMZN, META, GOOGL, AMD)?
5. **Futures roots** — ES, NQ, GC, SI (default) — add CL / MNQ / MES?
6. **Equity top-up tagging** — accept untagged rows in `us_equity_ohlcv` (recommended), or
   `ADD COLUMN source TEXT` post-anchor for full attribution?
7. **Session bars** — regular trading hours only (recommended; matches the bulk of the anchor),
   or include pre/post-market where sources provide it?
8. **Alerting** — logs + `/us/status` only (recommended for now), or wire the progress JSON to a
   Discord/webhook alert on `SOURCE_SUSPECT`/consecutive failures?

---

## 10. Risks & mitigations

| Risk | Mitigation |
|---|---|
| Free tiers change/retire (happened to Polygon→Massive rename, Stooq, Nasdaq Data Link, IEX Cloud) | Two sources per asset class; SOURCE_SUSPECT tripwire; adapters are thin so a third source is a drop-in |
| Alpaca 15-min delay | Irrelevant — we capture after close; bars are complete by 16:30 ET |
| Massive 5/min makes options sweeps slow | Overnight scheduling + cap-aware pause/resume; curated underlyings keep it ~2 h |
| Yahoo ToS/availability drift (unofficial) | Backstop only; never the sole source for any asset class |
| Duplicate rows on the unique-index-less anchor table | Forward-only insert design + verified-empty gap windows (§6.3) |
| Survivorship in T1 (S&P membership changes) | T1 list is a file — membership changes are a config edit, not a data change; delisted names remain queryable from the anchor |
| Options bars are trade-only (sparse) | Documented; NBBO/Greeks explicitly out of scope (§2) |
| Both free APIs down on the same day | Next run's `[last+1m, now]` window backfills automatically; audit job flags the hole |

---

## 11. File change list (estimated)

| File | Action |
|---|---|
| `app/exchanges/us_alpaca.py`, `app/exchanges/us_massive.py` | **new** REST adapters |
| `app/ingest/rate_limiter.py` | **new** token-bucket limiter (shared) |
| `app/ingest/us_daily_topup.py`, `us_gap_audit.py`, `us_yahoo_harvest.py` | **new** jobs |
| `app/exchanges/exchange_factory.py` | **register** `us_alpaca`, `us_massive` |
| `app/main.py` | **add** `us_scheduler` block + 6 routes (§6.6) — no existing job/route altered |
| `app/config/config.py` + `.env.example` | **add** flags/keys (§6.5) |
| `manage.py` | **add** `ingest us-topup/us-audit/us-harvest` |
| `data/us_tier1_symbols.txt` | **new** T1 universe file |
| `docs/` | **add** this plan |
