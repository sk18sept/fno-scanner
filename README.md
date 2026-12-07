# NSE F&O daily scanner

Scans every NSE F&O stock after market close and ranks the strongest bullish and
bearish setups using price trend, 20-day breakouts with volume, RSI, relative
strength versus Nifty, futures OI build-up and option-chain OI (put/call writing,
OI walls). Data: NSE's free daily F&O bhavcopy and ban list, plus Yahoo prices.

Each pick comes with a trigger, ATR stop, target capped at the nearest OI wall,
reward-to-risk and rupee risk per lot.

- Cloud / Linux: `./run_cloud.sh` (or `./run_cloud.sh --date 2026-11-20` for a past day)
- Windows: `run_scanner.bat` from a folder next to the TradingAgents `.venv`

Output goes to `scans/`: `picks_<date>.txt`, `picks_<date>.csv`,
`all_scores_<date>.csv`, `last_run.json`, `scanner.log`.

Mechanical screen, not investment advice.
