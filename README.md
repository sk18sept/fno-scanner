# NSE F&O daily scanner

Scans every NSE F&O stock after market close and ranks the strongest bullish and
bearish setups using price trend, 20-day breakouts with volume, RSI, relative
strength versus Nifty, futures OI build-up and option-chain OI (put/call writing,
OI walls). Data: NSE's free daily F&O bhavcopy and ban list, plus Yahoo prices.

Each pick comes with a trigger, ATR stop, target capped at the nearest OI wall,
reward-to-risk and rupee risk per lot.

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

Output goes to `scans/`: `picks_<date>.txt`, `picks_<date>.csv`, `options_<date>.csv`,
`all_scores_<date>.csv`, `last_run.json`, `scanner.log`.

Mechanical screen, not investment advice.
