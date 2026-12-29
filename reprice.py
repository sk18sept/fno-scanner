"""Re-price the scanner's option sells with live quotes (run after the market opens).

1. python3 reprice.py --list
       prints the instruments to quote (Zerodha symbols for each option and its underlying)
2. fetch those quotes (for example with the Kite MCP market tool, mode=quote) and save them to
   scans/live_quotes.json, either as the raw Kite response or compactly as
   {"NFO:LTM26DEC4200PE": {"ltp": 41.2, "time": "2026-12-09 09:30:05"}, ...}
3. python3 reprice.py [--history history]
       rebuilds the list at live prices and writes scans/live_<scan_day>.txt and .csv
       (and history/<scan_day>/live.txt, live.csv plus history/live_log.csv)

Sell = last traded price (you handle the spread when placing the order). The premium stop
keeps the same multiple of the sell price as in the closing-price list, kept between 1.5x and
3x; the target keeps half the premium. Spot SL is unchanged. A contract that has not traded
yet today is flagged, because its last price is from an earlier session.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "scans")
SL_MULT = (1.5, 3.0)
TARGET_KEEP = 0.5  # CTC level: once the premium trades here, the SL moves to the sell price
MIN_PREM_LOT = {"NIFTY": 1500}
MIN_PREM_LOT_STOCK = 3000
JUMP_FLAG = 0.5  # flag premiums that rose more than this since the close
IST = ZoneInfo("Asia/Kolkata")


def tick_size(symbol: str, spot: float) -> float:
    """NSE option tick: 0.01 for stock options whose underlying trades below Rs 250, else 0.05
    (NSE circular FAOP70382, from 3 Nov 2025, reset monthly). Index options stay at 0.05."""
    if symbol == "NIFTY" or not (spot > 0):
        return 0.05
    return 0.01 if spot < 250 else 0.05


def tick(x: float, step: float = 0.05) -> float:
    """Snap a derived price (stop, target) to the contract's tick, at least one tick."""
    return max(step, round(round(x / step) * step, 2))


def load_scan():
    with open(os.path.join(OUT_DIR, "last_run.json"), encoding="utf-8") as fh:
        status = json.load(fh)
    if not status.get("ok"):
        sys.exit(f"Last scan did not succeed: {status.get('error')}")
    day = status["scan_day"]
    path = os.path.join(OUT_DIR, f"options_{day}.csv")
    if not os.path.exists(path):
        sys.exit(f"No option sells for {day}.")
    opts = pd.read_csv(path)
    if "kite_symbol" not in opts.columns:
        sys.exit("options file has no kite_symbol column; rerun the scanner.")
    scores = os.path.join(OUT_DIR, f"all_scores_{day}.csv")
    if os.path.exists(scores):  # bull/bear scores per stock, shown on each row
        s = pd.read_csv(scores)[["symbol", "bull_score", "bear_score"]]
        opts = opts.merge(s, on="symbol", how="left")
    return day, opts


def load_quotes(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        q = json.load(fh)
    return q.get("data", q) if isinstance(q, dict) else {}


def parse_quote(q: dict) -> tuple[float, str]:
    """(last price, last trade time) from a Kite quote or a compact {ltp, time} entry."""
    if not q:
        return 0.0, ""
    if "last_price" in q:
        ltp, t = float(q.get("last_price") or 0), str(q.get("last_trade_time") or "")
    else:
        ltp, t = float(q.get("ltp") or 0), str(q.get("time") or "")
    return ltp, ("" if t.startswith("0001") else t)  # Kite sends year 1 when there is no trade time


def reprice(opts: pd.DataFrame, quotes: dict) -> tuple[pd.DataFrame, str]:
    rows, latest = [], ""
    today = datetime.now(IST).strftime("%Y-%m-%d")
    for _, o in opts.iterrows():
        r = o.to_dict()
        live, t = parse_quote(quotes.get(o["kite_symbol"], {}))
        spot, _ = parse_quote(quotes.get(o["spot_symbol"], {}))
        latest = max(latest, t)
        notes = []
        if live <= 0:
            notes.append("no live price, closing levels kept")
            live = float(o["sell"])
        elif t and t[:10] < today:
            notes.append(f"no trade yet today, last price from {pd.Timestamp(t[:10]):%d %b}")
        mult = float(o["sl"]) / float(o["sell"]) if o["sell"] else SL_MULT[0]
        mult = min(max(mult, SL_MULT[0]), SL_MULT[1])
        # The last traded price is already a valid exchange price: keep it exactly as quoted.
        step = tick_size(o["symbol"], float(o["spot"]))
        sell = round(live, 2)
        sl, tgt = max(tick(live * mult, step), round(sell + step, 2)), tick(live * TARGET_KEEP, step)
        lot = float(o["lot"])
        r.update({"close_sell": float(o["sell"]), "sell": sell, "sl": sl, "tgt": tgt,
                  "prem_lot": sell * lot, "risk_lot": (sl - sell) * lot,
                  "live_spot": spot if spot > 0 else math.nan, "quote_time": t})
        if o["sell"] and live > float(o["sell"]) * (1 + JUMP_FLAG):
            notes.append(f"premium up {live / float(o['sell']) - 1:.0%} since close, recheck")
        if spot > 0 and ((o["type"] == "PE" and spot <= o["spot_sl"]) or (o["type"] == "CE" and spot >= o["spot_sl"])):
            notes.append("SKIP: spot already past Spot SL")
        floor = MIN_PREM_LOT.get(o["symbol"], MIN_PREM_LOT_STOCK)
        if sell * lot < floor:
            notes.append(f"premium per lot below {floor:,}")
        r["live_note"] = "; ".join(notes)
        rows.append(r)
    return pd.DataFrame(rows), latest


def render(day: str, live: pd.DataFrame, latest: str) -> str:
    when = latest.replace("T", " ")[:16] if latest else "unknown time"
    lines = [f"LIVE option sells ({day} scan) at {when} IST",
             "Sell = last traded price. SL keeps the same multiple of the premium. No target: hold to expiry.",
             "Prem/Risk = premium per lot divided by risk per lot. Bull/Bear = scanner scores out of 10 "
             "(n/a: the Nifty index is not scored).",
             ""]
    groups = (("Nifty weekly", live["symbol"] == "NIFTY"),
              ("Stock puts, monthly", (live["symbol"] != "NIFTY") & (live["type"] == "PE")),
              ("Stock calls, monthly", (live["symbol"] != "NIFTY") & (live["type"] == "CE")))
    for title, mask in groups:
        lines.append(f" {title}:")
        sub = live[mask]
        if sub.empty:
            lines.append("  none today")
            continue
        lines.append(f"  {'Contract':<28}{'Sc':>3}{'Sell':>8}{'SL':>8}{'Prem/lot':>10}{'Risk/lot':>10}"
                     f"{'Prem/Risk':>11}{'Bull/Bear':>11}")
        for _, o in sub.iterrows():
            ratio = o["prem_lot"] / o["risk_lot"] if o["risk_lot"] else math.nan
            bb = "n/a" if pd.isna(o.get("bull_score")) else f"{int(o['bull_score'])}/{int(o['bear_score'])}"
            lines.append(f"  {o['contract']:<28}{int(o['score']):>3}{o['sell']:>8.2f}{o['sl']:>8.2f}"
                         f"{o['prem_lot']:>10,.0f}{o['risk_lot']:>10,.0f}{ratio:>11.2f}{bb:>11}")
            if o["live_note"]:
                lines.append(f"    {o['live_note']}")
    lines.append("")
    lines.append("Mechanical screen, not advice. Check margin, results dates and news before selling.")
    return "\n".join(lines)


def save(day: str, live: pd.DataFrame, text: str, history: str | None) -> None:
    live.round(4).to_csv(os.path.join(OUT_DIR, f"live_{day}.csv"), index=False)
    with open(os.path.join(OUT_DIR, f"live_{day}.txt"), "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    if not history:
        return
    day_dir = os.path.join(history, day)
    os.makedirs(day_dir, exist_ok=True)
    live.round(4).to_csv(os.path.join(day_dir, "live.csv"), index=False)
    with open(os.path.join(day_dir, "live.txt"), "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    log_path = os.path.join(history, "live_log.csv")
    old = pd.read_csv(log_path) if os.path.exists(log_path) else pd.DataFrame()
    if len(old) and "scan_day" in old.columns:
        old = old[old["scan_day"].astype(str) != day]
    new = live.copy()
    if "scan_day" not in new.columns:
        new.insert(0, "scan_day", day)
    pd.concat([old, new.round(4)], ignore_index=True).to_csv(log_path, index=False)


def main() -> int:
    ap = argparse.ArgumentParser(description="Re-price option sells with live quotes")
    ap.add_argument("--list", action="store_true", help="print the instruments to quote as JSON")
    ap.add_argument("--quotes", default=os.path.join(OUT_DIR, "live_quotes.json"))
    ap.add_argument("--history", help="also save under this folder for forward testing")
    args = ap.parse_args()
    day, opts = load_scan()
    if args.list:
        inst = list(dict.fromkeys(opts["kite_symbol"].tolist() + opts["spot_symbol"].tolist()))
        print(json.dumps(inst))
        return 0
    live, latest = reprice(opts, load_quotes(args.quotes))
    text = render(day, live, latest)
    save(day, live, text, args.history)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
