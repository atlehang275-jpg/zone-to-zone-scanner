# Zone-to-zone scanner (GOLD + SILVER)

**Alerts only. This code never trades, never touches a broker, and uses no broker keys.**
Not financial advice - always confirm on your own chart.

## Rules (prop-challenge mode, 10 Dec 2026: limit orders at the zone edge, 1:5 minimum)
Alerts only. Never trades, no broker keys. Config constants sit at the top of `scanner.py`.
- **Instruments:** GOLD (`GC=F`) and SILVER (`SI=F`) via free `yfinance`. These are *futures* prices, offset from the CFD chart (GC=F is usually $20-25 above XAUUSD; SI=F is usually within a few cents to a dollar or so of XAGUSD).
- **Zones (15M, refined on 5M):** base candle(s) before a 15M impulse (> 1.5 ATR15). Only **untouched** zones formed in the last 16 h qualify. A 5M base inside the 15M zone, if there is one, becomes the refined zone.
- **Entry = exact LIMIT at the zone's near edge** (refined 5M zone if any, else the 15M zone): top edge for demand, bottom edge for supply. No confirmation candle is needed.
- **Stop** = just beyond the far edge + `STOP_BUFFER_ATR` (0.15 ATR15; allowed range 0.10-0.20). Sanity floor `MIN_STOP`: $1.00 on gold, $0.03 on silver (spread + slippage); the alert says when the floor was applied. Stops wider than 3 ATR15 are skipped. (The old 0.6 ATR minimum is gone.)
- **TP1** = the nearest *structural* level at >= `MIN_R_TP1` (5R): an opposing 1H/4H zone (near edge) or a swing high/low (1H pivots over 10 days, 15M pivots over 3 days). If the structure does not offer 5R the setup is skipped and the reason is logged. **Counter-bias** setups need >= 8R to TP1 and carry "⚠️ counter-bias, lower confidence".
- **TP2** aims for 10R: the 10R price, or the next structural level if that comes before 10R (then the actual R is shown). If TP1 is already 10R+, TP2 is n/a.
- **Bias (1H/4H only)** as before: EMA20 on 1H and 4H, 24h move, nearness to a fresh 1H/4H zone. HTF confluence is tagged when the 15M zone overlaps a same-type 1H/4H zone.
- **Lot size for $25 risk:** gold = 25 / (stop $ x 100); silver = 25 / (stop $ x 5,000), assuming 1 lot = 5,000 oz (check your broker's contract size). Rounded down to 0.01, minimum 0.01 (the alert says if the minimum lot risks more than $25).
- **Offset:** every SET LIMIT shows the futures-minus-spot offset and the levels shifted for his chart when a free source allows it. Gold: GC=F daily close minus a free daily XAU/USD snapshot (approximate, updates once a day; falls back to a typical $22). Silver: SI=F daily close minus a free daily XAG/USD snapshot from the same source (approximate; if unavailable the alert says to compare with your chart). No paid API.

### Alert lifecycle (deduped in `state.json`)
1. **SET LIMIT** when a qualifying zone forms (place the pending order now). Valid for 10 h or until 19:00 SAST, whichever is first. No new orders after 18:15 SAST.
2. **TRIGGERED** when a 5M bar taps the entry (the limit should be filled).
3. **INVALIDATED (cancel order)** if price reaches TP1 without tapping the entry, or a 5M candle gaps through and closes beyond the zone.
4. **EXPIRED (cancel order)** at the expiry time.
5. Stop / TP1 results are tracked silently (decisions log, evening wrap).
- **Challenge guards:** at most `MAX_TRIGGERS_PER_DAY` = 2 TRIGGERED alerts per SAST day, combined across gold and silver. After that, new SET LIMIT alerts are info only ("daily trade cap reached"), other pending limits get a cancel notice, and later taps are sent as "TAPPED - daily cap reached, do not take". At $25 risk, two losing trades cost $50 against his $150 daily / $500 total limits.
- Every skip, trigger, invalidation and result is logged with its reason in `decisions.md`. A Telegram send that fails is kept in an outbox and retried (dropped after 3 h).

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
- **Session open:** the first run at/after 09:00 SAST on a weekday sends gold and silver prices plus the number of fresh zones.
- **Session close:** the first run at/after 18:45 SAST sends a summary: runs that day, signals sent, notable skips.
- Both are deduped per SAST date with `state.json -> days[date].open_sent / close_sent`.
- Extra crons at 17:20 and 17:40 UTC (19:20 / 19:40 SAST) are backups for a delayed or dropped 19:00 close run. Once the summary is sent, later runs outside session exit immediately.

## Catch-up for delayed runs
GitHub scheduled runs are best-effort and can be late or skipped. Every pending/triggered order remembers the last 5M bar it checked (`checked`), and each run re-checks all 5M bars since then,
so a late run still detects taps, invalidations, stops and TP1 hits with their real bar times (TRIGGERED shows the tap time).

## Daily check-ins (added 8 Dec 2026)
Three check-ins every day, weekends included, each sent once per day (dedupe keys `state.json -> days[date].checkin_morning|midday|evening`).
Each is sent by the first run inside its one-hour window (e.g. 09:00-09:59 SAST), even when there are no signals.
- **09:00 SAST morning update:** gold and silver price, nearest fresh demand and supply zones with distance, live setups, today's bias.
- **15:00 SAST midday update:** same, plus signals triggered since the morning, and a note that New York opens 16:30 SAST.
- **19:00 SAST evening wrap:** the day's signals with results (TP hit / SL hit / open, judged on 1H bars) and zones to watch tomorrow. Replaces the old 18:45 close summary.
- **Weekends (Sat/Sun):** short "market closed, no scanning" version with last prices and key zones for the week. No signal scanning on weekends.

Check-in crons (every day): 07:00, 07:10, 07:25 UTC (09:00/09:10/09:25 SAST); 13:00, 13:10, 13:25 UTC (15:00/15:10/15:25 SAST);
17:00, 17:10, 17:25 UTC (19:00/19:10/19:25 SAST), plus 17:20 and 17:40 UTC Mon-Fri. The 15-minute weekday scan is unchanged.
Manual test: `workflow_dispatch` with input `checkin=morning|midday|evening` sends a sample (labelled "(sample)").
Bias is mechanical: last ~1 day of 1H closes vs the 20-period EMA, plus whether price is within 2 ATR of a fresh zone.

## Check-ins
Each check-in shows, per pair: price, 1H/4H bias, the nearest fresh HTF demand/supply (plus a nearer tested one), nearest 15M zones, and the pending limit orders. Samples never count as the day's real check-in.

## Tests and sample alerts
`python -m unittest discover -s tests -v` covers lot sizing, entry/stop/TP/RR rules, the invalidation rules, dedupe and the daily cap.
Manual run with `checkin=alerts` sends a SAMPLE SET LIMIT and TRIGGERED alert per pair (synthetic, never stored).

## Data limits
yfinance 5M history is about 60 days (the scanner pulls 10 days) and 15M is fine (15 days). 1H pulls 60 days. GitHub schedule runs on this repo have often been late or skipped, so a SET LIMIT can arrive well after the zone formed: check the alert's "Price now" line and the zone age before placing an order.

## Backtest (14 days to 10 Dec 2026, about 10 trading days, weekdays 09:00-19:00 SAST, 15-min steps)
18 SET LIMIT setups (US30 12, GOLD 6). 11 triggered: 1 TP1 win, 9 stops, 1 open; 4 invalidated, 1 expired, 1 tapped after the daily cap (1 info-only SET LIMIT).
Average -0.33R, total -3.3R, worst day -$50 at $25 risk. Tiny sample: this is a smoke test, not evidence of an edge. A 5R target needs only about a 17% win rate to break even; this sample won 1 in 10.

## Silver replaces US30 (12 Dec 2026)
US30 (`YM=F`, `^DJI`) is removed. SILVER (`SI=F`, Yahoo Finance COMEX silver futures, representing XAGUSD) is scanned alongside GOLD with the same rules.
Silver-specific settings: prices in alerts show 3 decimals (gold: 2), check-in prices 2 decimals and check-in zones 2 decimals (gold: 1 and 0), log lines 3 decimals,
stop sanity floor `MIN_STOP["SILVER"]` = $0.03, lot size assumes 5,000 oz per lot. Zone, proximity and stop-buffer rules are ATR-based, so they scale to silver automatically.
Old US30 lines in `decisions.md` / `state.json` are historical and are left as they are. The backtest above was run with GOLD + US30.
