#!/usr/bin/env python3
"""Zone-to-zone signal scanner for GOLD (GC=F) and US30 (YM=F). SIGNALS ONLY - never trades, no broker keys."""
import json, os, sys, time, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone
import pandas as pd
import yfinance as yf

# ---------------- tunables (see README) ----------------
SYMBOLS = {"GOLD": "GC=F", "US30": "YM=F"}
IMPULSE_ATR = 1.5        # impulse candle body must exceed this x ATR(14)
BASE_BODY_ATR = 0.6      # base candle body must be <= this x ATR
BASE_MAX = 3             # max base candles before the impulse
ZONE_MAX_ATR = 1.5       # skip zones wider than this x ATR
STOP_BUFFER_ATR = 0.3    # stop buffer beyond zone, x ATR(1H)
MIN_RR = 2.0
PIN_WICK_BODY = 2.0      # pin bar: rejection wick >= this x body
TOUCH_WINDOW_H = 3       # zone stays "fresh" if first touch happened within this many hours
ZONE_MAX_AGE_D = {"1H": 20, "4H": 45}
BOS_LOOKBACK = 6         # bars used for swing high/low for break of structure
SESSION = (9, 19)        # SAST hours, Mon-Fri
CATCHUP_MIN_MIN = 30     # always check at least the last 30 min of 5M bars for zone touches
CATCHUP_MAX_MIN = 180    # never look back more than 3 h (matches freshness window)
CLOSE_SUMMARY_FROM = (18, 45)  # SAST: first run at/after this sends the session-close summary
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
    r = h1.resample("4h", origin="start_day", offset="1h").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna()
    return r


def atr(df, n=14):
    pc = df["Close"].shift()
    tr = pd.concat([df.High - df.Low, (df.High - pc).abs(), (df.Low - pc).abs()], axis=1).max(axis=1)
    return tr.rolling(n).mean()


# ---------------- zones ----------------
def find_zones(df, tf, bar_minutes):
    """Base candle(s) before an impulse candle. Returns list of dicts."""
    zones, a = [], atr(df)
    max_age = NOW - timedelta(days=ZONE_MAX_AGE_D[tf])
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
        # impulse must leave the zone
        if up and c <= hi:
            continue
        if not up and c >= lo:
            continue
        zones.append({"id": f"{tf}|{'D' if up else 'S'}|{t.strftime('%Y%m%d%H%M')}", "tf": tf,
                      "type": "demand" if up else "supply", "hi": float(hi), "lo": float(lo),
                      "formed_end": t + timedelta(minutes=bar_minutes), "ts": t})
    return zones


def classify(zones, h1):
    """Mark zones fresh / broken using completed 1H bars (excluding the last TOUCH_WINDOW_H hours)."""
    cutoff = NOW - timedelta(hours=TOUCH_WINDOW_H)
    out = []
    for z in zones:
        after = h1[(h1.index >= z["formed_end"])]
        old = after[after.index + timedelta(hours=1) <= cutoff]
        touched_old = ((old.Low <= z["hi"]) & (old.High >= z["lo"])).any()
        z["fresh"] = not touched_old
        # broken: a completed 1H close through the far side
        if z["type"] == "demand":
            z["broken"] = bool((after.Close < z["lo"]).any())
        else:
            z["broken"] = bool((after.Close > z["hi"]).any())
        out.append(z)
    return out


# ---------------- confirmation ----------------
def candle_signals(df, i, direction):
    """pattern names present at bar i for given direction ('long'/'short')."""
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
            found.append("pin-bar")
    else:
        if pc > po and c < o and c <= po and o >= pc:
            found.append("engulfing")
        uw = h - max(o, c)
        if uw >= PIN_WICK_BODY * max(body, rng * 0.02) and uw >= 0.5 * rng and c <= h - 0.6 * rng:
            found.append("pin-bar")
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


def confirm(m15, m5, zone, direction, n15=3, n5=12):
    """Returns (type_string, detail) or (None, reason)."""
    c15 = None
    for k in range(1, n15 + 1):
        i = len(m15) - k
        if i < BOS_LOOKBACK + 2:
            continue
        in_zone = m15.Low.iloc[i] <= zone["hi"] and m15.High.iloc[i] >= zone["lo"]
        sigs = candle_signals(m15, i, direction) if in_zone else []
        if bos(m15, i, direction, zone):
            sigs.append("BOS")
        if sigs:
            c15 = (sigs, m15.index[i]); break
    agree5 = []
    for k in range(1, n5 + 1):
        i = len(m5) - k
        if i < BOS_LOOKBACK + 2:
            continue
        in_zone = m5.Low.iloc[i] <= zone["hi"] and m5.High.iloc[i] >= zone["lo"]
        s = candle_signals(m5, i, direction) if in_zone else []
        b = bos(m5, i, direction, zone)
        if s or b:
            agree5.append((s + (["BOS"] if b else []), m5.index[i]))
    bos5 = [x for x in agree5 if "BOS" in x[0]]
    if c15 and agree5:
        return f"15M {'+'.join(c15[0])} with 5M {'+'.join(agree5[0][0])}", None
    if bos5:
        return "5M BOS (clear break of structure)", None
    if c15:
        return None, f"15M {'+'.join(c15[0])} but no 5M agreement"
    return None, "price in zone but no 15M/5M confirmation yet"


# ---------------- scan one symbol ----------------
def scan(name, ticker, state):
    sigs = []
    h1 = fetch(ticker, "1h", "60d")
    m15 = fetch(ticker, "15m", "10d")
    m5 = fetch(ticker, "5m", "5d")
    if h1 is None or m15 is None or m5 is None:
        decide(name, "SKIP data unavailable from Yahoo Finance (will retry next run)")
        return sigs, False, None
    h1, m15, m5 = completed(h1, 60), completed(m15, 15), completed(m5, 5)
    last = m5.index[-1]
    if NOW - last > timedelta(minutes=90):
        decide(name, f"SKIP market looks closed/stale (last 5M bar {last.astimezone(SAST):%a %H:%M} SAST)")
        h4s = resample_4h(h1)
        h4s = h4s[h4s.index + timedelta(hours=4) <= NOW]
        zs = [z for z in classify(find_zones(h4s, "4H", 240) + find_zones(h1, "1H", 60), h1) if not z["broken"]]
        return sigs, True, {"price": float(m5.Close.iloc[-1]), "fresh": sum(1 for z in zs if z["fresh"]),
                            "stale": True, "last": f"{last.astimezone(SAST):%a %H:%M} SAST",
                            "zones": zs, "h1": h1, "setups": [], "atr": float(atr(h1).iloc[-1])}
    h4 = resample_4h(h1)
    # a 4H bar is only complete if its end <= now
    h4 = h4[h4.index + timedelta(hours=4) <= NOW]
    price = float(m5.Close.iloc[-1])
    a1 = float(atr(h1).iloc[-1])
    zones = classify(find_zones(h4, "4H", 240) + find_zones(h1, "1H", 60), h1)
    live = [z for z in zones if not z["broken"]]
    decide(name, f"price {price:.2f} | ATR1H {a1:.2f} | zones: {sum(1 for z in live if z['fresh'])} fresh, "
                 f"{sum(1 for z in live if not z['fresh'])} tested, {len(zones) - len(live)} broken")
    # catch-up window: bars completed since the previous run (min CATCHUP_MIN_MIN, max CATCHUP_MAX_MIN)
    prev = state.get("last_run")
    gap_min = (NOW - datetime.fromisoformat(prev)).total_seconds() / 60 if prev else CATCHUP_MIN_MIN
    look_min = min(max(gap_min + 5, CATCHUP_MIN_MIN), CATCHUP_MAX_MIN)
    win_start = NOW - timedelta(minutes=look_min)
    recent5 = m5[m5.index + timedelta(minutes=5) > win_start]
    if prev and gap_min > CATCHUP_MIN_MIN:
        decide(name, f"catch-up: previous run {gap_min:.0f} min ago, checking 5M bars since {win_start.astimezone(SAST):%H:%M} SAST")
    cands, waits = [], []
    for z in live:
        in_now = z["lo"] - 0.05 * a1 <= price <= z["hi"] + 0.05 * a1
        touched_recent = recent5[(recent5.Low <= z["hi"] + 0.05 * a1) & (recent5.High >= z["lo"] - 0.05 * a1)]
        if not in_now and not len(touched_recent):
            continue
        zl = f"{z['tf']} {z['type']} {z['lo']:.2f}-{z['hi']:.2f}"
        where = "price in" if in_now else "price touched (earlier in catch-up window)"
        if not z["fresh"]:
            decide(name, f"SKIP {where} {zl} but zone already tested earlier (not fresh)")
            continue
        if f"{name}|{z['id']}" in state["alerted"]:
            decide(name, f"SKIP {zl} already alerted (dedupe)")
            continue
        direction = "long" if z["type"] == "demand" else "short"
        n15 = max(3, int(look_min // 15) + 1)
        n5 = max(12, int(look_min // 5) + 1)
        ctype, why = confirm(m15, m5, z, direction, n15, n5)
        if not ctype:
            decide(name, f"WAIT {zl}: {why}")
            waits.append(f"{zl} ({'buy' if direction == 'long' else 'sell'}): {why.replace('price in zone but ', '')}")
            continue
        entry = price
        if direction == "long":
            sl = z["lo"] - STOP_BUFFER_ATR * a1
            opp = [o for o in live if o["type"] == "supply" and o["lo"] > entry]
            tp = min((o["lo"] for o in opp), default=None)
        else:
            sl = z["hi"] + STOP_BUFFER_ATR * a1
            opp = [o for o in live if o["type"] == "demand" and o["hi"] < entry]
            tp = max((o["hi"] for o in opp), default=None)
        risk = abs(entry - sl)
        if tp is None:
            decide(name, f"SKIP {zl} confirmed ({ctype}) but no opposing zone for target")
            continue
        if (direction == "long" and price <= sl) or (direction == "short" and price >= sl):
            decide(name, f"SKIP {zl} confirmed ({ctype}) but price {price:.2f} is already beyond the stop {sl:.2f}")
            continue
        rr = abs(tp - entry) / risk if risk > 0 else 0
        if rr < MIN_RR:
            decide(name, f"SKIP {zl} confirmed ({ctype}) but RR {rr:.2f} < {MIN_RR}")
            continue
        cands.append({"sym": name, "zone": z, "dir": direction, "entry": entry, "sl": sl, "tp": tp,
                      "rr": rr, "conf": ctype, "zl": zl, "late": not in_now})
    if cands:
        cands.sort(key=lambda s: (s["zone"]["tf"] == "4H", s["rr"]), reverse=True)
        best = cands[0]
        decide(name, f"SIGNAL {best['dir'].upper()} {best['zl']} entry {best['entry']:.2f} "
                     f"SL {best['sl']:.2f} TP {best['tp']:.2f} RR {best['rr']:.2f} ({best['conf']})")
        sigs.append(best)
        for c in cands[1:]:
            decide(name, f"SKIP {c['zl']} also valid but a better-ranked signal was sent this run")
    fresh_n = sum(1 for z in live if z["fresh"])
    return sigs, True, {"price": price, "fresh": fresh_n, "stale": False, "zones": live, "h1": h1,
                        "setups": waits, "atr": a1}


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
    z = s["zone"]
    arrow = "BUY (long)" if s["dir"] == "long" else "SELL (short)"
    return (f"=== {s['sym']} ===\n{arrow} - zone-to-zone setup\n"
            f"Zone: {z['tf']} {z['type']} {z['lo']:.2f} - {z['hi']:.2f} (fresh)\n"
            f"Confirmation: {s['conf']}\n"
            f"Entry ~ {s['entry']:.2f}\nStop: {s['sl']:.2f}\nTarget: {s['tp']:.2f} (next opposing zone)\n"
            f"RR: 1:{s['rr']:.1f}\nTime: {now_sast()}\n"
            + ("Note: price has already moved away from the zone since this setup formed (late/catch-up run) - check before acting.\n" if s.get("late") else "") +
            f"Note: futures price (GC=F / YM=F) is offset from broker spot - adjust levels on your chart.\n"
            f"{DISCLAIMER}")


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


def fmt_snapshot(snaps):
    lines = []
    for name in SYMBOLS:
        sn = snaps.get(name)
        if not sn:
            lines.append(f"{name}: data unavailable")
        else:
            if sn.get("stale"):
                lines.append(f"{name}: no current price (Yahoo data stale, last bar {sn['last']})")
            else:
                lines.append(f"{name}: {sn['price']:.2f} | fresh zones: {sn['fresh']}")
    return "\n".join(lines)



# ---------------- daily check-ins (09:00, 15:00, 19:00 SAST, every day) ----------------
CHECKINS = {"morning": 9 * 60, "midday": 15 * 60, "evening": 19 * 60}   # SAST minutes; window = that hour
CHECKIN_ENV = os.getenv("CHECKIN", "").strip().lower()


def _fmt_zone(z, price):
    if z is None:
        return "none found"
    if z["lo"] <= price <= z["hi"]:
        d = "price inside"
    elif price > z["hi"]:
        d = f"{price - z['hi']:.0f} below price"
    else:
        d = f"{z['lo'] - price:.0f} above price"
    return f"{z['tf']} {z['lo']:.0f}-{z['hi']:.0f} ({d})"


def _dedupe_overlaps(zs):
    out = []
    for z in sorted(zs, key=lambda z: z["tf"] != "4H"):   # prefer 4H when overlapping
        if any(not (z["hi"] < o["lo"] or z["lo"] > o["hi"]) for o in out):
            continue
        out.append(z)
    return out


def nearest_zones(sn, n=1):
    price = sn["price"]
    fresh = [z for z in (sn.get("zones") or []) if z.get("fresh")]
    dem = sorted(_dedupe_overlaps([z for z in fresh if z["type"] == "demand" and z["lo"] <= price]),
                 key=lambda z: max(price - z["hi"], 0))
    sup = sorted(_dedupe_overlaps([z for z in fresh if z["type"] == "supply" and z["hi"] >= price]),
                 key=lambda z: max(z["lo"] - price, 0))
    return dem[:n], sup[:n]


def bias(sn):
    h1 = sn.get("h1")
    if h1 is None or len(h1) < 30:
        return "neutral"
    c = h1.Close
    price = sn["price"]
    d1 = price - float(c.iloc[-25])          # ~1 day of trading
    e20 = float(c.ewm(span=20).mean().iloc[-1])
    a = sn.get("atr") or 1
    score = (1 if d1 > 0.3 * a else -1 if d1 < -0.3 * a else 0) + (1 if price > e20 else -1)
    dem, sup = nearest_zones(sn)
    zone_note = ""
    if dem and sup:
        dd = max(price - dem[0]["hi"], 0); ds = max(sup[0]["lo"] - price, 0)
        if min(dd, ds) <= 2 * a:
            if dd < ds * 0.5:
                zone_note = ", price at demand (watch for buys)"
            elif ds < dd * 0.5:
                zone_note = ", price at supply (watch for sells)"
    label = "bullish" if score >= 2 else "bearish" if score <= -2 else "neutral"
    return label + zone_note


def symbol_block(name, sn, zones_n=1):
    if not sn:
        return f"{name}: data unavailable"
    price = sn["price"]
    head = f"{name} {price:.0f}" if name == "US30" else f"{name} {price:.1f}"
    if sn.get("stale"):
        head += f" (last price, {sn.get('last', 'stale')})"
    dem, sup = nearest_zones(sn, zones_n)
    out = [head,
           "  Demand: " + ("; ".join(_fmt_zone(z, price) for z in dem) or "none fresh below"),
           "  Supply: " + ("; ".join(_fmt_zone(z, price) for z in sup) or "none fresh above")]
    return "\n".join(out)


def build_checkin(kind, sast, snaps, day, weekend, sample=False):
    tag = " (sample)" if sample else ""
    date = f"{sast:%a %d %b}"
    if weekend:
        title = {"morning": "Morning update", "midday": "Midday update", "evening": "Evening wrap"}[kind]
        lines = [f"{title} {date}{tag} - market closed, no scanning"]
        for name in SYMBOLS:
            lines.append(symbol_block(name, snaps.get(name), zones_n=2))
        lines.append("Zones above = key zones for the week. Reopens Mon 01:00 SAST.")
        lines.append(DISCLAIMER)
        return "\n".join(lines)
    if kind == "morning":
        lines = [f"Morning update {date}{tag}"]
        for name in SYMBOLS:
            sn = snaps.get(name)
            lines.append(symbol_block(name, sn))
            if sn:
                lines.append(f"  Bias: {bias(sn)}")
                for w in sn.get("setups", [])[:2]:
                    lines.append(f"  Live setup: {w}")
        lines.append(DISCLAIMER)
        return "\n".join(lines)
    if kind == "midday":
        lines = [f"Midday update {date}{tag}"]
        for name in SYMBOLS:
            sn = snaps.get(name)
            lines.append(symbol_block(name, sn))
            if sn:
                lines.append(f"  Bias: {bias(sn)}")
                for w in sn.get("setups", [])[:2]:
                    lines.append(f"  Live setup: {w}")
        trig = day.get("signals", [])
        lines.append("Triggered since morning: " + ("; ".join(trig) if trig else "none"))
        lines.append("New York opens 16:30 SAST.")
        lines.append(DISCLAIMER)
        return "\n".join(lines)
    # evening
    lines = [f"Evening wrap {date}{tag}"]
    sigs = day.get("signals", [])
    if sigs:
        lines.append("Signals today:")
        for x in day.get("signal_results", []) or sigs:
            lines.append("- " + x)
    else:
        lines.append("Signals today: none")
    lines.append("Zones to watch tomorrow:")
    for name in SYMBOLS:
        lines.append(symbol_block(name, snaps.get(name)))
    lines.append(DISCLAIMER)
    return "\n".join(lines)


def signal_results(day, snaps):
    """For each signal sent today, check whether TP or SL was hit afterwards (using 1H bars)."""
    out = []
    for sg in day.get("signal_details", []):
        sn = snaps.get(sg["sym"])
        res = "open"
        if sn and sn.get("h1") is not None:
            h1 = sn["h1"]
            after = h1[h1.index >= datetime.fromisoformat(sg["time"]) - timedelta(hours=1)]
            for _, b in after.iterrows():
                if sg["dir"] == "long":
                    if b.Low <= sg["sl"]: res = "SL hit"; break
                    if b.High >= sg["tp"]: res = "TP hit"; break
                else:
                    if b.High >= sg["sl"]: res = "SL hit"; break
                    if b.Low <= sg["tp"]: res = "TP hit"; break
        out.append(f"{sg['sym']} {sg['dir'].upper()} entry {sg['entry']:.2f} SL {sg['sl']:.2f} "
                   f"TP {sg['tp']:.2f} RR 1:{sg['rr']:.1f} -> {res}")
    return out


def due_checkins(sast, day, forced=None):
    mins = sast.hour * 60 + sast.minute
    due = []
    for kind, start in CHECKINS.items():
        if day.get(f"checkin_{kind}"):
            continue
        if forced == kind:
            due.append(kind)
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
                                  f"TP {x['tp']:.2f} RR 1:{x['rr']:.1f}")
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
            day[f"checkin_{kind}"] = True
            if kind == "morning":
                day["open_sent"] = True
            if kind == "evening":
                day["close_sent"] = True
            decide("ALL", f"check-in {kind} sent")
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
