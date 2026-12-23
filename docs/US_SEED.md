# US market data: clean install and seeding

The US tables (`us_equity_ohlcv`, `us_options_ohlcv`, `us_futures_ohlcv`, `us_futures_tick`,
`crypto_perp_aggtrades`, `us_rates`) are seeded from two Hugging Face datasets at pinned revisions, so a
clean install loads exactly what this service was built and checked on.

| Source | Repo @ revision | What | Size |
|---|---|---|---|
| mito0o852 | `mito0o852/OHLCV-1m` @ `77632844…` | 411 monthly files, US equities 1m, 1992-01 to 2026-03, raw prices | ~88 GB |
| h0d4r1 | `h0d4r1/historical-market-data` @ `b753968d…` | daily rates (`fed_rate`), stocks, indices, options, futures 1m, futures ticks, crypto perp aggTrades | ~72 GB used |

Code: `app/us_market/seed.py` (CLI and background runner), `app/us_market/corporate_actions.py`.

## Clean install

1. Start the stack. On startup the service applies the US schema (tables, hypertables,
   compression; indexes only while the tables are empty).
2. Choose where downloads go: `US_SEED_HOST_DIR` in the platform `.env` (default
   `./seed_data`, mounted at `/seed`). It uses the Hugging Face cache layout, so pointing it at an
   existing `~/.cache/huggingface/hub` reuses files already downloaded. Downloads are one file at
   a time; `US_SEED_PRUNE=true` deletes each file once loaded (peak disk stays at one file).
3. Run the seed, either
   - `docker exec vritti-market-data python -m app.us_market.seed all` (foreground, logs to the
     terminal), or
   - `US_SEED_ON_STARTUP=true` and restart market-data (background thread), or
   - `POST /us/seed/run` (background), then watch `GET /us/seed/status`.

Expect days, not hours: about 45 s per mito month in the small early years, several minutes per
month later on, plus 37,482 h0d4r1 files. Every step can be stopped and re-run.

## Rules the loader enforces

- **Rates.** `us_rates` holds h0d4r1's six daily `fed_rate` series in percent, keyed by file
  name: US3M (3-month T-bill; the engine credits idle futures collateral with it), FEDFUNDS,
  US2Y, US10Y, US30Y, US10Y2Y. 1989-12 to 2026-10.
- **New categories.** A stored file listing that lacks a category added later is listed again
  (adds only), so upgrading the service picks up new files on the next run.
- **Exactly once.** A file's rows, its catalog update and its `us_seed_files` row commit in one
  transaction. A crash never leaves half a file; a re-run skips finished files.
- **Order.** All mito0o852 months, then h0d4r1 rates, futures, indices, stocks, options, ticks,
  aggTrades. h0d4r1 stocks refuse to start until every mito month is loaded.
- **Overlap.** h0d4r1 stock minutes are inserted only where no bar exists for (symbol, minute):
  mito0o852 wins, the rule the original dedup applied.
- **Price basis.** mito0o852 is raw. h0d4r1 stocks are split-adjusted through their last bar
  (2026-10-23) and not dividend-adjusted (checked: NVDA h0d4r1/mito = 1/40 before 2021-07, 1/10
  to 2024-06, then 1; KO and XOM 1.000 every year). Rows are stored as published, tagged with
  `source`. Readers take one source per session and convert h0d4r1-only sessions back with the
  recorded splits (CryptoTAEngine `app/data/us_market.py`, CryptoWebServer
  `home/us_market_data.py`).
- **Indices** are stored with exchange `index` and catalogued as dataset `index`.

## Corporate actions

Splits and dividends come from Yahoo Finance through yfinance, for *active* symbols (catalog
equities with a bar in the 45 days before the newest bar). Yahoo does not know delisted symbols;
for those the TA engine refuses windows whose split-like gaps no recorded action explains.

- First fill: the `all` step runs it; alone, `python -m app.us_market.seed corporate-actions`.
- Refresh: weekly, Saturday 06:00 UTC (`US_CORP_ACTIONS_REFRESH`, default on).
- API: `GET /us/corporate-actions/{symbol}`.
- yfinance runs in its own virtualenv (`/opt/yf`, `requirements-yf.txt`) because it needs newer
  beautifulsoup4 and websockets than jugaad-data pins; `yahoo_fetch.py` is the subprocess it runs.

## Existing database (loaded by the original scripts)

`python -m app.us_market.seed adopt-progress` marks the files recorded in the original loaders'
progress JSONs (`us_seed_loader_progress.json`, `us_deriv_loader_progress*.json`) as loaded, and
moves index series to the `index` dataset in the catalog. Done on market_data on 2026-12-23:
411 + 37,482 files, matching the Hub listings exactly, so `seed all` there loads nothing.

## Indexes

`python -m app.us_market.seed indexes` builds missing `(symbol, time)` indexes one chunk per
transaction. On a loaded `us_options_ohlcv` (~2.3 B rows, uncompressed) this takes hours and
around 100 GB of disk.
