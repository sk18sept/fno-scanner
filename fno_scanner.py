"""NSE F&O daily scanner.

Scans every stock in NSE's F&O segment after market close and ranks the
strongest bullish and bearish setups. It combines:
  - price trend (20/50/200-day EMAs), 20-day breakout/breakdown with volume,
    RSI momentum and 20-day relative strength versus Nifty (from Yahoo prices)
  - futures open-interest build-up today and over the last few sessions
  - option-chain OI: put-call ratio, where fresh puts/calls are being written,
    the call OI wall above price and the put OI wall below it
    (all from NSE's free daily F&O bhavcopy)

Output: a short pick list with trigger, stop, target, reward-to-risk and rupee
risk per lot, plus a CSV of every stock's scores, in the scans folder.

These are mechanical screens, not advice. Check each pick before trading.

Usage:  python fno_scanner.py                 (latest available day)
        python fno_scanner.py --date 2026-11-20   (scan as of a past day)
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
import traceback
import zipfile
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

# ----------------------------------------------------------------- settings
MIN_SCORE = 7            # out of 10; a setup needs at least this to be listed
TOP_N = 10               # most picks shown per side
OI_DAYS = 5              # sessions used for the multi-day OI build-up
ATR_STOP = 1.5           # stop distance in ATRs from the close
ATR_TARGET = 3.0         # target distance in ATRs from the trigger
MIN_RR = 1.5             # picks below this reward-to-risk are marked
LIQUIDITY_DROP_PCT = 15  # skip this % of stocks with the thinnest futures turnover
PRICE_HISTORY_DAYS = 420

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "cache")
FO_DIR = os.path.join(CACHE, "fo")
OUT_DIR = os.path.join(HERE, "scans")
PRICE_CACHE = os.path.join(CACHE, "prices.pkl")

FO_URL = "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d}_F_0000.csv.zip"
BAN_URL = "https://nsearchives.nseindia.com/content/fo/fo_secban.csv"
NIFTY = "^NSEI"
UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "*/*",
}

log = logging.getLogger("scanner")


def setup_logging() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    fh = logging.FileHandler(os.path.join(OUT_DIR, "scanner.log"), mode="w", encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(logging.Formatter("%(message)s"))
    sh.setLevel(logging.WARNING)
    log.addHandler(sh)


# ----------------------------------------------------------------- downloads
def http_session():
    import requests

    s = requests.Session()
    s.trust_env = True  # go out through the proxy/VPN Windows is set to
    s.headers.update(UA)
    return s


def http_get(session, url: str, tries: int = 3):
    """Return (status, bytes). status 0 means a network error."""
    status = 0
    for attempt in range(tries):
        try:
            r = session.get(url, timeout=60)
            status = r.status_code
            if status == 200:
                return status, r.content
            if status in (403, 404):
                return status, None
        except Exception as e:  # noqa: BLE001
            log.info("GET %s failed: %s", url, e)
        time.sleep(3 * (attempt + 1))
    return status, None


def fo_file(session, d: date, statuses: list):
    """Path to the cached F&O bhavcopy for day d, downloading it if needed."""
    path = os.path.join(FO_DIR, f"fo_{d:%Y%m%d}.csv.zip")
    if os.path.exists(path) and os.path.getsize(path) > 1000:
        return path
    if d.weekday() >= 5:
        return None
    status, data = http_get(session, FO_URL.format(d=f"{d:%Y%m%d}"))
    statuses.append(status)
    if data and data[:2] == b"PK":
        with open(path, "wb") as f:
            f.write(data)
        log.info("Downloaded F&O bhavcopy %s (%d KB)", d, len(data) // 1024)
        return path
    return None


def prune_cache(keep_days: int = 45) -> None:
    """Delete cached bhavcopies older than keep_days to save disk space."""
    cutoff = time.time() - keep_days * 86400
    for name in os.listdir(FO_DIR):
        p = os.path.join(FO_DIR, name)
        try:
            if name.startswith("fo_") and os.path.getmtime(p) < cutoff:
                os.remove(p)
        except OSError:
            pass


def recent_fo_files(session, end: date, n: int):
    """Newest-first list of (date, path) for the last n trading days up to end."""
    os.makedirs(FO_DIR, exist_ok=True)
    found, statuses, d = [], [], end
    for _ in range(30):
        if len(found) >= n:
            break
        p = fo_file(session, d, statuses)
        if p:
            found.append((d, p))
        d -= timedelta(days=1)
    if not found:
        if statuses and all(s == 403 for s in statuses):
            raise RuntimeError("NSE refused every download (HTTP 403). Is your VPN on?")
        raise RuntimeError(f"No F&O bhavcopy found in the 30 days up to {end}.")
    return found


def ban_list(session) -> set:
    status, data = http_get(session, BAN_URL)
    if not data:
        log.warning("Could not fetch the F&O ban list (HTTP %s); ban filter skipped.", status)
        return set()
    names = set()
    for line in data.decode("utf-8", "ignore").splitlines():
        parts = [p.strip().upper() for p in line.split(",")]
        if len(parts) >= 2 and parts[0].isdigit() and parts[1]:
            names.add(parts[1])
    return names


# ----------------------------------------------------------------- bhavcopy
NUMERIC = ["StrkPric", "ClsPric", "PrvsClsgPric", "UndrlygPric", "OpnIntrst",
           "ChngInOpnIntrst", "TtlTrfVal", "NewBrdLotQty"]


def read_fo(path: str) -> pd.DataFrame:
    with zipfile.ZipFile(path) as z:
        name = [n for n in z.namelist() if n.lower().endswith(".csv")][0]
        df = pd.read_csv(z.open(name), low_memory=False)
    df.columns = [str(c).strip() for c in df.columns]
    need = ["FinInstrmTp", "TckrSymb", "XpryDt", "OptnTp"] + NUMERIC
    missing = [c for c in need if c not in df.columns]
    if missing:
        raise RuntimeError(f"NSE bhavcopy format changed; missing {missing}. "
                           f"Columns found: {list(df.columns)}")
    for c in ("FinInstrmTp", "TckrSymb", "OptnTp"):
        df[c] = df[c].astype(str).str.strip().str.upper()
    df["XpryDt"] = pd.to_datetime(df["XpryDt"], errors="coerce")
    for c in NUMERIC:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def futures_view(fo: pd.DataFrame, keep_expiries=None) -> pd.DataFrame:
    """Per-stock futures OI, turnover, spot and lot. keep_expiries limits OI to
    contracts still trading on the scan day, so an expiry in between does not
    look like positions being closed."""
    f = fo[fo["FinInstrmTp"] == "STF"]
    oi_rows = f if keep_expiries is None else f[f["XpryDt"].isin(keep_expiries)]
    tot = oi_rows.groupby("TckrSymb").agg(fut_oi=("OpnIntrst", "sum"))
    tot = tot.join(f.groupby("TckrSymb").agg(fut_turnover=("TtlTrfVal", "sum")), how="outer")
    near = (f.sort_values("XpryDt").groupby("TckrSymb").first()
            [["ClsPric", "PrvsClsgPric", "UndrlygPric", "NewBrdLotQty"]])
    out = tot.join(near)
    spot = out["UndrlygPric"].where(out["UndrlygPric"] > 0, out["ClsPric"])
    out["spot"] = spot
    return out


def pick_expiry(o: pd.DataFrame, today: date):
    exps = sorted(o["XpryDt"].dropna().unique())
    if not exps:
        return None
    exp = exps[0]
    if (pd.Timestamp(exp) - pd.Timestamp(today)).days <= 2 and len(exps) > 1:
        exp = exps[1]  # skip an expiry that is about to lapse
    return exp


def chain_view(o: pd.DataFrame, spot: float, exp) -> dict:
    ch = o[o["XpryDt"] == exp]
    agg = {"oi": ("OpnIntrst", "sum"), "doi": ("ChngInOpnIntrst", "sum")}
    calls = ch[ch["OptnTp"] == "CE"].groupby("StrkPric").agg(**agg)
    puts = ch[ch["OptnTp"] == "PE"].groupby("StrkPric").agg(**agg)
    ce, pe = calls["oi"].sum(), puts["oi"].sum()
    res = {"pcr": pe / ce if ce > 0 else np.nan, "call_wall": np.nan, "put_wall": np.nan,
           "call_doi_near": 0.0, "put_doi_near": 0.0, "max_pain": np.nan}
    if not np.isfinite(spot) or spot <= 0:
        return res
    above = calls[calls.index >= spot]
    below = puts[puts.index <= spot]
    if len(above) and above["oi"].max() > 0:
        res["call_wall"] = float(above["oi"].idxmax())
    if len(below) and below["oi"].max() > 0:
        res["put_wall"] = float(below["oi"].idxmax())
    lo, hi = spot * 0.9, spot * 1.1
    res["call_doi_near"] = float(calls[(calls.index >= lo) & (calls.index <= hi)]["doi"].sum())
    res["put_doi_near"] = float(puts[(puts.index >= lo) & (puts.index <= hi)]["doi"].sum())
    strikes = np.array(sorted(set(calls.index) | set(puts.index)), dtype=float)
    if len(strikes):
        c_oi = calls["oi"].reindex(strikes, fill_value=0).to_numpy(dtype=float)
        p_oi = puts["oi"].reindex(strikes, fill_value=0).to_numpy(dtype=float)
        k = strikes[:, None]
        pain = (c_oi * np.clip(k - strikes, 0, None)).sum(1) + (p_oi * np.clip(strikes - k, 0, None)).sum(1)
        res["max_pain"] = float(strikes[int(np.argmin(pain))])
    return res


def index_pcr(fo: pd.DataFrame, today: date, name: str = "NIFTY"):
    o = fo[(fo["FinInstrmTp"] == "IDO") & (fo["TckrSymb"] == name)]
    exp = pick_expiry(o, today)
    if exp is None:
        return np.nan
    ch = o[o["XpryDt"] == exp]
    ce = ch[ch["OptnTp"] == "CE"]["OpnIntrst"].sum()
    pe = ch[ch["OptnTp"] == "PE"]["OpnIntrst"].sum()
    return pe / ce if ce > 0 else np.nan


# ----------------------------------------------------------------- prices
def yahoo_symbol(sym: str) -> str:
    return sym + ".NS"


def _yf_session():
    """In the cloud, Yahoo traffic goes through a TLS-inspecting proxy; trust its CA bundle."""
    ca = os.environ.get("CURL_CA_BUNDLE") or os.environ.get("REQUESTS_CA_BUNDLE")
    if not ca:
        return None
    try:
        from curl_cffi import requests as creq

        return creq.Session(impersonate="chrome", verify=ca)
    except Exception:  # noqa: BLE001
        return None


def _yf_download(tickers: list, start: date) -> pd.DataFrame:
    import yfinance as yf

    session = _yf_session()
    extra = {"session": session} if session is not None else {}
    frames = []
    for i in range(0, len(tickers), 60):
        chunk = tickers[i:i + 60]
        try:
            df = yf.download(chunk, start=start.isoformat(), interval="1d", auto_adjust=True,
                             group_by="ticker", threads=True, progress=False, **extra)
        except Exception as e:  # noqa: BLE001
            log.warning("Yahoo download failed for %d tickers: %s", len(chunk), e)
            continue
        if df is None or df.empty:
            continue
        for t in chunk:
            if isinstance(df.columns, pd.MultiIndex):
                if t not in df.columns.get_level_values(0):
                    continue
                sub = df[t]
            else:
                sub = df
            sub = sub.dropna(subset=["Close"])
            if sub.empty:
                continue
            idx = pd.to_datetime(sub.index)
            if getattr(idx, "tz", None) is not None:
                idx = idx.tz_localize(None)
            part = pd.DataFrame({
                "Date": idx.normalize(), "Ticker": t,
                "Open": sub["Open"].to_numpy(), "High": sub["High"].to_numpy(),
                "Low": sub["Low"].to_numpy(), "Close": sub["Close"].to_numpy(),
                "Volume": sub["Volume"].to_numpy() if "Volume" in sub else np.nan,
            })
            frames.append(part)
        time.sleep(1)
    if not frames:
        return pd.DataFrame(columns=["Date", "Ticker", "Open", "High", "Low", "Close", "Volume"])
    return pd.concat(frames, ignore_index=True)


def load_prices(tickers: list) -> pd.DataFrame:
    """Daily prices with a local cache, so each run only fetches the last few days."""
    os.makedirs(CACHE, exist_ok=True)
    today = date.today()
    cols = ["Date", "Ticker", "Open", "High", "Low", "Close", "Volume"]
    cache = pd.read_pickle(PRICE_CACHE) if os.path.exists(PRICE_CACHE) else pd.DataFrame(columns=cols)
    last = cache.groupby("Ticker")["Date"].max() if len(cache) else pd.Series(dtype="datetime64[ns]")
    recent = [t for t in tickers if t in last.index and (pd.Timestamp(today) - last[t]).days <= 20]
    full = [t for t in tickers if t not in recent]
    parts = []
    if recent:
        start = (last[recent].min() - pd.Timedelta(days=7)).date()
        parts.append(_yf_download(recent, start))
    if full:
        log.info("Fetching a full price history for %d tickers", len(full))
        parts.append(_yf_download(full, today - timedelta(days=PRICE_HISTORY_DAYS)))
    new = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=cols)

    # A split or bonus changes Yahoo's adjusted history: refetch those tickers in full.
    if len(cache) and len(new):
        both = new.merge(cache, on=["Ticker", "Date"], suffixes=("", "_old"))
        moved = both[(both["Close"] / both["Close_old"] - 1).abs() > 0.015]["Ticker"].unique().tolist()
        moved = [t for t in moved if t in recent]
        if moved:
            log.info("Adjusted history changed for %s; refetching in full", moved)
            again = _yf_download(moved, today - timedelta(days=PRICE_HISTORY_DAYS))
            cache = cache[~cache["Ticker"].isin(moved)]
            new = pd.concat([new[~new["Ticker"].isin(moved)], again], ignore_index=True)

    if len(new):
        key_new = pd.MultiIndex.from_frame(new[["Ticker", "Date"]])
        key_old = pd.MultiIndex.from_frame(cache[["Ticker", "Date"]]) if len(cache) else None
        if key_old is not None:
            cache = cache[~key_old.isin(key_new)]
        cache = pd.concat([cache, new], ignore_index=True)
    cutoff = pd.Timestamp(today - timedelta(days=PRICE_HISTORY_DAYS + 30))
    cache = cache[cache["Date"] >= cutoff].sort_values(["Ticker", "Date"]).reset_index(drop=True)
    cache.to_pickle(PRICE_CACHE)
    return cache


# ----------------------------------------------------------------- indicators
def technicals(px: pd.DataFrame) -> dict | None:
    px = px.sort_values("Date")
    if len(px) < 210:
        return None
    c, h, lo, v = px["Close"], px["High"], px["Low"], px["Volume"]
    ema20 = c.ewm(span=20, adjust=False).mean()
    ema50 = c.ewm(span=50, adjust=False).mean()
    ema200 = c.ewm(span=200, adjust=False).mean()
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rsi = 100 - 100 / (1 + up / dn.replace(0, np.nan))
    prev_c = c.shift(1)
    tr = pd.concat([h - lo, (h - prev_c).abs(), (lo - prev_c).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / 14, adjust=False).mean()
    hi20 = h.shift(1).rolling(20).max()
    lo20 = lo.shift(1).rolling(20).min()
    vol20 = v.shift(1).rolling(20).mean()
    i = -1
    return {
        "price_date": px["Date"].iloc[i].date(),
        "close": float(c.iloc[i]), "high": float(h.iloc[i]), "low": float(lo.iloc[i]),
        "ema20": float(ema20.iloc[i]), "ema50": float(ema50.iloc[i]), "ema200": float(ema200.iloc[i]),
        "rsi": float(rsi.iloc[i]), "atr": float(atr.iloc[i]),
        "hi20": float(hi20.iloc[i]), "lo20": float(lo20.iloc[i]),
        "vol_ratio": float(v.iloc[i] / vol20.iloc[i]) if vol20.iloc[i] and vol20.iloc[i] > 0 else np.nan,
        "ret20": float(c.iloc[i] / c.iloc[i - 20] - 1),
    }


# ----------------------------------------------------------------- scoring
def score(r: dict) -> tuple:
    """Return (bull_score, bull_tags, bear_score, bear_tags), each score out of 10."""
    b, bt, s, st = 0, [], 0, []
    c, atr = r["close"], r["atr"]

    if c > r["ema20"] > r["ema50"]:
        b += 1; bt.append("trend up")
    if c < r["ema20"] < r["ema50"]:
        s += 1; st.append("trend down")
    if r["ema50"] > r["ema200"]:
        b += 1; bt.append("above 200d")
    if r["ema50"] < r["ema200"]:
        s += 1; st.append("below 200d")

    strong_vol = np.isfinite(r["vol_ratio"]) and r["vol_ratio"] >= 1.5
    if c > r["hi20"]:
        b += 2 if strong_vol else 1
        bt.append("20d breakout" + (" on volume" if strong_vol else ""))
    if c < r["lo20"]:
        s += 2 if strong_vol else 1
        st.append("20d breakdown" + (" on volume" if strong_vol else ""))

    if 55 <= r["rsi"] <= 75:
        b += 1; bt.append("RSI strong")
    if 25 <= r["rsi"] <= 45:
        s += 1; st.append("RSI weak")

    if r["px_chg_1d"] > 0 and r["oi_chg_1d"] > 0.01:
        b += 1; bt.append("long build-up")
    if r["px_chg_1d"] < 0 and r["oi_chg_1d"] > 0.01:
        s += 1; st.append("short build-up")
    if r["px_chg_nd"] > 0 and r["oi_chg_nd"] > 0.03:
        b += 1; bt.append(f"long build-up {OI_DAYS}d")
    if r["px_chg_nd"] < 0 and r["oi_chg_nd"] > 0.03:
        s += 1; st.append(f"short build-up {OI_DAYS}d")

    # Stock-option PCRs sit mostly below 1, so judge the change, not the level.
    pcr, chg = r.get("pcr", np.nan), r.get("pcr_chg", np.nan)
    cd, pd_ = r.get("call_doi_near", 0), r.get("put_doi_near", 0)
    rising = chg > 0 if np.isfinite(chg) else (np.isfinite(pcr) and pcr >= 1.0)
    falling = chg < 0 if np.isfinite(chg) else (np.isfinite(pcr) and pcr <= 0.6)
    if pd_ > cd and rising:
        b += 1; bt.append("put writing")
    if cd > pd_ and falling:
        s += 1; st.append("call writing")

    if r["rs20"] > 0:
        b += 1; bt.append("beats Nifty")
    if r["rs20"] < 0:
        s += 1; st.append("lags Nifty")

    cw, pw = r.get("call_wall"), r.get("put_wall")
    if not np.isfinite(cw) or cw - c >= atr:
        b += 1; bt.append("room to call wall")
    if not np.isfinite(pw) or c - pw >= atr:
        s += 1; st.append("room to put wall")
    return b, bt, s, st


def trade_plan(r: dict, side: str) -> dict:
    atr, lot = r["atr"], r["lot"]
    if side == "LONG":
        trigger = r["high"]
        stop = r["close"] - ATR_STOP * atr
        target = trigger + ATR_TARGET * atr
        if np.isfinite(r["call_wall"]) and trigger < r["call_wall"] < target:
            target = r["call_wall"]
        risk, reward = trigger - stop, target - trigger
    else:
        trigger = r["low"]
        stop = r["close"] + ATR_STOP * atr
        target = trigger - ATR_TARGET * atr
        if np.isfinite(r["put_wall"]) and target < r["put_wall"] < trigger:
            target = r["put_wall"]
        risk, reward = stop - trigger, trigger - target
    rr = reward / risk if risk > 0 else np.nan
    return {"trigger": trigger, "stop": stop, "target": target, "rr": rr,
            "risk_per_lot": risk * lot if np.isfinite(lot) else np.nan}


# ----------------------------------------------------------------- main scan
def scan(as_of: date | None) -> str:
    session = http_session()
    end = as_of or date.today()
    files = recent_fo_files(session, end, OI_DAYS + 1)
    if as_of is None:
        prune_cache()
    scan_day, latest_path = files[0]
    oldest_day, oldest_path = files[-1]
    prev_day, prev_path = files[1] if len(files) > 1 else files[0]
    log.info("Scan day %s (OI compared with %s and %s)", scan_day, prev_day, oldest_day)

    fo = read_fo(latest_path)
    fo_prev = read_fo(prev_path)
    fo_old = read_fo(oldest_path)
    alive = set(fo.loc[fo["FinInstrmTp"] == "STF", "XpryDt"].dropna().unique())
    first_alive = min(alive)
    fut = futures_view(fo)
    fut_prev = futures_view(fo_prev, alive)
    fut_old = futures_view(fo_old, alive)
    # Rollover around a monthly expiry distorts multi-day OI; skip that signal then.
    old_exps = fo_old.loc[fo_old["FinInstrmTp"] == "STF", "XpryDt"].dropna()
    expiry_in_window = bool((old_exps < first_alive).any())
    if expiry_in_window:
        log.info("A futures expiry fell inside the %d-session window; multi-day OI build-up not scored", OI_DAYS)
    symbols = sorted(fut.index)
    log.info("%d F&O stocks in the bhavcopy", len(symbols))

    banned = ban_list(session) if as_of is None else set()

    tickers = [yahoo_symbol(s) for s in symbols] + [NIFTY]
    prices = load_prices(tickers)
    prices = prices[prices["Date"] <= pd.Timestamp(scan_day)]
    by_t = {t: g for t, g in prices.groupby("Ticker")}

    nifty = technicals(by_t[NIFTY]) if NIFTY in by_t else None
    nifty_ret20 = nifty["ret20"] if nifty else 0.0

    sto = fo[fo["FinInstrmTp"] == "STO"]
    sto_by = {s: g for s, g in sto.groupby("TckrSymb")}
    sto_prev = fo_prev[fo_prev["FinInstrmTp"] == "STO"]
    sto_prev_by = {s: g for s, g in sto_prev.groupby("TckrSymb")}

    liq_floor = fut["fut_turnover"].quantile(LIQUIDITY_DROP_PCT / 100)
    rows, skipped = [], {"banned": [], "thin": [], "no prices": []}
    for sym in symbols:
        if sym in banned:
            skipped["banned"].append(sym); continue
        f = fut.loc[sym]
        if not np.isfinite(f["fut_turnover"]) or f["fut_turnover"] < liq_floor:
            skipped["thin"].append(sym); continue
        t = technicals(by_t[yahoo_symbol(sym)]) if yahoo_symbol(sym) in by_t else None
        if t is None:
            skipped["no prices"].append(sym); continue
        spot = float(f["spot"])
        r = dict(t)
        r.update({
            "symbol": sym, "spot": spot, "lot": float(f["NewBrdLotQty"]),
            "fut_oi": float(f["fut_oi"]), "fut_turnover": float(f["fut_turnover"]),
            "rs20": t["ret20"] - nifty_ret20,
        })
        p1 = fut_prev["spot"].get(sym, np.nan)
        pn = fut_old["spot"].get(sym, np.nan)
        o1 = fut_prev["fut_oi"].get(sym, np.nan)
        on = fut_old["fut_oi"].get(sym, np.nan)
        r["px_chg_1d"] = spot / p1 - 1 if p1 and np.isfinite(p1) else 0.0
        r["px_chg_nd"] = spot / pn - 1 if pn and np.isfinite(pn) else 0.0
        r["oi_chg_1d"] = f["fut_oi"] / o1 - 1 if o1 and np.isfinite(o1) else 0.0
        r["oi_chg_nd"] = f["fut_oi"] / on - 1 if on and np.isfinite(on) else 0.0
        if expiry_in_window:
            r["oi_chg_nd"] = np.nan
        chain = {"pcr": np.nan, "call_wall": np.nan, "put_wall": np.nan,
                 "call_doi_near": 0.0, "put_doi_near": 0.0, "max_pain": np.nan}
        if sym in sto_by:
            exp = pick_expiry(sto_by[sym], scan_day)
            if exp is not None:
                chain = chain_view(sto_by[sym], spot, exp)
                r["opt_expiry"] = pd.Timestamp(exp).date()
                if sym in sto_prev_by and np.isfinite(chain["pcr"]):
                    base = p1 if p1 and np.isfinite(p1) else spot
                    prev_pcr = chain_view(sto_prev_by[sym], base, exp)["pcr"]
                    chain["pcr_chg"] = chain["pcr"] - prev_pcr if np.isfinite(prev_pcr) else np.nan
        r.update(chain)
        bs, btags, ss, stags = score(r)
        r.update({"bull_score": bs, "bull_why": ", ".join(btags),
                  "bear_score": ss, "bear_why": ", ".join(stags)})
        rows.append(r)

    if not rows:
        raise RuntimeError("No stock could be scored; see scanner.log.")
    allr = pd.DataFrame(rows)

    picks, poor_rr = [], 0
    for side, col, why in (("LONG", "bull_score", "bull_why"), ("SHORT", "bear_score", "bear_why")):
        cand = allr[allr[col] >= MIN_SCORE].copy()
        cand["_oi"] = cand["oi_chg_nd"].abs()
        cand = cand.sort_values([col, "vol_ratio", "_oi"], ascending=False)
        taken = 0
        for _, r in cand.iterrows():
            if taken >= TOP_N:
                break
            plan = trade_plan(r.to_dict(), side)
            if not np.isfinite(plan["rr"]) or plan["rr"] < 1.0:
                poor_rr += 1
                continue
            taken += 1
            picks.append({"side": side, "symbol": r["symbol"], "score": int(r[col]),
                          "close": r["close"], **plan, "lot": r["lot"],
                          "pcr": r["pcr"], "call_wall": r["call_wall"], "put_wall": r["put_wall"],
                          "why": r[why]})
    picks = pd.DataFrame(picks)

    # ------------------------------------------------------------- outputs
    os.makedirs(OUT_DIR, exist_ok=True)
    tag = f"{scan_day:%Y-%m-%d}"
    allr.round(4).to_csv(os.path.join(OUT_DIR, f"all_scores_{tag}.csv"), index=False)
    if len(picks):
        picks.round(2).to_csv(os.path.join(OUT_DIR, f"picks_{tag}.csv"), index=False)

    stale = int((allr["price_date"] < scan_day).sum())
    sides = set(picks["side"]) if len(picks) else set()
    lines = [f"NSE F&O scan for {scan_day:%d-%b-%Y}  ({len(allr)} stocks scored)"]
    if nifty:
        trend = ("uptrend" if nifty["close"] > nifty["ema20"] > nifty["ema50"]
                 else "downtrend" if nifty["close"] < nifty["ema20"] < nifty["ema50"] else "mixed")
        npcr = index_pcr(fo, scan_day)
        pcr_txt = f", PCR {npcr:.2f}" if np.isfinite(npcr) else ""
        lines.append(f"Nifty: {trend}, RSI {nifty['rsi']:.0f}{pcr_txt}")
        if trend == "downtrend" and "LONG" in sides:
            lines.append("Note: longs are against the Nifty trend today.")
        if trend == "uptrend" and "SHORT" in sides:
            lines.append("Note: shorts are against the Nifty trend today.")
    if expiry_in_window:
        lines.append(f"Expiry week: the {OI_DAYS}-day OI build-up signal is switched off today.")
    lines.append(f"Setups at {MIN_SCORE}+/10: {int((allr['bull_score'] >= MIN_SCORE).sum())} bullish, "
                 f"{int((allr['bear_score'] >= MIN_SCORE).sum())} bearish")
    if banned:
        lines.append("In F&O ban (skipped): " + ", ".join(sorted(banned)))
    if poor_rr:
        lines.append(f"Left out {poor_rr} setups whose nearest OI wall leaves less reward than risk.")
    if as_of is not None:
        lines.append("Past-date scan: today's ban list was not applied.")
    if stale:
        lines.append(f"Warning: Yahoo prices lag the bhavcopy for {stale} stocks; their technicals use the previous day.")

    for side in ("LONG", "SHORT"):
        sub = picks[picks["side"] == side] if len(picks) else picks
        lines.append("")
        lines.append("BULLISH (buy above trigger)" if side == "LONG" else "BEARISH (sell below trigger)")
        if not len(sub):
            lines.append("  none today")
            continue
        lines.append(f"  {'Symbol':<12}{'Score':>5}{'Close':>10}{'Trigger':>10}{'Stop':>10}{'Target':>10}"
                     f"{'R:R':>6}{'Risk/lot':>11}")
        for _, p in sub.iterrows():
            flag = " *" if np.isfinite(p["rr"]) and p["rr"] < MIN_RR else ""
            lines.append(f"  {p['symbol']:<12}{p['score']:>5}{p['close']:>10.1f}{p['trigger']:>10.1f}"
                         f"{p['stop']:>10.1f}{p['target']:>10.1f}{p['rr']:>6.1f}{p['risk_per_lot']:>11,.0f}{flag}")
            lines.append(f"  {'':<12}{p['why']}")
    lines.append("")
    lines.append(f"* reward-to-risk below {MIN_RR}. Stops are {ATR_STOP} ATR from the close; targets are "
                 f"{ATR_TARGET} ATR or the nearest OI wall.")
    lines.append("Mechanical screen, not advice. Check results dates, news and liquidity before trading.")
    text = "\n".join(lines)
    picks_file = os.path.join(OUT_DIR, f"picks_{tag}.txt")
    with open(picks_file, "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    LAST_RUN.update({"scan_day": str(scan_day), "picks_file": picks_file,
                     "bullish": picks[picks["side"] == "LONG"]["symbol"].tolist() if len(picks) else [],
                     "bearish": picks[picks["side"] == "SHORT"]["symbol"].tolist() if len(picks) else []})
    for k, v in skipped.items():
        if v:
            log.info("Skipped (%s): %s", k, ", ".join(v))
    return text


LAST_RUN: dict = {}


def write_status(ok: bool, error: str | None = None) -> None:
    """Write scans/last_run.json so other tools (and Claude) can tell if today's run worked."""
    import json

    data = {"run_at": datetime.now().isoformat(timespec="seconds"), "ok": ok, "error": error, **LAST_RUN}
    try:
        with open(os.path.join(OUT_DIR, "last_run.json"), "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1)
    except OSError:
        pass


def main() -> int:
    ap = argparse.ArgumentParser(description="NSE F&O daily scanner")
    ap.add_argument("--date", help="scan as of this past date (YYYY-MM-DD)")
    args = ap.parse_args()
    setup_logging()
    as_of = datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else None
    try:
        text = scan(as_of)
    except Exception as e:  # noqa: BLE001
        log.info("SCAN FAILED: %s", e)
        log.info(traceback.format_exc())
        print(f"\nScan failed: {e}\nDetails are in scans\\scanner.log")
        write_status(False, str(e))
        return 1
    print(text)
    log.info("SCAN OK")
    write_status(True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
