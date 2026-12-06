"""Daily trend context for index research and historical replays."""

import json
import os
from datetime import datetime, timedelta
from statistics import mean
from urllib.parse import urlencode

PERIODS = (20, 50, 200)
PAIRS = ((20, 50), (20, 200), (50, 200))


def trend_summary(closes, as_of):
    """Evaluate each pair using completed sessions only, newest session last."""
    current = {n: mean(closes[-n:]) for n in PERIODS if len(closes) >= n}
    previous = {n: mean(closes[-n-1:-1]) for n in PERIODS if len(closes) > n}
    pairs = {}
    for fast, slow in PAIRS:
        if slow not in current:
            continue
        gap = current[fast] - current[slow]
        crossover = None
        if slow in previous:
            old_gap = previous[fast] - previous[slow]
            if old_gap <= 0 < gap:
                crossover = "bullish"
            elif old_gap >= 0 > gap:
                crossover = "bearish"
        pairs[f"{fast}/{slow}"] = {
            "position": "above" if gap > 0 else "below" if gap < 0 else "equal",
            "crossover": crossover,
        }
    return {"as_of": as_of.isoformat(), "feed": "SIP",
            "sma": {str(n): round(value, 4) for n, value in current.items()}, "pairs": pairs}


def daily_trends(tickers, as_of, download, eastern):
    """Fetch split-adjusted historical SIP closes through the prior session."""
    if not tickers:
        return {}
    headers = {
        "APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],
        "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"],
    }
    rows = {ticker: {} for ticker in tickers}
    for offset in range(0, len(tickers), 40):
        params = {
            "symbols": ",".join(tickers[offset:offset + 40]), "feed": "sip",
            "timeframe": "1Day", "adjustment": "split", "limit": 10000,
            "start": (as_of - timedelta(days=365)).isoformat(), "end": (as_of + timedelta(days=1)).isoformat(),
        }
        while True:
            page = json.loads(download("https://data.alpaca.markets/v2/stocks/bars?" + urlencode(params), headers))
            for ticker, bars in (page.get("bars") or {}).items():
                for bar in bars:
                    day = datetime.fromisoformat(bar["t"]).astimezone(eastern).date()
                    if day <= as_of and bar.get("c", 0) > 0:
                        rows[ticker][day] = bar["c"]
            token = page.get("next_page_token")
            if not token:
                break
            params["page_token"] = token
    return {
        ticker: trend_summary([prices[day] for day in sorted(prices)], as_of)
        for ticker, prices in rows.items() if as_of in prices
    }
