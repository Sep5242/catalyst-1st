"""Deliver first index breakout alerts for each ticker and session."""

import argparse
import json
import os
import smtplib
import ssl
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import make_msgid
from html import escape
from io import BytesIO
from pathlib import Path
from math import floor, isfinite
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from evaluate_breakout import entry_ceiling

DATA = Path(__file__).resolve().parent / "data"
EASTERN = ZoneInfo("America/New_York")
BUY = "Buy alert"
WATCH = "Building toward breakout"
PULLBACK = "Watch for pullback"
MAX_QUOTE_AGE_SECONDS = 60
MAX_LIVE_SIGNAL_AGE_SECONDS = 10 * 60


def collect_signals(snapshot):
    signals = {}
    for index in snapshot["indexes"]:
        for row in index["early"].get("email_candidates", index["early"]["signals"]):
            status = row["status"]
            if status in (BUY, WATCH):
                signals.setdefault((row["ticker"], status), row)
    return sorted(signals.values(), key=lambda row: (row["status"] != BUY, row["ticker"]))


def live_signal_age_seconds(row, now):
    observed = datetime.fromisoformat(row["observed_at"])
    return (now - observed).total_seconds()


def candle_pattern(bars, trigger):
    candle = bars[-1]
    prior = bars[-2]
    span = candle["h"] - candle["l"]
    if candle["h"] > trigger >= candle["c"]:
        return "Breakout level rejected"
    if (prior["o"] > prior["c"] and candle["c"] > candle["o"]
            and candle["o"] <= prior["c"] and candle["c"] >= prior["o"]):
        return "Bullish engulfing"
    if span > 0 and (candle["c"] - candle["o"]) / span >= 0.60 and (candle["h"] - candle["c"]) / span <= 0.20:
        return "Strong bullish close"
    return "No clear pattern"


def render_candle_chart(row, bars, pattern, test):
    from PIL import Image, ImageDraw, ImageFont

    width, height = 760, 490
    chart = Image.new("RGB", (width, height), "#101a2b")
    draw = ImageDraw.Draw(chart)
    title = ImageFont.load_default(size=26)
    label = ImageFont.load_default(size=19)
    small = ImageFont.load_default(size=16)
    pale, muted, accent = "#f4f7fb", "#b8c6d9", "#ffd166"
    source = "Illustrative candles" if test else "IEX data"
    draw.text((24, 18), f"{row['ticker']}  |  {row['status']}  |  5 min", fill=pale, font=title)
    draw.text((24, 53), f"{pattern}  |  {source}", fill=muted, font=label)
    left, right, top, bottom = 68, 601, 96, 315
    volume_top, volume_bottom = 350, 431
    trigger = row["trigger"]
    low = min(trigger, *(bar["l"] for bar in bars))
    high = max(trigger, *(bar["h"] for bar in bars))
    pad = max((high - low) * 0.08, 0.0001)
    low, high = low - pad, high + pad
    def price_y(price):
        return round(bottom - (price - low) / (high - low) * (bottom - top))

    step = (right - left) / len(bars)
    signal_x = round(left + (len(bars) - 0.5) * step)
    draw.rectangle((signal_x - 28, top, signal_x + 28, volume_bottom), fill="#253347")
    for index in range(5):
        price = low + (high - low) * index / 4
        y = price_y(price)
        draw.line((left, y, right, y), fill="#40516a")
        draw.text((right + 9, y), f"{price:.2f}", fill=muted, font=small, anchor="lm")
    max_volume = max(1, *(bar["v"] for bar in bars))
    draw.text((left, 328), "Volume (shares)", fill=muted, font=small)
    for index, bar in enumerate(bars):
        x = round(left + (index + 0.5) * step)
        color = "#63d6a1" if bar["c"] >= bar["o"] else "#ff8c89"
        body_top, body_bottom = sorted((price_y(bar["o"]), price_y(bar["c"])))
        draw.line((x, price_y(bar["h"]), x, price_y(bar["l"])), fill=color, width=3)
        draw.rectangle((x - 12, body_top, x + 12, max(body_top + 2, body_bottom)),
                       fill=color, outline=accent if index == len(bars) - 1 else color, width=2)
        bar_height = round((volume_bottom - volume_top) * bar["v"] / max_volume)
        draw.rectangle((x - 12, volume_bottom - bar_height, x + 12, volume_bottom), fill=color)
        at = datetime.fromisoformat(bar["t"]).astimezone(EASTERN) + timedelta(minutes=5)
        draw.text((x, 443), f"{at:%H:%M}", fill=muted, font=small, anchor="mt")
    y = price_y(trigger)
    for x in range(left, right, 15):
        draw.line((x, y, min(x + 8, right), y), fill=accent, width=2)
    draw.text((right + 8, 328), f"Level {trigger:.2f}", fill=accent, font=small)
    draw.text((signal_x, 467), "Signal", fill=accent, font=small, anchor="mt")
    draw.text((left, 467), "Bar close times (ET)", fill=muted, font=small)
    output = BytesIO()
    chart.save(output, format="PNG", optimize=True)
    return output.getvalue()


def latest_quotes(tickers):
    if not tickers:
        return {}
    try:
        headers = {name: os.environ[name.replace("-", "_")]
                   for name in ("APCA-API-KEY-ID", "APCA-API-SECRET-KEY")}
        params = urlencode({"symbols": ",".join(sorted(tickers)), "feed": "iex"})
        request = Request("https://data.alpaca.markets/v2/stocks/quotes/latest?" + params, headers=headers)
        with urlopen(request, timeout=8) as response:
            return json.load(response).get("quotes") or {}
    except (OSError, ValueError, KeyError):
        print("IEX quotes unavailable. Sending qualifying breakout candidates as Watch.")
        return {}


def assess_buy(row, quote, now):
    def watch(reason, **details):
        return {**row, **details, "status": PULLBACK, "watch_reason": reason}

    levels = row.get("levels") or {}
    stop, target = levels.get("stop"), levels.get("target")
    if stop is None or target is None:
        return watch("The scanner could not establish a structural stop and nearby resistance target.")
    try:
        entry, bid = quote["ap"], quote["bp"]
        quote_at = datetime.fromisoformat(quote["t"])
        age = (now - quote_at).total_seconds()
        if not (0 <= age <= MAX_QUOTE_AGE_SECONDS and 0 < bid <= entry
                and isfinite(entry) and quote["as"] > 0):
            raise ValueError("Invalid quote")
    except (KeyError, TypeError, ValueError):
        return watch("A fresh IEX bid and ask were unavailable.")
    if bid < row["trigger"] or entry <= stop:
        return watch("The quote is back below the breakout level.")
    cost = entry - bid
    try:
        ceiling = floor(entry_ceiling(stop, target, cost) * 100) / 100
    except ValueError:
        return watch("The stop, target and quoted spread leave insufficient reward to risk.")
    if entry > ceiling:
        return watch("The IEX ask is above the 2:1 maximum entry.", max_entry=ceiling)
    return {**row, "entry": entry, "max_entry": ceiling, "quote_at": quote_at.isoformat(),
            "reward_risk": (target - entry - cost) / (entry - stop + cost)}


def alert_message(row, sender, recipient, test, bars=None):
    message = EmailMessage()
    message["From"], message["To"] = sender, recipient
    stage = {BUY: "BUY ALERT", WATCH: "BREAKOUT HEADS-UP", PULLBACK: "WATCH FOR PULLBACK"}[row["status"]]
    tag = "TEST ONLY | " if test else ""
    message["Subject"] = f"Catalyst 1st | {tag}INDEX {stage} | {row['ticker']}"
    if row["status"] == BUY:
        message["Importance"] = "high"
        message["X-Priority"] = "1"
    observed = datetime.fromisoformat(row["observed_at"]).astimezone(EASTERN)
    detected = datetime.fromisoformat(row["detected_at"]).astimezone(EASTERN)
    lines = [
        "Illustrative sample chart for delivery verification." if test else "Catalyst 1st index scanner signal.",
        f"Signal bar closed: {observed:%b %d, %Y %I:%M %p %Z}",
        f"Scan started: {detected:%b %d, %Y %I:%M %p %Z}",
        f"Price at signal: {row['price']:.2f} USD | Breakout level: {row['trigger']:.2f} USD",
        f"15-minute IEX volume: {row['relative_volume']:.2f}x usual "
        f"({row['shares']:,} shares vs. {row['usual_shares']:,} usual)",
    ]
    if row["status"] == BUY:
        levels = row["levels"]
        lines[1:1] = [
            f"Entry: ${row['entry']:.4f}".rstrip("0").rstrip("."),
            f"Stop: ${levels['stop']:.2f} (recent five-minute candle lows)",
            f"Target: ${levels['target']:.2f} (first identified resistance)",
            f"Maximum entry: ${row['max_entry']:.2f} | Reward/risk: {row['reward_risk']:.2f}:1",
            "Entry uses the IEX ask. Reward/risk allows one quoted spread for trading costs.",
        ]
        if row.get("quote_at"):
            quote_at = datetime.fromisoformat(row["quote_at"]).astimezone(EASTERN)
            lines.insert(5, f"IEX quote checked at {quote_at:%I:%M:%S %p %Z}.")
    if row.get("watch_reason"):
        lines.append(row["watch_reason"])
        if "max_entry" in row:
            lines.append(f"Maximum entry for 2:1: ${row['max_entry']:.2f}.")
    if row.get("caught_up"):
        lines.append("This signal was found while catching up on an earlier bar.")
    if row.get("filing"):
        lines.append(f"Related SEC filing: {row['filing']['url']}")
    lines.append("Research: https://sep5242.github.io/catalyst-1st/?v=completed-bars")
    image = None
    if bars:
        try:
            pattern = candle_pattern(bars, row["trigger"])
            image = render_candle_chart(row, bars, pattern, test)
            lines.append(f"Signal candle: {pattern}.")
        except (ImportError, OSError, ValueError, KeyError, TypeError) as error:
            print(f"Chart unavailable for {row['ticker']}: {type(error).__name__}.")
    message.set_content("\n".join(lines))
    if image:
        cid = make_msgid()
        details = "<br>".join(escape(line) for line in lines)
        message.add_alternative(
            f'<html><body><p>{details}</p><img src="cid:{cid[1:-1]}" '
            'alt="Five-minute candle chart with the signal candle highlighted" '
            'width="760" style="width:100%;max-width:760px;height:auto"></body></html>', subtype="html")
        message.get_body(preferencelist=("html",)).add_related(
            image, maintype="image", subtype="png", cid=cid, filename="signal-candles.png", disposition="inline")
    return message


def scan_status_message(snapshot, signals, sender, recipient):
    scanned = datetime.fromisoformat(snapshot["generated_at"]).astimezone(EASTERN)
    indexes = snapshot["indexes"]
    complete = bool(indexes) and all(index["early"]["compared"] > 0 for index in indexes)
    if not complete:
        result = "SCAN STATUS | LIMITED MARKET DATA"
        summary = "The scanner ran, but one or more indexes had no comparable bars. This scan could not fully evaluate breakout setups."
    elif signals:
        result = "SCAN COMPLETE | NO NEW LIVE ALERTS"
        summary = "The scan found signals, but none qualified for a new email. Signals may have already been sent or aged out."
    else:
        result = "SCAN COMPLETE | NO QUALIFYING SETUPS"
        summary = "Catalyst 1st completed its index scan and found no setups that met the breakout or Buy alert rules among the stocks it evaluated."
    message = EmailMessage()
    message["From"], message["To"] = sender, recipient
    message["Subject"] = f"Catalyst 1st | {result}"
    lines = [summary, f"Scan started: {scanned:%b %d, %Y %I:%M %p %Z}", ""]
    for index in indexes:
        early = index["early"]
        lines.append(f"{index['name']}: {early['compared']} of {early['screened']} shortlisted stocks had comparable bars.")
    lines.extend(["", "Research: https://sep5242.github.io/catalyst-1st/"])
    message.set_content("\n".join(lines))
    return message


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", action="store_true")
    test = parser.parse_args().test
    state_path = DATA / "index-alert-delivery.json"
    sent = {}
    last_status_hour = None
    status_hour = None
    now = datetime.now(EASTERN)
    session = now.date().isoformat()
    charts = {}
    if not test and os.environ.get("RUNNER_TEMP"):
        chart_path = Path(os.environ["RUNNER_TEMP"]) / "index-alert-candles.json"
        if chart_path.is_file():
            try:
                charts = json.loads(chart_path.read_text())
            except (OSError, ValueError):
                print("Could not read signal candles. Sending text alerts.")
    if test:
        sample = {"ticker": "DELL", "price": 292.07, "trigger": 291.945, "relative_volume": 2.56,
                  "shares": 2564, "usual_shares": 1000, "observed_at": "2026-11-25T13:45:00-05:00",
                  "detected_at": "2026-11-25T13:47:00-05:00"}
        sample_prices = [(291.00, 291.35, 290.95, 291.22), (291.22, 291.58, 291.12, 291.48),
                         (291.48, 291.60, 291.35, 291.39), (291.39, 291.77, 291.31, 291.70),
                         (291.70, 291.89, 291.63, 291.80), (291.80, 291.945, 291.49, 291.58)]
        sample_volumes = [475, 611, 480, 510, 610, 710, 1244]
        first_bar = datetime.fromisoformat(sample["observed_at"]) - timedelta(minutes=35)
        for stage, last_close in ((BUY, 292.07), (WATCH, 291.88)):
            prices = sample_prices + [(291.56, 292.10, 291.52, last_close)]
            charts[f"DELL|{stage}|{sample['observed_at']}"] = [
                dict(t=(first_bar + timedelta(minutes=5 * index)).isoformat(),
                     o=prices_at[0], h=prices_at[1], l=prices_at[2], c=prices_at[3], v=sample_volumes[index])
                for index, prices_at in enumerate(prices)
            ]
        rows = [{**sample, "status": stage, "price": last_close}
                for stage, last_close in ((BUY, 292.07), (WATCH, 291.88))]
        rows[0].update(entry=292.07, levels={"stop": 291.49, "target": 294.00},
                       max_entry=292.31, reward_risk=(294.00 - 292.07 - 0.01) / (292.07 - 291.49 + 0.01))
    else:
        snapshot = json.loads((DATA / "index-opportunities.json").read_text())
        if snapshot.get("session_date") != session:
            return
        if state_path.exists():
            state = json.loads(state_path.read_text())
            if state.get("session_date") == session:
                sent = state["sent"]
                last_status_hour = state.get("last_status_hour")
        signals = collect_signals(snapshot)
        rows = [row for row in signals if row["status"] == BUY]
        for row in signals:
            print(
                f"Index trial: {row['ticker']} {row['status']} at {row['observed_at']}; "
                f"price ${row['price']:.2f}; relative volume {row['relative_volume']:.3f}x."
            )
        rows = [row for row in rows if row["status"] not in sent.get(row["ticker"], [])
                and BUY not in sent.get(row["ticker"], [])]
        fresh_rows = []
        for row in rows:
            age_seconds = live_signal_age_seconds(row, now)
            if 0 <= age_seconds <= MAX_LIVE_SIGNAL_AGE_SECONDS:
                fresh_rows.append(row)
            else:
                print(f"Skipped live email for {row['ticker']}: signal age {age_seconds:.0f}s.")
        rows = [] if session >= "2026-12-28" else fresh_rows  # Historical baseline only; discovery-first delivers Heads-Ups.
    if not rows:
        indexes = snapshot["indexes"]
        if indexes and all(index["early"]["compared"] > 0 for index in indexes):
            print("Index scan complete; no new qualifying live alerts. Routine status email suppressed.")
            return
        scanned = datetime.fromisoformat(snapshot["generated_at"]).astimezone(EASTERN)
        if scanned.hour * 60 + scanned.minute < 10 * 60 + 6:
            print("Opening breakout evaluation is still warming up.")
            return
        status_hour = scanned.strftime("%Y-%m-%dT%H")
        if status_hour == last_status_hour:
            print("A scan status email was already sent this hour.")
            return
    sender = os.environ["ALERT_SMTP_USERNAME"].strip()
    recipient = os.environ["ALERT_EMAIL_TO"].strip()
    password = os.environ["ALERT_SMTP_PASSWORD"].strip()
    if not all((sender, recipient, password)):
        raise SystemExit("Index email configuration is incomplete.")
    try:
        with smtplib.SMTP("smtp.mail.me.com", 587, timeout=15) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            smtp.login(sender, password)
            if status_hour:
                smtp.send_message(scan_status_message(snapshot, signals, sender, recipient))
                print("iCloud accepted the index scan status email.")
                last_status_hour = status_hour
            for row in rows:
                stages = sent.get(row["ticker"], [])
                if not test and BUY in stages:
                    continue
                key = f"{row['ticker']}|{row['status']}|{row['observed_at']}"
                if not test and row["status"] == BUY:
                    if live_signal_age_seconds(row, datetime.now(EASTERN)) > MAX_LIVE_SIGNAL_AGE_SECONDS:
                        continue
                    quotes = latest_quotes({row["ticker"]})
                    row = assess_buy(row, quotes.get(row["ticker"], {}), datetime.now(EASTERN))
                    if row["status"] != BUY:
                        print(f"Skipped Buy email for {row['ticker']}: {row['watch_reason']}")
                        continue
                    if row["status"] in stages:
                        continue
                smtp.send_message(alert_message(row, sender, recipient, test, charts.get(key)))
                print(f"iCloud accepted {row['status']} for {row['ticker']}.")
                if not test:
                    sent.setdefault(row["ticker"], []).append(row["status"])
                    state_path.write_text(json.dumps({"session_date": session, "sent": sent,
                                                      "last_status_hour": last_status_hour}, indent=2) + "\n")
            if status_hour:
                state_path.write_text(json.dumps({"session_date": session, "sent": sent,
                                                  "last_status_hour": last_status_hour}, indent=2) + "\n")
    except smtplib.SMTPResponseException as error:
        raise SystemExit(f"iCloud SMTP returned status {error.smtp_code}.") from None
    except (smtplib.SMTPException, OSError):
        raise SystemExit("Could not complete iCloud SMTP delivery.") from None


if __name__ == "__main__":
    main()
