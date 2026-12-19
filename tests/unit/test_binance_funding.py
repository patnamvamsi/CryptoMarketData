"""D-05 funding ingest: paging, resume, idempotent re-ingest (AT-17.D1), available_at = ts (D3)."""
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.ingest import binance_funding as f

H8 = 8 * 3600 * 1000
T0 = 1568102400000          # 2019-09-10 08:00 UTC


class FakeBinance:
    def __init__(self, n, symbol="BTCUSDT"):
        self.rows = [{"symbol": symbol, "fundingTime": T0 + k * H8 + (2 if k % 7 == 0 else 0),
                      "fundingRate": f"{0.0001 + k * 1e-7:.8f}"} for k in range(n)]
        self.calls = []

    def __call__(self, url, params, timeout):
        self.calls.append(dict(params))
        start = params["startTime"]
        page = [r for r in self.rows if r["fundingTime"] >= start][:params["limit"]]
        return type("R", (), {"json": lambda self_: page, "raise_for_status": lambda self_: None})()


def session():
    return sessionmaker(bind=create_engine("sqlite://"))()


def rows(s):
    return s.execute(text("SELECT series_id, ts, close, available_at, source FROM external_series_daily "
                          "ORDER BY ts")).fetchall()


def test_backfill_pages_and_stores_every_event():
    s, api = session(), FakeBinance(2500)
    out = f.update_symbol(s, "btcusdt", http=api, sleep=lambda _: None)
    assert out["fetched"] == 2500 and out["inserted"] == 2500
    assert [c["startTime"] for c in api.calls][0] == f.EARLIEST_MS and len(api.calls) == 3
    stored = rows(s)
    assert len(stored) == 2500 and stored[0][0] == "binance:funding_8h:BTCUSDT"
    assert all(r[1] == r[3] for r in stored)                       # D3: available_at = ts
    assert stored[0][2] == 0.0001 and stored[0][4] == f.SOURCE


def test_reingest_changes_nothing_and_resume_fetches_only_new():
    s, api = session(), FakeBinance(1200)
    f.update_symbol(s, "BTCUSDT", http=api, sleep=lambda _: None)
    again = f.update_symbol(s, "BTCUSDT", http=api, sleep=lambda _: None)
    assert again["inserted"] == 0 and len(rows(s)) == 1200          # D1
    api.rows += FakeBinance(1210).rows[1200:]
    more = f.update_symbol(s, "BTCUSDT", http=api, sleep=lambda _: None)
    assert more["inserted"] == 10 and len(rows(s)) == 1210
    first = rows(s)[0][1]
    s.execute(f.INSERT, {"series_id": f.series_id("BTCUSDT"), "ts": first, "close": 9.9,
                         "available_at": first, "source": "x"})
    assert len(rows(s)) == 1210 and rows(s)[0][2] == 0.0001         # first release kept


def test_one_failing_symbol_does_not_stop_the_rest():
    s = session()
    good = FakeBinance(5, "ETHUSDT")

    def http(url, params, timeout):
        if params["symbol"] == "NOPERP":
            raise RuntimeError("400 invalid symbol")
        return good(url, params, timeout)
    out = f.update_all(s, ["NOPERP", "ETHUSDT"], http=http, sleep=lambda _: None)
    assert "error" in out[0] and out[1]["inserted"] == 5
