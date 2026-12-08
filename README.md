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

## Session messages (added 8 Dec 2026)
- **Session open:** the first run at/after 09:00 SAST on a weekday sends gold and US30 prices plus the number of fresh zones.
- **Session close:** the first run at/after 18:45 SAST sends a summary: runs that day, signals sent, notable skips.
- Both are deduped per SAST date with `state.json -> days[date].open_sent / close_sent`.
- Extra crons at 17:20 and 17:40 UTC (19:20 / 19:40 SAST) are backups for a delayed or dropped 19:00 close run. Once the summary is sent, later runs outside session exit immediately.

## Catch-up for delayed runs
GitHub scheduled runs are best-effort and can be late or skipped. Each run checks the 5M bars since the previous run
(at least 30 min, at most 3 h) for zone touches, and widens the 15M/5M confirmation window to match. Entry is the latest price.
If price has already left the zone, the alert says it is a late/catch-up setup. If price is already beyond the stop, the setup is skipped.

## Daily check-ins (added 8 Dec 2026)
Three check-ins every day, weekends included, each sent once per day (dedupe keys `state.json -> days[date].checkin_morning|midday|evening`).
Each is sent by the first run inside its one-hour window (e.g. 09:00-09:59 SAST), even when there are no signals.
- **09:00 SAST morning update:** gold and US30 price, nearest fresh demand and supply zones with distance, live setups, today's bias.
- **15:00 SAST midday update:** same, plus signals triggered since the morning, and a note that New York opens 16:30 SAST.
- **19:00 SAST evening wrap:** the day's signals with results (TP hit / SL hit / open, judged on 1H bars) and zones to watch tomorrow. Replaces the old 18:45 close summary.
- **Weekends (Sat/Sun):** short "market closed, no scanning" version with last prices and key zones for the week. No signal scanning on weekends.

Check-in crons (every day): 07:00, 07:10, 07:25 UTC (09:00/09:10/09:25 SAST); 13:00, 13:10, 13:25 UTC (15:00/15:10/15:25 SAST);
17:00, 17:10, 17:25 UTC (19:00/19:10/19:25 SAST), plus 17:20 and 17:40 UTC Mon-Fri. The 15-minute weekday scan is unchanged.
Manual test: `workflow_dispatch` with input `checkin=morning|midday|evening` sends a sample (labelled "(sample)").
Bias is mechanical: last ~1 day of 1H closes vs the 20-period EMA, plus whether price is within 2 ATR of a fresh zone.
