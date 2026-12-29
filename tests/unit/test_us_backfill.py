"""Yahoo top-up: futures chunk keys, and the 1m/60m de-duplication in new_rows."""
import datetime as dt

from app.us_market import backfill as b

UTC = dt.timezone.utc


def t(h, m=0, day=1):
    return dt.datetime(2026, 11, day, h, m, tzinfo=UTC)


def row(ts, interval="1m"):
    return (ts, "us_futures", "ES", interval, 1.0, 1.0, 1.0, 1.0, 0, "yahoo")


def test_futures_keys_use_the_yahoo_ticker_and_never_match_an_equity_key():
    fut = b.DATASETS["futures"]
    a, z = dt.date(2026, 12, 1), dt.date(2026, 12, 8)
    assert b.chunk_key(fut.ticker("ES"), a, z) == "yahoo/ES=F/2026-12-01..2026-12-08"
    assert b.chunk_key(b.EQUITY.ticker("ES"), a, z) == "yahoo/ES/2026-12-01..2026-12-08"
    assert b.chunk_key("ES=F", a, z, kind="60m") == "yahoo/ES=F/60m/2026-12-01..2026-12-08"
    assert b.chunk_window("yahoo/ES=F/60m/2026-12-01..2026-12-08") == (a, z)
    assert b.chunk_window("yahoo/SPY/2026-12-01..2026-12-08") == (a, z)


def test_futures_universe_defaults_to_the_four_roots_without_touching_the_db():
    assert b.universe(None, ds=b.DATASETS["futures"]) == ["ES", "NQ", "GC", "SI"]
    assert b.universe(None, symbols="es", ds=b.DATASETS["futures"]) == ["ES"]


def test_minutes_skip_exact_matches_and_any_hour_holding_a_60m_row():
    rows = [row(t(9, 59)), row(t(10, 0)), row(t(10, 30)), row(t(11, 0)), row(t(11, 1))]
    existing = [(t(10, 0), "60m"), (t(11, 1), "1m")]
    kept = [r[0] for r in b.new_rows(rows, existing)]
    assert kept == [t(9, 59), t(11, 0)]


def test_hours_are_written_only_where_no_row_of_any_interval_exists():
    rows = [row(t(h), "60m") for h in (9, 10, 11, 12)]
    existing = [(t(10, 59), "1m"), (t(12, 0), "60m")]
    kept = [r[0] for r in b.new_rows(rows, existing, hourly=True)]
    assert kept == [t(9), t(11)]


def test_nothing_stored_keeps_everything():
    rows = [row(t(9)), row(t(10))]
    assert b.new_rows(rows, []) == rows
    assert b.new_rows(rows, [], hourly=True) == rows


def test_volume_is_read_by_column_name_not_position():
    import pandas as pd
    idx = pd.DatetimeIndex([pd.Timestamp("2026-12-01 15:00", tz="UTC")])
    df = pd.DataFrame({"Open": [10.0], "High": [11.0], "Low": [9.0], "Close": [10.5],
                       "Adj Close": [10.4], "Volume": [1234], "Dividends": [0.0]}, index=idx)
    (r,) = b._rows("ES", df, b.DATASETS["futures"])
    assert r[4:9] == (10.0, 11.0, 9.0, 10.5, 1234)
    assert r[1] == "us_futures" and r[3] == "1m" and r[9] == "yahoo"
