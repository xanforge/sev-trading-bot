#!/usr/bin/env python3
"""Root shim so the original snr_backtest.py workflow works:
    python snr_backtest.py data.csv --strategy sev --htf D1
Real implementation: src/sev_trading_bot/backtest.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
from sev_trading_bot.backtest import *  # noqa: F401,F403
from sev_trading_bot import backtest as _bt
sys.modules[__name__] = _bt
