"""MCX commodity option-selling scan, scored with the NSE scanner's own rules.

Universe: the MCX commodities that trade options in F&O. Lot sizes are the sheet's
Multiplier column, the lot in quoted units (GOLD is quoted per 10 g, so 100 = 1 kg).

Data:
  Angel One SmartAPI (primary): scrip master (tokens, expiries), daily candles of the front
  futures contract, live quotes for futures and options (last traded price, OI, volume).
  Kite (backup, --kite-json): recent futures candles and last traded prices, written to a
  JSON file by the scheduled run. Kite gives no option OI here, so the previous session's
  snapshot supplies OI and volume and the output says so.

Files:
  mcx/bars/<UNDERLYING>.csv      daily futures bars, merged each run (the cache)
  history/mcx/<date>/chain.csv   option chain snapshot, used for OI change next run
  history/mcx/<date>/picks.csv   the picks, forward testing

Usage:
  python3 mcx/mcx_scanner.py --history history              Angel One
  python3 mcx/mcx_scanner.py --plan --history history       list what Kite must quote
  python3 mcx/mcx_scanner.py --history history --kite-json scans/mcx_kite.json
"""
from __future__ import annotations

import argparse
import base64
import glob
import hashlib
import hmac
import json
import os
import struct
import sys
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import fno_scanner as fs  # noqa: E402  NSE scanner: technicals, score, option selection

IST = ZoneInfo("Asia/Kolkata")
BARS_DIR = os.path.join(HERE, "bars")
OUT_DIR = os.path.join(ROOT, "scans")
ANGEL_BASE = os.environ.get("ANGEL_BASE", "https://apiconnect.angelbroking.com")
SCRIP_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
BAR_DAYS = 420      # daily bars requested from Angel One
MAX_BARS = 600      # cache length per underlying
BAND = 0.15         # Kite backup: strikes within this share of spot
LIMITS = fs.OPT_STOCK   # same option-selling limits as the stock sells
TOP_N = fs.OPT_TOP_N    # most sells shown per side
BAR_COLS = ["Date", "Open", "High", "Low", "Close", "Volume", "OI", "Contract"]

# underlying: (names used by Angel One and Kite, lot size in quoted units)
UNIVERSE = {
    "CRUDEOIL": (("CRUDEOIL",), 100),
    "CRUDEOILM": (("CRUDEOILM", "CRUDEOIL MINI"), 10),
    "COPPER": (("COPPER",), 2500),
    "ZINC": (("ZINC",), 5000),
    "NATURALGAS": (("NATURALGAS",), 1250),
    "NATGASMINI": (("NATGASMINI", "NATURALGASMINI", "NATURALGAS MINI"), 250),
    "GOLD": (("GOLD",), 100),
    "GOLDM": (("GOLDM",), 10),
    "SILVER": (("SILVER",), 30),
    "SILVERM": (("SILVERM",), 5),
}


# ----------------------------------------------------------------- Angel One
def totp(secret: str) -> str:
    s = secret.replace(" ", "").upper()
    key = base64.b32decode(s + "=" * (-len(s) % 8))
    digest = hmac.new(key, struct.pack(">Q", int(time.time()) // 30), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[off:off + 4])[0] & 0x7FFFFFFF) % 1000000:06d}"


def _env(name: str) -> str:
    v = os.environ.get(name, "").strip()
    if not v:
        raise RuntimeError(f"{name} is not set in this environment")
    return v


class Angel:
    def __init__(self):
        self.key = _env("ANGEL_API_KEY")
        self.client = _env("ANGEL_CLIENT_CODE")
        self.pin = _env("ANGEL_PIN")
        self.secret = _env("ANGEL_TOTP_SECRET")
        self.h: dict = {}

    def login(self):
        base = {"Content-Type": "application/json", "Accept": "application/json", "X-UserType": "USER",
                "X-SourceID": "WEB", "X-ClientLocalIP": "127.0.0.1", "X-ClientPublicIP": "127.0.0.1",
                "X-MACAddress": "00:00:00:00:00:00", "X-PrivateKey": self.key}
        r = requests.post(f"{ANGEL_BASE}/rest/auth/angelbroking/user/v1/loginByPassword", headers=base,
                          json={"clientcode": self.client, "password": self.pin, "totp": totp(self.secret)},
                          timeout=30)
        j = r.json()
        if not j.get("status"):
            raise RuntimeError(f"Angel login failed: {j.get('message')} {j.get('errorcode', '')}")
        self.h = {**base, "Authorization": f"Bearer {j['data']['jwtToken']}"}

    def call(self, path: str, body: dict):
        r = requests.post(ANGEL_BASE + path, headers=self.h, json=body, timeout=60)
        j = r.json()
        if not j.get("status"):
            raise RuntimeError(f"Angel call failed: {j.get('message')} {j.get('errorcode', '')}")
        return j.get("data")

    def candles(self, token: str, start: date, end: date) -> pd.DataFrame:
        rows = self.call("/rest/secure/angelbroking/historicalData/v1/getCandleData",
                         {"exchange": "MCX", "symboltoken": token, "interval": "ONE_DAY",
                          "fromdate": f"{start:%Y-%m-%d} 09:00", "todate": f"{end:%Y-%m-%d} 23:59"}) or []
        time.sleep(0.4)
        df = pd.DataFrame(rows, columns=["ts", "Open", "High", "Low", "Close", "Volume", "OI"])
        df["Date"] = pd.to_datetime(df["ts"].astype(str).str[:10])
        return df.drop(columns=["ts"])

    def quotes(self, tokens: list) -> dict:
        out = {}
        for i in range(0, len(tokens), 50):
            d = self.call("/rest/secure/angelbroking/market/v1/quote/",
                          {"mode": "FULL", "exchangeTokens": {"MCX": tokens[i:i + 50]}}) or {}
            for q in d.get("fetched", []):
                out[str(q.get("symbolToken"))] = {"ltp": float(q.get("ltp") or 0),
                                                   "oi": float(q.get("opnInterest") or 0),
                                                   "volume": float(q.get("tradeVolume") or 0)}
            time.sleep(1.1)
        return out


def scrip_master() -> pd.DataFrame:
    r = requests.get(SCRIP_URL, timeout=180)
    r.raise_for_status()
    m = pd.DataFrame(r.json())
    m = m[m["exch_seg"] == "MCX"].copy()
    m["expiry_dt"] = pd.to_datetime(m["expiry"], format="%d%b%Y", errors="coerce")
    m["strike_k"] = pd.to_numeric(m["symbol"].str.extract(r"(\d+(?:\.\d+)?)(?:CE|PE)$")[0], errors="coerce")
    m["opt_type"] = m["symbol"].str.extract(r"(CE|PE)$")[0]
    return m


# ----------------------------------------------------------------- helpers
def nifty_ret20() -> float:
    try:
        px = fs.load_prices([fs.NIFTY])
        return float(fs.technicals(px[px["Ticker"] == fs.NIFTY])["ret20"])
    except Exception:  # noqa: BLE001  a missing Nifty leaves rs20 unscored, nothing else
        return float("nan")


def front_future(fut: pd.DataFrame, today: date):
    f = fut[fut["expiry_dt"] >= pd.Timestamp(today)].sort_values("expiry_dt")
    return f.iloc[0] if len(f) else None


def nearest_expiry(exps: pd.Series, today: date):
    for x in sorted(pd.to_datetime(exps.dropna().unique())):
        if (pd.Timestamp(x) - pd.Timestamp(today)).days >= LIMITS["min_dte"]:
            return pd.Timestamp(x)
    return None


def load_bars(u: str) -> pd.DataFrame:
    p = os.path.join(BARS_DIR, f"{u}.csv")
    if not os.path.exists(p):
        return pd.DataFrame(columns=BAR_COLS)
    df = pd.read_csv(p, parse_dates=["Date"])
    return df


def merge_bars(old: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    df = pd.concat([old, new], ignore_index=True)
    df["Date"] = pd.to_datetime(df["Date"])
    return df.drop_duplicates("Date", keep="last").sort_values("Date").tail(MAX_BARS).reset_index(drop=True)


def save_bars(u: str, df: pd.DataFrame):
    os.makedirs(BARS_DIR, exist_ok=True)
    df.to_csv(os.path.join(BARS_DIR, f"{u}.csv"), index=False, date_format="%Y-%m-%d")


def load_prev_chain(hist: str, today: date):
    dirs = sorted(d for d in glob.glob(os.path.join(hist, "mcx", "*"))
                  if os.path.basename(d) < f"{today:%Y-%m-%d}")
    for d in reversed(dirs):
        p = os.path.join(d, "chain.csv")
        if os.path.exists(p):
            df = pd.read_csv(p)
            df["expiry"] = pd.to_datetime(df["expiry"])
            return df
    return None


def chain_frame(contracts: list, expiry: pd.Timestamp, lot: float, prev_oi: dict | None) -> pd.DataFrame:
    """Option chain in the bhavcopy layout that the NSE functions read. Quantities are in
    units (contracts x lot) so the NSE lot arithmetic holds."""
    rows = []
    for c in contracts:
        doi = (c["oi"] - prev_oi[c["symbol"]]) if prev_oi and c["symbol"] in prev_oi else 0.0
        rows.append({"XpryDt": expiry, "OptnTp": c["type"], "StrkPric": float(c["strike"]),
                     "OpnIntrst": c["oi"] * lot, "ChngInOpnIntrst": doi * lot,
                     "TtlTradgVol": c["volume"] * lot, "ClsPric": c["ltp"]})
    return pd.DataFrame(rows, columns=["XpryDt", "OptnTp", "StrkPric", "OpnIntrst", "ChngInOpnIntrst",
                                       "TtlTradgVol", "ClsPric"])


def futures_fields(bars: pd.DataFrame, nifty: float):
    b = bars.sort_values("Date")
    px = b[["Date", "Open", "High", "Low", "Close", "Volume"]]
    t = fs.technicals(px)
    if t is None:
        return None
    c, oi = b["Close"].astype(float), b["OI"].astype(float)

    def chg(s, n):
        base = s.iloc[-1 - n]
        return float(s.iloc[-1] / base - 1) if base else np.nan

    t.update({"px_chg_1d": chg(c, 1), "oi_chg_1d": chg(oi, 1),
              "px_chg_nd": chg(c, fs.OI_DAYS), "oi_chg_nd": chg(oi, fs.OI_DAYS),
              "rs20": t["ret20"] - nifty if np.isfinite(nifty) else np.nan})
    return t


def analyse(u: str, lot: float, bars: pd.DataFrame, chain: pd.DataFrame, spot: float,
            nifty: float, today: date) -> list:
    """The NSE stock-sell logic, applied to one MCX underlying."""
    t = futures_fields(bars, nifty)
    if t is None:
        raise RuntimeError(f"{u}: fewer than 210 daily bars")
    exp = fs.expiry_with_min_dte(chain, today, LIMITS["min_dte"]) if len(chain) else None
    if exp is not None:
        t.update(fs.chain_view(chain, spot, exp))
    else:
        t.update({"pcr": np.nan, "call_wall": np.nan, "put_wall": np.nan,
                  "call_doi_near": 0.0, "put_doi_near": 0.0, "max_pain": np.nan})
    t["pcr_chg"] = np.nan
    bs, btags, ss, stags = fs.score(t)
    rows = []
    if exp is None:
        return rows
    info = {"symbol": u, "spot": spot, "atr": t["atr"], "lot": lot, "hv20": t["hv20"]}
    for put in (True, False):
        main_s, other_s = (bs, ss) if put else (ss, bs)
        if main_s < 5 or other_s > 3:
            continue
        flow = "put writing" if put else "call writing"
        o = fs.best_short_option(chain, info, put, today, LIMITS, 2 if main_s >= 7 else 1,
                                 f"{'bull' if put else 'bear'} {main_s}/10",
                                 flow in (btags if put else stags), flow)
        if o:
            o.update(bull_score=bs, bear_score=ss,
                     contract=f"{u} {o['expiry']:%d%b} {o['strike']:g} {o['type']}".upper())
            rows.append(o)
    return rows


# ----------------------------------------------------------------- data paths
def build_angel(today: date, hist: str):
    api = Angel()
    api.login()
    master = scrip_master()
    nifty = nifty_ret20()
    fut_all = master[master["instrumenttype"] == "FUTCOM"]
    opt_all = master[master["instrumenttype"] == "OPTFUT"]
    jobs, warnings, tokens = {}, [], []
    for u, (names, lot) in UNIVERSE.items():
        try:
            f = front_future(fut_all[fut_all["name"].isin(names)], today)
            e = nearest_expiry(opt_all[opt_all["name"].isin(names)]["expiry_dt"], today)
            if f is None or e is None:
                raise RuntimeError("no active futures or option expiry in the scrip master")
            oc = opt_all[opt_all["name"].isin(names) & (opt_all["expiry_dt"] == e) & opt_all["strike_k"].notna()]
            jobs[u] = (f, e, oc, lot)
            tokens += [str(f["token"])] + [str(t) for t in oc["token"]]
        except Exception as ex:  # noqa: BLE001
            warnings.append(f"{u}: {ex}")
    quotes = api.quotes(list(dict.fromkeys(tokens))) if tokens else {}
    prev = load_prev_chain(hist, today)
    prev_oi = dict(zip(prev["symbol"], prev["oi"])) if prev is not None else None
    results, snap = [], []
    for u, (f, e, oc, lot) in jobs.items():
        try:
            new = api.candles(str(f["token"]), today - timedelta(days=BAR_DAYS), today - timedelta(days=1))
            new["Contract"] = f["symbol"]
            bars = merge_bars(load_bars(u), new)
            save_bars(u, bars)
            spot = quotes.get(str(f["token"]), {}).get("ltp") or float(bars["Close"].iloc[-1])
            contracts = []
            for _, r in oc.iterrows():
                q = quotes.get(str(r["token"]), {"ltp": 0.0, "oi": 0.0, "volume": 0.0})
                contracts.append({"symbol": r["symbol"], "type": r["opt_type"], "strike": r["strike_k"], **q})
            chain = chain_frame(contracts, e, lot, prev_oi)
            results += analyse(u, lot, bars, chain, spot, nifty, today)
            snap += [{"symbol": c["symbol"], "underlying": u, "type": c["type"], "strike": c["strike"],
                      "expiry": e.date(), "ltp": c["ltp"], "oi": c["oi"], "volume": c["volume"]}
                     for c in contracts]
        except Exception as ex:  # noqa: BLE001
            warnings.append(f"{u}: {ex}")
    return results, warnings, snap


def build_kite(today: date, hist: str, data: dict):
    prev = load_prev_chain(hist, today)
    if prev is None:
        raise RuntimeError("no earlier MCX chain snapshot in history/mcx; Angel One must succeed once first")
    nifty = nifty_ret20()
    ltp = data.get("ltp", {})
    results, warnings = [], []
    for u, (names, lot) in UNIVERSE.items():
        try:
            bars = load_bars(u)
            contract = data.get("futures", {}).get(u) or (bars["Contract"].iloc[-1] if len(bars) else None)
            if not contract:
                raise RuntimeError("no futures symbol")
            kb = data.get("bars", {}).get(u) or []
            if kb:
                new = pd.DataFrame(kb)
                new["Contract"] = contract
                bars = merge_bars(bars, new)
                save_bars(u, bars)
            spot = ltp.get(f"MCX:{contract}") or float(bars["Close"].iloc[-1])
            pu = prev[prev["underlying"] == u]
            e = nearest_expiry(pu["expiry"], today)
            if e is None:
                raise RuntimeError("no option expiry in the previous snapshot")
            band = pu[(pu["expiry"] == e) & pu["strike"].between(spot * (1 - BAND), spot * (1 + BAND))]
            contracts = [{"symbol": r.symbol, "type": r.type, "strike": r.strike,
                          "ltp": float(ltp.get(f"MCX:{r.symbol}", 0.0)), "oi": float(r.oi),
                          "volume": float(r.volume)} for r in band.itertuples()]
            contracts = [c for c in contracts if c["ltp"] > 0]
            chain = chain_frame(contracts, e, lot, None)
            results += analyse(u, lot, bars, chain, spot, nifty, today)
        except Exception as ex:  # noqa: BLE001
            warnings.append(f"{u}: {ex}")
    return results, warnings


def write_plan(today: date, hist: str):
    prev = load_prev_chain(hist, today)
    out = {"futures": {}, "ltp_instruments": []}
    for u in UNIVERSE:
        b = load_bars(u)
        if not len(b):
            continue
        sym, spot = str(b["Contract"].iloc[-1]), float(b["Close"].iloc[-1])
        out["futures"][u] = sym
        out["ltp_instruments"].append(f"MCX:{sym}")
        if prev is None:
            continue
        pu = prev[prev["underlying"] == u]
        e = nearest_expiry(pu["expiry"], today)
        if e is None:
            continue
        band = pu[(pu["expiry"] == e) & pu["strike"].between(spot * (1 - BAND), spot * (1 + BAND))]
        out["ltp_instruments"] += [f"MCX:{s}" for s in band["symbol"]]
    out["ltp_instruments"] = list(dict.fromkeys(out["ltp_instruments"]))
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "mcx_plan.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh)
    print(json.dumps(out))


# ----------------------------------------------------------------- output
HDR = (f"  {'Contract':<30}{'Sc':>3}{'Sell':>10}{'SL':>10}{'Prem/lot':>12}{'Risk/lot':>12}"
       f"{'Prem/Risk':>11}{'Bull/Bear':>11}")


def top_per_side(rows: list):
    def key(r):
        return (-r["score"], -r["prem_lot"])
    puts = sorted([r for r in rows if r["type"] == "PE"], key=key)[:TOP_N]
    calls = sorted([r for r in rows if r["type"] == "CE"], key=key)[:TOP_N]
    return puts, calls


def render(today: date, puts: list, calls: list, source: str, warnings: list, error: str | None) -> str:
    stamp = datetime.now(IST).strftime("%H:%M")
    lines = [f"MCX option sells ({today:%d %b %Y}), from {source}, at {stamp} IST",
             "Sell = last traded price. SL = stop-loss premium, exit if the option trades here. "
             "Prem/Risk = premium per lot divided by risk per lot. Bull/Bear = scanner scores out of 10 "
             "for the underlying (bull for puts, bear for calls).", ""]
    if error:
        lines += [f"MCX NOT SCANNED: {error}", "Check the ANGEL_* credentials and that the Angel One API hosts are allowed.", ""]
    if source.startswith("Kite"):
        lines += ["WARNING: Angel One gave no MCX data, so the Kite backup was used. Check the ANGEL_* credentials. "
                  "Option OI and volume are from the previous session.", ""]
    for w in warnings:
        lines.append(f"  skipped {w}")
    if warnings:
        lines.append("")

    def block(title, grp):
        out = [f" {title}:", HDR]
        if not grp:
            out.append("  none today")
        for r in grp:
            ratio = r["prem_lot"] / r["risk_lot"] if r["risk_lot"] else float("nan")
            bb = f"{int(r['bull_score'])}/{int(r['bear_score'])}"
            out.append(f"  {r['contract']:<30}{int(r['score']):>3}{r['sell']:>10.2f}{r['sl']:>10.2f}"
                       f"{r['prem_lot']:>12,.0f}{r['risk_lot']:>12,.0f}{ratio:>11.2f}{bb:>11}")
            if r.get("live_note"):
                out.append(f"    {r['live_note']}")
        return out + [""]

    lines += block("MCX puts, monthly", puts)
    lines += block("MCX calls, monthly", calls)
    lines.append("Mechanical screen, not advice. Check margin, expiry and news before selling.")
    return "\n".join(lines)


def save(today: date, text: str, puts: list, calls: list, snap: list | None, hist: str | None, status: dict):
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, f"mcx_{today:%Y-%m-%d}.txt"), "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    with open(os.path.join(OUT_DIR, "mcx_status.json"), "w", encoding="utf-8") as fh:
        json.dump(status, fh, indent=1, default=str)
    if not hist or not status["ok"]:
        return  # forward-test files only for a scan that ran
    d = os.path.join(hist, "mcx", f"{today:%Y-%m-%d}")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "picks.txt"), "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    pd.DataFrame(puts + calls).to_csv(os.path.join(d, "picks.csv"), index=False)
    if snap is not None:
        pd.DataFrame(snap).to_csv(os.path.join(d, "chain.csv"), index=False)


def main() -> int:
    ap = argparse.ArgumentParser(description="MCX commodity option sells")
    ap.add_argument("--history", help="folder under the repo for forward-test files, e.g. history")
    ap.add_argument("--plan", action="store_true", help="print the Kite symbols the backup needs")
    ap.add_argument("--kite-json", help="Kite backup data (futures, bars, ltp) written by the scheduled run")
    args = ap.parse_args()
    now = datetime.now(IST)
    today = now.date()
    hist = os.path.join(ROOT, args.history) if args.history else None
    hist_read = hist or os.path.join(ROOT, "history")
    if args.plan:
        write_plan(today, hist_read)
        return 0
    status = {"run_at": now.isoformat(timespec="seconds"), "ok": False, "source": None,
              "error": None, "warnings": [], "picks": 0}
    snap = None
    try:
        if args.kite_json:
            with open(args.kite_json, encoding="utf-8") as fh:
                data = json.load(fh)
            rows, warnings = build_kite(today, hist_read, data)
            source = "Kite backup"
        else:
            rows, warnings, snap = build_angel(today, hist_read)
            source = "Angel One"
        if not rows and len(warnings) == len(UNIVERSE):
            raise RuntimeError("every MCX underlying was skipped: " + "; ".join(warnings[:3]))
        puts, calls = top_per_side(rows)
        text = render(today, puts, calls, source, warnings, None)
        status.update(ok=True, source=source, warnings=warnings, picks=len(puts) + len(calls))
        if source == "Angel One":
            status["warnings"] = warnings
    except Exception as ex:  # noqa: BLE001  never stop the NSE list
        puts, calls = [], []
        text = render(today, puts, calls, "Angel One" if not args.kite_json else "Kite backup", [], str(ex))
        status["error"] = str(ex)
    save(today, text, puts, calls, snap if status["ok"] and not args.kite_json else None, hist, status)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
