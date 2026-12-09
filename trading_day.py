"""Exit 0 if NSE trades today (IST), 1 on a weekend or a listed NSE holiday.

Holidays come from nse_holidays.csv (NSE F&O circular). Add the new year's dates when NSE
publishes them, usually in December. For a year with no dates listed it warns and exits 0,
so the morning task's live Kite check is then the only holiday guard.
Usage: python3 trading_day.py [YYYY-MM-DD]
"""
import csv
import os
import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))


def main() -> int:
    day = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else datetime.now(ZoneInfo("Asia/Kolkata")).date()
    with open(os.path.join(HERE, "nse_holidays.csv"), encoding="utf-8") as fh:
        hols = {r["date"]: r["holiday"] for r in csv.DictReader(fh)}
    if day.weekday() >= 5:
        print(f"{day}: weekend, NSE closed")
        return 1
    if day.isoformat() in hols:
        print(f"{day}: NSE holiday ({hols[day.isoformat()]})")
        return 1
    if not any(d.startswith(str(day.year)) for d in hols):
        print(f"{day}: WARNING no NSE holiday list for {day.year} yet; treating as a trading day")
    else:
        print(f"{day}: NSE trading day")
    return 0


if __name__ == "__main__":
    sys.exit(main())
