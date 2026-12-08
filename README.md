# Zone-to-zone scanner (GOLD + US30)

**Signals only. This code never trades, never touches a broker, and uses no broker keys.**
Not financial advice - always confirm on your own chart.

## Rules
- **Instruments:** GOLD (`GC=F`) and US30 (`YM=F`) only, via free `yfinance` (no key).
  These are *futures* prices, so levels are offset from broker spot (CFD) prices. Adjust levels on your chart.
- **Zones (1H and 4H; 4H resampled from 1H):** the base candle(s) (up to 3 small-body candles, body <= 0.6 ATR)
  right before an impulse candle with body > 1.5 x ATR(14). Zone = high-low of the base. Demand if the impulse is up, supply if down.
- **Fresh:** a zone is fresh until price first returns to it (checked with completed 1H bars; a touch within the last 3 hours still counts as the current touch). Zones closed through are dropped.
- **Trigger:** current price (latest 5M close) inside a fresh zone.
- **Confirmation (inside the zone):** engulfing candle, pin bar (rejection wick >= 2x body), or break of structure away from the zone.
  Needs **15M confirmation + 5M agreement**, or a **clear 5M BOS**.
- **Signal:** entry at current price, stop beyond the far side of the zone + 0.3 x ATR(1H), target at the next opposing zone (zone to zone). **RR < 2 is skipped.**
- **Dedupe:** one alert per zone (`state.json`, committed back by the workflow).
- **Logs:** every decision, including skips and waits with reasons, goes to `decisions.md`; sent signals to `signals.md`.

## Cadence
GitHub Actions, every 15 min, Mon-Fri, 09:00-19:00 SAST (cron is UTC: `*/15 7-16` + `0 17`). The repo is public, so Actions minutes are free.
Manual runs (`workflow_dispatch`, `force` input defaults to true) bypass the session check. GitHub cron can run a few minutes late.
A "Zone-to-zone scanner online" message is sent the first time a run succeeds.

## Setup
Repo secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`. Nothing else. Never commit secrets (this repo is public).

## Tuning
All thresholds are constants at the top of `scanner.py`: `IMPULSE_ATR`, `BASE_BODY_ATR`, `BASE_MAX`, `ZONE_MAX_ATR`,
`STOP_BUFFER_ATR`, `MIN_RR`, `PIN_WICK_BODY`, `TOUCH_WINDOW_H`, `ZONE_MAX_AGE_D`, `BOS_LOOKBACK`, `SESSION`.
Lower `IMPULSE_ATR` / `MIN_RR` for more signals, raise for fewer, higher-quality ones. Check `decisions.md` to see why setups were skipped.

## Known limits
Yahoo data can be delayed or occasionally unavailable (run logs a skip and retries next run). Zone detection is mechanical and
will not match every zone you would draw by hand. Public repo: signals and decisions are visible to anyone. GitHub pauses scheduled
workflows after 60 days of repo inactivity (state commits normally keep it active; re-enable in the Actions tab if needed).
