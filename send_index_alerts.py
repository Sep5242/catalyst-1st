"""Deliver first index breakout alerts for each ticker and session."""

import argparse
import json
import os
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

DATA = Path(__file__).resolve().parent / "data"
EASTERN = ZoneInfo("America/New_York")
BUY = "Buy alert"
WATCH = "Building toward breakout"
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


def alert_message(row, sender, recipient, test):
    message = EmailMessage()
    message["From"], message["To"] = sender, recipient
    stage = "BUY ALERT" if row["status"] == BUY else "BREAKOUT HEADS-UP"
    tag = "TEST ONLY | " if test else ""
    message["Subject"] = f"Catalyst 1st | {tag}INDEX {stage} | {row['ticker']}"
    if row["status"] == BUY:
        message["Importance"] = "high"
        message["X-Priority"] = "1"
    observed = datetime.fromisoformat(row["observed_at"]).astimezone(EASTERN)
    detected = datetime.fromisoformat(row["detected_at"]).astimezone(EASTERN)
    lines = [
        "Historical sample for delivery verification." if test else "Catalyst 1st index scanner signal.",
        f"Signal bar closed: {observed:%b %d, %Y %I:%M %p %Z}",
        f"Scan started: {detected:%b %d, %Y %I:%M %p %Z}",
        f"Price at signal: {row['price']:.2f} USD | Breakout level: {row['trigger']:.2f} USD",
        f"15-minute IEX volume: {row['relative_volume']:.2f}x usual "
        f"({row['shares']:,} shares vs. {row['usual_shares']:,} usual)",
    ]
    if row.get("caught_up"):
        lines.append("This signal was found while catching up on an earlier bar.")
    if row.get("filing"):
        lines.append(f"Related SEC filing: {row['filing']['url']}")
    lines.append("Research: https://sep5242.github.io/catalyst-1st/?v=completed-bars")
    message.set_content("\n".join(lines))
    return message


def scan_status_message(snapshot, signals, sender, recipient):
    scanned = datetime.fromisoformat(snapshot["generated_at"]).astimezone(EASTERN)
    indexes = snapshot["indexes"]
    complete = bool(indexes) and all(index["early"]["compared"] > 0 for index in indexes)
    if signals:
        result = "SCAN COMPLETE | NO NEW LIVE ALERTS"
        summary = "The scan found signals, but none qualified for a new email. Signals may have already been sent or aged out."
    elif complete:
        result = "SCAN COMPLETE | NO QUALIFYING SETUPS"
        summary = "Catalyst 1st completed its index scan and found no setups that met the breakout or Buy alert rules among the stocks it evaluated."
    else:
        result = "SCAN STATUS | LIMITED MARKET DATA"
        summary = "The scanner ran, but one or more indexes had no comparable bars. This scan could not fully evaluate breakout setups."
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
    if test:
        sample = {"ticker": "DELL", "price": 292.07, "trigger": 291.945, "relative_volume": 2.56,
                  "shares": 2564, "usual_shares": 1000, "observed_at": "2026-11-25T13:45:00-05:00",
                  "detected_at": "2026-11-25T13:47:00-05:00"}
        rows = [{**sample, "status": stage} for stage in (BUY, WATCH)]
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
        rows = signals
        rows = [row for row in rows if row["status"] not in sent.get(row["ticker"], [])
                and BUY not in sent.get(row["ticker"], [])]
        fresh_rows = []
        for row in rows:
            age_seconds = live_signal_age_seconds(row, now)
            if 0 <= age_seconds <= MAX_LIVE_SIGNAL_AGE_SECONDS:
                fresh_rows.append(row)
            else:
                print(f"Skipped live email for {row['ticker']}: signal age {age_seconds:.0f}s.")
        rows = fresh_rows
    if not rows:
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
                smtp.send_message(alert_message(row, sender, recipient, test))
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
