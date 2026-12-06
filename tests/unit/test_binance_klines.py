"""Candle storage and live stream supervision.

Database tests need a disposable TimescaleDB: set TEST_DATABASE_URL. They create
and drop their own tables; never point it at the market database.
"""
import datetime as dt
import os
import threading

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.db.timescaledb import crud
from app.ingest import historical_data_to_db as h
from app.stream import get_streaming_kline as s

MINUTE = 60_000
T0 = 1_700_000_040_000


def candle(i, close=10.0, volume=5.0):
    start = T0 + i * MINUTE
    return [start, "9", "11", "8", str(close), str(volume), start + MINUTE - 1, "50", 7, "2", "20", "0"]


def message(i, closed, close=10.0):
    row = candle(i, close)
    keys = "t o h l c v T q n V Q B".split()
    return {"data": {"e": "kline", "s": "AAAUSDT", "k": dict(zip(keys, row), x=closed)}}


@pytest.fixture
def stream(monkeypatch):
    stored = []
    monkeypatch.setattr(crud, "get_active_symbols", lambda session, active: ["AAAUSDT"])
    monkeypatch.setattr(crud, "insert_kline_rows", lambda sym, k, rows, session: stored.append(rows) or True)
    monkeypatch.setattr(s, "STREAM_MARKET_DATA_KAFKA", False)
    obj = s.StreamKLineData(object(), backfill_session=object(), status=s.StreamStatus())
    obj.stored = stored
    return obj


def test_only_closed_candles_are_stored(stream):
    failed = threading.Event()
    stream.handle_message(message(0, closed=False), failed)
    assert stream.stored == []
    stream.handle_message(message(0, closed=True), failed)
    assert len(stream.stored) == 1 and stream.status.last_stored_at is not None


def test_socket_error_marks_session_failed_without_raising(stream):
    failed = threading.Event()
    stream.handle_message({"e": "error", "m": "Max reconnect retries reached"}, failed)
    assert failed.is_set()
    stream.handle_message({"unexpected": 1}, threading.Event())
    stream.handle_message(message(0, closed=True), failed)  # old socket is ignored
    assert stream.stored == []


def test_forming_candle_is_dropped_from_rest_results():
    rows = [candle(0), candle(1)]
    assert h.closed_candles(rows, now_ms=rows[1][0] + 30_000) == rows[:1]
    assert h.closed_candles(rows, now_ms=rows[1][6] + 1) == rows


def test_failed_backfill_is_retried_with_the_same_start(stream):
    calls = []

    class Downloader:
        def fetch_since(self, symbol, start):
            calls.append(start)
            if len(calls) == 1:
                raise ConnectionError("down")

    stream.downloader_factory = Downloader
    stream.pending_backfill = {"AAAUSDT": 123.0}
    stream.backfill()
    assert stream.pending_backfill == {"AAAUSDT": 123.0} and stream.status.pending_backfill == 1
    stream.backfill()
    assert calls == [123.0, 123.0] and stream.pending_backfill == {}


class FakeManager:
    def __init__(self, deliver):
        self.deliver, self.alive, self._bsm, self.stopped = deliver, False, object(), False

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def start_multiplex_socket(self, callback, streams):
        self.deliver(callback)

    def stop(self):
        self.stopped, self.alive = True, False

    def join(self, timeout=None):
        pass


@pytest.mark.parametrize("deliver", [
    lambda cb: cb({"e": "error", "m": "Max reconnect retries reached"}),
    lambda cb: None,  # silent socket
])
def test_dead_or_silent_socket_is_replaced(stream, monkeypatch, deliver):
    for name, value in (("CHECK_EVERY_S", 0.01), ("SETTLE_S", 0), ("RETRY_MIN_S", 0.01),
                        ("RETRY_MAX_S", 0.01), ("NO_MESSAGE_TIMEOUT_S", 0.05)):
        monkeypatch.setattr(s, name, value)
    stream.remember_backfill_starts = lambda: None
    managers = []

    def factory():
        if len(managers) == 2:
            stream.stop()
        managers.append(FakeManager(deliver))
        return managers[-1]

    stream.manager_factory = factory
    worker = threading.Thread(target=stream.main, daemon=True)
    worker.start()
    worker.join(10)
    assert not worker.is_alive()
    assert len(managers) >= 3 and all(m.stopped for m in managers[:2])
    assert stream.status.restarts >= 2


def test_connection_failure_does_not_hang(stream):
    class Dead(FakeManager):
        def start(self):
            self._bsm, self.alive = None, False

    stream.manager_factory = lambda: Dead(lambda cb: None)
    with pytest.raises(ConnectionError):
        stream.start_socket(threading.Event())


def test_status_reports_a_stalled_stream():
    now = [0.0]
    status = s.StreamStatus(clock=lambda: now[0])
    assert status.snapshot()["status"] == "not_started"
    status.started_at = 0.0
    assert status.snapshot()["status"] == "starting"
    now[0] = s.NO_CANDLE_TIMEOUT_S
    assert status.snapshot()["status"] == "unhealthy"
    status.last_stored_at = now[0]
    assert status.snapshot()["status"] == "healthy"
    status.pending_backfill = 1
    assert status.snapshot()["status"] == "backfilling"
    now[0] += s.NO_CANDLE_TIMEOUT_S
    assert status.snapshot()["status"] == "unhealthy"


@pytest.fixture
def database():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    engine = create_engine(url, future=True)
    names = [("AAAUSDT", "binance"), ("BBBUSDT", "binance"), ("AAAUSDT", "zerodha")]
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb"))
        for symbol, exchange in names:
            query, table = crud.create_kline_binance_table(symbol, "1m", exchange)
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
            conn.execute(text(query))
    factory = sessionmaker(bind=engine, future=True)
    sessions = []

    def open_session():
        sessions.append(factory())
        return sessions[-1]

    yield open_session
    for session in sessions:  # an open read would block the next test's DROP TABLE
        session.close()
    engine.dispose()


def closes(session, table):
    rows = session.execute(text(f"SELECT close FROM {table} ORDER BY open_time")).fetchall()
    session.commit()
    return [float(r[0]) for r in rows]


def test_binance_candle_is_corrected_and_other_exchange_kept(database):
    session = database()
    for exchange in ("binance", "zerodha"):
        assert crud.insert_kline_rows("AAAUSDT", "1m", [candle(0, close=1.0)], session, exchange)
        assert crud.insert_kline_rows("AAAUSDT", "1m", [candle(0, close=2.0), candle(1, close=3.0)], session, exchange)
    assert closes(session, "binance_aaausdt_kline_1m") == [2.0, 3.0]
    assert closes(session, "zerodha_aaausdt_kline_1m") == [1.0, 3.0]


def test_stored_times_and_values(database):
    session = database()
    assert crud.insert_kline_rows("AAAUSDT", "1m", [candle(0), candle(0, close=4.0)], session)
    row = session.execute(text("SELECT open_time, close_time, volume, trades FROM binance_aaausdt_kline_1m")).one()
    assert row.open_time == dt.datetime.fromtimestamp(T0 / 1000, dt.timezone.utc)
    assert row.close_time == dt.datetime.fromtimestamp((T0 + MINUTE - 1) / 1000, dt.timezone.utc)
    assert (float(row.volume), int(row.trades)) == (5.0, 7)


def test_concurrent_writers_never_mix_symbols(database):
    results = []

    def write(symbol, price):
        session = database()
        for batch in range(40):
            rows = [candle(batch * 25 + i, close=price) for i in range(25)]
            results.append(crud.insert_kline_rows(symbol, "1m", rows, session))

    threads = [threading.Thread(target=write, args=a) for a in (("AAAUSDT", 1.0), ("BBBUSDT", 2.0))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(results)
    session = database()
    assert closes(session, "binance_aaausdt_kline_1m") == [1.0] * 1000
    assert closes(session, "binance_bbbusdt_kline_1m") == [2.0] * 1000


def test_failed_insert_is_reported(database):
    assert crud.insert_kline_rows("NOTABLE", "1m", [candle(0)], database()) is False
