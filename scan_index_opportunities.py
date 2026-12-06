"""Find upward movers in three index-tracking ETF universes using IEX snapshots."""

import csv
import json
import os
import re
from statistics import mean
from datetime import date, datetime, timedelta
from pathlib import Path
from math import floor
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from exchange_calendars import get_calendar

from daily_trend import daily_trends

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
        "prior_close": previous["c"], "near_high": price / (today.get("h") or price),
        "iex_shares": shares, "iex_dollar_volume": round(turnover), "bar_at": at.isoformat(),
        "prior_session_volume_pct": round(100 * shares / previous["v"], 1) if previous.get("v") else None,
    }


def early_bars(tickers, start, cutoff):
    headers = {
        "APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],
        "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"],
    }
    bars = {ticker: {} for ticker in tickers}
    for offset in range(0, len(tickers), 40):
        params = {"symbols": ",".join(tickers[offset:offset + 40]), "feed": "iex",
                  "timeframe": "5Min", "start": start.isoformat(), "end": cutoff.isoformat(),
                  "limit": 10000, "adjustment": "raw"}
        while True:
            page = json.loads(download("https://data.alpaca.markets/v2/stocks/bars?" + urlencode(params), headers))
            for ticker, rows in (page.get("bars") or {}).items():
                for row in rows:
                    at = datetime.fromisoformat(row["t"]).astimezone(EASTERN)
                    bars[ticker][at] = row
            token = page.get("next_page_token")
            if not token:
                break
            params["page_token"] = token
    return bars


def breakout_levels(bars, sessions, cutoff, recent):
    """Use completed regular-session candles to estimate stop and resistance."""
    step = timedelta(minutes=5)
    stop = floor(min(bar["l"] for bar in recent[-3:]) * 100) / 100
    price = recent[-1]["c"]
    resistance = []
    for opened, closed in sessions:
        end = min(closed, cutoff - step)
        highs = {at: bar["h"] for at, bar in bars.items() if opened <= at < end}
        for at, high in highs.items():
            before, after = highs.get(at - step), highs.get(at + step)
            if high > price and before is not None and after is not None and high > before and high >= after:
                resistance.append(high)
        if closed < cutoff and highs:
            high = max(highs.values())
            if high > price:
                resistance.append(high)
    target = floor(min(resistance) * 100) / 100 if resistance else None
    return {"stop": stop, "target": target if target and target > price else None}


def breakout_signal(bars, current_open, cutoff, sessions, prior_close):
    interval = timedelta(minutes=5)
    range_times = [cutoff - n * interval for n in range(7, 0, -1)]
    if range_times[0] < current_open or any(at not in bars for at in range_times):
        return None, False
    recent = [bars[at] for at in range_times]
    elapsed = cutoff - current_open
    samples = []
    for past_open, past_close in sessions[:-1]:
        past_cutoff = past_open + elapsed
        times = [past_cutoff - n * interval for n in (3, 2, 1)]
        if past_cutoff <= past_close and all(at in bars for at in times):
            samples.append(sum(bars[at]["v"] for at in times))
    if len(samples) < 5 or not sum(samples):
        return None, False
    baseline = mean(samples)
    shares = sum(bar["v"] for bar in recent[-3:])
    ratio = shares / baseline
    trigger = max(bar["h"] for bar in recent[:-1])
    candle = recent[-1]
    close = candle["c"]
    gain = 100 * (close / prior_close - 1)
    if not -1 <= gain <= 5 or close <= candle["o"] or not trigger * 0.995 <= close <= trigger * 1.008:
        return None, True
    if close > trigger and ratio >= 1.30:
        status = "Buy alert"
    elif close <= trigger and ratio >= 1.10:
        status = "Building toward breakout"
    else:
        return None, True
    levels = breakout_levels(bars, sessions, cutoff, recent) if status == "Buy alert" else None
    return {"status": status, "levels": levels, "price": close, "gain_pct": round(gain, 2),
            "trigger": trigger, "relative_volume": round(ratio, 3), "shares": shares,
            "usual_shares": round(baseline), "observed_at": cutoff.isoformat(),
            "chart_bars": [{key: bar[key] for key in ("t", "o", "h", "l", "c", "v")}
                           for bar in recent]}, True


def scan_breakouts(by_index, pool, sessions, now, filings, previous):
    market_open = sessions[-1][0]
    cutoff = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    if now - cutoff < timedelta(minutes=1):
        cutoff -= timedelta(minutes=5)
    shortlist = {}
    for name, symbols in by_index.items():
        shortlist[name] = sorted(symbols & pool.keys(), key=lambda ticker: (
            -pool[ticker]["iex_dollar_volume"], -pool[ticker]["near_high"], ticker
        ))[:24]
    tickers = sorted({ticker for group in shortlist.values() for ticker in group})
    checked = set()
    signals = {}
    same_session = previous.get("session_date") == now.date().isoformat()
    history = previous.get("early_history", {}) if same_session else {}
    last_cutoff = previous.get("early_checked_through") if same_session else None
    interval = timedelta(minutes=5)
    start = datetime.fromisoformat(last_cutoff) + interval if last_cutoff else cutoff - 2 * interval
    start = max(start, market_open + 7 * interval)
    cutoffs = [start + i * interval for i in range((cutoff - start) // interval + 1)]
    if last_cutoff and not cutoffs:
        print("No new completed five-minute bar slots. Keeping the current breakout cards.")
        return {item["name"]: item["early"] for item in previous["indexes"]}, history, last_cutoff
    if tickers and cutoffs:
        bars = early_bars(tickers, sessions[0][0], cutoff)
        for ticker in tickers:
            for evaluated_at in cutoffs:
                signal, comparable = breakout_signal(
                    bars[ticker], market_open, evaluated_at, sessions, pool[ticker]["prior_close"]
                )
                if comparable:
                    checked.add(ticker)
                if not signal:
                    continue
                first = history.setdefault(ticker, {"first_flagged_at": signal["observed_at"]})
                if signal["status"] == "Buy alert":
                    first.setdefault("first_buy_at", signal["observed_at"])
                existing = signals.get(ticker)
                if existing and existing["status"] == "Buy alert":
                    continue
                signals[ticker] = {**signal, **first, "ticker": ticker, "filing": filings.get(ticker),
                                   "detected_at": now.isoformat(), "caught_up": evaluated_at < cutoff}
    results = {}
    for name, tickers in shortlist.items():
        ranked = sorted((signals[ticker] for ticker in tickers if ticker in signals), key=lambda row: (
            row["status"] != "Buy alert", -row["relative_volume"], row["ticker"]
        ))
        results[name] = {"screened": len(tickers), "compared": len(set(tickers) & checked),
                         "signals": ranked[:8], "email_candidates": ranked, "total_signals": len(ranked)}
        print(f"{name} early breakout checks: {results[name]['compared']}/{len(tickers)} comparable, "
              f"{len(ranked)} signals, {sum(row['status'] == 'Buy alert' for row in ranked)} buy alerts.")
    print(f"Evaluated {len(cutoffs) if tickers else 0} completed five-minute bar slots through {cutoff:%H:%M %Z}.")
    return results, history, cutoff.isoformat() if tickers and cutoffs else last_cutoff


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
    early_pool = {}
    for ticker, snapshot in snapshots(universe):
        result = read_snapshot(ticker, snapshot, market_open, datetime.now(EASTERN), sessions[-2][0].date())
        if result is None:
            continue
        covered.add(ticker)
        if (-1 <= result["gain_pct"] <= 5 and result["iex_dollar_volume"] >= 100000
                and result["near_high"] >= 0.97):
            early_pool[ticker] = result
        if result["gain_pct"] >= 2 and result["iex_dollar_volume"] >= 100000:
            result["filing"] = filings.get(ticker)
            movers[ticker] = result
    if not covered:
        raise RuntimeError("No fresh IEX snapshots were available.")
    output = DATA / "index-opportunities.json"
    previous = json.loads(output.read_text()) if output.exists() else {}
    early, history, checked_through = scan_breakouts(by_index, early_pool, sessions, now, filings, previous)
    indexes = []
    for name, symbols in by_index.items():
        ranked = sorted((movers[ticker] for ticker in symbols & movers.keys()),
                        key=lambda row: (-row["gain_pct"], -row["iex_dollar_volume"], row["ticker"]))
        item = {"name": name, "source": UNIVERSES[name][0], "symbols": len(symbols),
                "covered": len(symbols & covered), "qualified": len(ranked), "movers": ranked[:8], "early": early[name]}
        indexes.append(item)
        print(f"{name}: {item['covered']}/{item['symbols']} fresh IEX snapshots, {item['qualified']} movers.")
    trend_date = sessions[-2][0].date()
    research_rows = [row for index in indexes for row in index["early"]["signals"] + index["movers"]]
    trends = previous.get("daily_trends", {}) if previous.get("trend_date") == trend_date.isoformat() else {}
    missing = sorted({row["ticker"] for row in research_rows} - trends.keys())
    try:
        if missing:
            trends.update(daily_trends(missing, trend_date, download, EASTERN))
            for ticker in missing:
                trends.setdefault(ticker, None)
    except (URLError, TimeoutError, ValueError) as error:
        print(f"Daily trend data unavailable this cycle: {error}")
    for row in research_rows:
        row["daily_trend"] = trends.get(row["ticker"])
    charts = {}
    for index in indexes:
        for row in index["early"].get("email_candidates", index["early"]["signals"]):
            candles = row.pop("chart_bars", None)
            if candles:
                charts[f"{row['ticker']}|{row['status']}|{row['observed_at']}"] = candles
    if os.environ.get("RUNNER_TEMP"):
        (Path(os.environ["RUNNER_TEMP"]) / "index-alert-candles.json").write_text(json.dumps(charts))
    output.write_text(json.dumps({
        "generated_at": now.isoformat(), "unique_symbols": len(universe), "indexes": indexes,
        "session_date": now.date().isoformat(), "early_history": history,
        "early_checked_through": checked_through,
        "trend_date": trend_date.isoformat(), "daily_trends": trends,
    }, indent=2) + "\n")


if __name__ == "__main__":
    main()
