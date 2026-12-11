#!/usr/bin/env python3
"""Original snr_backtest entry point (preserved/adapted in package).
    python snr_backtest.py data.csv --strategy sev|msnr|ems|alchemist --htf D1"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
from sev_trading_bot.snr_backtest import main
if __name__ == "__main__":
    main()
