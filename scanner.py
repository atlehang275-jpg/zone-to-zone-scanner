#!/usr/bin/env python3
"""Zone-to-zone signal scanner for GOLD (GC=F) and US30 (YM=F). SIGNALS ONLY - never trades, no broker keys.

Entries are analysed on 15M (zones) and 5M (refinement + confirmation). 1H/4H are used for bias and confluence only.
"""
import json, os, sys, time, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone
import pandas as pd
import yfinance as yf

# ---------------- tunables (see README) ----------------
SYMBOLS = {"GOLD": "GC=F", "US30": "YM=F"}
IMPULSE_ATR = 1.5        # impulse candle body must exceed this x ATR(14) of the zone's own timeframe
BASE_BODY_ATR = 0.6      # base candle body must be <= this x ATR
BASE_MAX = 3             # max base candles before the impulse
ZONE_MAX_ATR = 1.5       # skip zones wider than this x ATR
STOP_BUFFER_ATR = 0.3    # stop buffer beyond the (refined) zone, x ATR(15M)
MIN_RISK_ATR = 0.6       # stops tighter than this x ATR(15M) are widened to it
MAX_RISK_ATR = 3.0       # stops wider than this x ATR(15M) are skipped
MIN_RR = 2.0             # with-bias / neutral
MIN_RR_COUNTER = 3.0     # counter-bias setups need this much
PIN_WICK_BODY = 2.0      # pin bar: rejection wick >= this x body
TOUCH_WINDOW_H = 3       # 1H/4H zone stays "fresh" if first touched within this many hours
TAP_WINDOW_MIN = 120     # a 15M zone is still tradable if first tapped within this many minutes (widened by catch-up)
ZONE_MAX_AGE_D = {"1H": 20, "4H": 45, "15M": 8, "5M": 8}
BOS_LOOKBACK = 6         # bars used for swing high/low for break of structure
SESSION = (9, 19)        # SAST hours, Mon-Fri
CATCHUP_MIN_MIN = 30     # always check at least the last 30 min of 5M bars
CATCHUP_MAX_MIN = 180    # never look back more than 3 h
LOG_MAX_LINES = 1500

SAST = timezone(timedelta(hours=2))
UTC = timezone.utc
FORCE = os.getenv("FORCE", "").lower() in ("1", "true", "yes")
EVENT = os.getenv("GITHUB_EVENT_NAME", "")
DISCLAIMER = "Signal only, not financial advice. Confirm on your chart before acting."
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


# ---------------- 5M confirmation ----------------
def candle_signals(df, i, direction):
    o, h, l, c = (df[k].iloc[i] for k in ("Open", "High", "Low", "Close"))
    po, pc = df.Open.iloc[i - 1], df.Close.iloc[i - 1]
    body, rng = abs(c - o), h - l
    found = []
    if rng <= 0:
        return found
    if direction == "long":
        if pc < po and c > o and c >= po and o <= pc:
            found.append("engulfing")
        lw = min(o, c) - l
        if lw >= PIN_WICK_BODY * max(body, rng * 0.02) and lw >= 0.5 * rng and c >= l + 0.6 * rng:
            found.append("pin bar")
    else:
        if pc > po and c < o and c <= po and o >= pc:
            found.append("engulfing")
        uw = h - max(o, c)
        if uw >= PIN_WICK_BODY * max(body, rng * 0.02) and uw >= 0.5 * rng and c <= h - 0.6 * rng:
            found.append("pin bar")
    return found


def bos(df, i, direction, zone):
    """close breaks the recent swing extreme away from the zone, after the zone was touched."""
    if i < BOS_LOOKBACK + 1:
        return False
    win = df.iloc[i - BOS_LOOKBACK:i]
    touched = ((win.Low <= zone["hi"]) & (win.High >= zone["lo"])).any() or \
              (df.Low.iloc[i] <= zone["hi"] and df.High.iloc[i] >= zone["lo"])
    if not touched:
        return False
    return df.Close.iloc[i] > win.High.max() if direction == "long" else df.Close.iloc[i] < win.Low.min()


def find_trigger(m5, z, direction, since):
    """Earliest completed 5M bar at/after `since` that confirms (engulfing / pin bar inside the zone, or BOS away from it)."""
    for i in range(max(BOS_LOOKBACK + 2, 1), len(m5)):
        t = m5.index[i]
        if t < since:
            continue
        in_zone = m5.Low.iloc[i] <= z["hi"] and m5.High.iloc[i] >= z["lo"]
        sigs = candle_signals(m5, i, direction) if in_zone else []
        if bos(m5, i, direction, z):
            sigs.append("BOS")
        if sigs:
            return i, sigs
    return None, None


# ---------------- context + scan ----------------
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


def swing_target(m15, entry, direction, n=3, days=3):
    """Nearest 15M pivot high above (long) / pivot low below (short) entry in the last few days. Used only when there is no opposing 15M zone."""
    d = m15[m15.index >= m15.index[-1] - timedelta(days=days)]
    best = None
    for i in range(n, len(d) - n):
        w = d.iloc[i - n:i + n + 1]
        if direction == "long" and d.High.iloc[i] == w.High.max() and d.High.iloc[i] > entry:
            best = d.High.iloc[i] if best is None else min(best, d.High.iloc[i])
        if direction == "short" and d.Low.iloc[i] == w.Low.min() and d.Low.iloc[i] < entry:
            best = d.Low.iloc[i] if best is None else max(best, d.Low.iloc[i])
    return float(best) if best is not None else None


def overlaps(a, b):
    return not (a["hi"] < b["lo"] or a["lo"] > b["hi"])


def scan(name, ticker, state):
    sigs = []
    h1 = fetch(ticker, "1h", "60d")
    m15 = fetch(ticker, "15m", "15d")
    m5 = fetch(ticker, "5m", "10d")
    if h1 is None or m15 is None or m5 is None:
        decide(name, "SKIP data unavailable from Yahoo Finance (will retry next run)")
        return sigs, False, None
    h1, m15, m5 = completed(h1, 60), completed(m15, 15), completed(m5, 5)
    last = m5.index[-1]
    prev = state.get("last_run")
    gap_min = (NOW - datetime.fromisoformat(prev)).total_seconds() / 60 if prev else CATCHUP_MIN_MIN
    look_min = min(max(gap_min + 5, CATCHUP_MIN_MIN), CATCHUP_MAX_MIN)
    window_min = max(TAP_WINDOW_MIN, look_min)
    ctx = build_context(name, h1, m15, m5, window_min)
    price, a15, bias = ctx["price"], ctx["a15"], ctx["bias"]
    snap = {"price": price, "stale": False, "last": f"{last.astimezone(SAST):%a %H:%M} SAST", "h1": h1, "m5": m5,
            "atr1": ctx["a1"], "atr15": a15, "bias": bias, "htf": ctx["htf_live"], "z15": ctx["z15_live"],
            "setups": [], "fresh": sum(1 for z in ctx["z15_live"] if z["fresh"])}
    if NOW - last > timedelta(minutes=90):
        decide(name, f"SKIP market looks closed/stale (last 5M bar {last.astimezone(SAST):%a %H:%M} SAST)")
        snap["stale"] = True
        return sigs, True, snap
    z15, htf_live = ctx["z15_live"], ctx["htf_live"]
    decide(name, f"price {price:.2f} | ATR15 {a15:.2f} | bias {bias['label']} ({bias['why']}) | 15M zones: "
                 f"{sum(1 for z in z15 if z['fresh'])} fresh, {sum(1 for z in z15 if not z['fresh'])} tapped earlier, "
                 f"{len(ctx['z15']) - len(z15)} broken | HTF live {len(htf_live)}")
    if prev and gap_min > CATCHUP_MIN_MIN:
        decide(name, f"catch-up: previous run {gap_min:.0f} min ago, re-checking 5M bars since "
                     f"{(NOW - timedelta(minutes=look_min)).astimezone(SAST):%H:%M} SAST")
    win_start = NOW - timedelta(minutes=look_min)
    cands = []
    for z in z15:
        zl = f"15M {z['type']} {z['lo']:.2f}-{z['hi']:.2f}"
        direction = "long" if z["type"] == "demand" else "short"
        key = f"{name}|{z['id']}"
        if key in state["alerted"]:
            continue
        if z["untouched"]:
            dist = (price - z["hi"]) if z["type"] == "demand" else (z["lo"] - price)
            if 0 < dist <= 1.0 * a15:
                snap["setups"].append(f"{zl} ({'buy' if direction == 'long' else 'sell'}) approaching, {dist:.0f} away")
            continue
        if not z["fresh"]:
            if z["tap"] >= NOW - timedelta(hours=6):
                decide(name, f"SKIP {zl} already tapped earlier ({z['tap'].astimezone(SAST):%H:%M} SAST), not fresh")
            continue
        # tapped recently: look for 5M confirmation since the tap, within the catch-up window
        since = max(z["tap"], z["formed_end"])
        idx, sigs_found = find_trigger(m5, z, direction, since)
        if idx is None:
            decide(name, f"WAIT {zl} tapped {z['tap'].astimezone(SAST):%H:%M} SAST, no 5M confirmation yet")
            snap["setups"].append(f"{zl} ({'buy' if direction == 'long' else 'sell'}) tapped, waiting for 5M confirmation")
            continue
        tbar = m5.index[idx]
        if tbar + timedelta(minutes=5) <= win_start:
            decide(name, f"SKIP {zl} 5M {'+'.join(sigs_found)} at {tbar.astimezone(SAST):%H:%M} SAST is older than the catch-up window")
            continue
        entry = float(m5.Close.iloc[idx])
        ref5 = refine_5m(z, ctx["z5"], a15)
        buf = STOP_BUFFER_ATR * a15
        base_lo, base_hi = (ref5["lo"], ref5["hi"]) if ref5 else (z["lo"], z["hi"])
        sl = base_lo - buf if direction == "long" else base_hi + buf
        risk = abs(entry - sl)
        if risk < MIN_RISK_ATR * a15:
            sl = entry - MIN_RISK_ATR * a15 if direction == "long" else entry + MIN_RISK_ATR * a15
            risk = MIN_RISK_ATR * a15
        if risk > MAX_RISK_ATR * a15:
            decide(name, f"SKIP {zl} confirmed (5M {'+'.join(sigs_found)}) but stop too wide ({risk:.2f} > {MAX_RISK_ATR} ATR15)")
            continue
        # targets
        if direction == "long":
            opp15 = sorted([o for o in z15 if o["type"] == "supply" and o["lo"] > entry], key=lambda o: o["lo"])
            opph = sorted([o for o in htf_live if o["type"] == "supply" and o["lo"] > entry], key=lambda o: o["lo"])
        else:
            opp15 = sorted([o for o in z15 if o["type"] == "demand" and o["hi"] < entry], key=lambda o: -o["hi"])
            opph = sorted([o for o in htf_live if o["type"] == "demand" and o["hi"] < entry], key=lambda o: -o["hi"])
        edge = (lambda o: o["lo"]) if direction == "long" else (lambda o: o["hi"])
        if opp15:
            tp1, tp1_src = edge(opp15[0]), "15M " + opp15[0]["type"]
        else:
            sw = swing_target(m15, entry, direction)
            if sw is None:
                decide(name, f"SKIP {zl} confirmed (5M {'+'.join(sigs_found)}) but no opposing 15M zone or 15M swing for TP1")
                continue
            tp1, tp1_src = sw, "15M swing high" if direction == "long" else "15M swing low"
        beyond = (lambda p: p > tp1) if direction == "long" else (lambda p: p < tp1)
        tp2, tp2_src = None, None
        for o in opph:
            if beyond(edge(o)):
                tp2, tp2_src = edge(o), f"{o['tf']} {o['type']}"
                break
        rr = abs(tp1 - entry) / risk
        counter = (direction == "long" and bias["label"] == "bearish") or (direction == "short" and bias["label"] == "bullish")
        need = MIN_RR_COUNTER if counter else MIN_RR
        tag = f"{zl} 5M {'+'.join(sigs_found)} @ {tbar.astimezone(SAST):%H:%M}"
        if rr < need:
            decide(name, f"SKIP {tag}: RR {rr:.2f} < {need}" + (" (counter-bias needs 3)" if counter else ""))
            continue
        # sanity: setup must still be alive
        after = m5.iloc[idx + 1:]
        if len(after):
            if (direction == "long" and after.Low.min() <= sl) or (direction == "short" and after.High.max() >= sl):
                decide(name, f"SKIP {tag}: stop {sl:.2f} was already hit after the trigger")
                continue
            moved = (after.High.max() - entry) if direction == "long" else (entry - after.Low.min())
            if moved >= abs(tp1 - entry):
                decide(name, f"SKIP {tag}: TP1 {tp1:.2f} already reached after the trigger (missed)")
                continue
        conf = [h for h in htf_live if h["type"] == z["type"] and overlaps(h, z)]
        conf_s = f"{conf[0]['tf']} {conf[0]['type']} {conf[0]['lo']:.0f}-{conf[0]['hi']:.0f}" if conf else None
        if counter:
            decide(name, f"COUNTER-BIAS {tag}: bias {bias['label']}, RR {rr:.2f} >= 3 so it is sent, marked lower confidence")
        cands.append({"sym": name, "zone": z, "dir": direction, "entry": entry, "sl": sl, "tp": tp1, "tp1_src": tp1_src,
                      "tp2": tp2, "tp2_src": tp2_src, "rr": rr, "rr2": (abs(tp2 - entry) / risk if tp2 else None),
                      "trig": f"5M {'+'.join(sigs_found)} @ {tbar.astimezone(SAST):%H:%M} SAST", "ref5": ref5,
                      "bias": bias, "confluence": conf_s, "counter": counter, "zl": zl, "now": price, "trig_ts": tbar.isoformat(),
                      "late": abs(price - entry) > 0.5 * a15, "conf": f"5M {'+'.join(sigs_found)}"})
    if cands:
        cands.sort(key=lambda s: (not s["counter"], s["confluence"] is not None, s["rr"]), reverse=True)
        best = cands[0]
        decide(name, f"SIGNAL {best['dir'].upper()} {best['zl']} entry {best['entry']:.2f} SL {best['sl']:.2f} "
                     f"TP1 {best['tp']:.2f} RR {best['rr']:.2f} bias {bias['label']}"
                     + (" COUNTER-BIAS" if best["counter"] else "") + (" HTF-confluence" if best["confluence"] else ""))
        sigs.append(best)
        for c in cands[1:]:
            decide(name, f"SKIP {c['zl']} also valid but a better-ranked signal was sent this run (re-checked next run)")
    return sigs, True, snap


# ---------------- telegram ----------------
def telegram(text):
    t, c = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (t and c):
        print("telegram: secrets not set"); return False
    try:
        req = urllib.request.Request(f"https://api.telegram.org/bot{t}/sendMessage",
                                     data=json.dumps({"chat_id": c, "text": text}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            ok = bool(json.loads(r.read()).get("ok"))
    except urllib.error.HTTPError as e:
        ok = False; print("telegram HTTP", e.code)
    except Exception as e:
        ok = False; print("telegram error", type(e).__name__)
    print(f"telegram ok={ok}")
    return ok


def fmt(s):
    z, ref = s["zone"], s.get("ref5")
    arrow = "BUY (long)" if s["dir"] == "long" else "SELL (short)"
    d = 0 if s["sym"] == "US30" else 1
    n = lambda v: f"{v:.{d}f}"
    L = [f"{s['sym']} {arrow}"]
    if s["counter"]:
        L.append("⚠️ counter-bias, lower confidence")
    L.append(f"Entry {n(s['entry'])} ({s['trig']})")
    L.append(f"SL {n(s['sl'])}")
    L.append(f"TP1 {n(s['tp'])} ({s['tp1_src']})")
    if s.get("tp2") is not None:
        L.append(f"TP2 {n(s['tp2'])} ({s['tp2_src']}, RR 1:{s['rr2']:.1f})")
    L.append(f"RR 1:{s['rr']:.1f} to TP1")
    L.append(f"15M zone: {z['type']} {n(z['lo'])}-{n(z['hi'])}" + (f" | 5M refined {n(ref['lo'])}-{n(ref['hi'])}" if ref else " | no 5M base inside"))
    L.append(f"Bias (1H/4H): {s['bias']['label']} - {s['bias']['why']}")
    L.append("HTF confluence: " + (s["confluence"] if s["confluence"] else "none"))
    if s.get("late"):
        L.append(f"Price now {n(s['now'])} - setup is {abs(s['now'] - s['entry']):.0f} pts past entry, check before acting")
    L.append(f"Time: {now_sast()}")
    L.append("Futures price (GC=F/YM=F) is offset from broker spot - adjust levels on your chart.")
    L.append(DISCLAIMER)
    return "\n".join(L)


# ---------------- state / logs ----------------
def load_state():
    try:
        s = json.load(open(STATE_FILE))
    except Exception:
        s = {}
    s.setdefault("alerted", {}); s.setdefault("online_sent", False)
    cut = (NOW - timedelta(days=90)).isoformat()
    s["alerted"] = {k: v for k, v in s["alerted"].items() if v >= cut}
    return s


def write_logs(state, sigs):
    json.dump(state, open(STATE_FILE, "w"), indent=1, sort_keys=True)
    old = []
    if os.path.exists(DEC_FILE):
        old = [l for l in open(DEC_FILE).read().splitlines() if l.startswith("- ")]
    lines = (old + decisions)[-LOG_MAX_LINES:]
    open(DEC_FILE, "w").write("# Decision log (every scan decision, newest last)\n\n" + "\n".join(lines) + "\n")
    if not os.path.exists(SIG_FILE):
        open(SIG_FILE, "w").write("# Signals sent (signals only - no trades are placed)\n\n")
    if sigs:
        with open(SIG_FILE, "a") as f:
            for s in sigs:
                f.write(f"## {now_sast()} - {s['sym']} {s['dir'].upper()}\n```\n{fmt(s)}\n```\n\n")


def day_state(state, d):
    days = state.setdefault("days", {})
    for k in [k for k in days if k < (d - timedelta(days=30)).isoformat()]:
        del days[k]
    return days.setdefault(d.isoformat(), {"runs": 0, "signals": [], "skips": [], "open_sent": False, "close_sent": False})


# ---------------- daily check-ins (09:00, 15:00, 19:00 SAST, every day) ----------------
CHECKINS = {"morning": 9 * 60, "midday": 15 * 60, "evening": 19 * 60}   # SAST minutes; window = that hour
CHECKIN_ENV = os.getenv("CHECKIN", "").strip().lower()


def _dist(z, price):
    if z["lo"] <= price <= z["hi"]:
        return 0.0
    return price - z["hi"] if price > z["hi"] else z["lo"] - price


def _fz(z, price, tag=""):
    d = _dist(z, price)
    where = "price inside" if d == 0 else (f"{d:.0f} below" if price > z["hi"] else f"{d:.0f} above")
    return f"{z['tf']} {z['lo']:.0f}-{z['hi']:.0f} ({where}{tag})"


def _nearest(zs, ztype, price, fresh_only):
    c = [z for z in zs if z["type"] == ztype and (z.get("fresh") or not fresh_only)
         and ((ztype == "demand" and z["lo"] <= price) or (ztype == "supply" and z["hi"] >= price))]
    c.sort(key=lambda z: (_dist(z, price), z["tf"] != "4H"))
    return c[0] if c else None


def block(name, sn, entries=True, live=True):
    if not sn:
        return f"{name}: data unavailable"
    price = sn["price"]
    d = 0 if name == "US30" else 1
    head = f"{name} {price:.{d}f}" + (f" (last price, {sn['last']})" if sn.get("stale") else "")
    b = sn.get("bias") or {}
    out = [head, f"Bias (1H/4H): {b.get('label', 'neutral')} - {b.get('why', '')}"]
    htf = sn.get("htf") or []
    for ztype, lab in (("demand", "HTF demand"), ("supply", "HTF supply")):
        fz, tz = _nearest(htf, ztype, price, True), _nearest(htf, ztype, price, False)
        txt = _fz(fz, price) if fz else "none fresh"
        if tz and not tz.get("fresh") and (fz is None or _dist(tz, price) < _dist(fz, price)):
            txt += f"; nearer tested: {_fz(tz, price, ', tested')}"
        out.append(f"  {lab}: {txt}")
    if entries:
        z15 = sn.get("z15") or []
        for ztype, lab in (("demand", "15M demand"), ("supply", "15M supply")):
            z = _nearest(z15, ztype, price, True)
            out.append(f"  Entry {lab}: " + (f"{z['lo']:.0f}-{z['hi']:.0f} ({_dist(z, price):.0f} away)" if z else "none fresh"))
    if live:
        for w in (sn.get("setups") or [])[:2]:
            out.append(f"  Live: {w}")
    return "\n".join(out)


def build_checkin(kind, sast, snaps, day, weekend, sample=False):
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
            sigs = day.get("signal_results") or day.get("signals", [])
            lines.append("Signals today: " + ("" if sigs else "none"))
            lines += ["- " + x for x in sigs]
        lines += [block(n, snaps.get(n)) for n in SYMBOLS]
        if kind == "midday":
            trig = day.get("signals", [])
            lines.append("Triggered since morning: " + ("; ".join(trig) if trig else "none"))
            lines.append("New York opens 16:30 SAST.")
        if kind == "evening":
            lines.append("Zones above = what to watch tomorrow.")
    lines.append(DISCLAIMER)
    return "\n".join(lines)


def signal_results(day, snaps):
    """For each signal sent today, check whether TP1 or SL was hit afterwards (5M bars)."""
    out = []
    for sg in day.get("signal_details", []):
        sn = snaps.get(sg["sym"])
        res = "open"
        if sn and sn.get("m5") is not None:
            after = sn["m5"][sn["m5"].index >= datetime.fromisoformat(sg["time"])]
            for _, b in after.iterrows():
                if sg["dir"] == "long":
                    if b.Low <= sg["sl"]: res = "SL hit"; break
                    if b.High >= sg["tp"]: res = "TP1 hit"; break
                else:
                    if b.High >= sg["sl"]: res = "SL hit"; break
                    if b.Low <= sg["tp"]: res = "TP1 hit"; break
        out.append(f"{sg['sym']} {sg['dir'].upper()} entry {sg['entry']:.2f} SL {sg['sl']:.2f} "
                   f"TP1 {sg['tp']:.2f} RR 1:{sg['rr']:.1f} -> {res}")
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
    forced_checkin = CHECKIN_ENV if CHECKIN_ENV in CHECKINS else None
    state = load_state()
    day = day_state(state, sast.date())
    # legacy close summary (18:45) is folded into the 19:00 evening wrap
    due = due_checkins(sast, day, forced_checkin)
    # full signal scan: weekday session only (weekends: check-ins only). A sample check-in skips the signal scan.
    do_scan = weekday and not forced_checkin and (in_session or FORCE or manual)
    if not do_scan and not due:
        print("nothing due (outside session, no check-in window), skipping")
        return 0
    if do_scan and not in_session:
        decide("ALL", "outside session hours - running anyway (manual/force run)")
    all_sigs, any_ok, snaps = [], False, {}
    if do_scan:
        day["runs"] += 1
    for name, tk in SYMBOLS.items():
        try:
            sg, ok, snap = scan(name, tk, state)
        except Exception as e:
            decide(name, f"ERROR {type(e).__name__}: {str(e)[:120]}")
            sg, ok, snap = [], False, None
        any_ok |= ok
        snaps[name] = snap
        if do_scan:
            all_sigs += sg
    sent = []
    for x in all_sigs:
        if telegram(fmt(x)):
            state["alerted"][f"{x['sym']}|{x['zone']['id']}"] = NOW.isoformat()
            sent.append(x)
            day["signals"].append(f"{x['sym']} {x['dir'].upper()} entry {x['entry']:.2f} SL {x['sl']:.2f} "
                                  f"TP1 {x['tp']:.2f} RR 1:{x['rr']:.1f}")
            day.setdefault("signal_details", []).append(
                {"sym": x["sym"], "dir": x["dir"], "entry": x["entry"], "sl": x["sl"], "tp": x["tp"],
                 "rr": x["rr"], "time": NOW.isoformat()})
        else:
            decide(x["sym"], "Telegram send failed - will retry next run (not marked alerted)")
    for l in decisions:
        parts = [p.strip() for p in l.split("|", 2)]
        if len(parts) == 3 and (parts[2].startswith("SKIP") or parts[2].startswith("WAIT")) and "dedupe" not in parts[2]:
            item = f"{parts[1]}: {parts[2]}"
            if item not in day["skips"]:
                day["skips"].append(item)
    day["skips"] = day["skips"][-40:]

    for kind in due:
        if kind == "evening":
            day["signal_results"] = signal_results(day, snaps)
        msg = build_checkin(kind, sast, snaps, day, weekend, sample=bool(forced_checkin))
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
        if telegram("Zone-to-zone scanner online (GOLD + US30, signals only, 09:00-19:00 SAST Mon-Fri)."):
            state["online_sent"] = True
    if do_scan:
        state["last_run"] = NOW.isoformat()
    write_logs(state, sent)
    return 0


if __name__ == "__main__":
    sys.exit(main())
