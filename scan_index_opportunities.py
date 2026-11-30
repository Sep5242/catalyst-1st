"""Find upward movers in three index-tracking ETF universes using IEX snapshots."""

import csv
import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from exchange_calendars import get_calendar

DATA = Path(__file__).resolve().parent / "data"
EASTERN = ZoneInfo("America/New_York")
ISHARES = "https://www.ishares.com/us/products/"
UNIVERSES = {
    "S&P 500": ("IVV", "239726/ishares-core-sp-500-etf", 480),
    "Nasdaq-100": ("IQQ", "351653/ishares-nasdaq-100-etf", 90),
    "Russell 2000": ("IWM", "239710/ishares-russell-2000-etf", 1800),
}


def download(url, headers=None):
    with urlopen(Request(url, headers=headers or {"User-Agent": "Catalyst1st/1.0"}), timeout=25) as response:
        return response.read()


def holdings(path, minimum):
    lines = download(ISHARES + path + "/latest-holdings.csv").decode("utf-8-sig").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("Ticker,"))
    symbols = set()
    for row in csv.DictReader(lines[start:]):
        ticker = (row.get("Ticker") or "").strip().replace(" ", ".").replace("/", ".")
        if row.get("Asset Class") == "Equity" and re.fullmatch(r"[A-Z][A-Z0-9.]{0,11}", ticker):
            symbols.add(ticker)
    if len(symbols) < minimum:
        raise ValueError(f"Incomplete equity holdings for {path}: {len(symbols)}")
    return symbols


def snapshots(symbols):
    headers = {
        "APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],
        "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"],
    }
    def fetch_batch(batch):
        params = urlencode({"symbols": ",".join(batch), "feed": "iex"})
        try:
            data = json.loads(download("https://data.alpaca.markets/v2/stocks/snapshots?" + params, headers))
        except HTTPError as error:
            if error.code not in (400, 414):
                raise
            if len(batch) == 1:
                print(f"IEX rejected symbol {batch[0]} (HTTP {error.code}).")
                return
            middle = len(batch) // 2
            yield from fetch_batch(batch[:middle])
            yield from fetch_batch(batch[middle:])
            return
        yield from data.items()

    tickers = sorted(symbols)
    for start in range(0, len(tickers), 50):
        yield from fetch_batch(tickers[start:start + 50])


def recent_filings(today):
    feed = json.loads((DATA / "sec-analysis.json").read_text())
    matched = {}
    for row in sorted(feed["filings"], key=lambda item: item["filed"], reverse=True):
        if row.get("status") != "Analyzed" or not 0 <= (today - date.fromisoformat(row["filed"])).days <= 7:
            continue
        for symbol in row.get("tickers") or [row.get("ticker")]:
            matched.setdefault(symbol, {
                "form": row["form"], "date": row["filed"], "url": row["url"],
                "signals": [signal["phrase"] for signal in row.get("signals", [])][:3],
            })
    return matched


def read_snapshot(ticker, record, market_open, now, previous_date):
    if not record:
        return None
    minute = record.get("minuteBar") or {}
    today = record.get("dailyBar") or {}
    previous = record.get("prevDailyBar") or {}
    if not all(bar.get("t") for bar in (minute, today, previous)):
        return None
    at = datetime.fromisoformat(minute["t"]).astimezone(EASTERN)
    today_date = datetime.fromisoformat(today["t"]).astimezone(EASTERN).date()
    prior_date = datetime.fromisoformat(previous["t"]).astimezone(EASTERN).date()
    if not market_open <= at <= now or now - at > timedelta(minutes=15):
        return None
    if today_date != now.date() or prior_date != previous_date or not previous.get("c"):
        return None
    price = minute["c"]
    shares = today.get("v", 0)
    change = 100 * (price / previous["c"] - 1)
    turnover = shares * (today.get("vw") or price)
    return {
        "ticker": ticker, "price": price, "gain_pct": round(change, 2),
        "iex_shares": shares, "iex_dollar_volume": round(turnover), "bar_at": at.isoformat(),
        "prior_session_volume_pct": round(100 * shares / previous["v"], 1) if previous.get("v") else None,
    }


def main():
    now = datetime.now(EASTERN)
    calendar = get_calendar("XNYS", start=now.date() - timedelta(days=15), end=now.date() + timedelta(days=7))
    sessions = [(row.open.to_pydatetime().astimezone(EASTERN), row.close.to_pydatetime().astimezone(EASTERN))
                for row in calendar.schedule.itertuples() if row.Index.date() <= now.date()]
    market_open, close = sessions[-1]
    if not market_open <= now < close:
        print("Outside regular market hours. Keeping the latest intraday result.")
        return
    by_index = {name: holdings(path, minimum) for name, (_, path, minimum) in UNIVERSES.items()}
    universe = set.union(*by_index.values())
    filings = recent_filings(now.date())
    covered = set()
    movers = {}
    for ticker, snapshot in snapshots(universe):
        result = read_snapshot(ticker, snapshot, market_open, datetime.now(EASTERN), sessions[-2][0].date())
        if result is None:
            continue
        covered.add(ticker)
        if result["gain_pct"] >= 2 and result["iex_dollar_volume"] >= 100000:
            result["filing"] = filings.get(ticker)
            movers[ticker] = result
    if not covered:
        raise RuntimeError("No fresh IEX snapshots were available.")
    indexes = []
    for name, symbols in by_index.items():
        ranked = sorted((movers[ticker] for ticker in symbols & movers.keys()),
                        key=lambda row: (-row["gain_pct"], -row["iex_dollar_volume"], row["ticker"]))
        item = {"name": name, "source": UNIVERSES[name][0], "symbols": len(symbols),
                "covered": len(symbols & covered), "qualified": len(ranked), "movers": ranked[:8]}
        indexes.append(item)
        print(f"{name}: {item['covered']}/{item['symbols']} fresh IEX snapshots, {item['qualified']} movers.")
    (DATA / "index-opportunities.json").write_text(
        json.dumps({"generated_at": now.isoformat(), "unique_symbols": len(universe), "indexes": indexes}, indent=2) + "\n"
    )


if __name__ == "__main__":
    main()
