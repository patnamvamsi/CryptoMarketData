"""Standalone Yahoo corporate-action fetcher, run by the interpreter that has yfinance.

yfinance needs beautifulsoup4>=4.11.1 while jugaad-data pins 4.9.3, so yfinance lives in its own
virtualenv (YF_PYTHON, /opt/yf/bin/python in the image). This script imports nothing from the
app: it reads one Yahoo ticker per stdin line and writes one JSON line per ticker:

    {"ticker": "AAPL", "actions": [["2020-08-31", "split", 4.0, null], ...]}
    {"ticker": "XXXX", "error": "..."}
"""
import json
import math
import sys


def actions_for(ticker):
    import yfinance as yf
    frame = yf.Ticker(ticker).actions
    out = []
    if frame is None or len(frame) == 0:
        return out
    cols = set(frame.columns)
    for ts, row in frame.iterrows():
        day = ts.date().isoformat()
        if "Stock Splits" in cols:
            r = float(row["Stock Splits"] or 0)
            if r > 0 and math.isfinite(r) and r != 1:
                out.append([day, "split", r, None])
        if "Dividends" in cols:
            a = float(row["Dividends"] or 0)
            if a > 0 and math.isfinite(a):
                out.append([day, "dividend", None, a])
    return out


def main():
    for line in sys.stdin:
        ticker = line.strip()
        if not ticker:
            continue
        try:
            msg = {"ticker": ticker, "actions": actions_for(ticker)}
        except Exception as e:  # report and carry on with the next ticker
            msg = {"ticker": ticker, "error": f"{type(e).__name__}: {e}"[:500]}
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
