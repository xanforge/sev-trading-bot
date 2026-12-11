import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sev_trading_bot.exness import (AccountProfile, Signal, cascade_for,
                                    default_config, get_spec, read_signal,
                                    signal_from_order, size_position,
                                    write_signal)
from sev_trading_bot.sev import RiskManager, engulfing_zones


class TestCascade(unittest.TestCase):
    def test_default_cascades(self):
        self.assertEqual(cascade_for("D1"),
                         {"storyline": "D1", "breakout": ["H4", "H1"],
                          "entry": "H1"})
        self.assertEqual(cascade_for("H4")["breakout"], ["H1", "M15"])
        self.assertEqual(cascade_for("H4")["entry"], "M15")
        self.assertEqual(cascade_for("H1")["breakout"], ["M15", "M5"])
        self.assertEqual(cascade_for("H1")["entry"], "M5")

    def test_unknown_tf(self):
        with self.assertRaises(ValueError):
            cascade_for("M30")  # skipped in practical ladder
        with self.assertRaises(ValueError):
            cascade_for("XX")


class TestTenDollarSizing(unittest.TestCase):
    def test_profile_defaults(self):
        p = AccountProfile()
        self.assertEqual(p.equity, 10.0)
        self.assertEqual(p.risk_budget_usd(), 0.25)
        self.assertEqual(p.max_daily_loss_usd, 0.50)
        self.assertEqual(p.max_trades_day, 2)
        self.assertNotIn("hidden", p.engulfing_kinds)
        self.assertTrue(any("Cent" in w for w in p.warnings()))

    def test_xauusd_min_lot_math(self):
        spec = get_spec("XAUUSD")
        self.assertEqual(spec.contract_size, 100.0)
        # 0.01 lot, $1 stop = $1 risk; $0.20 stop = $0.20 fits $0.25.
        ok = size_position(spec, 2650.0, 2649.80, 0.25)
        self.assertTrue(ok.ok)
        self.assertAlmostEqual(ok.lots, 0.01)
        self.assertAlmostEqual(ok.risk_usd, 0.20)
        # $5 stop at min lot = $5 = 50% of $10 account: REFUSE.
        no = size_position(spec, 2650.0, 2645.0, 0.25)
        self.assertFalse(no.ok)
        self.assertAlmostEqual(no.min_lot_risk_usd, 5.0)
        self.assertIn("REFUSED", str(no))

    def test_xauusd_lots_floor_to_step(self):
        spec = get_spec("XAUUSD")
        # $0.10 stop: per-lot risk $10, budget $0.25 -> raw 0.025 -> 0.02.
        r = size_position(spec, 2650.0, 2649.90, 0.25)
        self.assertTrue(r.ok)
        self.assertAlmostEqual(r.lots, 0.02)
        self.assertAlmostEqual(r.risk_usd, 0.20)

    def test_ger40_min_lot_refusal_and_override(self):
        spec = get_spec("GER40")
        self.assertEqual(spec.contract_size, 1.0)
        # Default min 0.10, 25-point stop -> $2.50 risk: REFUSE on $10.
        no = size_position(spec, 19500.0, 19475.0, 0.25)
        self.assertFalse(no.ok)
        self.assertAlmostEqual(no.min_lot_risk_usd, 2.50)
        # If MT5 Specification says min 0.01, same trade fits exactly.
        spec2 = get_spec("GER40", {"min_lot": 0.01})
        ok = size_position(spec2, 19500.0, 19475.0, 0.25)
        self.assertTrue(ok.ok)
        self.assertAlmostEqual(ok.lots, 0.01)
        self.assertAlmostEqual(ok.risk_usd, 0.25)

    def test_suffix_and_unknown_symbol(self):
        self.assertEqual(get_spec("XAUUSDm").contract_size, 100.0)
        with self.assertRaises(ValueError):
            get_spec("BTCUSD")

    def test_zero_stop_refused(self):
        self.assertFalse(size_position(get_spec("XAUUSD"), 100, 100, 0.25).ok)


class TestRiskManagerFixed(unittest.TestCase):
    def test_daily_usd_cap_and_max_trades(self):
        rm = RiskManager()  # $10, fixed $0.25, cap $0.50, max 2/day
        now = datetime(2026, 12, 12, 10)
        self.assertTrue(rm.can_trade(now)[0])
        rm.record_open(now); rm.record_close(now, -1)   # -$0.25
        self.assertAlmostEqual(rm.equity, 9.75)
        self.assertTrue(rm.can_trade(now)[0])
        rm.record_open(now); rm.record_close(now, -1)   # -$0.50 cap hit
        ok, why = rm.can_trade(now)
        self.assertFalse(ok)
        self.assertIn("cap", why)
        # Next day resets.
        self.assertTrue(rm.can_trade(now + timedelta(days=1))[0])

    def test_percent_mode_still_available(self):
        rm = RiskManager(equity=10000, risk_mode="percent", risk_pct=0.5)
        self.assertAlmostEqual(rm.position_size(100, 99), 50)


class TestHiddenOff(unittest.TestCase):
    def _hidden_candidate(self):
        # Wick engulfs prior body, body inside prior range, close
        # beyond midpoint: would be 'hidden' if enabled.
        return {"ts": [datetime(2025, 1, 1)] * 2,
                "ct": [datetime(2025, 1, 1)] * 2,
                "o": [10.0, 9.4], "h": [10.1, 9.9], "l": [8.9, 8.8],
                "c": [9.0, 9.8], "v": [1, 1]}

    def test_hidden_not_in_default_zones(self):
        kinds = {z.kind for z in engulfing_zones(self._hidden_candidate())}
        self.assertNotIn("hidden", kinds)

    def test_hidden_only_when_explicitly_enabled(self):
        kinds = {z.kind for z in engulfing_zones(
            self._hidden_candidate(),
            kinds=("normal", "oc", "failed", "hidden"))}
        self.assertIn("hidden", kinds)


class TestSignalBridge(unittest.TestCase):
    def test_write_read_roundtrip(self):
        sig = Signal(symbol="XAUUSD", side=1, price=2650.0, sl=2649.8,
                     tp1=2650.3, tp2=2650.6, lots=0.01, risk_usd=0.20,
                     model="SNRC1", grade="B").finalize()
        with tempfile.TemporaryDirectory() as d:
            path = write_signal(sig, Path(d) / "sev_signal.json")
            data = json.loads(Path(path).read_text())
            self.assertEqual(data["side_name"], "buy_limit")
            back = read_signal(path)
            self.assertEqual(back.id, sig.id)
            self.assertEqual(back.symbol, "XAUUSD")

    def test_invalid_signal_refused(self):
        bad = Signal(symbol="XAUUSD", side=1, price=100, sl=101,
                     tp1=102, tp2=103, lots=0.01)
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                write_signal(bad, Path(d) / "x.json")

    def test_signal_from_order_refuses_min_lot(self):
        order = {"side": 1, "price": 2650.0, "sl": 2645.0,
                 "tp1": 2657.5, "tp2": 2665.0, "model": "QM", "grade": "B"}
        with self.assertRaises(ValueError):
            signal_from_order(order, "XAUUSD", AccountProfile())
        order["sl"] = 2649.8
        order["tp1"], order["tp2"] = 2650.3, 2650.6
        sig = signal_from_order(order, "XAUUSD", AccountProfile())
        self.assertAlmostEqual(sig.lots, 0.01)

    def test_default_config(self):
        cfg = default_config()
        self.assertEqual(cfg["symbols"], ["XAUUSD", "GER40"])
        self.assertIn("OFF", cfg["hidden_engulfing"])
        self.assertEqual(cfg["account"]["fixed_risk_usd"], 0.25)


if __name__ == "__main__":
    unittest.main()
