"""NSE F&O daily scanner.

Scans every stock in NSE's F&O segment after market close and ranks the
strongest bullish and bearish setups. It combines:
  - price trend (20/50/200-day EMAs), 20-day breakout/breakdown with volume,
    RSI momentum and 20-day relative strength versus Nifty (from Yahoo prices)
  - futures open-interest build-up today and over the last few sessions
  - option-chain OI: put-call ratio, where fresh puts/calls are being written,
    the call OI wall above price and the put OI wall below it
    (all from NSE's free daily F&O bhavcopy)

Output: option-selling ideas (Nifty weekly and stock monthly OTM strikes at the OI
walls, with sell price, premium stop, spot stop and target), a short pick list of
spot setups with trigger, stop, target, reward-to-risk and rupee risk per lot, plus
CSVs of every stock's scores, in the scans folder.

These are mechanical screens, not advice. Check each pick before trading.

Usage:  python fno_scanner.py                 (latest available day)
        python fno_scanner.py --date 2026-11-20   (scan as of a past day)
"""
from __future__ import annotations

import argparse
import logging
import math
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
MAX_STALE_PCT = 10       # fail the run if more than this % of stocks have no price for the scan day

# Option selling
RISK_FREE = 0.065            # for Black-Scholes IV and delta
OPT_TOP_N = 6                # most stock option sells shown per side (puts, calls)
OPT_MIN_SCORE = 6            # out of 10
SKIP_RESULTS = True          # drop stock sells with a results board meeting before expiry (backtest Sep-Dec 2026)
EVENT_URL = ("https://www.nseindia.com/api/event-calendar?index=equities&from_date={a:%d-%m-%Y}"
             "&to_date={b:%d-%m-%Y}")
OPT_DELTA = (0.08, 0.30)     # sell strikes whose |delta| is in this range
OPT_MIN_ATR_OTM = 1.0        # strike at least this many ATRs away from spot
OPT_TARGET_KEEP = 0.5        # no profit target: once the premium trades at half, the SL moves to cost (CTC)
OPT_SL_MULT = (1.5, 3.0)     # premium stop kept between these multiples of the sell price
OPT_STOCK = {"min_dte": 7, "min_contracts": 100, "min_oi_lots": 100, "min_prem_lot": 3000}
OPT_INDEX = {"min_dte": 3, "min_contracts": 5000, "min_oi_lots": 5000, "min_prem_lot": 1500}

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "cache")
FO_DIR = os.path.join(CACHE, "fo")
CM_DIR = os.path.join(CACHE, "cm")
OUT_DIR = os.path.join(HERE, "scans")
PRICE_CACHE = os.path.join(CACHE, "prices.pkl")

FO_URL = "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d}_F_0000.csv.zip"
CM_URL = "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{d}_F_0000.csv.zip"
IDX_URL = "https://nsearchives.nseindia.com/content/indices/ind_close_all_{d}.csv"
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
    for folder in (FO_DIR, CM_DIR):
        if not os.path.isdir(folder):
            continue
        for name in os.listdir(folder):
            p = os.path.join(folder, name)
            try:
                if name.startswith(("fo_", "cm_", "idx_")) and os.path.getmtime(p) < cutoff:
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


def _cached_get(session, url: str, path: str, magic: bytes):
    """Download once and keep it; magic is how a good file starts (not an error page)."""
    if os.path.exists(path) and os.path.getsize(path) > 1000:
        with open(path, "rb") as f:
            return f.read()
    status, data = http_get(session, url)
    if not data or not data.startswith(magic):
        log.info("Could not fetch %s (HTTP %s)", url, status)
        return None
    with open(path, "wb") as f:
        f.write(data)
    return data


def nse_day_bars(session, d: date) -> pd.DataFrame:
    """One day's OHLCV from NSE: every equity from the cash bhavcopy, plus Nifty 50
    from the index close file. Used where Yahoo has no bar for that day."""
    import io

    os.makedirs(CM_DIR, exist_ok=True)
    cols = ["Ticker", "Open", "High", "Low", "Close", "Volume"]
    parts = []
    data = _cached_get(session, CM_URL.format(d=f"{d:%Y%m%d}"), os.path.join(CM_DIR, f"cm_{d:%Y%m%d}.csv.zip"), b"PK")
    if data:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            name = [n for n in z.namelist() if n.lower().endswith(".csv")][0]
            cm = pd.read_csv(z.open(name), low_memory=False)
        cm.columns = [str(c).strip() for c in cm.columns]
        cm = cm[cm["SctySrs"].astype(str).str.strip().isin(["EQ", "BE"])]
        cm = cm.drop_duplicates("TckrSymb")
        parts.append(pd.DataFrame({
            "Ticker": cm["TckrSymb"].astype(str).str.strip().map(yahoo_symbol),
            "Open": pd.to_numeric(cm["OpnPric"], errors="coerce"),
            "High": pd.to_numeric(cm["HghPric"], errors="coerce"),
            "Low": pd.to_numeric(cm["LwPric"], errors="coerce"),
            "Close": pd.to_numeric(cm["ClsPric"], errors="coerce"),
            "Volume": pd.to_numeric(cm["TtlTradgVol"], errors="coerce"),
        }))
    data = _cached_get(session, IDX_URL.format(d=f"{d:%d%m%Y}"), os.path.join(CM_DIR, f"idx_{d:%Y%m%d}.csv"), b"Index Name")
    if data:
        ix = pd.read_csv(io.BytesIO(data))
        ix.columns = [str(c).strip() for c in ix.columns]
        n50 = ix[ix["Index Name"].astype(str).str.strip().str.lower() == "nifty 50"]
        if len(n50):
            n = n50.iloc[0]
            parts.append(pd.DataFrame([{
                "Ticker": NIFTY, "Open": float(n["Open Index Value"]), "High": float(n["High Index Value"]),
                "Low": float(n["Low Index Value"]), "Close": float(n["Closing Index Value"]),
                "Volume": float(pd.to_numeric(n.get("Volume"), errors="coerce")),
            }]))
    if not parts:
        return pd.DataFrame(columns=cols)
    out = pd.concat(parts, ignore_index=True).dropna(subset=["Close"])
    return out[out["Close"] > 0]


def fill_missing_bars(session, prices: pd.DataFrame, tickers: list, days: list) -> tuple:
    """Yahoo often posts NSE's daily bar late or leaves it blank. For each recent trading
    day, add the bar from NSE's own files for every ticker that lacks it."""
    filled = []
    for d in sorted(days):
        ts = pd.Timestamp(d)
        have = set(prices.loc[prices["Date"] == ts, "Ticker"])
        known = set(prices.loc[prices["Date"] < ts, "Ticker"])
        need = [t for t in tickers if t not in have and t in known]
        if not need:
            continue
        bars = nse_day_bars(session, d)
        bars = bars[bars["Ticker"].isin(need)]
        if not len(bars):
            log.warning("NSE files for %s have none of the %d missing bars", d, len(need))
            continue
        bars = _typed(bars.assign(Date=ts)[["Date", "Ticker", "Open", "High", "Low", "Close", "Volume"]])
        prices = pd.concat([prices, bars], ignore_index=True)
        filled.append((d, len(bars)))
        log.info("Filled %d missing %s bars from NSE files: %s", len(bars), d, " ".join(bars["Ticker"]))
    prices = prices.sort_values(["Ticker", "Date"]).reset_index(drop=True)
    return prices, filled


# ----------------------------------------------------------------- bhavcopy
NUMERIC = ["StrkPric", "ClsPric", "PrvsClsgPric", "UndrlygPric", "OpnIntrst",
           "ChngInOpnIntrst", "TtlTradgVol", "TtlTrfVal", "NewBrdLotQty"]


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


def _as_dates(x):
    """One date type everywhere (pandas mixes datetime64[s], [ns] and object), so
    merges between the cache and fresh downloads never clash."""
    return pd.to_datetime(x).astype("datetime64[ns]")


def _typed(df: pd.DataFrame) -> pd.DataFrame:
    """Fixed column types, so concat with an empty frame never turns prices into objects."""
    df = df.copy()
    df["Date"] = _as_dates(df["Date"])
    df["Ticker"] = df["Ticker"].astype(str)
    for c in ("Open", "High", "Low", "Close", "Volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
    return df


def _empty_prices() -> pd.DataFrame:
    return _typed(pd.DataFrame(columns=["Date", "Ticker", "Open", "High", "Low", "Close", "Volume"]))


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
                "Date": _as_dates(idx.normalize()), "Ticker": t,
                "Open": sub["Open"].to_numpy(), "High": sub["High"].to_numpy(),
                "Low": sub["Low"].to_numpy(), "Close": sub["Close"].to_numpy(),
                "Volume": sub["Volume"].to_numpy() if "Volume" in sub else np.nan,
            })
            frames.append(part)
        time.sleep(1)
    if not frames:
        return _empty_prices()
    return _typed(pd.concat(frames, ignore_index=True))


def load_prices(tickers: list) -> pd.DataFrame:
    """Daily prices with a local cache, so each run only fetches the last few days."""
    os.makedirs(CACHE, exist_ok=True)
    today = date.today()
    cache = _empty_prices()
    if os.path.exists(PRICE_CACHE):
        try:
            cache = _typed(pd.read_pickle(PRICE_CACHE))
        except Exception as e:  # noqa: BLE001
            log.warning("Price cache unreadable (%s); fetching full history", e)
            cache = _empty_prices()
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
    new = _typed(pd.concat(parts, ignore_index=True)) if parts else _empty_prices()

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
        cache = _typed(pd.concat([cache, new], ignore_index=True))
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
    hv20 = float(np.log(c / c.shift(1)).iloc[-20:].std() * np.sqrt(252))
    i = -1
    return {
        "price_date": px["Date"].iloc[i].date(),
        "hv20": hv20,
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


# ----------------------------------------------------------------- option selling
_erf = np.vectorize(math.erf, otypes=[float])


def _ncdf(x):
    return 0.5 * (1.0 + _erf(np.asarray(x, dtype=float) / math.sqrt(2.0)))


def _d1d2(S, K, T, vol):
    T = np.maximum(np.asarray(T, dtype=float), 1e-6)
    vol = np.maximum(np.asarray(vol, dtype=float), 1e-4)
    sq = vol * np.sqrt(T)
    d1 = (np.log(np.asarray(S, dtype=float) / np.asarray(K, dtype=float)) + (RISK_FREE + 0.5 * vol ** 2) * T) / sq
    return d1, d1 - sq, T


def bs_price(S, K, T, vol, put: bool):
    d1, d2, T = _d1d2(S, K, T, vol)
    disc = np.asarray(K, dtype=float) * np.exp(-RISK_FREE * T)
    if put:
        return disc * _ncdf(-d2) - np.asarray(S, dtype=float) * _ncdf(-d1)
    return np.asarray(S, dtype=float) * _ncdf(d1) - disc * _ncdf(d2)


def implied_vol(price, S, K, T, put: bool):
    price = np.asarray(price, dtype=float)
    lo, hi = np.full(price.shape, 0.01), np.full(price.shape, 3.0)
    for _ in range(50):
        mid = (lo + hi) / 2
        over = bs_price(S, K, T, mid, put) > price
        hi, lo = np.where(over, mid, hi), np.where(over, lo, mid)
    iv = (lo + hi) / 2
    return np.where((iv < 0.02) | (iv > 2.9), np.nan, iv)


def _tick_size(symbol: str, spot: float) -> float:
    """NSE option tick: 0.01 for stock options whose underlying trades below Rs 250, else 0.05
    (NSE circular FAOP70382, from 3 Nov 2025, reset monthly). Index options stay at 0.05."""
    if symbol == "NIFTY" or not (spot > 0):
        return 0.05
    return 0.01 if spot < 250 else 0.05


def _tick(x: float, step: float = 0.05) -> float:
    """Snap a derived price (stop, target) to the contract's tick, at least one tick."""
    return max(step, round(round(x / step) * step, 2))


def results_calendar(start: date, end: date) -> dict | None:
    """Board meetings for results between start and end, {SYMBOL: [dates]}, from NSE's event
    calendar. None if NSE did not answer (the scan carries on and says so)."""
    import requests

    s = requests.Session()
    s.trust_env = True
    s.headers.update({**UA, "Accept": "application/json,*/*", "Accept-Language": "en-US,en;q=0.9"})
    try:
        s.get("https://www.nseindia.com/", timeout=30)
        time.sleep(0.6)
        r = s.get(EVENT_URL.format(a=start, b=end), timeout=60,
                  headers={"Referer": "https://www.nseindia.com/companies-listing/corporate-filings-event-calendar"})
        rows = r.json() if r.status_code == 200 else None
    except Exception as e:  # noqa: BLE001
        log.info("event calendar failed: %s", e)
        return None
    if not isinstance(rows, list):
        return None
    cal: dict = {}
    for e in rows:
        text = f"{e.get('purpose', '')} {e.get('bm_desc', '')}".lower()
        if "result" not in text:
            continue
        try:
            d = datetime.strptime(str(e.get("date")), "%d-%b-%Y").date()
        except ValueError:
            continue
        cal.setdefault(str(e.get("symbol", "")).upper(), []).append(d)
    return cal


def expiry_with_min_dte(o: pd.DataFrame, today: date, min_dte: int):
    for e in sorted(o["XpryDt"].dropna().unique()):
        if (pd.Timestamp(e) - pd.Timestamp(today)).days >= min_dte:
            return pd.Timestamp(e)
    return None


def best_short_option(o: pd.DataFrame, info: dict, put: bool, today: date, lim: dict,
                      bias_pts: int, bias_txt: str, flow_pt: bool, flow_txt: str,
                      lot_by_exp: dict = None):
    """Pick the best OTM strike to sell on one side of one underlying's chain.

    Score out of 10: direction (0-2), strike at or beyond the OI wall (2), wall still
    being added to (1), fresh writing at the strike (1), POP 80%+ (1), IV rich versus
    20-day realised vol (1), 1.5+ ATR from spot (1), stock-level put/call writing (1).
    """
    exp = expiry_with_min_dte(o, today, lim["min_dte"])
    if exp is None:
        return None
    typ = "PE" if put else "CE"
    spot, atr, hv = info["spot"], info["atr"], info.get("hv20", np.nan)
    # Lot of the futures contract with the same expiry (lot sizes differ by series).
    lot = info["lot"] if lot_by_exp is None else lot_by_exp.get(pd.Timestamp(exp), np.nan)
    ch = o[(o["XpryDt"] == exp) & (o["OptnTp"] == typ)]
    side = ch[ch["StrkPric"] < spot] if put else ch[ch["StrkPric"] > spot]
    if side.empty or not (np.isfinite(atr) and atr > 0 and np.isfinite(lot) and lot > 0):
        return None
    by_k = side.groupby("StrkPric").agg(oi=("OpnIntrst", "sum"), doi=("ChngInOpnIntrst", "sum"))
    wall = float(by_k["oi"].idxmax()) if by_k["oi"].max() > 0 else np.nan
    wall_doi = float(by_k.loc[wall, "doi"]) if np.isfinite(wall) else 0.0

    c = side[(side["TtlTradgVol"] >= lim["min_contracts"]) & (side["OpnIntrst"] / lot >= lim["min_oi_lots"])
             & (side["ClsPric"] > 0)].copy()
    if c.empty:
        return None
    T = (exp - pd.Timestamp(today)).days / 365.0
    K, P = c["StrkPric"].to_numpy(float), c["ClsPric"].to_numpy(float)
    iv = implied_vol(P, spot, K, T, put)
    d1, d2, _ = _d1d2(spot, K, T, np.nan_to_num(iv, nan=0.3))
    c["iv"] = iv
    c["delta"] = np.abs(_ncdf(d1) - 1.0) if put else _ncdf(d1)
    c["pop"] = _ncdf(d2) if put else _ncdf(-d2)
    c["dist_atr"] = np.abs(spot - K) / atr
    c["prem_lot"] = P * lot
    c = c[c["iv"].notna() & c["delta"].between(*OPT_DELTA) & (c["dist_atr"] >= OPT_MIN_ATR_OTM)
          & (c["prem_lot"] >= lim["min_prem_lot"])]
    if c.empty:
        return None

    def score_row(r):
        s, why = bias_pts, [bias_txt] if bias_txt else []
        beyond = np.isfinite(wall) and (r["StrkPric"] <= wall if put else r["StrkPric"] >= wall)
        if beyond:
            s += 2
            why.append(f"{'below put' if put else 'above call'} wall {wall:g}")
            if wall_doi > 0:
                s += 1; why.append("wall still growing")
        if r["ChngInOpnIntrst"] > 0:
            s += 1; why.append("fresh writing at strike")
        if r["pop"] >= 0.80:
            s += 1
        if np.isfinite(hv) and hv > 0 and r["iv"] >= 1.2 * hv:
            s += 1; why.append(f"IV {r['iv']:.0%} vs HV {hv:.0%}")
        if r["dist_atr"] >= 1.5:
            s += 1
        why.append(f"{r['dist_atr']:.1f} ATR OTM")
        if flow_pt:
            s += 1; why.append(flow_txt)
        return s, ", ".join(why)

    scored = c.apply(score_row, axis=1, result_type="expand")
    c["score"], c["why"] = scored[0].astype(int), scored[1]
    r = c.sort_values(["score", "prem_lot"], ascending=False).iloc[0]

    # The exchange's closing price is already on a valid tick: keep it exactly.
    step = _tick_size(info["symbol"], spot)
    k, p, v = float(r["StrkPric"]), round(float(r["ClsPric"]), 2), float(r["iv"])
    # Exit if spot moves 1.5 ATR against the position (never past the strike).
    spot_sl = max(spot - ATR_STOP * atr, k) if put else min(spot + ATR_STOP * atr, k)
    t1 = max(T - 1 / 365.0, 1 / 365.0)
    adverse = float(bs_price(spot_sl, k, t1, v * (1.1 if put else 1.0), put))  # puts get an IV bump in a fall
    sl = max(_tick(min(max(adverse, OPT_SL_MULT[0] * p), OPT_SL_MULT[1] * p), step), round(p + step, 2))
    tgt = _tick(p * OPT_TARGET_KEEP, step)
    return {"symbol": info["symbol"], "type": typ, "strike": k, "expiry": exp.date(), "dte": int(T * 365),
            "spot": spot, "sell": p, "sl": sl, "tgt": tgt, "spot_sl": spot_sl, "pop": float(r["pop"]),
            "delta": float(r["delta"]), "iv": v, "hv20": hv, "lot": lot, "prem_lot": p * lot,
            "risk_lot": (sl - p) * lot, "score": int(r["score"]), "oi_strike": float(r["OpnIntrst"]),
            "contracts": float(r["TtlTradgVol"]), "why": r["why"]}


_KITE_MONTH = "123456789OND"


def kite_symbol(o: dict, index_expiries: list) -> str:
    """Zerodha tradingsymbol: monthly 'LTM26DEC4200PE', Nifty weekly 'NIFTY26D1525400PE'."""
    e = pd.Timestamp(o["expiry"])
    tail = f"{o['strike']:g}{o['type']}"
    if o["symbol"] == "NIFTY":
        same_month = [x for x in index_expiries if x.year == e.year and x.month == e.month]
        if same_month and e < max(same_month):
            return f"NIFTY{e:%y}{_KITE_MONTH[e.month - 1]}{e.day:02d}{tail}"
    return f"{o['symbol']}{e:%y}{e:%b}".upper() + tail


def contract_name(o: dict) -> str:
    """e.g. 'RBLBANK 29DEC 390 PE'."""
    return f"{o['symbol']} {o['expiry']:%d%b}".upper() + f" {o['strike']:g} {o['type']}"


def option_lines(rows: list) -> list:
    out = [f"  {'Contract':<28}{'Sc':>3}{'Sell':>8}{'SL':>8}{'CTC at':>8}{'Spot SL':>9}{'POP':>5}"
           f"{'Prem/lot':>10}{'Risk/lot':>10}"]
    for o in rows:
        out.append(f"  {contract_name(o):<28}{o['score']:>3}{o['sell']:>8.2f}{o['sl']:>8.2f}{o['tgt']:>8.2f}"
                   f"{o['spot_sl']:>9.1f}{o['pop']:>5.0%}{o['prem_lot']:>10,.0f}{o['risk_lot']:>10,.0f}")
        out.append(f"    {o['why']}")
    return out


def save_history(root: str, tag: str, text: str, opt_all: list, allr: pd.DataFrame) -> None:
    """Keep every day's output in history/ (committed to git) for forward testing."""
    day_dir = os.path.join(root, tag)
    os.makedirs(day_dir, exist_ok=True)
    with open(os.path.join(day_dir, "picks.txt"), "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    allr.round(4).to_csv(os.path.join(day_dir, "all_scores.csv"), index=False)
    opts = pd.DataFrame(opt_all)
    if len(opts):
        opts.insert(0, "scan_day", tag)
        front = ["scan_day", "contract"]
        opts = opts[front + [c for c in opts.columns if c not in front]].round(4)
        opts.to_csv(os.path.join(day_dir, "options.csv"), index=False)
    log_path = os.path.join(root, "options_log.csv")
    old = pd.read_csv(log_path) if os.path.exists(log_path) else pd.DataFrame()
    if len(old) and "scan_day" in old.columns:
        old = old[old["scan_day"].astype(str) != tag]  # a rerun replaces that day's rows
    merged = pd.concat([old, opts], ignore_index=True) if len(opts) else old
    if len(merged):
        merged.to_csv(log_path, index=False)


# ----------------------------------------------------------------- main scan
def scan(as_of: date | None, history: str | None = None) -> str:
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
    prices, filled = fill_missing_bars(session, prices, tickers, [d for d, _ in files])
    by_t = {t: g for t, g in prices.groupby("Ticker")}

    nifty = technicals(by_t[NIFTY]) if NIFTY in by_t else None
    if nifty is None or nifty["price_date"] < scan_day:
        raise RuntimeError(f"No Nifty price for {scan_day} from Yahoo or NSE's index file; "
                           "not printing picks built on stale prices.")
    nifty_ret20 = nifty["ret20"]
    trend = ("uptrend" if nifty["close"] > nifty["ema20"] > nifty["ema50"]
             else "downtrend" if nifty["close"] < nifty["ema20"] < nifty["ema50"] else "mixed")

    sto = fo[fo["FinInstrmTp"] == "STO"]
    sto_by = {s: g for s, g in sto.groupby("TckrSymb")}
    # Lot size per symbol and expiry, from its futures (STF) and Nifty index futures (IDF) rows.
    lots_by_exp = {}
    for (sym_, exp_), lot_ in (fo[fo["FinInstrmTp"].isin(["STF", "IDF"])]
                               .groupby(["TckrSymb", "XpryDt"])["NewBrdLotQty"].first().items()):
        if pd.notna(lot_) and pd.notna(exp_):
            lots_by_exp.setdefault(sym_, {})[pd.Timestamp(exp_)] = float(lot_)
    sto_prev = fo_prev[fo_prev["FinInstrmTp"] == "STO"]
    sto_prev_by = {s: g for s, g in sto_prev.groupby("TckrSymb")}

    liq_floor = fut["fut_turnover"].quantile(LIQUIDITY_DROP_PCT / 100)
    rows, opt_rows, skipped = [], [], {"banned": [], "thin": [], "no prices": [], "stale prices": []}
    for sym in symbols:
        if sym in banned:
            skipped["banned"].append(sym); continue
        f = fut.loc[sym]
        if not np.isfinite(f["fut_turnover"]) or f["fut_turnover"] < liq_floor:
            skipped["thin"].append(sym); continue
        t = technicals(by_t[yahoo_symbol(sym)]) if yahoo_symbol(sym) in by_t else None
        if t is None:
            skipped["no prices"].append(sym); continue
        if t["price_date"] < scan_day:
            skipped["stale prices"].append(sym); continue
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
        if sym in sto_by:
            for put in (True, False):
                main_s, other_s = (bs, ss) if put else (ss, bs)
                if main_s < 5 or other_s > 3:
                    continue
                flow = "put writing" if put else "call writing"
                o = best_short_option(sto_by[sym], r, put, scan_day, OPT_STOCK, 2 if main_s >= 7 else 1,
                                      f"{'bull' if put else 'bear'} {main_s}/10",
                                      flow in (btags if put else stags), flow,
                                      lot_by_exp=lots_by_exp.get(sym, {}))
                if o:
                    opt_rows.append(o)
        r.update({"bull_score": bs, "bull_why": ", ".join(btags),
                  "bear_score": ss, "bear_why": ", ".join(stags)})
        rows.append(r)

    stale = len(skipped["stale prices"])
    if stale > MAX_STALE_PCT / 100 * len(symbols):
        raise RuntimeError(f"{stale} stocks have no price for {scan_day} from Yahoo or NSE's cash bhavcopy; "
                           "not printing picks built on stale prices.")
    if not rows:
        raise RuntimeError("No stock could be scored; see scanner.log.")
    allr = pd.DataFrame(rows)

    # Option selling: Nifty weekly (both sides) plus the best stock puts and calls.
    npcr = index_pcr(fo, scan_day)
    idx_opts = []
    ido = fo[(fo["FinInstrmTp"] == "IDO") & (fo["TckrSymb"] == "NIFTY")]
    und = ido.loc[ido["UndrlygPric"] > 0, "UndrlygPric"]
    if len(und):
        info = {"symbol": "NIFTY", "spot": float(und.iloc[0]), "atr": nifty["atr"],
                "lot": float(ido["NewBrdLotQty"].iloc[0]), "hv20": nifty["hv20"]}
        for put in (True, False):
            good, bad = ("uptrend", "downtrend") if put else ("downtrend", "uptrend")
            bias = 2 if trend == good else 0 if trend == bad else 1
            flow = np.isfinite(npcr) and (npcr >= 1.0 if put else npcr <= 0.8)
            o = best_short_option(ido, info, put, scan_day, OPT_INDEX, bias, f"Nifty {trend}",
                                  bool(flow), f"PCR {npcr:.2f}", lot_by_exp=lots_by_exp.get("NIFTY", {}))
            if o:
                idx_opts.append(o)
    results_note, dropped = "", []
    if SKIP_RESULTS and opt_rows:
        last_exp = max(o["expiry"] for o in opt_rows)
        cal = results_calendar(scan_day + timedelta(days=1), last_exp)
        if cal is None:
            results_note = "Results calendar unavailable from NSE today: check results dates yourself."
        else:
            keep = []
            for o in opt_rows:
                hit = [d for d in cal.get(o["symbol"], []) if scan_day < d <= o["expiry"]]
                if hit:
                    o["results"] = min(hit)
                    dropped.append(o)
                else:
                    keep.append(o)
            opt_rows = keep
    stock_opts = {}
    for typ in ("PE", "CE"):
        cand = [o for o in opt_rows if o["type"] == typ and o["score"] >= OPT_MIN_SCORE]
        cand.sort(key=lambda o: (o["score"], o["pop"] * o["prem_lot"]), reverse=True)
        stock_opts[typ] = cand[:OPT_TOP_N]
    opt_all = idx_opts + stock_opts["PE"] + stock_opts["CE"]
    nifty_exps = [pd.Timestamp(x) for x in sorted(ido["XpryDt"].dropna().unique())]
    for o in opt_all:
        o["contract"] = contract_name(o)
        o["kite_symbol"] = "NFO:" + kite_symbol(o, nifty_exps)
        o["spot_symbol"] = "NSE:NIFTY 50" if o["symbol"] == "NIFTY" else f"NSE:{o['symbol']}"

    # ------------------------------------------------------------- outputs
    os.makedirs(OUT_DIR, exist_ok=True)
    tag = f"{scan_day:%Y-%m-%d}"
    allr.round(4).to_csv(os.path.join(OUT_DIR, f"all_scores_{tag}.csv"), index=False)
    if opt_all:
        pd.DataFrame(opt_all).round(4).to_csv(os.path.join(OUT_DIR, f"options_{tag}.csv"), index=False)

    lines = [f"NSE F&O scan for {scan_day:%d-%b-%Y}  ({len(allr)} stocks scored)"]
    pcr_txt = f", PCR {npcr:.2f}" if np.isfinite(npcr) else ""
    lines.append(f"Nifty: {trend}, RSI {nifty['rsi']:.0f}{pcr_txt}")
    if expiry_in_window:
        lines.append(f"Expiry week: the {OI_DAYS}-day OI build-up signal is switched off today.")
    if banned:
        lines.append("In F&O ban (skipped): " + ", ".join(sorted(banned)))
    if as_of is not None:
        lines.append("Past-date scan: today's ban list was not applied.")
    if stale:
        lines.append(f"Skipped {stale} stocks with no price for {scan_day:%d-%b}: " + ", ".join(skipped["stale prices"]))

    lines.append("")
    lines.append("OPTION SELLING (sell at or above Sell; hold to expiry; exit at SL or if spot crosses Spot SL)")
    for title, grp in (("Nifty weekly", idx_opts), ("Stock puts, monthly", stock_opts["PE"]),
                       ("Stock calls, monthly", stock_opts["CE"])):
        lines.append(f" {title}:")
        if grp:
            lines.extend(option_lines(grp))
        else:
            lines.append("  none today")
    lines.append(f"Sell = {scan_day:%d-%b} closing premium, so recheck at the open. SL is the premium if spot "
                 f"moves {ATR_STOP} ATR against you. No target: once the premium trades at CTC at (half), move the SL to "
                 "your sell price from the next session, not intraday. "
                 "POP is the model chance of expiring worthless. Check margin before selling.")

    shown = [o for o in dropped if o["score"] >= OPT_MIN_SCORE]
    if shown:
        shown.sort(key=lambda o: o["results"])
        lines.append("Left out, results before expiry: " + ", ".join(
            f"{o['symbol']} {o['type']} ({o['results']:%d %b})" for o in shown[:12])
            + (f" and {len(shown) - 12} more" if len(shown) > 12 else ""))
    if results_note:
        lines.append(results_note)
    lines.append("Mechanical screen, not advice. Check news and liquidity before trading.")
    text = "\n".join(lines)
    picks_file = os.path.join(OUT_DIR, f"picks_{tag}.txt")
    with open(picks_file, "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    LAST_RUN.update({"scan_day": str(scan_day), "picks_file": picks_file,
                     "option_sells": [f"{o['contract']} @{o['sell']:.2f} SL{o['sl']:.2f} CTC{o['tgt']:.2f}"
                                      for o in opt_all],
                     "prices_filled_from_nse": sum(n for _, n in filled),
                     "results_skipped": len(dropped), "results_calendar": not results_note})
    for k, v in skipped.items():
        if v:
            log.info("Skipped (%s): %s", k, ", ".join(v))
    if history:
        save_history(history, tag, text, opt_all, allr)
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
    ap.add_argument("--history", help="also save the output under this folder (e.g. history) for forward testing")
    args = ap.parse_args()
    setup_logging()
    as_of = datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else None
    try:
        text = scan(as_of, args.history)
    except Exception as e:  # noqa: BLE001
        log.info("SCAN FAILED: %s", e)
        log.info(traceback.format_exc())
        print(f"\nScan failed: {e}\nDetails are in scans\\scanner.log")
        write_status(False, str(e))
        return 1
    print(text)
    log.info("SCAN OK")
    write_status(True)
    if args.history and LAST_RUN.get("scan_day"):
        import shutil

        shutil.copy(os.path.join(OUT_DIR, "last_run.json"),
                    os.path.join(args.history, LAST_RUN["scan_day"], "last_run.json"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
