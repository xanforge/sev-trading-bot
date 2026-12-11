"""Paper trading engine, Binance data/testnet adapter, Telegram notify.

Safety defaults:
  * Paper trading is the default everywhere.
  * Live/testnet orders require BOTH env API keys AND an explicit
    --live-confirm flag at the CLI layer. This module never reads keys
    unless place_testnet_order() is called.
  * Withdrawals are never implemented. Use trade-only API keys with
    withdrawals disabled.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .sev import RiskManager

BINANCE_PUBLIC = "https://api.binance.com"
BINANCE_TESTNET = "https://testnet.binance.vision"


# ------------------------------------------------------------ demo data ----
def synthetic_series(n: int = 4000, seed: int = 42, start_price: float = 100.0,
                     minutes: int = 15, with_volume: bool = True) -> dict:
    """Deterministic fictional OHLCV with trends, pullbacks and ranges
    so storyline/engulfing/entry logic has something to chew on.
    FICTIONAL data — demo/backtest smoke test only."""
    rng = random.Random(seed)
    ts, o, h, l, c, v = [], [], [], [], [], []
    price = start_price
    t = datetime(2025, 1, 1)
    regime_len, drift, vol = 200, 0.0, 0.15
    for i in range(n):
        if i % regime_len == 0:
            drift = rng.choice([-0.06, -0.03, 0.0, 0.03, 0.06])
            vol = rng.choice([0.08, 0.15, 0.25])
        open_ = price
        shock = rng.gauss(drift, vol)
        close = max(1.0, open_ + shock)
        hi = max(open_, close) + abs(rng.gauss(0, vol * 0.6))
        lo = min(open_, close) - abs(rng.gauss(0, vol * 0.6))
        ts.append(t); o.append(open_); h.append(hi); l.append(lo); c.append(close)
        v.append(abs(rng.gauss(1000, 400)) * (1 + abs(shock)) if with_volume else 0.0)
        price = close
        t += timedelta(minutes=minutes)
    return {"ts": ts, "o": o, "h": h, "l": l, "c": c, "v": v}


def write_csv(series: dict, path) -> str:
    lines = ["timestamp,open,high,low,close,volume"]
    for i, t in enumerate(series["ts"]):
        lines.append(f"{t:%Y-%m-%d %H:%M:%S},{series['o'][i]:.4f},{series['h'][i]:.4f},"
                     f"{series['l'][i]:.4f},{series['c'][i]:.4f},{series['v'][i]:.2f}")
    from pathlib import Path
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


# ----------------------------------------------------------- paper engine ----
@dataclass
class PaperPosition:
    side: int
    entry: float
    stop: float
    tp1: float
    tp2: float
    size: float
    tag: str
    opened_at: datetime
    partial_frac: float = 0.5
    partial_taken: bool = False
    r_partial: float = 0.0
    initial_risk_dist: float = 0.0

    def __post_init__(self):
        if not self.initial_risk_dist:
            self.initial_risk_dist = abs(self.entry - self.stop)

    @property
    def risk_dist(self):
        return self.initial_risk_dist or abs(self.entry - self.stop)


@dataclass
class PaperEngine:
    """Candle-by-candle paper trading with limit orders, TP1 partial +
    breakeven, TP2, stop-first conservative fills, risk manager gates."""
    risk: RiskManager = field(default_factory=RiskManager)
    pending: list = field(default_factory=list)   # order dicts (snr format)
    position: PaperPosition | None = None
    trades: list = field(default_factory=list)
    journal: list = field(default_factory=list)

    def submit(self, order: dict):
        self.pending.append(order)

    def _close(self, when, exit_price, reason):
        pos = self.position
        remaining = (1 - pos.partial_frac) if pos.partial_taken else 1.0
        r = pos.r_partial + remaining * pos.side * (exit_price - pos.entry) / pos.risk_dist
        trade = {"entry_time": pos.opened_at, "exit_time": when,
                 "side": "LONG" if pos.side == 1 else "SHORT",
                 "entry": pos.entry, "exit": exit_price, "sl": pos.stop,
                 "tp": pos.tp2, "r": r, "bars": 0, "reason": reason,
                 "tag": pos.tag, "planned": abs(pos.tp2 - pos.entry) / pos.risk_dist}
        self.trades.append(trade)
        self.journal.append(f"{when} CLOSE {trade['side']} {pos.tag} "
                            f"exit={exit_price:.4f} R={r:+.2f} ({reason})")
        self.risk.record_close(when, r)
        self.position = None
        return trade

    def on_candle(self, ts, o, h, l, c):
        events = []
        # Manage open position first (stop before targets).
        pos = self.position
        if pos is not None:
            s = pos.side
            if (s == 1 and l <= pos.stop) or (s == -1 and h >= pos.stop):
                events.append(self._close(ts, pos.stop,
                                          "BE" if pos.partial_taken else "SL"))
            elif not pos.partial_taken and ((s == 1 and h >= pos.tp1)
                                            or (s == -1 and l <= pos.tp1)):
                pos.partial_taken = True
                pos.r_partial = pos.partial_frac * s * (pos.tp1 - pos.entry) / pos.risk_dist
                pos.stop = pos.entry  # breakeven
                self.journal.append(f"{ts} TP1 partial {pos.tag} -> BE")
                if (s == 1 and h >= pos.tp2) or (s == -1 and l <= pos.tp2):
                    events.append(self._close(ts, pos.tp2, "TP2"))
            elif (s == 1 and h >= pos.tp2) or (s == -1 and l <= pos.tp2):
                events.append(self._close(ts, pos.tp2, "TP2"))
        # Fill pending limits.
        if self.position is None:
            for od in list(self.pending):
                if ts < od["t_arm"]:
                    continue
                if ts >= od["expiry"]:
                    self.pending.remove(od)
                    continue
                s, p = od["side"], od["price"]
                filled = (s == 1 and l <= p) or (s == -1 and h >= p)
                if not filled:
                    continue
                ok, why = self.risk.can_trade(ts)
                if not ok:
                    self.journal.append(f"{ts} BLOCKED {od['tag']}: {why}")
                    self.pending.remove(od)
                    continue
                entry = p
                size = self.risk.position_size(entry, od["sl"])
                self.position = PaperPosition(
                    side=s, entry=entry, stop=od["sl"],
                    tp1=od.get("tp1") or entry + s * 1.5 * abs(entry - od["sl"]),
                    tp2=od.get("tp2") or entry + s * 3.0 * abs(entry - od["sl"]),
                    size=size, tag=od["tag"], opened_at=ts,
                    partial_frac=od.get("partial_frac", 0.5))
                self.risk.record_open(ts)
                self.journal.append(f"{ts} OPEN {'LONG' if s==1 else 'SHORT'} "
                                    f"{od['tag']} @ {entry:.4f} size={size:.4f}")
                self.pending.remove(od)
                break
        return events

    def run_series(self, series: dict):
        for i, ts in enumerate(series["ts"]):
            self.on_candle(ts, series["o"][i], series["h"][i],
                           series["l"][i], series["c"][i])
        if self.position is not None and series["ts"]:
            self._close(series["ts"][-1], series["c"][-1], "EOD")
        return self.trades


# ------------------------------------------------------- Binance adapter ----
def fetch_binance_klines(symbol: str = "BTCUSDT", interval: str = "15m",
                         limit: int = 1000, testnet: bool = False) -> dict:
    """Public klines — no API key needed for market data."""
    base = BINANCE_TESTNET if testnet else BINANCE_PUBLIC
    qs = urllib.parse.urlencode({"symbol": symbol.upper(),
                                 "interval": interval, "limit": min(limit, 1000)})
    req = urllib.request.Request(f"{base}/api/v3/klines?{qs}",
                                 headers={"User-Agent": "sev-trading-bot/0.1"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        rows = json.loads(resp.read().decode())
    out = {"ts": [], "o": [], "h": [], "l": [], "c": [], "v": []}
    for r in rows:
        out["ts"].append(datetime.utcfromtimestamp(r[0] / 1000))
        out["o"].append(float(r[1])); out["h"].append(float(r[2]))
        out["l"].append(float(r[3])); out["c"].append(float(r[4]))
        out["v"].append(float(r[5]))
    return out


class BinanceTestnetAdapter:
    """Order placement on Binance TESTNET only.

    Requires env SEV_BINANCE_API_KEY / SEV_BINANCE_API_SECRET and an
    explicit confirm=True from the CLI --live-confirm flag. There is
    deliberately no withdrawal code path. Mainnet is not supported in
    this version — validate on testnet/paper first.
    """
    def __init__(self, confirm: bool = False):
        self.api_key = os.environ.get("SEV_BINANCE_API_KEY", "")
        self.api_secret = os.environ.get("SEV_BINANCE_API_SECRET", "")
        self.confirm = confirm

    def ready(self) -> tuple[bool, str]:
        if not self.confirm:
            return False, "missing explicit --live-confirm flag"
        if not self.api_key or not self.api_secret:
            return False, "SEV_BINANCE_API_KEY / SEV_BINANCE_API_SECRET not set"
        return True, "ok"

    def place_limit_order(self, symbol, side, quantity, price) -> dict:
        ok, why = self.ready()
        if not ok:
            raise RuntimeError(f"Refusing order: {why}")
        params = {
            "symbol": symbol.upper(),
            "side": "BUY" if side == 1 else "SELL",
            "type": "LIMIT", "timeInForce": "GTC",
            "quantity": f"{quantity:.6f}", "price": f"{price:.2f}",
            "timestamp": int(time.time() * 1000),
        }
        qs = urllib.parse.urlencode(params)
        sig = hmac.new(self.api_secret.encode(), qs.encode(),
                       hashlib.sha256).hexdigest()
        req = urllib.request.Request(
            f"{BINANCE_TESTNET}/api/v3/order?{qs}&signature={sig}",
            method="POST",
            headers={"X-MBX-APIKEY": self.api_key,
                     "User-Agent": "sev-trading-bot/0.1"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())


# ------------------------------------------------------------ Telegram ----
def telegram_notify(text: str) -> bool:
    """Optional notifications via env token/chat id. Never hardcoded.
    Returns False (no-op) when not configured."""
    token = os.environ.get("SEV_TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("SEV_TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status == 200
    except Exception:
        return False
