import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sev_trading_bot import backtest as bt
from sev_trading_bot import snr_backtest as snr
from sev_trading_bot.cli import _args_namespace, _run_backtest
from sev_trading_bot.engine import (BinanceTestnetAdapter, PaperEngine,
                                    synthetic_series, telegram_notify, write_csv)
from sev_trading_bot.sev import (RiskManager, crt_frame, crt_target,
                                 detect_entry_models, detect_qm, detect_qmm,
                                 detect_snrc1, detect_snrc2, engulfing_zones,
                                 grade_setup, sev_orders, volume_profile)


def series_from(closes, spread=0.1, vol=100.0):
    ts = [datetime(2025, 1, 1) + timedelta(minutes=15 * i) for i in range(len(closes))]
    o = [closes[0]] + closes[:-1]
    return {"ts": ts, "ct": [t + timedelta(minutes=15) for t in ts],
            "o": o, "h": [max(a, b) + spread for a, b in zip(o, closes)],
            "l": [min(a, b) - spread for a, b in zip(o, closes)],
            "c": list(closes), "v": [vol] * len(closes)}


class TestBacktest(unittest.TestCase):
    def test_load_csv_formats(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.csv"
            p.write_text("timestamp,open,high,low,close,volume\n"
                         "2025-01-01 00:00:00,1,2,0.5,1.5,10\n"
                         "2025-01-01 00:15:00,1.5,2,1,1.8,12\n")
            s = bt.load_csv(p)
            self.assertEqual(len(s["c"]), 2)
            p2 = Path(d) / "b.csv"
            p2.write_text("<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\n"
                          "2025.01.01\t00:00:00\t1\t2\t0.5\t1.5\t10\n")
            self.assertEqual(bt.load_csv(p2)["c"], [1.5])
            p3 = Path(d) / "c.csv"
            p3.write_text("1735689600000,1,2,0.5,1.5,10\n1735690500000,1.5,2,1,1.8,9\n")
            self.assertEqual(len(bt.load_csv(p3)["c"]), 2)

    def test_resample_and_base_minutes(self):
        s = synthetic_series(n=96, minutes=15)
        self.assertAlmostEqual(bt.base_minutes(s), 15)
        h1 = bt.resample(s, "H1")
        self.assertEqual(len(h1["c"]), 24)
        d1 = bt.resample(s, "D1")
        self.assertEqual(len(d1["c"]), 1)
        self.assertEqual(d1["h"][0], max(s["h"]))
        self.assertEqual(d1["l"][0], min(s["l"]))
        for tf in bt.LADDER:
            self.assertTrue(bt.resample(s, tf)["c"])

    def test_atr_and_stats(self):
        a = bt.atr([2, 3, 4], [1, 1, 2], [1.5, 2.5, 3.5], 2)
        self.assertEqual(len(a), 3)
        self.assertTrue(all(x > 0 for x in a))
        trades = [{"r": r, "bars": 5} for r in (2, -1, 3, -1, -1, 2)]
        st = bt.compute_stats(trades, SimpleNamespace(rr=2, risk=1, start_equity=10000))
        self.assertEqual(st["trades"], 6)
        self.assertEqual(st["wins"], 3)
        self.assertAlmostEqual(st["win_rate"], 50)
        self.assertAlmostEqual(st["pf"], 7 / 3)
        self.assertEqual(st["loss_streak"], 2)
        self.assertTrue(st["max_dd_r"] >= 2)
        self.assertEqual(bt.fmt_pf(None), "n/a")
        self.assertIn("inf", bt.fmt_pf(float("inf")))

    def test_slice_dates(self):
        s = synthetic_series(n=200, minutes=15)
        out = bt.slice_dates(s, "2025-01-02", "2025-01-02")
        self.assertTrue(all(t.day == 2 for t in out["ts"]))


class TestEngulfing(unittest.TestCase):
    def test_normal_bull_bear(self):
        s = {"ts": [datetime(2025, 1, 1)] * 2, "ct": [datetime(2025, 1, 1)] * 2,
             "o": [10, 8.5], "h": [10.1, 10.2], "l": [8.9, 8.4],
             "c": [9, 10.1], "v": [1, 1]}
        z = engulfing_zones(s)
        self.assertTrue(any(x.kind == "normal" and x.side == 1 for x in z))

    def test_failed_kind_and_hidden_off_by_default(self):
        # Failed bullish attempt: wick above prior open, close back inside.
        s = {"ts": [datetime(2025, 1, 1)] * 2, "ct": [datetime(2025, 1, 1)] * 2,
             "o": [10, 9.2], "h": [10.1, 10.5], "l": [8.9, 9.1],
             "c": [9, 9.6], "v": [1, 1]}
        kinds = {x.kind for x in engulfing_zones(s)}
        self.assertIn("failed", kinds)


class TestEntryModels(unittest.TestCase):
    def test_snrc1(self):
        s = series_from([9, 9.5, 10.5, 10.2, 9.9, 10.4, 11])
        setup = detect_snrc1(s, 10.0, 1)
        self.assertIsNotNone(setup)
        self.assertEqual(setup.model, "SNRC1")

    def test_snrc2_oscillation(self):
        s = series_from([9.5, 10.5, 9.6, 10.6, 9.8, 10.7, 10.1, 10.9])
        setup = detect_snrc2(s, 10.0, 1)
        self.assertIsNotNone(setup)

    def test_qm(self):
        # LL head, HH break of shoulder, return to QM level.
        s = series_from([10, 9, 10, 8, 9, 10.5, 10.1, 10.6])
        setup = detect_qm(s, 1)
        self.assertIsNotNone(setup)
        self.assertEqual(setup.model, "QM")

    def test_qmm(self):
        s = series_from([10.5, 10.2, 8.0, 10.4, 10.05, 11.0], spread=0.1)
        setup = detect_qmm(s, 10.0, 1, atr_value=0.5)
        self.assertIsNotNone(setup)

    def test_detect_all_returns_list(self):
        s = series_from([9, 9.5, 10.5, 10.2, 9.9, 10.4, 11])
        self.assertIsInstance(detect_entry_models(s, 10.0, 1), list)


class TestVolumeAndCRT(unittest.TestCase):
    def test_profile_and_grade_no_volume_is_b(self):
        s = synthetic_series(n=500, with_volume=False)
        prof = volume_profile(s)
        self.assertFalse(prof.has_volume)
        self.assertEqual(grade_setup(1, 100, 99, 103, prof), "B")

    def test_grade_no_trade_obstacle_and_no_storyline(self):
        s = synthetic_series(n=500)
        prof = volume_profile(s)
        self.assertEqual(grade_setup(1, 100, 99, 100.5, prof), "NO_TRADE")
        self.assertEqual(grade_setup(1, 100, 99, 103, prof,
                                     storyline_complete=False), "NO_TRADE")

    def test_crt(self):
        s = series_from([10, 11, 12])
        frame = crt_frame(s)
        self.assertEqual(crt_target(1, frame), frame["range_high"])
        self.assertEqual(crt_target(-1, frame), frame["range_low"])


class TestRisk(unittest.TestCase):
    def test_position_size_and_limits(self):
        rm = RiskManager(equity=10000, risk_mode="percent", risk_pct=0.5, max_trades_day=2)
        self.assertAlmostEqual(rm.position_size(100, 99), 50)
        now = datetime(2025, 1, 1, 10)
        self.assertTrue(rm.can_trade(now)[0])
        rm.record_open(now); rm.record_close(now, -1)
        rm.record_open(now); rm.record_close(now, -1)
        self.assertFalse(rm.can_trade(now)[0])  # -2R daily limit / max trades

    def test_kill_switch_env(self):
        os.environ["SEV_KILL_SWITCH"] = "1"
        try:
            self.assertFalse(RiskManager().can_trade(datetime(2025, 1, 1))[0])
        finally:
            del os.environ["SEV_KILL_SWITCH"]


class TestPaperAndStrategies(unittest.TestCase):
    def test_paper_tp1_partial_be_tp2(self):
        eng = PaperEngine(risk=RiskManager())
        t0 = datetime(2025, 1, 1)
        eng.submit({"side": 1, "kind": "limit", "price": 100, "sl": 99,
                    "t_arm": t0, "expiry": t0 + timedelta(days=1),
                    "group": ("t", 1), "tag": "SEV-SNRC1-A",
                    "tp1": 101.5, "tp2": 103, "partial_frac": 0.5})
        eng.on_candle(t0, 100.5, 100.6, 99.9, 100.4)          # fill
        self.assertIsNotNone(eng.position)
        eng.on_candle(t0 + timedelta(hours=1), 100.4, 101.6, 100.3, 101.5)  # TP1
        self.assertTrue(eng.position.partial_taken)
        self.assertEqual(eng.position.stop, 100)               # BE
        eng.on_candle(t0 + timedelta(hours=2), 101.5, 103.1, 101.4, 103)    # TP2
        self.assertEqual(len(eng.trades), 1)
        self.assertAlmostEqual(eng.trades[0]["r"], 0.5 * 1.5 + 0.5 * 3)

    def test_paper_stop_first(self):
        eng = PaperEngine(risk=RiskManager())
        t0 = datetime(2025, 1, 1)
        eng.submit({"side": 1, "kind": "limit", "price": 100, "sl": 99,
                    "t_arm": t0, "expiry": t0 + timedelta(days=1),
                    "group": ("t", 1), "tag": "X", "tp1": 101.5, "tp2": 103})
        eng.on_candle(t0, 100.5, 100.6, 99.9, 100.4)
        eng.on_candle(t0 + timedelta(hours=1), 100, 104, 98, 103)
        self.assertEqual(eng.trades[0]["reason"], "SL")
        self.assertAlmostEqual(eng.trades[0]["r"], -1)

    def test_all_strategies_run_on_synthetic(self):
        s = synthetic_series(n=6000, seed=42)
        for strat in ("sev", "msnr", "ems", "alchemist"):
            trades, _ = _run_backtest(s, strat, "D1")
            self.assertIsInstance(trades, list)

    def test_sev_orders_shape(self):
        s = synthetic_series(n=6000, seed=42)
        a = _args_namespace(strategy="sev")
        a.pip = snr.auto_pip(s["c"])
        data = snr.Data(s, 0.0)
        orders, stories = sev_orders(data, a, "D1", "H4", snr)
        for od in orders:
            self.assertEqual(od["kind"], "limit")
            self.assertIn(od["grade"], ("A", "B"))
            self.assertTrue(od["tp1"] and od["tp2"])

    def test_sample_csv_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p = str(Path(d) / "sample.csv")
            write_csv(synthetic_series(n=100), p)
            self.assertEqual(len(bt.load_csv(p)["c"]), 100)


class TestSafety(unittest.TestCase):
    def test_testnet_refuses_without_confirm_or_keys(self):
        adapter = BinanceTestnetAdapter(confirm=False)
        self.assertFalse(adapter.ready()[0])
        with self.assertRaises(RuntimeError):
            adapter.place_limit_order("BTCUSDT", 1, 0.001, 100)

    def test_telegram_noop_without_env(self):
        for k in ("SEV_TELEGRAM_BOT_TOKEN", "SEV_TELEGRAM_CHAT_ID"):
            os.environ.pop(k, None)
        self.assertFalse(telegram_notify("hi"))


if __name__ == "__main__":
    unittest.main()
