#!/usr/bin/env python3
"""Zone-to-zone limit-order alert scanner for GOLD (GC=F) and SILVER (SI=F). ALERTS ONLY - never trades, no broker keys.

Zones are found on 15M and refined on 5M. Every qualifying zone becomes a pending LIMIT order at the zone's near edge
(SET LIMIT -> TRIGGERED / INVALIDATED / EXPIRED). 1H/4H are used for bias, confluence and structural targets only.
Prop-challenge mode: reward:risk >= 1:5 (aim 1:10), max 2 TRIGGERED alerts a day, lot size for a fixed $ risk.
"""
import json, math, os, sys, time, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone
import pandas as pd
import yfinance as yf

# ---------------- tunables (see README) ----------------
SYMBOLS = {"GOLD": "GC=F", "SILVER": "SI=F"}
IMPULSE_ATR = 1.5        # impulse candle body must exceed this x ATR(14) of the zone's own timeframe
BASE_BODY_ATR = 0.6      # base candle body must be <= this x ATR
BASE_MAX = 3             # max base candles before the impulse
ZONE_MAX_ATR = 1.5       # skip zones wider than this x ATR
STOP_BUFFER_ATR = 0.15   # stop buffer beyond the far edge, x ATR(15M). Allowed range 0.10-0.20
MIN_STOP = {"GOLD": 1.0, "SILVER": 0.03}   # sanity floor on stop distance ($ on gold and silver): spread + slippage
MAX_RISK_ATR = 3.0       # stops wider than this x ATR(15M) are skipped
MIN_R_TP1 = 5.0          # TP1 must be at least this many R away AND at a structural level
MIN_R_TP1_COUNTER = 8.0  # counter-bias setups need this many R to TP1
TARGET_R_TP2 = 10.0      # TP2 aims for this many R
TOUCH_WINDOW_H = 3       # 1H/4H zone stays "fresh" if first touched within this many hours
TAP_WINDOW_MIN = 120     # (15M zone classification window, used for the check-in "fresh" lists)
ZONE_MAX_AGE_D = {"1H": 20, "4H": 45, "15M": 8, "5M": 8}
ZONE_MAX_AGE_FOR_ORDER_H = 16   # only zones formed within this many hours get a SET LIMIT
ORDER_MAX_AGE_H = 10     # a pending limit expires this long after SET LIMIT (or at session end, whichever is first)
NO_NEW_ORDERS_AFTER = (18, 15)  # SAST: no new SET LIMIT after this (we stop monitoring at 19:00)
MAX_ENTRY_DISTANCE_ATR = 10.0   # skip zones whose entry is further than this x ATR(15M) from price
PIVOT_1H_N, PIVOT_15M_N = 2, 3  # bars each side for swing highs/lows
PIVOT_1H_DAYS, PIVOT_15M_DAYS = 10, 3
# prop challenge guards
RISK_USD = 25.0          # risk per trade for lot sizing
MIN_LOT = 0.01
GOLD_USD_PER_POINT_PER_LOT = 100.0   # gold: 1.00 price move x 1 lot = $100
SILVER_USD_PER_POINT_PER_LOT = 5000.0  # silver: 1.00 price move x 1 lot (5,000 oz) = $5,000 (check your broker)
MAX_TRIGGERS_PER_DAY = 2             # combined across GOLD + SILVER, SAST day
DAILY_LOSS_LIMIT_USD, TOTAL_LOSS_LIMIT_USD = 150, 500   # his challenge limits (info only; 2 x $25 max/day is well inside)
USD_PER_POINT_PER_LOT = {}   # filled below from the per-instrument constants
GOLD_OFFSET_TYPICAL = 22.0           # fallback: GC=F is typically ~$20-25 above spot XAUUSD
OUTBOX_MAX_AGE_MIN = 180             # an alert that could not be delivered is dropped after this long
SESSION = (9, 19)        # SAST hours, Mon-Fri
CATCHUP_MIN_MIN = 30     # always check at least the last 30 min of 5M bars
CATCHUP_MAX_MIN = 180    # never look back more than 3 h
LOG_MAX_LINES = 1500
# per-instrument display: price decimals in alerts, decimals in logs, lot-size unit label, spot instrument name
PRICE_DECIMALS = {"GOLD": 2, "SILVER": 3}
LOG_DECIMALS = {"GOLD": 2, "SILVER": 3}
CHECKIN_PRICE_DECIMALS = {"GOLD": 1, "SILVER": 2}
CHECKIN_ZONE_DECIMALS = {"GOLD": 0, "SILVER": 2}
LOT_UNIT = {"GOLD": "$100/pt/lot", "SILVER": "$5,000/pt/lot (5,000 oz) assumed"}
OFFSET_NOTE = {"GOLD": " (GC=F is usually $20-25 above XAUUSD).", "SILVER": "."}
USD_PER_POINT_PER_LOT.update({"GOLD": GOLD_USD_PER_POINT_PER_LOT, "SILVER": SILVER_USD_PER_POINT_PER_LOT})

SAST = timezone(timedelta(hours=2))
UTC = timezone.utc
FORCE = os.getenv("FORCE", "").lower() in ("1", "true", "yes")
EVENT = os.getenv("GITHUB_EVENT_NAME", "")
DISCLAIMER = "Alert only, not financial advice. Confirm on your chart before acting."
DEC_FILE, SIG_FILE, STATE_FILE = "decisions.md", "signals.md", "state.json"
NOW = datetime.now(UTC)
decisions = []


def now_sast():
    return NOW.astimezone(SAST).strftime("%Y-%m-%d %H:%M SAST")


def decide(sym, msg):
    line = f"- {now_sast()} | {sym} | {msg}"
    decisions.append(line)
    print(line, flush=True)


# ---------------- data ----------------
def fetch(ticker, interval, period):
    for i in range(3):
        try:
            d = yf.Ticker(ticker).history(period=period, interval=interval, auto_adjust=False)
            if d is not None and len(d):
                d = d[["Open", "High", "Low", "Close"]].dropna()
                d.index = d.index.tz_convert(UTC)
                return d
        except Exception as e:
            print("fetch error", ticker, interval, type(e).__name__)
        time.sleep(2 * (i + 1))
    return None


def completed(df, minutes):
    """drop the in-progress bar"""
    if df is None or not len(df):
        return df
    if df.index[-1] + timedelta(minutes=minutes) > NOW:
        return df.iloc[:-1]
    return df


def resample_4h(h1):
    return h1.resample("4h", origin="start_day", offset="1h").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna()


def atr(df, n=14):
    pc = df["Close"].shift()
    tr = pd.concat([df.High - df.Low, (df.High - pc).abs(), (df.Low - pc).abs()], axis=1).max(axis=1)
    return tr.rolling(n).mean()


# ---------------- zones ----------------
def find_zones(df, tf, bar_minutes, ref=None):
    """Base candle(s) before an impulse candle. Returns list of dicts. Age is measured from `ref` (default NOW)."""
    ref = ref or NOW
    max_age = ref - timedelta(days=ZONE_MAX_AGE_D[tf])
    df = df[df.index >= max_age - timedelta(minutes=bar_minutes * 30)]
    zones, a = [], atr(df)
    for i in range(15, len(df)):
        t = df.index[i]
        if t < max_age or pd.isna(a.iloc[i - 1]):
            continue
        o, c, av = df.Open.iloc[i], df.Close.iloc[i], a.iloc[i - 1]
        body = abs(c - o)
        if body < IMPULSE_ATR * av:
            continue
        up = c > o
        base = []
        j = i - 1
        while j >= 0 and len(base) < BASE_MAX:
            if abs(df.Close.iloc[j] - df.Open.iloc[j]) <= BASE_BODY_ATR * av:
                base.append(j); j -= 1
            else:
                break
        if not base:
            continue
        hi, lo = max(df.High.iloc[k] for k in base), min(df.Low.iloc[k] for k in base)
        if hi - lo > ZONE_MAX_ATR * av:
            continue
        if up and c <= hi:      # impulse must leave the zone
            continue
        if not up and c >= lo:
            continue
        zones.append({"id": f"{tf}|{'D' if up else 'S'}|{t.strftime('%Y%m%d%H%M')}", "tf": tf,
                      "type": "demand" if up else "supply", "hi": float(hi), "lo": float(lo),
                      "formed_end": t + timedelta(minutes=bar_minutes), "ts": t})
    return zones


def classify(zones, h1):
    """1H/4H zones: fresh / broken using completed 1H bars (a touch within the last TOUCH_WINDOW_H hours still counts as fresh)."""
    cutoff = NOW - timedelta(hours=TOUCH_WINDOW_H)
    for z in zones:
        after = h1[(h1.index >= z["formed_end"])]
        old = after[after.index + timedelta(hours=1) <= cutoff]
        z["fresh"] = not ((old.Low <= z["hi"]) & (old.High >= z["lo"])).any()
        z["broken"] = bool((after.Close < z["lo"]).any()) if z["type"] == "demand" else bool((after.Close > z["hi"]).any())
    return zones


def classify15(zones, m15, m5, window_min):
    """15M zones: tap = first bar overlapping the zone after it formed (15M bars before the 5M data starts, 5M bars after).
    Fresh = never tapped, or first tapped within window_min."""
    cutoff = NOW - timedelta(minutes=window_min)
    m5_start = m5.index[0]
    for z in zones:
        a15 = m15[(m15.index >= z["formed_end"]) & (m15.index + timedelta(minutes=15) <= m5_start)]
        a5 = m5[m5.index >= z["formed_end"]]
        taps = [d.index[0] for d in (a15[(a15.Low <= z["hi"]) & (a15.High >= z["lo"])],
                                     a5[(a5.Low <= z["hi"]) & (a5.High >= z["lo"])]) if len(d)]
        z["tap"] = taps[0] if taps else None
        z["untouched"] = z["tap"] is None
        z["fresh"] = z["untouched"] or z["tap"] >= cutoff
        c = pd.concat([a15.Close, a5.Close])
        z["broken"] = bool((c < z["lo"]).any()) if z["type"] == "demand" else bool((c > z["hi"]).any())
    return zones


def refine_5m(z15, zones5, a15):
    """Latest 5M same-type zone sitting inside the 15M zone, formed around the 15M impulse. None if absent."""
    tol = 0.05 * a15
    c = [q for q in zones5 if q["type"] == z15["type"]
         and z15["ts"] - timedelta(minutes=60) <= q["ts"] <= z15["ts"] + timedelta(minutes=15)
         and q["lo"] >= z15["lo"] - tol and q["hi"] <= z15["hi"] + tol and q["hi"] > q["lo"]]
    return max(c, key=lambda q: q["ts"]) if c else None


# ---------------- bias (1H/4H only) ----------------
def htf_bias(h1, h4, price, a1, htf_live):
    score, why = 0, []
    if h1 is not None and len(h1) > 30:
        e1 = float(h1.Close.ewm(span=20).mean().iloc[-1])
        score += 1 if price > e1 else -1
        why.append("1H " + ("above" if price > e1 else "below") + " EMA20")
        d1 = price - float(h1.Close.iloc[-25])
        if abs(d1) > 0.3 * a1:
            score += 1 if d1 > 0 else -1
            why.append(f"24h {d1:+.0f}")
    if h4 is not None and len(h4) > 25:
        e4 = float(h4.Close.ewm(span=20).mean().iloc[-1])
        score += 1 if price > e4 else -1
        why.append("4H " + ("above" if price > e4 else "below") + " EMA20")
    near = None
    for z in htf_live:
        if z["lo"] <= price <= z["hi"]:
            d = 0
        elif price > z["hi"]:
            d = price - z["hi"]
        else:
            d = z["lo"] - price
        if d <= 1.5 * a1 and (near is None or d < near[0]):
            near = (d, z)
    if near:
        z = near[1]
        score += 1 if z["type"] == "demand" else -1
        why.append(("at " if near[0] == 0 else "near ") + f"{z['tf']} {z['type']}")
    label = "bullish" if score >= 2 else "bearish" if score <= -2 else "neutral"
    return {"label": label, "score": score, "why": ", ".join(why)}



# ---------------- context ----------------
def build_context(name, h1, m15, m5, window_min):
    """Everything derived from the data: price, ATRs, HTF zones, 15M zones, 5M zones, bias."""
    last = m5.index[-1]
    ref = min(NOW, last + timedelta(minutes=5))
    h4 = resample_4h(h1)
    h4 = h4[h4.index + timedelta(hours=4) <= NOW]
    price = float(m5.Close.iloc[-1])
    a1 = float(atr(h1).iloc[-1])
    a15 = float(atr(m15).iloc[-1])
    htf = classify(find_zones(h4, "4H", 240, ref) + find_zones(h1, "1H", 60, ref), h1)
    htf_live = [z for z in htf if not z["broken"]]
    z15 = classify15(find_zones(m15, "15M", 15, ref), m15, m5, window_min)
    z5 = find_zones(m5, "5M", 5, ref)
    return {"price": price, "a1": a1, "a15": a15, "htf": htf, "htf_live": htf_live, "z15": z15,
            "z15_live": [z for z in z15 if not z["broken"]], "z5": z5,
            "bias": htf_bias(h1, h4, price, a1, htf_live), "h4": h4}


# ---------------- structure, targets, sizing ----------------
def pivots(df, n, days, kind):
    """Swing highs ('high') or lows ('low') as (price, time), confirmed by n bars each side, over the last `days`."""
    if df is None or len(df) < 2 * n + 1:
        return []
    d = df[df.index >= df.index[-1] - timedelta(days=days)]
    col = d.High if kind == "high" else d.Low
    out = []
    for i in range(n, len(d) - n):
        w = col.iloc[i - n:i + n + 1]
        v = col.iloc[i]
        if (kind == "high" and v == w.max()) or (kind == "low" and v == w.min()):
            out.append((float(v), d.index[i]))
    return out


def structural_levels(direction, entry, htf_live, h1, m15):
    """Real structure beyond the entry in the trade direction: opposing 1H/4H zones (near edge) and swing highs/lows.
    Returns [(price, label)] nearest first."""
    lv = []
    for z in htf_live:
        if direction == "long" and z["type"] == "supply" and z["lo"] > entry:
            lv.append((z["lo"], f"{z['tf']} supply"))
        if direction == "short" and z["type"] == "demand" and z["hi"] < entry:
            lv.append((z["hi"], f"{z['tf']} demand"))
    kind, word = ("high", "high") if direction == "long" else ("low", "low")
    for df, n, days, tf in ((h1, PIVOT_1H_N, PIVOT_1H_DAYS, "1H"), (m15, PIVOT_15M_N, PIVOT_15M_DAYS, "15M")):
        for p, _ in pivots(df, n, days, kind):
            if (direction == "long" and p > entry) or (direction == "short" and p < entry):
                lv.append((p, f"{tf} swing {word}"))
    lv.sort(key=lambda x: abs(x[0] - entry))
    out = []
    for p, lab in lv:            # drop near-duplicate levels
        if not out or abs(p - out[-1][0]) > 1e-9 + 0.0002 * abs(p):
            out.append((p, lab))
    return out


def select_targets(direction, entry, stop_dist, levels, min_r):
    """TP1 = nearest structural level with R >= min_r. TP2 aims at TARGET_R_TP2.
    Returns (dict | None, reason_if_none)."""
    sgn = 1 if direction == "long" else -1
    R = lambda p: abs(p - entry) / stop_dist
    if not levels:
        return None, "no structural level (opposing 1H/4H zone or swing) beyond the entry"
    tp1 = next((l for l in levels if R(l[0]) >= min_r), None)
    if tp1 is None:
        far = max(levels, key=lambda l: R(l[0]))
        return None, f"structure does not offer {min_r:g}R (farthest level {far[1]} at {R(far[0]):.1f}R, nearest {R(levels[0][0]):.1f}R)"
    r1 = R(tp1[0])
    t = {"tp1": tp1[0], "tp1_src": tp1[1], "r1": r1, "tp2": None, "tp2_src": None, "r2": None}
    if r1 >= TARGET_R_TP2:
        return t, None
    price10 = entry + sgn * TARGET_R_TP2 * stop_dist
    nxt = next((l for l in levels if R(l[0]) >= r1 + 1.0), None)
    if nxt is None:
        t.update(tp2=price10, tp2_src="10R target (no structure beyond TP1)", r2=TARGET_R_TP2)
    elif R(nxt[0]) >= TARGET_R_TP2:
        t.update(tp2=price10, tp2_src=f"10R target (next structure {nxt[1]} at {R(nxt[0]):.1f}R)", r2=TARGET_R_TP2)
    else:
        t.update(tp2=nxt[0], tp2_src=nxt[1], r2=R(nxt[0]))
    return t, None


def lot_size(sym, stop_dist):
    """Lots for RISK_USD: gold = risk / (stop $ x 100), silver = risk / (stop $ x 5,000). Floored to 0.01, minimum 0.01."""
    per = USD_PER_POINT_PER_LOT.get(sym, GOLD_USD_PER_POINT_PER_LOT)
    lots = math.floor(RISK_USD / (stop_dist * per) * 100 + 1e-9) / 100
    min_applied = lots < MIN_LOT
    lots = max(lots, MIN_LOT)
    return round(lots, 2), lots * stop_dist * per, min_applied


def overlaps(a, b):
    return not (a["hi"] < b["lo"] or a["lo"] > b["hi"])


def build_order(sym, z, ref5, ctx, h1, m15, now):
    """Turn a fresh untouched 15M zone into a pending limit order. Returns (order | None, code, reason)."""
    direction = "long" if z["type"] == "demand" else "short"
    price, a15, bias = ctx["price"], ctx["a15"], ctx["bias"]
    base = ref5 or z
    if direction == "long":
        entry, far = base["hi"], base["lo"]
        sl = far - STOP_BUFFER_ATR * a15
    else:
        entry, far = base["lo"], base["hi"]
        sl = far + STOP_BUFFER_ATR * a15
    if (direction == "long" and price <= entry) or (direction == "short" and price >= entry):
        return None, "side", f"price {price:.2f} is already at/through the limit level {entry:.2f}"
    if abs(price - entry) > MAX_ENTRY_DISTANCE_ATR * a15:
        return None, "far", f"entry {entry:.2f} is more than {MAX_ENTRY_DISTANCE_ATR:g} ATR15 from price {price:.2f}"
    stop_dist = abs(entry - sl)
    floor = MIN_STOP[sym]
    floor_applied = False
    if stop_dist < floor:
        stop_dist, floor_applied = floor, True
        sl = entry - floor if direction == "long" else entry + floor
    if stop_dist > MAX_RISK_ATR * a15:
        return None, "wide", f"stop {stop_dist:.2f} is wider than {MAX_RISK_ATR:g} ATR15 ({a15:.2f})"
    counter = (direction == "long" and bias["label"] == "bearish") or (direction == "short" and bias["label"] == "bullish")
    need = MIN_R_TP1_COUNTER if counter else MIN_R_TP1
    levels = structural_levels(direction, entry, ctx["htf_live"], h1, m15)
    t, why = select_targets(direction, entry, stop_dist, levels, need)
    if t is None:
        return None, "r", why + (f" (counter-bias, needs {need:g}R)" if counter else f" (needs {need:g}R)")
    lots, risk, min_applied = lot_size(sym, stop_dist)
    conf = [h for h in ctx["htf_live"] if h["type"] == z["type"] and overlaps(h, z)]
    exp = min(now + timedelta(hours=ORDER_MAX_AGE_H),
              now.astimezone(SAST).replace(hour=SESSION[1], minute=0, second=0, microsecond=0))
    o = {"id": f"{sym}|{z['id']}", "sym": sym, "dir": direction, "z_id": z["id"], "z_lo": z["lo"], "z_hi": z["hi"],
         "ref_lo": ref5["lo"] if ref5 else None, "ref_hi": ref5["hi"] if ref5 else None,
         "entry": entry, "sl": sl, "stop_dist": stop_dist, "floor_applied": floor_applied,
         "tp1": t["tp1"], "tp1_src": t["tp1_src"], "r1": t["r1"], "tp2": t["tp2"], "tp2_src": t["tp2_src"], "r2": t["r2"],
         "lots": lots, "risk_usd": risk, "lot_min_applied": min_applied,
         "bias": bias["label"], "bias_why": bias["why"], "counter": counter,
         "confluence": (f"{conf[0]['tf']} {conf[0]['type']} {conf[0]['lo']:.{CHECKIN_ZONE_DECIMALS.get(sym, 0)}f}-{conf[0]['hi']:.{CHECKIN_ZONE_DECIMALS.get(sym, 0)}f}" if conf else None),
         "price_at_set": price, "created": now.isoformat(), "expires_at": exp.astimezone(UTC).isoformat(),
         "checked": None, "status": "pending", "info_only": False}
    return o, None, None


# ---------------- order lifecycle ----------------
TERMINAL = ("invalidated", "expired", "sl", "tp1", "tapped_capped", "info")


def _close_trade(o, res, ts):
    o["status"] = res
    o["result_ts"] = ts.isoformat()
    o["r_result"] = -1.0 if res == "sl" else o["r1"]


def advance_order(o, m5, now):
    """Walk completed 5M bars after o['checked']. Mutates o; returns events [{kind, ts, reason}].
    pending : bar low <= entry (long) / high >= entry (short) -> TRIGGERED (and SL on the same bar if the stop is also hit)
              TP1 reached without tapping the entry -> INVALIDATED; a candle that gaps past and closes beyond the zone -> INVALIDATED
    triggered: SL hit -> sl (same-bar SL+TP1 counts as SL); TP1 hit -> tp1
    pending past expires_at -> EXPIRED."""
    ev = []
    long = o["dir"] == "long"
    chk = pd.Timestamp(o["checked"]) if o.get("checked") else None
    exp = datetime.fromisoformat(o["expires_at"])
    bars = m5 if chk is None else m5[m5.index > chk]
    for ts, b in bars.iterrows():
        if o["status"] == "pending" and ts >= exp:
            break
        if o["status"] == "pending":
            tapped = b.Low <= o["entry"] if long else b.High >= o["entry"]
            reached = b.High >= o["tp1"] if long else b.Low <= o["tp1"]
            through = b.Close < o["z_lo"] if long else b.Close > o["z_hi"]
            gapped = b.Open < o["z_lo"] if long else b.Open > o["z_hi"]
            if tapped and through and gapped:
                o["status"] = "invalidated"
                ev.append({"kind": "INVALIDATED", "ts": ts, "reason": "a 5M candle gapped through and closed beyond the zone"})
            elif tapped:
                o["status"], o["trig_ts"] = "triggered", ts.isoformat()
                ev.append({"kind": "TRIGGERED", "ts": ts})
                if (b.Low <= o["sl"]) if long else (b.High >= o["sl"]):
                    _close_trade(o, "sl", ts); ev.append({"kind": "SL", "ts": ts})
            elif reached:
                o["status"] = "invalidated"
                ev.append({"kind": "INVALIDATED", "ts": ts, "reason": "price reached TP1 without tapping the entry"})
            elif through:
                o["status"] = "invalidated"
                ev.append({"kind": "INVALIDATED", "ts": ts, "reason": "a 5M candle closed through the zone"})
        elif o["status"] == "triggered":
            sl_hit = b.Low <= o["sl"] if long else b.High >= o["sl"]
            tp_hit = b.High >= o["tp1"] if long else b.Low <= o["tp1"]
            if sl_hit:
                _close_trade(o, "sl", ts); ev.append({"kind": "SL", "ts": ts})
            elif tp_hit:
                _close_trade(o, "tp1", ts); ev.append({"kind": "TP1", "ts": ts})
        o["checked"] = ts.isoformat()
        if o["status"] in TERMINAL:
            break
    if o["status"] == "pending" and now >= exp:
        o["status"] = "expired"
        ev.append({"kind": "EXPIRED", "ts": now})
    return ev


def process(state, snaps, cands, now, allow_create):
    """Advance all open orders, apply the daily TRIGGERED cap, then create new orders from `cands`.
    Returns messages to send: [{key, kind, oid, ...}]. Dedupe of sends is handled by the outbox (state['sent'])."""
    msgs = []
    orders = state.setdefault("orders", {})
    events = []
    for oid, o in orders.items():
        if o["status"] in ("pending", "triggered"):
            sn = snaps.get(o["sym"])
            if not sn or sn.get("m5") is None:
                continue
            for e in advance_order(o, sn["m5"], now):
                e["oid"] = oid
                events.append(e)
    events.sort(key=lambda e: e["ts"])
    for e in events:
        o = orders[e["oid"]]
        label = f"{o['sym']} {'BUY' if o['dir'] == 'long' else 'SELL'} LIMIT {o['entry']:.2f}"
        tsl = e["ts"].astimezone(SAST).strftime("%a %H:%M SAST")
        if e["kind"] == "TRIGGERED":
            dkey = e["ts"].astimezone(SAST).date()
            day = day_state(state, dkey)
            if day.get("triggered", 0) >= MAX_TRIGGERS_PER_DAY:
                o["status"] = "tapped_capped"
                decide(o["sym"], f"TAPPED {label} at {tsl} but daily trade cap ({MAX_TRIGGERS_PER_DAY}) already reached - info only, do not take")
                msgs.append({"key": f"TAPCAP|{o['id']}", "kind": "TAPCAP", "oid": o["id"], "ts": e["ts"].isoformat()})
                continue
            day["triggered"] = day.get("triggered", 0) + 1
            o["trig_day"] = dkey.isoformat()
            o["trade_no"] = day["triggered"]
            day.setdefault("signals", []).append(
                f"{o['sym']} {'BUY' if o['dir'] == 'long' else 'SELL'} @ {o['entry']:.2f} SL {o['sl']:.2f} TP1 {o['tp1']:.2f} ({o['r1']:.1f}R)")
            decide(o["sym"], f"TRIGGERED {label} at {tsl} (trade {day['triggered']}/{MAX_TRIGGERS_PER_DAY} today)")
            msgs.append({"key": f"TRIG|{o['id']}", "kind": "TRIGGERED", "oid": o["id"], "ts": e["ts"].isoformat()})
            if day["triggered"] >= MAX_TRIGGERS_PER_DAY:
                others = [x for x in orders.values() if x["status"] == "pending" and not x.get("info_only") and x["id"] != o["id"]]
                decide("ALL", f"daily trade cap reached ({MAX_TRIGGERS_PER_DAY}/{MAX_TRIGGERS_PER_DAY}); {len(others)} other pending limit(s) to cancel")
                msgs.append({"key": f"CAP|{dkey.isoformat()}", "kind": "CAP", "oid": None, "date": dkey.isoformat(),
                             "pending": [x["id"] for x in others]})
        elif e["kind"] in ("INVALIDATED",):
            decide(o["sym"], f"INVALIDATED {label}: {e['reason']}")
            msgs.append({"key": f"INV|{o['id']}", "kind": "INVALIDATED", "oid": o["id"], "reason": e["reason"]})
        elif e["kind"] == "EXPIRED":
            decide(o["sym"], f"EXPIRED {label} (not tapped before {datetime.fromisoformat(o['expires_at']).astimezone(SAST):%H:%M} SAST)")
            msgs.append({"key": f"EXP|{o['id']}", "kind": "EXPIRED", "oid": o["id"]})
        elif e["kind"] in ("SL", "TP1"):
            decide(o["sym"], f"RESULT {label}: {'stop hit, -1R' if e['kind'] == 'SL' else 'TP1 hit, +%.1fR' % o['r1']} at {tsl}")
    if allow_create:
        today = day_state(state, now.astimezone(SAST).date())
        capped = today.get("triggered", 0) >= MAX_TRIGGERS_PER_DAY
        for c in sorted(cands, key=lambda c: (c["counter"], -c["r1"])):
            if c["id"] in orders:
                continue
            c["info_only"] = capped
            sn = snaps.get(c["sym"])
            c["checked"] = sn["m5"].index[-1].isoformat() if sn and sn.get("m5") is not None and len(sn["m5"]) else now.isoformat()
            if capped:
                c["status"] = "info"
            orders[c["id"]] = c
            decide(c["sym"], f"SET LIMIT {c['dir'].upper()} {c['entry']:.2f} SL {c['sl']:.2f} TP1 {c['tp1']:.2f} ({c['r1']:.1f}R)"
                             f" bias {c['bias']}" + (" COUNTER-BIAS" if c["counter"] else "")
                             + (" HTF-confluence" if c["confluence"] else "")
                             + (" - INFO ONLY, daily trade cap reached" if capped else ""))
            msgs.append({"key": f"SET|{c['id']}", "kind": "SET", "oid": c["id"]})
    return msgs


# ---------------- context + scan ----------------
def log_once(state, key, sym, msg):
    sk = state.setdefault("skip_log", {})
    if key in sk:
        return
    sk[key] = NOW.isoformat()
    decide(sym, msg)


def scan(name, ticker, state):
    """Fetch data, build zones, return ([candidate orders], ok, snap). Does not touch state['orders']."""
    cands = []
    h1 = fetch(ticker, "1h", "60d")
    m15 = fetch(ticker, "15m", "15d")
    m5 = fetch(ticker, "5m", "10d")
    if h1 is None or m15 is None or m5 is None:
        decide(name, "SKIP data unavailable from Yahoo Finance (will retry next run)")
        return cands, False, None
    h1, m15, m5 = completed(h1, 60), completed(m15, 15), completed(m5, 5)
    last = m5.index[-1]
    ctx = build_context(name, h1, m15, m5, TAP_WINDOW_MIN)
    price, a15, bias = ctx["price"], ctx["a15"], ctx["bias"]
    snap = {"price": price, "stale": False, "last": f"{last.astimezone(SAST):%a %H:%M} SAST", "h1": h1, "m5": m5,
            "atr1": ctx["a1"], "atr15": a15, "bias": bias, "htf": ctx["htf_live"], "z15": ctx["z15_live"],
            "setups": [], "fresh": sum(1 for z in ctx["z15_live"] if z["fresh"])}
    if NOW - last > timedelta(minutes=90):
        decide(name, f"SKIP market looks closed/stale (last 5M bar {last.astimezone(SAST):%a %H:%M} SAST)")
        snap["stale"] = True
        return cands, True, snap
    z15 = ctx["z15_live"]
    ld = LOG_DECIMALS.get(name, 2)
    decide(name, f"price {price:.{ld}f} | ATR15 {a15:.{ld}f} | bias {bias['label']} ({bias['why']}) | 15M zones: "
                 f"{sum(1 for z in z15 if z['untouched'])} untouched, {sum(1 for z in z15 if not z['untouched'])} tapped, "
                 f"{len(ctx['z15']) - len(z15)} broken | HTF live {len(ctx['htf_live'])}")
    for z in z15:
        oid = f"{name}|{z['id']}"
        if oid in state.get("orders", {}) or not z["untouched"]:
            continue
        age_h = (NOW - z["formed_end"]).total_seconds() / 3600
        if age_h > ZONE_MAX_AGE_FOR_ORDER_H:
            continue
        o, code, why = build_order(name, z, refine_5m(z, ctx["z5"], a15), ctx, h1, m15, NOW)
        zl = f"15M {z['type']} {z['lo']:.{ld}f}-{z['hi']:.{ld}f}"
        if o is None:
            log_once(state, f"{oid}|{code}", name, f"SKIP {zl}: {why}")
            continue
        cands.append(o)
    return cands, True, snap


# ---------------- telegram ----------------
def telegram(text):
    t, c = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (t and c):
        print("telegram: secrets not set"); return False
    ok = False
    for attempt in range(3):          # retry transient network errors (not HTTP rejections)
        try:
            req = urllib.request.Request(f"https://api.telegram.org/bot{t}/sendMessage",
                                         data=json.dumps({"chat_id": c, "text": text}).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                ok = bool(json.loads(r.read()).get("ok"))
            break
        except urllib.error.HTTPError as e:
            print("telegram HTTP", e.code)
            break
        except Exception as e:
            print("telegram error", type(e).__name__)
            time.sleep(2 * (attempt + 1))
    print(f"telegram ok={ok}")
    return ok


# ---------------- state / logs ----------------
def load_state():
    try:
        s = json.load(open(STATE_FILE))
    except Exception:
        s = {}
    s.setdefault("alerted", {}); s.setdefault("online_sent", False)
    s.setdefault("orders", {}); s.setdefault("sent", {}); s.setdefault("outbox", []); s.setdefault("skip_log", {})
    cut = (NOW - timedelta(days=30)).isoformat()
    s["skip_log"] = {k: v for k, v in s["skip_log"].items() if v >= cut}
    s["orders"] = {k: o for k, o in s["orders"].items()
                   if o["status"] in ("pending", "triggered") or o["created"] >= cut}
    return s


def write_logs(state, texts):
    json.dump(state, open(STATE_FILE, "w"), indent=1, sort_keys=True)
    old = []
    if os.path.exists(DEC_FILE):
        old = [l for l in open(DEC_FILE).read().splitlines() if l.startswith("- ")]
    lines = (old + decisions)[-LOG_MAX_LINES:]
    open(DEC_FILE, "w").write("# Decision log (every scan decision, newest last)\n\n" + "\n".join(lines) + "\n")
    if not os.path.exists(SIG_FILE):
        open(SIG_FILE, "w").write("# Alerts sent (limit-order alerts only - no trades are placed)\n\n")
    if texts:
        with open(SIG_FILE, "a") as f:
            for t in texts:
                f.write(f"## {now_sast()}\n```\n{t}\n```\n\n")


def day_state(state, d):
    days = state.setdefault("days", {})
    for k in [k for k in days if k < (d - timedelta(days=30)).isoformat()]:
        del days[k]
    return days.setdefault(d.isoformat(), {"runs": 0, "signals": [], "skips": [], "open_sent": False, "close_sent": False})


# ---------------- spot offset (free sources only) ----------------
_offset_cache = {}


def _get_json(url, timeout=10):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "zone-scanner/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception:
        return None


def spot_offset(sym):
    """(offset futures-minus-spot, label) or (None, reason). GOLD: GC=F daily close minus a free daily XAU/USD snapshot
    (currency-api, no key; approximate, updates once a day). SILVER: SI=F minus the free daily XAG/USD snapshot, same way."""
    if sym in _offset_cache:
        return _offset_cache[sym]
    res = (None, "not available")
    try:
        if sym == "GOLD":
            j = _get_json("https://latest.currency-api.pages.dev/v1/currencies/xau.json")
            spot, d = float(j["xau"]["usd"]), j["date"]
            fut = yf.Ticker("GC=F").history(period="7d", interval="1d")
            row = fut[[str(i.date()) == d for i in fut.index]]
            if len(row) and 5 <= float(row.Close.iloc[-1]) - spot <= 60:
                res = (float(row.Close.iloc[-1]) - spot, f"approx, from daily spot snapshot {d}")
            else:
                res = (GOLD_OFFSET_TYPICAL, "typical value, live spot not available")
        else:
            j = _get_json("https://latest.currency-api.pages.dev/v1/currencies/xag.json")
            spot, d = float(j["xag"]["usd"]), j["date"]
            fut = yf.Ticker("SI=F").history(period="7d", interval="1d")
            row = fut[[str(i.date()) == d for i in fut.index]]
            if len(row) and abs(float(row.Close.iloc[-1]) - spot) <= 0.05 * spot:
                res = (float(row.Close.iloc[-1]) - spot, f"approx, from daily spot snapshot {d}")
            else:
                res = (None, "no reliable spot snapshot now - compare with your chart")
    except Exception:
        pass
    _offset_cache[sym] = res
    return res


# ---------------- alert text ----------------
def _fmtp(sym, v):
    return f"{v:.{PRICE_DECIMALS.get(sym, 2)}f}"


def _stop_txt(o):
    return f"${o['stop_dist']:.{PRICE_DECIMALS.get(o['sym'], 2)}f}"


def _head(o):
    return f"{o['sym']} {'BUY' if o['dir'] == 'long' else 'SELL'} LIMIT"


def build_message(kind, o, state=None, extra=None):
    n = lambda v: _fmtp(o["sym"], v)
    side = "below" if o["dir"] == "long" else "above"
    if kind == "SET":
        L = [f"{'🟢' if o['dir'] == 'long' else '🔴'} SET LIMIT - {_head(o)}"]
        if o["counter"]:
            L.append("⚠️ counter-bias, lower confidence")
        if o.get("info_only"):
            L.append(f"ℹ️ INFO ONLY - daily trade cap reached ({MAX_TRIGGERS_PER_DAY}/{MAX_TRIGGERS_PER_DAY}). Do not place.")
        L.append(f"Entry (limit) {n(o['entry'])}")
        L.append(f"SL {n(o['sl'])}  (stop {_stop_txt(o)})" + (" - sanity floor applied (spread+slippage)" if o["floor_applied"] else ""))
        L.append(f"TP1 {n(o['tp1'])}  = {o['r1']:.1f}R  ({o['tp1_src']})")
        if o["tp2"] is not None:
            L.append(f"TP2 {n(o['tp2'])}  = {o['r2']:.1f}R  ({o['tp2_src']})")
        else:
            L.append("TP2 n/a (TP1 is already 10R+)")
        unit = LOT_UNIT.get(o["sym"], "$100/pt/lot")
        L.append(f"Lot for ${RISK_USD:g} risk: {o['lots']:.2f} (about ${o['risk_usd']:.1f} risk, {unit})"
                 + (" - minimum lot, risk is above $25" if o["lot_min_applied"] else ""))
        L.append(f"15M zone {n(o['z_lo'])}-{n(o['z_hi'])}" + (f" | 5M refined {n(o['ref_lo'])}-{n(o['ref_hi'])}" if o["ref_lo"] is not None else " | no 5M base inside"))
        L.append(f"Bias (1H/4H): {o['bias']} - {o['bias_why']}")
        L.append("HTF confluence: " + (o["confluence"] if o["confluence"] else "none"))
        L.append(f"Price now {n(o['price_at_set'])}, {abs(o['price_at_set'] - o['entry']):.{PRICE_DECIMALS.get(o['sym'], 2)}f} {'above' if o['dir'] == 'long' else 'below'} entry")
        L.append(f"Valid until {datetime.fromisoformat(o['expires_at']).astimezone(SAST):%H:%M} SAST (cancel after that)")
        off, lab = spot_offset(o["sym"]) if not o.get("sample") else (o.get("sample_offset"), "sample")
        fut = SYMBOLS.get(o["sym"], o["sym"])
        if off is not None:
            sh = lambda v: n(v - off)
            L.append(f"Offset: {fut} is {off:+.{1 if o["sym"] == "GOLD" else PRICE_DECIMALS.get(o["sym"], 2)}f} vs spot ({lab}). Shifted for your CFD chart: entry {sh(o['entry'])} | SL {sh(o['sl'])} | TP1 {sh(o['tp1'])}"
                     + (f" | TP2 {sh(o['tp2'])}" if o["tp2"] is not None else ""))
        else:
            L.append(f"Offset: {fut} futures price differs from your CFD chart ({lab}). Shift all levels by the current gap"
                     + OFFSET_NOTE.get(o["sym"], "."))
        L.append(DISCLAIMER)
        return "\n".join(L)
    if kind == "TRIGGERED":
        ts = datetime.fromisoformat(o["trig_ts"]).astimezone(SAST)
        L = [f"✅ TRIGGERED - {_head(o)}",
             f"Entry {n(o['entry'])} tapped at {ts:%H:%M} SAST - order should be filled",
             f"SL {n(o['sl'])} (stop {_stop_txt(o)})",
             f"TP1 {n(o['tp1'])} = {o['r1']:.1f}R" + (f" | TP2 {n(o['tp2'])} = {o['r2']:.1f}R" if o["tp2"] is not None else ""),
             f"Lot {o['lots']:.2f} (about ${o['risk_usd']:.1f} risk)"]
        if o["counter"]:
            L.append("⚠️ counter-bias, lower confidence")
        L.append(f"Trade {o.get('trade_no', '?')} of {MAX_TRIGGERS_PER_DAY} today (SAST)")
        L.append(DISCLAIMER)
        return "\n".join(L)
    if kind == "TAPCAP":
        return (f"🚫 TAPPED but DAILY CAP REACHED ({MAX_TRIGGERS_PER_DAY}/{MAX_TRIGGERS_PER_DAY}) - {_head(o)} {n(o['entry'])}\n"
                f"Do NOT take this trade. If the limit filled, close it / move on.\n{DISCLAIMER}")
    if kind == "INVALIDATED":
        return (f"❌ INVALIDATED (cancel order) - {_head(o)} {n(o['entry'])}\nReason: {extra}\n{DISCLAIMER}")
    if kind == "EXPIRED":
        return (f"⌛ EXPIRED (cancel order) - {_head(o)} {n(o['entry'])}\n"
                f"Not tapped before {datetime.fromisoformat(o['expires_at']).astimezone(SAST):%H:%M} SAST; the scanner stops watching it.\n{DISCLAIMER}")
    return f"{kind} {o['id']}"


def build_cap_message(msg, state):
    orders = state.get("orders", {})
    pend = [orders[i] for i in msg.get("pending", []) if i in orders and orders[i]["status"] == "pending"]
    L = [f"🛑 DAILY TRADE CAP REACHED ({MAX_TRIGGERS_PER_DAY}/{MAX_TRIGGERS_PER_DAY}). No more TRIGGERED alerts today (SAST)."]
    if pend:
        L.append("Cancel the other pending limits:")
        L += [f"- {_head(o)} {_fmtp(o['sym'], o['entry'])}" for o in pend]
    L.append(f"New SET LIMIT alerts are info only until tomorrow. Challenge limits: ${DAILY_LOSS_LIMIT_USD} daily, ${TOTAL_LOSS_LIMIT_USD} total.")
    return "\n".join(L)


def render(msg, state):
    if msg["kind"] == "CAP":
        return build_cap_message(msg, state)
    o = state["orders"].get(msg["oid"])
    if o is None:
        return None
    return build_message(msg["kind"], o, state, msg.get("reason"))


# ---------------- outbox (dedupe + retry) ----------------
def enqueue(state, msgs):
    sent, box = state.setdefault("sent", {}), state.setdefault("outbox", [])
    queued = {m["key"] for m in box}
    for m in msgs:
        if m["key"] in sent or m["key"] in queued:
            continue
        m["queued"] = NOW.isoformat()
        box.append(m)


def flush_outbox(state):
    """Send queued alerts. A failed send stays queued (retried next run) until OUTBOX_MAX_AGE_MIN. Returns texts sent."""
    sent, box, out, keep = state.setdefault("sent", {}), state.setdefault("outbox", []), [], []
    for m in box:
        if m["key"] in sent:
            continue
        text = render(m, state)
        if text is None:
            continue
        if telegram(text):
            sent[m["key"]] = NOW.isoformat()
            out.append(text)
            decide("ALL", f"alert sent: {m['key']}")
            continue
        age = (NOW - datetime.fromisoformat(m["queued"])).total_seconds() / 60
        if age > OUTBOX_MAX_AGE_MIN:
            decide("ALL", f"alert dropped (could not deliver for {age:.0f} min): {m['key']}")
        else:
            keep.append(m)
            decide("ALL", f"Telegram send failed for {m['key']} - will retry next run")
    state["outbox"] = keep
    cut = (NOW - timedelta(days=30)).isoformat()
    state["sent"] = {k: v for k, v in sent.items() if v >= cut}
    return out


def sample_orders(snaps):
    """Synthetic SAMPLE order per pair for the format preview. Never stored."""
    out = []
    for name, sn in snaps.items():
        if not sn:
            continue
        price, a15 = sn["price"], sn["atr15"]
        entry = price - 1.2 * a15
        far = entry - 0.35 * a15
        sl = far - STOP_BUFFER_ATR * a15
        stop = max(entry - sl, MIN_STOP[name])
        lots, risk, mn = lot_size(name, stop)
        o = {"id": f"{name}|SAMPLE", "sym": name, "dir": "long", "z_id": "SAMPLE", "z_lo": far, "z_hi": entry,
             "ref_lo": None, "ref_hi": None, "entry": entry, "sl": entry - stop, "stop_dist": stop, "floor_applied": False,
             "tp1": entry + 5.4 * stop, "tp1_src": "sample - 1H swing high", "r1": 5.4,
             "tp2": entry + 10 * stop, "tp2_src": "10R target", "r2": 10.0, "lots": lots, "risk_usd": risk,
             "lot_min_applied": mn, "bias": sn["bias"]["label"], "bias_why": sn["bias"]["why"], "counter": False,
             "confluence": None, "price_at_set": price, "created": NOW.isoformat(),
             "expires_at": (NOW + timedelta(hours=3)).isoformat(), "trig_ts": NOW.isoformat(), "trade_no": 1,
             "sample": True, "sample_offset": GOLD_OFFSET_TYPICAL if name == "GOLD" else None, "status": "pending", "info_only": False}
        out.append(o)
    return out


# ---------------- daily check-ins (09:00, 15:00, 19:00 SAST, every day) ----------------
CHECKINS = {"morning": 9 * 60, "midday": 15 * 60, "evening": 19 * 60}   # SAST minutes; window = that hour
CHECKIN_ENV = os.getenv("CHECKIN", "").strip().lower()


def _dist(z, price):
    if z["lo"] <= price <= z["hi"]:
        return 0.0
    return price - z["hi"] if price > z["hi"] else z["lo"] - price


def _fz(z, price, tag="", zd=0):
    d = _dist(z, price)
    where = "price inside" if d == 0 else (f"{d:.{zd}f} below" if price > z["hi"] else f"{d:.{zd}f} above")
    return f"{z['tf']} {z['lo']:.{zd}f}-{z['hi']:.{zd}f} ({where}{tag})"


def _nearest(zs, ztype, price, fresh_only):
    c = [z for z in zs if z["type"] == ztype and (z.get("fresh") or not fresh_only)
         and ((ztype == "demand" and z["lo"] <= price) or (ztype == "supply" and z["hi"] >= price))]
    c.sort(key=lambda z: (_dist(z, price), z["tf"] != "4H"))
    return c[0] if c else None


def block(name, sn, entries=True, live=True):
    if not sn:
        return f"{name}: data unavailable"
    price = sn["price"]
    d = CHECKIN_PRICE_DECIMALS.get(name, 1)
    zd = CHECKIN_ZONE_DECIMALS.get(name, 0)
    head = f"{name} {price:.{d}f}" + (f" (last price, {sn['last']})" if sn.get("stale") else "")
    b = sn.get("bias") or {}
    out = [head, f"Bias (1H/4H): {b.get('label', 'neutral')} - {b.get('why', '')}"]
    htf = sn.get("htf") or []
    for ztype, lab in (("demand", "HTF demand"), ("supply", "HTF supply")):
        fz, tz = _nearest(htf, ztype, price, True), _nearest(htf, ztype, price, False)
        txt = _fz(fz, price, zd=zd) if fz else "none fresh"
        if tz and not tz.get("fresh") and (fz is None or _dist(tz, price) < _dist(fz, price)):
            txt += f"; nearer tested: {_fz(tz, price, ', tested', zd=zd)}"
        out.append(f"  {lab}: {txt}")
    if entries:
        z15 = sn.get("z15") or []
        for ztype, lab in (("demand", "15M demand"), ("supply", "15M supply")):
            z = _nearest(z15, ztype, price, True)
            out.append(f"  Entry {lab}: " + (f"{z['lo']:.{zd}f}-{z['hi']:.{zd}f} ({_dist(z, price):.{zd}f} away)" if z else "none fresh"))
    if live:
        for w in (sn.get("setups") or [])[:2]:
            out.append(f"  Live: {w}")
    return "\n".join(out)


def pending_lines(state):
    out = []
    for o in state.get("orders", {}).values():
        if o["status"] == "pending" and not o.get("info_only"):
            exp = datetime.fromisoformat(o["expires_at"]).astimezone(SAST)
            out.append(f"{_head(o)} {_fmtp(o['sym'], o['entry'])} -> TP1 {_fmtp(o['sym'], o['tp1'])} ({o['r1']:.1f}R), until {exp:%H:%M}")
    return out


def build_checkin(kind, sast, snaps, day, weekend, sample=False, pending=None, results=None):
    tag = " (sample)" if sample else ""
    date = f"{sast:%a %d %b}"
    title = {"morning": "Morning update", "midday": "Midday update", "evening": "Evening wrap"}[kind]
    if weekend:
        lines = [f"{title} {date}{tag} - market closed, no scanning"]
        lines += [block(n, snaps.get(n), live=False) for n in SYMBOLS]
        lines.append("Key zones for the week above. Reopens Mon 01:00 SAST.")
    else:
        lines = [f"{title} {date}{tag}"]
        if kind == "evening":
            lines.append("Triggered today: " + ("" if (results or day.get("signals")) else "none"))
            lines += ["- " + x for x in (results or day.get("signals", []))]
        lines += [block(n, snaps.get(n)) for n in SYMBOLS]
        if pending:
            lines.append(f"Pending limits ({len(pending)}):")
            lines += ["- " + p for p in pending[:4]]
        else:
            lines.append("Pending limits: none")
        if kind == "midday":
            trig = day.get("signals", [])
            lines.append(f"Triggered since morning ({day.get('triggered', 0)}/{MAX_TRIGGERS_PER_DAY} today): " + ("; ".join(trig) if trig else "none"))
            lines.append("New York opens 16:30 SAST.")
        if kind == "evening":
            lines.append("Zones above = what to watch tomorrow.")
    lines.append(DISCLAIMER)
    return "\n".join(lines)


def trade_results(state, date_iso):
    """Today's triggered trades with outcome (from tracked orders)."""
    out = []
    for o in state.get("orders", {}).values():
        if o.get("trig_day") == date_iso:
            res = {"sl": "SL hit -1R", "tp1": f"TP1 hit +{o['r1']:.1f}R"}.get(o["status"], "open")
            out.append(f"{_head(o)} {_fmtp(o['sym'], o['entry'])} SL {_fmtp(o['sym'], o['sl'])} TP1 {_fmtp(o['sym'], o['tp1'])} -> {res}")
    return out


def due_checkins(sast, day, forced=None):
    mins = sast.hour * 60 + sast.minute
    due = []
    for kind, start in CHECKINS.items():
        if forced == kind:           # sample: always send, never marks the day's real check-in as sent
            due.append(kind)
        elif day.get(f"checkin_{kind}"):
            continue
        elif start <= mins < start + 60 and not (kind == "morning" and day.get("open_sent")):
            due.append(kind)
    return due



def main():
    sast = NOW.astimezone(SAST)
    weekday = sast.weekday() < 5
    weekend = not weekday
    mins = sast.hour * 60 + sast.minute
    in_session = weekday and SESSION[0] * 60 <= mins <= SESSION[1] * 60
    manual = EVENT == "workflow_dispatch"
    sample_alerts = CHECKIN_ENV == "alerts"
    forced_checkin = CHECKIN_ENV if CHECKIN_ENV in CHECKINS else None
    state = load_state()
    day = day_state(state, sast.date())
    due = due_checkins(sast, day, forced_checkin)
    # full scan: weekday session only (weekends: check-ins only). Sample runs never scan or touch orders.
    do_scan = weekday and not forced_checkin and not sample_alerts and (in_session or FORCE or manual)
    has_work = do_scan or due or sample_alerts or state["outbox"]
    if not has_work:
        print("nothing due (outside session, no check-in window), skipping")
        return 0
    if do_scan and not in_session:
        decide("ALL", "outside session hours - running anyway (manual/force run); no new limit orders will be created")
    snaps, cands, any_ok = {}, [], False
    if do_scan or due or sample_alerts or any(o["status"] in ("pending", "triggered") for o in state["orders"].values()):
        if do_scan:
            day["runs"] += 1
        for name, tk in SYMBOLS.items():
            try:
                cs, ok, snap = scan(name, tk, state)
            except Exception as e:
                decide(name, f"ERROR {type(e).__name__}: {str(e)[:120]}")
                cs, ok, snap = [], False, None
            any_ok |= ok
            snaps[name] = snap
            cands += cs
    texts = []
    if sample_alerts:
        tag = "(SAMPLE - format preview only, not a real setup)\n"
        for o in sample_orders(snaps):
            for kind in ("SET", "TRIGGERED"):
                m = tag + build_message(kind, o)
                print(f"--- sample {kind} {o['sym']} ---\n{m}\n---")
                if telegram(m):
                    decide("ALL", f"sample {kind} {o['sym']} sent")
        write_logs(state, [])
        return 0
    if not forced_checkin:
        allow_create = do_scan and in_session and mins <= NO_NEW_ORDERS_AFTER[0] * 60 + NO_NEW_ORDERS_AFTER[1]
        if do_scan and in_session and not allow_create:
            log_once(state, f"late|{sast.date()}", "ALL", f"no new limit orders after {NO_NEW_ORDERS_AFTER[0]}:{NO_NEW_ORDERS_AFTER[1]:02d} SAST")
        enqueue(state, process(state, snaps, cands, NOW, allow_create))
        texts += flush_outbox(state)
    for l in decisions:
        parts = [p.strip() for p in l.split("|", 2)]
        if len(parts) == 3 and (parts[2].startswith("SKIP") or parts[2].startswith("WAIT")) and "dedupe" not in parts[2]:
            item = f"{parts[1]}: {parts[2]}"
            if item not in day["skips"]:
                day["skips"].append(item)
    day["skips"] = day["skips"][-40:]

    for kind in due:
        results = trade_results(state, sast.date().isoformat()) if kind == "evening" else None
        if kind == "evening":
            day["signal_results"] = results
        msg = build_checkin(kind, sast, snaps, day, weekend, sample=bool(forced_checkin),
                            pending=pending_lines(state), results=results)
        print(f"--- check-in {kind} ---\n{msg}\n---")
        if telegram(msg):
            if not forced_checkin:
                day[f"checkin_{kind}"] = True
                if kind == "morning":
                    day["open_sent"] = True
                if kind == "evening":
                    day["close_sent"] = True
            decide("ALL", f"check-in {kind} sent" + (" (sample, not counted)" if forced_checkin else ""))
        else:
            decide("ALL", f"check-in {kind} Telegram send failed - backup run will retry")

    if any_ok and not state["online_sent"]:
        if telegram("Zone-to-zone scanner online (GOLD + SILVER, limit-order alerts only, 09:00-19:00 SAST Mon-Fri)."):
            state["online_sent"] = True
    if do_scan:
        state["last_run"] = NOW.isoformat()
    write_logs(state, texts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
