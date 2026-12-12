"""Unit tests for the limit-order logic. Run: python -m unittest discover -s tests -v"""
import os, sys, unittest
from datetime import datetime, timedelta, timezone
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import scanner as S  # noqa: E402

UTC = timezone.utc
T0 = datetime(2026, 12, 8, 8, 0, tzinfo=UTC)          # 10:00 SAST Tuesday


def m5(rows, start=T0):
    """rows: (open, high, low, close) every 5 minutes from start."""
    idx = pd.DatetimeIndex([start + timedelta(minutes=5 * i) for i in range(len(rows))])
    return pd.DataFrame(rows, index=idx, columns=["Open", "High", "Low", "Close"])


def order(**kw):
    o = {"id": "GOLD|15M|D|x", "sym": "GOLD", "dir": "long", "z_id": "15M|D|x", "z_lo": 3780.0, "z_hi": 3784.0,
         "ref_lo": None, "ref_hi": None, "entry": 3784.0, "sl": 3778.0, "stop_dist": 6.0, "floor_applied": False,
         "tp1": 3820.0, "tp1_src": "1H supply", "r1": 6.0, "tp2": 3844.0, "tp2_src": "10R target", "r2": 10.0,
         "lots": 0.04, "risk_usd": 24.0, "lot_min_applied": False, "bias": "neutral", "bias_why": "x", "counter": False,
         "confluence": None, "price_at_set": 3800.0, "created": T0.isoformat(),
         "expires_at": (T0 + timedelta(hours=8)).isoformat(), "checked": (T0 - timedelta(minutes=5)).isoformat(),
         "status": "pending", "info_only": False}
    o.update(kw)
    return o


class LotSizing(unittest.TestCase):
    def test_gold(self):
        self.assertEqual(S.lot_size("GOLD", 5.7)[0], 0.04)       # 25 / (5.7*100) = 0.0438 -> 0.04
        self.assertEqual(S.lot_size("GOLD", 1.0)[0], 0.25)
        lots, risk, mn = S.lot_size("GOLD", 30.0)                # 25/3000 = 0.008 -> min lot
        self.assertEqual(lots, 0.01); self.assertTrue(mn); self.assertGreater(risk, 25)

    def test_silver(self):
        self.assertEqual(S.lot_size("SILVER", 0.25)[0], 0.02)     # 25 / (0.25*5000) = 0.02
        self.assertEqual(S.lot_size("SILVER", 0.16)[0], 0.03)     # 25/800 = 0.03125 -> 0.03 (rounded down)
        lots, risk, mn = S.lot_size("SILVER", 0.60)               # 25/3000 = 0.0083 -> min lot
        self.assertEqual(lots, 0.01); self.assertTrue(mn); self.assertGreater(risk, 25)

    def test_never_above_risk_unless_min_lot(self):
        for stop in (2.5, 4.4, 7.7, 12.3):
            lots, risk, mn = S.lot_size("GOLD", stop)
            if not mn:
                self.assertLessEqual(risk, S.RISK_USD + 1e-9)


class Targets(unittest.TestCase):
    def test_tp1_is_first_structure_at_5r(self):
        # entry 100, stop 2 -> R = dist/2. levels at 2.5R, 5.5R, 12.5R
        t, why = S.select_targets("long", 100, 2, [(105, "a"), (111, "b"), (125, "c")], 5)
        self.assertIsNone(why)
        self.assertEqual((t["tp1"], t["tp1_src"]), (111, "b"))
        self.assertAlmostEqual(t["r1"], 5.5)
        # next structure (c) is at 12.5R >= 10R, so TP2 is the 10R price
        self.assertEqual(t["tp2"], 120); self.assertAlmostEqual(t["r2"], 10.0)

    def test_tp2_uses_structure_if_it_comes_before_10r(self):
        t, _ = S.select_targets("long", 100, 2, [(111, "b"), (116, "c")], 5)
        self.assertEqual(t["tp2"], 116); self.assertAlmostEqual(t["r2"], 8.0)

    def test_tp2_no_structure_beyond(self):
        t, _ = S.select_targets("long", 100, 2, [(111, "b")], 5)
        self.assertEqual(t["tp2"], 120); self.assertIn("no structure", t["tp2_src"])

    def test_tp1_already_10r(self):
        t, _ = S.select_targets("long", 100, 2, [(122, "far")], 5)
        self.assertIsNone(t["tp2"]); self.assertGreaterEqual(t["r1"], 10)

    def test_short_direction(self):
        t, _ = S.select_targets("short", 100, 2, [(95, "a"), (88, "b")], 5)
        self.assertEqual(t["tp1"], 88); self.assertAlmostEqual(t["r1"], 6.0); self.assertEqual(t["tp2"], 80)

    def test_skip_when_structure_not_5r(self):
        t, why = S.select_targets("long", 100, 2, [(105, "a"), (108, "b")], 5)
        self.assertIsNone(t); self.assertIn("5R", why)

    def test_skip_when_no_structure(self):
        t, why = S.select_targets("long", 100, 2, [], 5)
        self.assertIsNone(t); self.assertIn("no structural", why)

    def test_counter_bias_needs_8r(self):
        levels = [(111, "b")]                       # 5.5R
        self.assertIsNotNone(S.select_targets("long", 100, 2, levels, S.MIN_R_TP1)[0])
        self.assertIsNone(S.select_targets("long", 100, 2, levels, S.MIN_R_TP1_COUNTER)[0])
        self.assertIsNotNone(S.select_targets("long", 100, 2, [(117, "c")], S.MIN_R_TP1_COUNTER)[0])


def ctx(price=3800.0, a15=10.0, bias="neutral", htf=None):
    return {"price": price, "a15": a15, "bias": {"label": bias, "why": "test"}, "htf_live": htf or []}


def zone(lo, hi, typ="demand"):
    return {"id": f"15M|{'D' if typ == 'demand' else 'S'}|202612080800", "tf": "15M", "type": typ, "lo": lo, "hi": hi,
            "ts": pd.Timestamp(T0), "formed_end": pd.Timestamp(T0)}


EMPTY = pd.DataFrame(columns=["Open", "High", "Low", "Close"])
SUP = lambda lo, hi: {"tf": "1H", "type": "supply", "lo": lo, "hi": hi}


class BuildOrder(unittest.TestCase):
    def test_entry_at_near_edge_and_stop_with_buffer(self):
        o, code, why = S.build_order("GOLD", zone(3780, 3784), None, ctx(htf=[SUP(3830, 3840)]), EMPTY, EMPTY, T0)
        self.assertIsNone(code, why)
        self.assertEqual(o["entry"], 3784.0)                              # demand: near edge = top
        self.assertAlmostEqual(o["sl"], 3780 - S.STOP_BUFFER_ATR * 10)    # far edge minus 0.15 ATR15
        self.assertAlmostEqual(o["stop_dist"], 4 + 1.5)
        self.assertAlmostEqual(o["r1"], (3830 - 3784) / 5.5)

    def test_supply_zone_entry_is_bottom_edge(self):
        dem = {"tf": "4H", "type": "demand", "lo": 3700, "hi": 3720}
        o, code, why = S.build_order("GOLD", zone(3810, 3814, "supply"), None, ctx(price=3800, htf=[dem]), EMPTY, EMPTY, T0)
        self.assertIsNone(code, why)
        self.assertEqual(o["entry"], 3810.0); self.assertAlmostEqual(o["sl"], 3814 + 1.5); self.assertEqual(o["dir"], "short")
        self.assertEqual(o["tp1"], 3720)

    def test_refined_5m_zone_is_used(self):
        ref = {"lo": 3782.0, "hi": 3783.0}
        o, code, _ = S.build_order("GOLD", zone(3780, 3784), ref, ctx(htf=[SUP(3830, 3840)]), EMPTY, EMPTY, T0)
        self.assertEqual(o["entry"], 3783.0); self.assertAlmostEqual(o["sl"], 3782 - 1.5)

    def test_stop_floor_gold_and_silver(self):
        o, code, _ = S.build_order("GOLD", zone(3783.8, 3784.0), None, ctx(price=3786.0, a15=0.5, htf=[SUP(3830, 3840)]), EMPTY, EMPTY, T0)
        self.assertTrue(o["floor_applied"]); self.assertAlmostEqual(o["stop_dist"], S.MIN_STOP["GOLD"])
        self.assertAlmostEqual(o["sl"], 3784.0 - 1.0)
        dem = {"tf": "4H", "type": "demand", "lo": 42.5, "hi": 42.6}
        o, code, why = S.build_order("SILVER", zone(43.500, 43.505, "supply"), None, ctx(price=43.40, a15=0.05, htf=[dem]), EMPTY, EMPTY, T0)
        self.assertIsNone(code, why)
        self.assertTrue(o["floor_applied"]); self.assertAlmostEqual(o["stop_dist"], S.MIN_STOP["SILVER"])
        self.assertAlmostEqual(o["sl"], 43.500 + 0.03)

    def test_silver_entry_stop_and_lots(self):
        sup = {"tf": "1H", "type": "supply", "lo": 44.2, "hi": 44.3}
        o, code, why = S.build_order("SILVER", zone(43.40, 43.50), None, ctx(price=43.70, a15=0.2, htf=[sup]), EMPTY, EMPTY, T0)
        self.assertIsNone(code, why)
        self.assertEqual(o["entry"], 43.50)
        self.assertAlmostEqual(o["sl"], 43.40 - 0.15 * 0.2)
        self.assertAlmostEqual(o["stop_dist"], 0.13)
        self.assertEqual(o["lots"], 0.03)                                 # 25 / (0.13 * 5000) = 0.038 -> 0.03

    def test_rr_filter_skips_when_structure_too_close(self):
        o, code, why = S.build_order("GOLD", zone(3780, 3784), None, ctx(htf=[SUP(3800, 3810)]), EMPTY, EMPTY, T0)  # 16/5.5 = 2.9R
        self.assertIsNone(o); self.assertEqual(code, "r"); self.assertIn("5R", why)

    def test_counter_bias_needs_8r_and_is_flagged(self):
        c = ctx(bias="bearish", htf=[SUP(3830, 3840)])                   # 46/5.5 = 8.4R -> ok for counter (>=8)
        o, code, _ = S.build_order("GOLD", zone(3780, 3784), None, c, EMPTY, EMPTY, T0)
        self.assertTrue(o["counter"])
        c = ctx(bias="bearish", htf=[SUP(3820, 3830)])                   # 36/5.5 = 6.5R -> fine with bias, not counter
        o, code, why = S.build_order("GOLD", zone(3780, 3784), None, c, EMPTY, EMPTY, T0)
        self.assertIsNone(o); self.assertEqual(code, "r"); self.assertIn("counter-bias", why)

    def test_price_must_be_on_the_entry_side(self):
        o, code, _ = S.build_order("GOLD", zone(3780, 3784), None, ctx(price=3783, htf=[SUP(3830, 3840)]), EMPTY, EMPTY, T0)
        self.assertIsNone(o); self.assertEqual(code, "side")

    def test_lot_sizing_in_order(self):
        o, _, _ = S.build_order("GOLD", zone(3780, 3784), None, ctx(htf=[SUP(3830, 3840)]), EMPTY, EMPTY, T0)
        self.assertEqual(o["lots"], 0.04)                                 # 25 / (5.5 * 100) = 0.045 -> 0.04


class Lifecycle(unittest.TestCase):
    NOW = T0 + timedelta(hours=1)

    def test_tap_triggers(self):
        o = order()
        ev = S.advance_order(o, m5([(3790, 3792, 3788, 3790), (3788, 3789, 3783.5, 3786), (3786, 3790, 3785, 3789)]), self.NOW)
        self.assertEqual([e["kind"] for e in ev], ["TRIGGERED"])
        self.assertEqual(o["status"], "triggered")

    def test_tap_and_stop_same_bar_is_a_loss(self):
        o = order()
        ev = S.advance_order(o, m5([(3790, 3792, 3788, 3790), (3788, 3789, 3777, 3779)]), self.NOW)
        self.assertEqual([e["kind"] for e in ev], ["TRIGGERED", "SL"]); self.assertEqual(o["status"], "sl")
        self.assertEqual(o["r_result"], -1.0)

    def test_tp1_after_trigger(self):
        o = order()
        ev = S.advance_order(o, m5([(3790, 3792, 3783, 3790), (3790, 3822, 3789, 3820)]), self.NOW)
        self.assertEqual([e["kind"] for e in ev], ["TRIGGERED", "TP1"]); self.assertAlmostEqual(o["r_result"], 6.0)

    def test_same_bar_tap_and_tp1_is_not_counted_as_win(self):
        o = order()
        S.advance_order(o, m5([(3790, 3825, 3783, 3790)]), self.NOW)
        self.assertEqual(o["status"], "triggered")

    def test_invalidated_when_tp1_reached_without_tap(self):
        o = order()
        ev = S.advance_order(o, m5([(3790, 3795, 3788, 3794), (3794, 3821, 3793, 3820)]), self.NOW)
        self.assertEqual([e["kind"] for e in ev], ["INVALIDATED"]); self.assertIn("TP1", ev[0]["reason"])
        self.assertEqual(o["status"], "invalidated")

    def test_invalidated_when_candle_gaps_and_closes_through_zone(self):
        o = order()
        ev = S.advance_order(o, m5([(3790, 3792, 3788, 3790), (3776, 3777, 3770, 3772)]), self.NOW)
        self.assertEqual([e["kind"] for e in ev], ["INVALIDATED"]); self.assertIn("through", ev[0]["reason"])

    def test_short_side(self):
        o = order(dir="short", z_lo=3810.0, z_hi=3814.0, entry=3810.0, sl=3816.0, tp1=3776.0)
        ev = S.advance_order(o, m5([(3800, 3805, 3798, 3802), (3802, 3811, 3801, 3805)]), self.NOW)
        self.assertEqual([e["kind"] for e in ev], ["TRIGGERED"])
        o2 = order(dir="short", z_lo=3810.0, z_hi=3814.0, entry=3810.0, sl=3816.0, tp1=3776.0)
        ev = S.advance_order(o2, m5([(3800, 3805, 3775, 3777)]), self.NOW)
        self.assertEqual([e["kind"] for e in ev], ["INVALIDATED"])

    def test_expiry_and_no_double_processing(self):
        o = order(expires_at=(T0 + timedelta(minutes=30)).isoformat())
        ev = S.advance_order(o, m5([(3790, 3795, 3788, 3794)] * 3), T0 + timedelta(hours=1))
        self.assertEqual([e["kind"] for e in ev], ["EXPIRED"]); self.assertEqual(o["status"], "expired")
        self.assertEqual(S.advance_order(o, m5([(3790, 3795, 3770, 3794)] * 3), T0 + timedelta(hours=2)), [])

    def test_bars_after_checked_only(self):
        o = order()
        bars = m5([(3790, 3795, 3788, 3794), (3790, 3795, 3783, 3794), (3790, 3795, 3788, 3794)])
        S.advance_order(o, bars, self.NOW)
        self.assertEqual(o["checked"], bars.index[2].isoformat())
        self.assertEqual(S.advance_order(o, bars, self.NOW), [])            # re-run adds nothing new
        self.assertEqual(o["status"], "triggered")


def snaps_for(name, rows, start=T0):
    return {name: {"m5": m5(rows, start)}}


class DailyCap(unittest.TestCase):
    def fresh_state(self):
        return {"orders": {}, "days": {}, "sent": {}, "outbox": []}

    def mk(self, i, sym="GOLD", **kw):
        return order(id=f"{sym}|{i}", sym=sym, z_id=str(i), **kw)

    def test_third_tap_same_day_is_capped(self):
        st = self.fresh_state()
        for i in range(3):
            o = self.mk(i)
            st["orders"][o["id"]] = o
        snaps = snaps_for("GOLD", [(3790, 3792, 3783, 3790), (3790, 3795, 3788, 3794)])
        msgs = S.process(st, snaps, [], T0 + timedelta(hours=1), False)
        kinds = [m["kind"] for m in msgs]
        self.assertEqual(kinds.count("TRIGGERED"), 2)
        self.assertEqual(kinds.count("TAPCAP"), 1)
        self.assertEqual(kinds.count("CAP"), 1)
        self.assertEqual(st["days"]["2026-12-08"]["triggered"], 2)
        self.assertEqual(sorted(o["status"] for o in st["orders"].values()), ["tapped_capped", "triggered", "triggered"])

    def test_cap_is_combined_across_pairs(self):
        st = self.fresh_state()
        sv = dict(entry=43.50, sl=43.35, tp1=44.40, z_lo=43.40, z_hi=43.50)
        for o in (self.mk(1, "GOLD"), self.mk(2, "SILVER", **sv), self.mk(3, "SILVER", **sv)):
            st["orders"][o["id"]] = o
        snaps = {"GOLD": {"m5": m5([(3790, 3792, 3783, 3790)])}, "SILVER": {"m5": m5([(43.70, 43.72, 43.49, 43.60)])}}
        msgs = S.process(st, snaps, [], T0 + timedelta(hours=1), False)
        self.assertEqual([m["kind"] for m in msgs].count("TRIGGERED"), 2)
        self.assertEqual([m["kind"] for m in msgs].count("TAPCAP"), 1)

    def test_cap_resets_on_next_sast_day(self):
        st = self.fresh_state()
        late = datetime(2026, 12, 8, 21, 50, tzinfo=UTC)                 # 23:50 SAST Tue
        early = datetime(2026, 12, 8, 22, 10, tzinfo=UTC)                # 00:10 SAST Wed
        for i, t in enumerate([late, late, early]):
            o = self.mk(i, checked=(t - timedelta(minutes=5)).isoformat(), expires_at=(t + timedelta(hours=5)).isoformat())
            st["orders"][o["id"]] = o
        for o, t in zip(st["orders"].values(), [late, late, early]):
            S.process(st, snaps_for("GOLD", [(3790, 3792, 3783, 3790)], t), [], t + timedelta(minutes=10), False)
        self.assertEqual(st["days"]["2026-12-08"]["triggered"], 2)
        self.assertEqual(st["days"]["2026-12-09"]["triggered"], 1)
        self.assertNotIn("tapped_capped", [o["status"] for o in st["orders"].values()])

    def test_new_set_limit_after_cap_is_info_only(self):
        st = self.fresh_state()
        st["days"]["2026-12-08"] = {"triggered": 2, "signals": [], "skips": []}
        sn = {"GOLD": {"m5": m5([(3790, 3792, 3788, 3790)])}}
        cand = order(id="GOLD|new", z_id="new", checked=None)
        msgs = S.process(st, sn, [cand], T0 + timedelta(hours=1), True)
        self.assertEqual([m["kind"] for m in msgs], ["SET"])
        self.assertTrue(st["orders"]["GOLD|new"]["info_only"]); self.assertEqual(st["orders"]["GOLD|new"]["status"], "info")
        text = S.build_message("SET", st["orders"]["GOLD|new"])
        self.assertIn("daily trade cap reached", text); self.assertIn("INFO ONLY", text)

    def test_set_limit_normal_when_under_cap(self):
        st = self.fresh_state()
        sn = {"GOLD": {"m5": m5([(3790, 3792, 3788, 3790)])}}
        msgs = S.process(st, sn, [order(id="GOLD|n", z_id="n", checked=None)], T0 + timedelta(hours=1), True)
        self.assertFalse(st["orders"]["GOLD|n"]["info_only"]); self.assertEqual(st["orders"]["GOLD|n"]["status"], "pending")
        self.assertEqual(st["orders"]["GOLD|n"]["checked"], sn["GOLD"]["m5"].index[-1].isoformat())


class Dedupe(unittest.TestCase):
    def test_outbox_sends_each_alert_once(self):
        sent_texts = []
        S.telegram = lambda t: (sent_texts.append(t), True)[1]
        st = {"orders": {"GOLD|x": order(id="GOLD|x")}, "sent": {}, "outbox": []}
        S.spot_offset = lambda sym: (None, "test")
        msg = [{"key": "SET|GOLD|x", "kind": "SET", "oid": "GOLD|x"}]
        S.enqueue(st, [dict(m) for m in msg]); S.enqueue(st, [dict(m) for m in msg])
        self.assertEqual(len(st["outbox"]), 1)
        S.flush_outbox(st)
        S.enqueue(st, [dict(m) for m in msg]); S.flush_outbox(st)
        self.assertEqual(len(sent_texts), 1)

    def test_failed_send_is_retried(self):
        calls = []
        S.telegram = lambda t: (calls.append(1), len(calls) > 1)[1]
        S.spot_offset = lambda sym: (None, "test")
        st = {"orders": {"GOLD|x": order(id="GOLD|x")}, "sent": {}, "outbox": []}
        S.enqueue(st, [{"key": "SET|GOLD|x", "kind": "SET", "oid": "GOLD|x"}])
        S.flush_outbox(st); self.assertEqual(len(st["outbox"]), 1)
        S.flush_outbox(st); self.assertEqual(len(st["outbox"]), 0); self.assertIn("SET|GOLD|x", st["sent"])


class MessageText(unittest.TestCase):
    def test_set_limit_contents(self):
        S.spot_offset = lambda sym: (22.0, "test")
        t = S.build_message("SET", order(counter=True))
        for needle in ("SET LIMIT", "BUY LIMIT", "Entry (limit) 3784.00", "SL 3778.00", "stop $6.00", "TP1 3820.00", "6.0R",
                       "TP2 3844.00", "10.0R", "Lot for $25 risk: 0.04", "counter-bias, lower confidence", "Offset: GC=F is +22.0"):
            self.assertIn(needle, t)

    def test_silver_formatting(self):
        S.spot_offset = lambda sym: (-0.043, "test")
        o = order(id="SILVER|x", sym="SILVER", z_lo=43.401, z_hi=43.507, entry=43.507, sl=43.371, stop_dist=0.136,
                  tp1=44.301, tp2=44.867, lots=0.03, risk_usd=20.4, price_at_set=43.682)
        t = S.build_message("SET", o)
        for needle in ("SILVER BUY LIMIT", "Entry (limit) 43.507", "SL 43.371", "stop $0.136", "TP1 44.301", "TP2 44.867",
                       "15M zone 43.401-43.507", "0.175 above entry", "Offset: SI=F is -0.043 vs spot", "entry 43.550",
                       "$5,000/pt/lot"):
            self.assertIn(needle, t)
        self.assertNotIn("US30", t)

    def test_symbols_are_gold_and_silver(self):
        self.assertEqual(S.SYMBOLS, {"GOLD": "GC=F", "SILVER": "SI=F"})
        self.assertNotIn("US30", S.MIN_STOP)

    def test_floor_note_present(self):
        S.spot_offset = lambda sym: (None, "n/a")
        self.assertIn("sanity floor", S.build_message("SET", order(floor_applied=True)))


if __name__ == "__main__":
    unittest.main()
