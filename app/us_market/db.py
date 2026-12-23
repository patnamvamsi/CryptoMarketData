"""Database access for the US market data tables.

The us_* tables live in the canonical market_data database. This module keeps its own
psycopg2 pool so the US endpoints work regardless of the main pool's target.

Credential resolution order (resolved once per process):
  1. US_DB_HOST / US_DB_PORT / US_DB_NAME / US_DB_USER / US_DB_PASSWORD
  2. The platform .env (~/Dev/Projects/.env, US_PLATFORM_ENV to override) with a complete
     TIMESCALE_* set: the canonical DB when running on the host. Checked before the process
     environment because app.config loads the repo's own .env (often a dev DB) into it.
  3. The service environment: TIMESCALE_HOST, TIMESCALE_PORT, TIMESCALE_USERNAME (or
     TIMESCALE_USER), TIMESCALE_MARKET_DATA_DB (or TIMESCALE_DB), TIMESCALE_PASSWORD
     (what docker-compose passes to the container, where no platform .env exists)

API connections carry a statement timeout (US_DB_STATEMENT_TIMEOUT_MS, default 30000);
bulk connections from ``connect_bulk`` have none.
"""
import contextlib
import os
import re
import threading
from typing import Optional

import psycopg2
import psycopg2.pool

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

CANDIDATE_ENV_FILES = [
    os.getenv("US_PLATFORM_ENV") or os.path.expanduser("~/Dev/Projects/.env"),
]


def _read_env_file(path: str) -> dict:
    env = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("#"):
                    continue
                m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*['\"]?(.*?)['\"]?\s*$", line)
                if m:
                    env[m.group(1)] = m.group(2)
    except OSError:
        pass
    return env


def _from_timescale(env) -> Optional[dict]:
    host = env.get("TIMESCALE_HOST")
    dbname = env.get("TIMESCALE_MARKET_DATA_DB") or env.get("TIMESCALE_DB")
    pw = env.get("TIMESCALE_PASSWORD")
    if not (host and dbname and pw):
        return None
    return {
        "host": host,
        "port": int(env.get("TIMESCALE_PORT") or 5432),
        "dbname": dbname,
        "user": env.get("TIMESCALE_USERNAME") or env.get("TIMESCALE_USER") or "postgres",
        "password": pw,
    }


def resolve_us_db() -> dict:
    """Return {host, port, dbname, user, password} for the US data DB."""
    if os.getenv("US_DB_HOST") and os.getenv("US_DB_NAME") and os.getenv("US_DB_PASSWORD"):
        return {
            "host": os.environ["US_DB_HOST"],
            "port": int(os.getenv("US_DB_PORT", "5432")),
            "dbname": os.environ["US_DB_NAME"],
            "user": os.getenv("US_DB_USER", "postgres"),
            "password": os.environ["US_DB_PASSWORD"],
        }
    for path in CANDIDATE_ENV_FILES:
        found = _from_timescale(_read_env_file(path))
        if found:
            return found
    found = _from_timescale(os.environ)
    if found:
        return found
    raise RuntimeError(
        "No US DB credentials found. Set US_DB_HOST/US_DB_NAME/US_DB_USER/US_DB_PASSWORD, "
        "or TIMESCALE_HOST/TIMESCALE_MARKET_DATA_DB/TIMESCALE_PASSWORD."
    )


_pool = None
_params: Optional[dict] = None
_slots: Optional[threading.BoundedSemaphore] = None
_lock = threading.Lock()


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def params() -> dict:
    """Connection parameters, resolved once per process."""
    global _params
    with _lock:
        if _params is None:
            _params = resolve_us_db()
        return _params


def get_pool():
    """The API pool (thread-safe), created once."""
    global _pool, _slots
    p = params()
    with _lock:
        if _pool is None:
            maxconn = max(1, _int_env("US_DB_MAXCONN", 8))
            timeout = _int_env("US_DB_STATEMENT_TIMEOUT_MS", 30000)
            _pool = psycopg2.pool.ThreadedConnectionPool(
                1, maxconn, connect_timeout=10, options=f"-c statement_timeout={timeout}", **p)
            _slots = threading.BoundedSemaphore(maxconn)
        return _pool


def get_conn(wait_s: float = 30.0):
    """A pooled connection; waits up to ``wait_s`` for a free one instead of failing at once."""
    pool = get_pool()
    if not _slots.acquire(timeout=wait_s):
        raise psycopg2.pool.PoolError("US DB pool busy")
    try:
        return pool.getconn()
    except Exception:
        _slots.release()
        raise


def put_conn(conn):
    if conn is None or _pool is None:
        return
    try:
        if not conn.closed:
            conn.rollback()           # never hand back a connection mid-transaction
        _pool.putconn(conn, close=bool(conn.closed))
    except Exception:
        pass
    finally:
        _slots.release()


@contextlib.contextmanager
def conn_ctx():
    conn = get_conn()
    try:
        yield conn
    finally:
        put_conn(conn)


def connect_bulk():
    """A plain connection without statement timeout, for seed loads and maintenance."""
    return psycopg2.connect(connect_timeout=10, **params())
