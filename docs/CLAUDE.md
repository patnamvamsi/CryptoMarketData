# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

CryptoMarketData is a microservice for the Vritti platform that captures and stores historical and streaming market data from multiple exchanges. **Now supports both Binance (cryptocurrency) and Zerodha/NSE (Indian stock market)** with a unified multi-exchange architecture.

## Architecture

### Core Components
- **FastAPI Application** (`app/main.py`): REST API server with background schedulers for data ingestion
- **Exchange Adapters** (`app/exchanges/`): **NEW!** Unified interface for multiple exchanges
  - `BaseExchange`: Abstract base class defining the exchange interface
  - `BinanceAdapter`: Binance cryptocurrency exchange implementation
  - `ZerodhaAdapter`: Zerodha/NSE stock exchange implementation
  - `ExchangeFactory`: Factory pattern for creating exchange instances
- **Data Models** (`app/models/`): **NEW!** Pydantic models for type-safe data structures
  - `Symbol`: Unified symbol/instrument representation
  - `Kline`: Standardized OHLCV candlestick data
  - `DataGap`, `StreamingStatus`, `ExchangeInfo`: Supporting models
- **Data Ingestion** (`app/ingest/`): Historical data downloaders and symbol management
- **Streaming** (`app/stream/`): WebSocket connections for real-time market data
- **Database Layer** (`app/db/`):
  - TimescaleDB integration (`app/db/timescaledb/`) for time-series data storage
  - **Unified symbols table** supporting multiple exchanges
  - Exchange-specific temporary tables (temp_kline_binance, temp_kline_zerodha)
  - KDB+ support (work in progress) (`app/db/kdb/`)
- **Kafka Integration** (`app/kafka/`): Message streaming for live data distribution
- **Configuration** (`app/config/`): API keys and database connection settings

### Data Flow
1. Historical data is fetched via REST APIs and stored in TimescaleDB
2. Streaming data is received via WebSocket and optionally published to Kafka
3. Background schedulers handle periodic data updates and gap filling
4. Symbol management controls which trading pairs are actively monitored
5. **Redis Cache Layer** (Cache-Aside pattern):
   - Transparent caching via `@cache_result` decorator
   - Automatic cache warming on startup for active symbols
   - Query results cached with configurable TTL
   - Hit rates typically >90% for repeated queries

### Startup Sequence

On application startup (`app.main:app_startup`), the following happens automatically:

1. **Redis Initialization**: Connect to Redis and verify health check
2. **Zerodha Symbol Check**: If Zerodha enabled, initialize default NSE symbols if none exist
3. **Background Schedulers**: Start jobs for:
   - Binance streaming (`stream_kline_data`)
   - Binance gap filling (`fetch_historical_gap_data`)
   - Zerodha streaming (`stream_zerodha_kline_data`) - if `ENABLE_ZERODHA_STREAMING=True`
   - Zerodha gap filling (`fetch_zerodha_gap_data`) - if `ENABLE_ZERODHA_GAP_FILL=True`
4. **Cache Warming**: Pre-load active symbols for both exchanges into Redis cache

**Zerodha Authentication**: Two methods available:

1. **Automated (Recommended)**: Configure credentials in `.env`:
   - `ZERODHA_USERNAME` - Your Zerodha user ID
   - `ZERODHA_PASSWORD` - Your Zerodha password
   - `ZERODHA_TOTP_KEY` - TOTP secret key from Zerodha
   - Authentication happens automatically on startup

2. **Manual (Fallback)**: If automated auth fails or credentials not provided:
   - Run `python scripts/zerodha_auth.py` to generate token manually
   - Token saved to `app/zerodha_access_token.txt` (valid 24 hours)

**Note**: If Zerodha authentication fails, Zerodha services are disabled but Binance continues normally.

## Development Setup

### Prerequisites
1. TimescaleDB installed and running
2. Python dependencies: `pip install -r requirements.txt`

### Initial Setup
1. Create a `.env` file in the project root directory:
   - Copy `.env.example` to `.env`
   - Configure all required environment variables:
     - **Binance** API keys (`API_KEY`, `API_SECRET`)
     - **Zerodha** API keys (`ZERODHA_API_KEY`, `ZERODHA_SECRET_KEY`)
     - TimescaleDB connection details (`TIMESCALE_*` variables)
     - Kafka settings if streaming is enabled
     - Data directory path (`DATA_ROOT_DIR`)
   - **IMPORTANT**: Never commit `.env` to version control (already in `.gitignore`)
2. Initialize database: `python app/db/timescaledb/sql_scripts/setup_db.sql` in your TimescaleDB
3. Run initialization script: `python app/initialise_db.py`
4. **For Zerodha**: Choose authentication method:

   **Option A - Automated (Recommended)**:
   - Add to `.env` file:
     ```bash
     ZERODHA_USERNAME=your_user_id
     ZERODHA_PASSWORD=your_password
     ZERODHA_TOTP_KEY=your_totp_secret
     ENABLE_ZERODHA_AUTO_AUTH=True
     ```
   - App will authenticate automatically on startup

   **Option B - Manual**:
   ```bash
   python scripts/zerodha_auth.py
   ```
   - Token valid for 24 hours, regenerate daily

### Running the Application

**Development Server:**
```bash
cd app/
python -m uvicorn main:app --reload --port 8002
```

**Docker:**
```bash
# Build image
sudo docker build -t cryptomarketdataimage:0.1 .

# Run container
sudo docker run -p 8002:8002 --name marketdata cryptomarketdataimage:0.1
```

### Key API Endpoints

**General:**
- `GET /`: Health check
- `GET /docs`: Interactive Swagger API documentation
- `GET /cache/stats`: Redis cache performance metrics

**Binance Endpoints:**
- `GET /historicaldata`: Fetch all historical data
- `GET /historicalgapdata`: Fill gaps in historical data
- `GET /update/symbols`: Refresh available trading symbols
- `POST /activatesymbol/{symbol}/{priority}/{state}`: Enable/disable symbol tracking
- `GET /update/marketdata/{symbol}`: Update recent data for specific symbol

**Zerodha/NSE Endpoints:**
- `GET /zerodha/update/symbols?exchange_segment=NSE`: Refresh Zerodha symbols
- `POST /zerodha/activatesymbol/{symbol}/{priority}/{state}`: Enable/disable Zerodha symbol
- `GET /zerodha/update/marketdata/{symbol}?exchange_segment=NSE&interval=1m`: Update symbol data
- `GET /zerodha/active-symbols`: Get list of active Zerodha symbols
- `POST /zerodha/initialize-defaults`: Initialize default NSE symbols

**Cache Management:**
- `DELETE /cache/clear`: Clear all cache
- `DELETE /cache/clear/{pattern}`: Clear cache by pattern

## Multi-Exchange Architecture

### Using Exchange Adapters

The application uses a **unified exchange adapter pattern** that provides consistent access to different exchanges:

```python
from app.exchanges import get_exchange
from datetime import datetime, timedelta

# Get Binance adapter (cryptocurrency)
binance = get_exchange('binance')
symbols = binance.get_symbols()
klines = binance.get_historical_data(
    symbol='BTCUSDT',
    interval='1m',
    start_time=datetime.now() - timedelta(hours=1),
    end_time=datetime.now()
)

# Get Zerodha adapter (NSE stocks)
zerodha = get_exchange('zerodha')  # Loads access token from file
nse_symbols = zerodha.get_symbols(exchange='NSE')
reliance_data = zerodha.get_historical_data(
    symbol='RELIANCE',
    interval='5m',
    start_time=datetime.now() - timedelta(days=1),
    end_time=datetime.now(),
    exchange='NSE'
)
```

### Key Differences: Binance vs Zerodha

| Feature | Binance | Zerodha |
|---------|---------|---------|
| **Authentication** | API Key + Secret (persistent) | Access token (24-hour validity) |
| **Instrument ID** | String symbol (e.g., 'BTCUSDT') | Numeric token + symbol (e.g., 408065) |
| **Market Segments** | Spot crypto | NSE, NFO, BSE |
| **Streaming** | ThreadedWebsocketManager | KiteTicker |
| **Intervals** | 1m, 3m, 5m, 15m, 30m, 1h, 2h, 4h, 6h, 8h, 12h, 1d, 3d, 1w, 1M | 1m, 3m, 5m, 10m, 15m, 30m, 1h, 1d |

## Symbol Management and Priority System

The application tracks which symbols to monitor using a priority-based system:

### Symbol States
- **Active** (`active=True`): Symbol is being actively monitored and streamed
- **Inactive** (`active=False`): Symbol metadata stored but not actively tracked
- **Priority** (1-10): Controls data collection frequency (higher = more important)

### Managing Symbols

**Binance:**
```python
# Refresh symbols from Binance API
sym.refresh_binance_symbols(session)

# Activate a symbol for tracking
sym.set_symbol_priority('BTCUSDT', priority=10, session, active=True)

# Deactivate a symbol
sym.set_symbol_priority('BTCUSDT', priority=0, session, active=False)
```

**Zerodha:**
```python
# Refresh symbols from Zerodha API
zerodha_sym.refresh_zerodha_symbols(session, exchange_segment='NSE')

# Initialize default NSE symbols (RELIANCE, TCS, HDFCBANK, etc.)
zerodha_sym.initialize_default_nse_symbols(session)

# Activate a symbol
zerodha_sym.set_symbol_priority('RELIANCE', priority=5, session, active=True, exchange='zerodha')
```

### Default NSE Symbols

On startup, if no Zerodha symbols are active, the system automatically initializes these NSE stocks:
- RELIANCE, TCS, HDFCBANK, INFY, ICICIBANK, HINDUNILVR, SBIN, BHARTIARTL, ITC, KOTAKBANK, LT, AXISBANK, ASIANPAINT, MARUTI, WIPRO

(Configured in `app/config/config.py::DEFAULT_NSE_SYMBOLS`)

## Database Schema

### Key Tables
- `symbols`: **NEW!** Unified table for all exchanges with JSONB metadata
  - Columns: `exchange`, `symbol`, `base_asset`, `quote_asset`, `priority`, `active`, `status`, `metadata`
  - Supports both Binance and Zerodha symbols in one table
- `binance_symbols`: Legacy Binance-specific metadata (backward compatibility)
- `temp_kline_binance`, `temp_kline_zerodha`: Temporary tables for data processing
- `market_data_source`: Supported exchange sources (binance, zerodha)

### Time-Series Data
Market data is stored as time-series in TimescaleDB with automatic partitioning and compression.

**Table Naming Convention**: `{exchange}_{symbol}_kline_{interval}`
- Example: `binance_btcusdt_kline_1m`
- Example: `zerodha_reliance_kline_5m`

### Multi-Exchange CRUD Functions

All database functions now support an `exchange` parameter:

```python
from app.db.timescaledb import crud

# Get table name for any exchange
table = crud.get_table_name('BTCUSDT', '1m', 'binance')     # binance_btcusdt_kline_1m
table = crud.get_table_name('RELIANCE', '5m', 'zerodha')    # zerodha_reliance_kline_5m

# Insert klines
crud.insert_kline_rows('BTCUSDT', '1m', kline_data, session, exchange='binance')
crud.insert_kline_rows('RELIANCE', '5m', kline_data, session, exchange='zerodha')

# Unified symbols table
crud.upsert_symbol({'exchange': 'zerodha', 'symbol': 'RELIANCE', ...}, session)
crud.update_symbol_status('zerodha', 'RELIANCE', priority=5, active=True, session)
active_symbols = crud.get_active_symbols_unified(session, exchange='zerodha')
```

## Redis Caching Architecture

The application uses **Redis** for high-performance caching with the Cache-Aside pattern implemented via decorators.

### Using the Cache Decorator

To add caching to any function:

```python
from app.cache.decorators import cache_result
from app.config import config

@cache_result(
    key_pattern="cryptomarket:symbols:{exchange}:{active}",
    ttl=300,  # 5 minutes
    enabled_check=lambda: config.ENABLE_REDIS_CACHE
)
def get_active_symbols_unified(session, exchange: str, active: bool = True):
    # Database query here
    return results
```

**Key Features:**
- Automatically generates cache keys from function parameters
- SQLAlchemy Session objects are excluded from cache keys
- TTL (time-to-live) controls cache expiration
- Graceful fallback if Redis is unavailable
- Cache hits/misses logged for monitoring

### Cache Key Conventions

- **Namespace**: All keys prefixed with `cryptomarket:`
- **Pattern**: `cryptomarket:{resource}:{identifier}:{filter}`
- **Examples**:
  - `cryptomarket:active_symbols:binance:true`
  - `cryptomarket:klines:BTCUSDT:1m:2024-01-01`
  - `cryptomarket:symbols:zerodha:NSE`

### Cache Management

The cache is automatically managed but can be controlled via API:

```bash
# View cache statistics
curl http://localhost:8002/cache/stats

# Clear all cache
curl -X DELETE http://localhost:8002/cache/clear

# Clear by pattern
curl -X DELETE http://localhost:8002/cache/clear/active_symbols:*
```

## Configuration Notes
- **Environment Variables**: All sensitive credentials and configuration are now loaded from a `.env` file
  - Copy `.env.example` to `.env` and fill in your actual values
  - The application uses `python-dotenv` to load environment variables
  - Never commit `.env` to version control
- **Redis Configuration**:
  - `ENABLE_REDIS_CACHE`: Toggle caching on/off (default: True)
  - `REDIS_HOST`, `REDIS_PORT`, `REDIS_DB`: Connection settings
  - Redis runs in Docker via `start.sh` script
- `DATA_ROOT_DIR`: Path for historical data file storage
- Kafka topics are pre-configured for market data, logs, news, orders, and trades
- Symbol priority system controls data collection frequency
- Background schedulers automatically start streaming and gap-filling processes

## Testing

Tests are organized by category in the `tests/` directory:

**Cache Tests:**
```bash
# Simple Redis connection test (no app dependencies)
python tests/cache/test_redis_simple.py

# Full cache integration test
python tests/integration/test_cache_integration.py
```

**Running with pytest:**
```bash
python -m pytest tests/
```

Test results and performance metrics are documented in `docs/SYSTEM_TEST_RESULTS.md` and `docs/REDIS_CACHE_TEST_RESULTS.md`.

## Working Directory and Python Path

**IMPORTANT**: All commands must be run from the project root directory (`/home/vamsi/Dev/Projects/CryptoMarketData`), not from the `app/` subdirectory.

The application uses relative imports (e.g., `from app.config import config`) which require:
1. Running from the project root
2. Using the module syntax: `python -m uvicorn app.main:app`

**Correct**:
```bash
cd /home/vamsi/Dev/Projects/CryptoMarketData
python -m uvicorn app.main:app --reload --port 8002
```

**Incorrect** (will fail with import errors):
```bash
cd /home/vamsi/Dev/Projects/CryptoMarketData/app
python -m uvicorn main:app --reload --port 8002  # ❌ Wrong!
```

## Common Commands

**Start Services:**
```bash
# One-command startup (recommended)
./start.sh

# Or manually (from project root)
python -m uvicorn app.main:app --reload --port 8002
```

**Stop Services:**
```bash
./stop.sh

# Or manually
pkill -f "uvicorn app.main:app"
```

**Database Operations:**
```bash
# Initialize database (first time setup)
python app/initialise_db.py

# Connect to TimescaleDB
psql -h $TIMESCALE_HOST -U postgres -d market_data_dev1

# Run SQL setup scripts
psql -h $TIMESCALE_HOST -U postgres -d market_data_dev1 -f app/db/timescaledb/sql_scripts/setup_db.sql
```

**Zerodha Authentication:**
```bash
# Generate fresh access token (valid 24 hours)
python scripts/zerodha_auth.py
```

**Docker Commands:**
```bash
# Build Docker image
docker build -t cryptomarketdata:latest .

# Run container
docker run -p 8002:8002 --name marketdata cryptomarketdata:latest

# Check Redis status
docker ps | grep cryptomarket-redis
docker logs -f cryptomarket-redis
```

**Logs:**
```bash
# Application logs
tail -f logs/app.log

# FastAPI startup logs (when using start.sh)
tail -f logs/app.log
```

## Troubleshooting

### Import Errors (`ModuleNotFoundError: No module named 'app'`)
**Cause**: Running from wrong directory or incorrect Python path.
**Solution**: Always run from project root using `python -m uvicorn app.main:app`

### Zerodha Streaming/Gap Fill Failing
**Cause**: Access token expired (24-hour validity).
**Solution**:
```bash
python scripts/zerodha_auth.py
# Follow prompts to generate new token
```

### Redis Connection Errors
**Cause**: Redis container not running or wrong host.
**Solution**:
```bash
# Check if Redis is running
docker ps | grep cryptomarket-redis

# Start Redis if stopped
docker start cryptomarket-redis

# Or use start.sh which handles Redis automatically
./start.sh
```

### Database Connection Errors
**Cause**: TimescaleDB not accessible or wrong credentials.
**Solution**:
```bash
# Test connection
psql -h $TIMESCALE_HOST -U postgres -d market_data_dev1 -c "SELECT 1"

# Check .env file has correct credentials
grep TIMESCALE .env
```

### Port 8002 Already in Use
**Cause**: Previous uvicorn process still running.
**Solution**:
```bash
# Kill existing process
pkill -f "uvicorn app.main:app"

# Or use stop.sh
./stop.sh

# Then restart
./start.sh
```

### Cache Not Working (Low Hit Rates)
**Cause**: Redis disabled or not connected.
**Solution**:
```bash
# Check cache status
curl http://localhost:8002/cache/stats

# Verify ENABLE_REDIS_CACHE=true in .env
grep ENABLE_REDIS_CACHE .env

# Restart application to reconnect
./stop.sh && ./start.sh
```

## Important Notes for Development

1. **Session Management**: Always use `session_pool()` to get database sessions and close them properly:
   ```python
   session = session_pool()
   try:
       # Do database work
       pass
   finally:
       session.close()
   ```

2. **Exchange Parameter**: All multi-exchange functions now require explicit `exchange` parameter:
   ```python
   # Correct
   crud.get_active_symbols_unified(session, exchange='binance')

   # Will fail
   crud.get_active_symbols_unified(session)  # Missing exchange!
   ```

3. **Table Naming**: Time-series table names follow pattern `{exchange}_{symbol}_kline_{interval}`:
   - Binance: `binance_btcusdt_kline_1m`
   - Zerodha: `zerodha_reliance_kline_5m`

4. **Environment Variables**: The `.env` file is loaded automatically by `python-dotenv`. Never hardcode credentials.

5. **Logging**: Use the centralized logger from `app.logger`:
   ```python
   from app.logger import setup_logging
   logger = setup_logging()
   logger.info("Message here")
   ```