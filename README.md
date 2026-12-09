# NSE F&O daily scanner

Scans every NSE F&O stock after market close, scores each one bullish and bearish
using price trend, 20-day breakouts with volume, RSI, relative strength versus Nifty,
futures OI build-up and option-chain OI (put/call writing, OI walls), and turns the
best setups into options to sell. Data: NSE's free daily F&O bhavcopy and ban list,
plus Yahoo prices. The output lists options only; each contract is named in one
column, e.g. `RBLBANK 29DEC 390 PE`.

Option selling: for Nifty (weekly) and the best-scoring stocks (monthly), it picks an
OTM strike to sell at or beyond the OI wall, with |delta| 0.08 to 0.30, at least 1 ATR
from spot and enough volume and OI. Each line gives the sell price (closing premium),
a premium stop (Black-Scholes value if spot moves 1.5 ATR against you, kept between
1.5x and 3x the premium), a spot stop, a target at 50% decay, POP, IV and rupees per lot.
Puts are sold on bullish names, calls on bearish ones.

Prices: Yahoo first; any bar Yahoo is missing for a recent session is filled from NSE's
cash bhavcopy (stocks) and index close file (Nifty). If more than 10% of stocks still
have no price for the scan day, the run fails rather than print stale picks.

- Cloud / Linux: `./run_cloud.sh` (or `./run_cloud.sh --date 2026-11-20` for a past day)
- Windows: `run_scanner.bat` from a folder next to the TradingAgents `.venv`

Output goes to `scans/`: `picks_<date>.txt`, `options_<date>.csv`,
`all_scores_<date>.csv`, `last_run.json`, `scanner.log`.

Forward testing: `./run_cloud.sh --history history` also saves each day under
`history/<date>/` (`picks.txt`, `options.csv`, `all_scores.csv`, `last_run.json`) and
appends that day's option sells to `history/options_log.csv` (a rerun replaces the
day's rows). The scheduled cloud run commits `history/` to this repo every weekday.

Mechanical screen, not investment advice.

Live prices: `reprice.py` rebuilds the list at live premiums after the open.
`python3 reprice.py --list` prints the Zerodha symbols to quote (each option and its
underlying); save the quotes to `scans/live_quotes.json` (raw Kite quote response, or
compact `{"NFO:LTM26DEC4200PE": {"ltp": 41.2, "bid": 41.0, "time": "..."}}`), then run
`python3 reprice.py --history history`. Sell becomes the best bid (last price if no bid),
SL keeps the same multiple of the premium, Tgt keeps half, and lines are flagged when the
premium jumped more than 50% since the close, when spot is already past Spot SL, or when
the premium per lot falls below the minimum. Output: `scans/live_<date>.txt/.csv`,
`history/<date>/live.txt/.csv` and `history/live_log.csv`.
