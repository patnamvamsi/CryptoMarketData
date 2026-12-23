"""Dedicated DB access for the US market data tables.

The us_* tables (us_equity_ohlcv, us_options_ohlcv, us_futures_ohlcv,
us_futures_tick) live in the canonical market_data DB (192.168.0.201),
which may differ from the DB the rest of the service uses. This module
keeps its own psycopg2 pool so the US endpoints work regardless of the
main pool's target.

Credential resolution order:
  1. Explicit env: US_DB_HOST / US_DB_PORT / US_DB_NAME / US_DB_USER / US_DB_PASSWORD
  2. First candidate .env that has a complete TIMESCALE_* set:
       ~/Dev/Projects/.env        (canonical DB creds)
       <repo>/.env                (service .env)
"""
import os
import re
import threading
from typing import Optional

import psycopg2
import psycopg2.pool

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

CANDIDATE_ENV_FILES = [
    os.path.expanduser("~/Dev/Projects/.env"),
    os.path.join(REPO_ROOT, ".env"),
]


def _read_env_file(path: str) -> dict:
    env = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*'?(.*?)'?\s*$", line)
                if m and not line.startswith("#"):
                    env[m.group(1)] = m.group(2)
    except OSError:
        pass
    return env


def resolve_us_db() -> dict:
    """Return {host, port, dbname, user, password} for the US data DB."""
    host = os.getenv("US_DB_HOST")
    dbname = os.getenv("US_DB_NAME")
    pw = os.getenv("US_DB_PASSWORD")
    if host and dbname and pw:
        return {
            "host": host,
            "port": int(os.getenv("US_DB_PORT", "5432")),
            "dbname": dbname,
            "user": os.getenv("US_DB_USER", "postgres"),
            "password": pw,
        }
    for path in CANDIDATE_ENV_FILES:
        env = _read_env_file(path)
        ehost = env.get("TIMESCALE_HOST")
        edb = env.get("TIMESCALE_MARKET_DATA_DB") or env.get("TIMESCALE_DB")
        epw = env.get("TIMESCALE_PASSWORD")
        if ehost and edb and epw:
            return {
                "host": ehost,
                "port": int(env.get("TIMESCALE_PORT", "5432")),
                "dbname": edb,
                "user": env.get("TIMESCALE_USER", "postgres"),
                "password": epw,
            }
    raise RuntimeError(
        "No US DB credentials found. Set US_DB_HOST/US_DB_NAME/US_DB_USER/US_DB_PASSWORD "
        "or provide a valid .env with TIMESCALE_HOST/TIMESCALE_MARKET_DATA_DB/TIMESCALE_PASSWORD."
    )


_pool = None
_pool_params: Optional[dict] = None
_lock = threading.Lock()


def _pool_max() -> int:
    try:
        return int(os.getenv("US_DB_MAXCONN", "8"))
    except ValueError:
        return 8


def get_pool():
    """Lazily create (once) the connection pool for the US DB."""
    global _pool, _pool_params
    with _lock:
        params = resolve_us_db()
        if _pool is None or _pool_params != params:
            if _pool is not None:
                try:
                    _pool.close()
                except Exception:
                    pass
            _pool = psycopg2.pool.SimpleConnectionPool(
                1, _pool_max(), connect_timeout=10, **params
            )
            _pool_params = params
        return _pool


def get_conn():
    return get_pool().getconn()


def put_conn(conn):
    try:
        get_pool().putconn(conn)
    except Exception:
        pass
