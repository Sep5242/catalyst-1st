"""Pair recent SEC filing signals with regular-session Alpaca IEX volume."""

import json
import os
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import mean
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from exchange_calendars import get_calendar

EASTERN = ZoneInfo("America/New_York")
FIVE_MINUTES = timedelta(minutes=5)
DATA = Path(__file__).resolve().parent / "data"


def filing_candidates(feed, today):
    filings = sorted(
        feed["filings"], key=lambda row: (row["filed"], row.get("score", 0)), reverse=True
    )
    candidates = {}
    for filing in filings:
        age = (today - date.fromisoformat(filing["filed"])).days
        if not 0 <= age <= 7 or filing.get("status") != "Analyzed" or filing.get("score", 0) <= 0:
            continue
        for ticker in filing.get("tickers") or [filing.get("ticker")]:
            if not ticker or not re.fullmatch(r"[A-Z][A-Z0-9.]{0,9}", ticker) or ticker in candidates:
                continue
            candidates[ticker] = {
                "ticker": ticker,
                "company": filing.get("company"),
                "form": filing["form"],
                "filed": filing["filed"],
                "url": filing["url"],
                "score": filing["score"],
                "signals": [signal["phrase"] for signal in filing.get("signals", [])],
            }
            if len(candidates) == 8:
                return candidates
    return candidates


def iex_bars(tickers, start, end):
    headers = {name.replace("_", "-"): os.environ[name] for name in (
        "APCA_API_KEY_ID", "APCA_API_SECRET_KEY"
    )}
    params = {
        "symbols": ",".join(tickers), "feed": "iex", "timeframe": "5Min",
        "start": start.isoformat(), "end": end.isoformat(), "limit": 10000,
        "adjustment": "raw",
    }
    bars = defaultdict(dict)
    while True:
        url = "https://data.alpaca.markets/v2/stocks/bars?" + urlencode(params)
        with urlopen(Request(url, headers=headers), timeout=25) as response:
            page = json.load(response)
        for ticker, rows in (page.get("bars") or {}).items():
            for row in rows:
                at = datetime.fromisoformat(row["t"]).astimezone(EASTERN)
                bars[ticker][at] = row
        token = page.get("next_page_token")
        if not token:
            return bars
        params["page_token"] = token


def compare_volume(candidate, bars, sessions, today, market_open, cutoff):
    elapsed = cutoff - market_open
    slots = range(elapsed // FIVE_MINUTES)
    times = [market_open + n * FIVE_MINUTES for n in slots]
    if any(at not in bars for at in times):
        candidate["status"] = "Incomplete current IEX volume"
        return
    candidate["price"] = bars[times[-1]]["c"]
    candidate["shares"] = sum(bars[at]["v"] for at in times)
    baseline = []
    for past_open, past_close in reversed(sessions):
        if past_open.date() >= today or past_open + elapsed > past_close:
            continue
        past_times = [past_open + n * FIVE_MINUTES for n in slots]
        if all(at in bars for at in past_times):
            baseline.append(sum(bars[at]["v"] for at in past_times))
            if len(baseline) == 20:
                break
    if len(baseline) < 20 or not sum(baseline):
        candidate["status"] = "Insufficient historical IEX volume"
        return
    relative_volume = candidate["shares"] / mean(baseline)
    candidate["relative_volume"] = round(relative_volume, 3)
    candidate["status"] = "Unusual volume" if relative_volume >= 1.30 else "Below 1.30× volume"


def main():
    now = datetime.now(EASTERN)
    today = now.date()
    feed = json.loads((DATA / "sec-analysis.json").read_text())
    candidates = filing_candidates(feed, today)
    history_start = today - timedelta(days=77)
    calendar = get_calendar("XNYS", start=history_start, end=today + timedelta(days=7))
    sessions = [(row.open.to_pydatetime().astimezone(EASTERN),
                 row.close.to_pydatetime().astimezone(EASTERN))
                for row in calendar.schedule.itertuples() if row.Index.date() <= today]
    session = next(((start, end) for start, end in reversed(sessions) if start.date() == today), None)
    cutoff = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    if now - cutoff < timedelta(minutes=1):
        cutoff -= FIVE_MINUTES
    observed_through = None
    if session and session[0] < cutoff and now < session[1] and candidates:
        observed_through = cutoff.isoformat()
        bars = iex_bars(candidates, sessions[0][0], cutoff)
        for ticker, candidate in candidates.items():
            compare_volume(candidate, bars[ticker], sessions, today, session[0], cutoff)
    else:
        for candidate in candidates.values():
            candidate["status"] = "Awaiting regular-session IEX volume"
    result = {
        "generated_at": now.isoformat(), "sec_feed_at": feed["generated_at"],
        "volume_through": observed_through, "candidates": list(candidates.values()),
    }
    (DATA / "sec-opportunities.json").write_text(json.dumps(result, indent=2) + "\n")
    print(f"Checked {len(candidates)} SEC candidates, with relative volume available for "
          f"{sum('relative_volume' in row for row in candidates.values())}.")


if __name__ == "__main__":
    main()
