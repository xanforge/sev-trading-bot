"""Exness / MT5 configuration, $10-account risk sizing, signal bridge.

Broker facts are ASSUMPTIONS to verify in MT5 (Market Watch -> symbol ->
Specification) because Exness specs vary by account type/entity:
  * XAUUSD: contract 100 oz/lot, min/step 0.01 lot. Tick 0.01, tick
    value $1.00 per lot, so 0.01 lot moves $1 per $1.00 gold move and
    $0.01 per $0.01 tick.
  * GER40 (DAX40, may appear as DE30/GER40 with suffixes): contract
    1 index unit/lot, tick 0.01, tick value $0.01 per lot, so 1.00 lot
    moves $1 per 1 index point. Minimum lot is often 0.07-0.10 for
    indices (NOT 0.01) depending on account type; default here is the
    conservative 0.10. That alone usually makes GER40 untradeable on a
    $10 account inside a $0.25 risk cap -- the sizer REFUSES rather
    than oversizing.

$10 account reality: 1% risk = $0.10, below what minimum lots allow
for most SEV stop distances. Default profile is therefore fixed-dollar:
$0.25/trade (2.5% of $10), hard daily loss cap $0.50, max 2 trades/day,
and a min-lot check that refuses any trade whose minimum-lot risk
exceeds the budget. An Exness Standard Cent account (balance shown in
cents, symbols often suffixed 'm', e.g. XAUUSDm) is strongly
recommended: it makes lot granularity ~100x finer. Verify GER40 is
even offered on the cent account before planning around it.

No guaranteed returns. Demo first. The Python MetaTrader5 package only
works with a locally running Windows MT5 terminal, so live execution
here is: (a) the native MQL5 EA in mql5/, or (b) this JSON signal-file
bridge that the EA (or any terminal-side reader) consumes.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Practical SEV cascade ladder (M30 skipped, per owner's rules):
# storyline HTF -> breakout 1-2 TF lower -> entry models 2 TF lower.
CASCADE_LADDER = ["MN1", "W1", "D1", "H4", "H1", "M15", "M5", "M1"]

DEFAULT_CASCADES = {
    "MN1": {"storyline": "MN1", "breakout": ["W1", "D1"], "entry": "D1"},
    "W1": {"storyline": "W1", "breakout": ["D1", "H4"], "entry": "H4"},
    "D1": {"storyline": "D1", "breakout": ["H4", "H1"], "entry": "H1"},
    "H4": {"storyline": "H4", "breakout": ["H1", "M15"], "entry": "M15"},
    "H1": {"storyline": "H1", "breakout": ["M15", "M5"], "entry": "M5"},
    "M15": {"storyline": "M15", "breakout": ["M5", "M1"], "entry": "M1"},
}

DEFAULT_SYMBOLS = ("XAUUSD", "GER40")
# Hidden engulfing: OFF by owner decision 2026-12-11 (definition pending).
DEFAULT_ENGULFING_KINDS = ("normal", "oc", "failed")


def cascade_for(storyline_tf: str) -> dict:
    """SEV timeframe cascade for a storyline TF (configurable by caller
    overriding breakout/entry). Raises ValueError for unknown TF."""
    tf = storyline_tf.upper()
    if tf in DEFAULT_CASCADES:
        return dict(DEFAULT_CASCADES[tf])
    if tf in CASCADE_LADDER:
        i = CASCADE_LADDER.index(tf)
        breakout = CASCADE_LADDER[i + 1:i + 3]
        entry = CASCADE_LADDER[min(i + 2, len(CASCADE_LADDER) - 1)]
        return {"storyline": tf, "breakout": breakout, "entry": entry}
    raise ValueError(f"unknown timeframe {storyline_tf!r}; "
                     f"use one of {CASCADE_LADDER}")


@dataclass
class SymbolSpec:
    symbol: str
    contract_size: float      # units per 1.00 lot
    min_lot: float
    lot_step: float
    tick_size: float          # smallest price increment
    tick_value_per_lot: float  # account-currency value of 1 tick, 1.00 lot
    max_lot: float = 100.0
    note: str = ""

    def risk_per_lot(self, entry: float, stop: float) -> float:
        """Currency lost at stop for 1.00 lot."""
        dist = abs(entry - stop)
        if dist <= 0 or self.tick_size <= 0:
            return 0.0
        return dist / self.tick_size * self.tick_value_per_lot

    def risk_at_lots(self, entry: float, stop: float, lots: float) -> float:
        return self.risk_per_lot(entry, stop) * lots


# Defaults are documented assumptions; override from MT5 Specification.
SPECS: dict[str, SymbolSpec] = {
    "XAUUSD": SymbolSpec(
        symbol="XAUUSD", contract_size=100.0, min_lot=0.01, lot_step=0.01,
        tick_size=0.01, tick_value_per_lot=1.0,
        note="100 oz/lot; 0.01 lot = 1 oz = $1 per $1 gold move. "
             "Cent account symbol often XAUUSDm."),
    "GER40": SymbolSpec(
        symbol="GER40", contract_size=1.0, min_lot=0.10, lot_step=0.01,
        tick_size=0.01, tick_value_per_lot=0.01,
        note="1 index unit/lot; 1.00 lot = $1 per 1 point. Min lot "
             "often 0.07-0.10 by account type (conservative 0.10 "
             "default) -- verify in MT5 Specification. May be DE30."),
}


def get_spec(symbol: str, overrides: dict | None = None) -> SymbolSpec:
    """Spec for XAUUSD/GER40 (suffixes like XAUUSDm/GER40m tolerated),
    with optional field overrides from the user's MT5 Specification."""
    key = symbol.upper().rstrip("M._-")
    for name in SPECS:
        if key.startswith(name) or name.startswith(key):
            spec = SymbolSpec(**asdict(SPECS[name]))
            break
    else:
        raise ValueError(f"no default spec for {symbol!r}; configured "
                         f"symbols: {sorted(SPECS)} (add a spec first)")
    spec.symbol = symbol.upper()
    for k, v in (overrides or {}).items():
        if not hasattr(spec, k):
            raise ValueError(f"unknown spec field {k!r}")
        setattr(spec, k, v)
    return spec


@dataclass
class AccountProfile:
    """Default $10 Exness profile (fixed-dollar risk)."""
    equity: float = 10.0
    risk_mode: str = "fixed"          # "fixed" USD/trade | "percent"
    fixed_risk_usd: float = 0.25      # 2.5% of $10; 1%=$0.10 is unusable
    risk_pct: float = 0.5             # used only in percent mode
    max_daily_loss_usd: float = 0.50  # hard cap: stop for the day
    max_trades_day: int = 2
    max_open: int = 1
    account_type: str = "standard_cent_recommended"
    symbols: tuple = DEFAULT_SYMBOLS
    storyline_tf: str = "H4"          # default cascade H4->H1->M15
    engulfing_kinds: tuple = DEFAULT_ENGULFING_KINDS  # hidden OFF
    magic: int = 20261211

    def risk_budget_usd(self) -> float:
        if self.risk_mode == "percent":
            return self.equity * self.risk_pct / 100.0
        return self.fixed_risk_usd

    def warnings(self) -> list[str]:
        out = []
        if self.equity <= 20:
            out.append(
                f"${self.equity:,.2f} account: 1% risk = "
                f"${self.equity * 0.01:.2f}, below minimum-lot reality. "
                "Use an Exness Standard Cent account (strongly "
                "recommended) and expect the sizer to REFUSE many "
                "setups whose min-lot risk exceeds the cap.")
            out.append(
                "On a $10 STANDARD account, 0.01 lot XAUUSD with a "
                "$5 stop risks $5 (50% of account); a $10 stop risks "
                "the whole account. GER40 min lot (often 0.07-0.10) "
                "is usually worse. Never widen risk to 'make it fit'.")
        return out


@dataclass
class SizingResult:
    ok: bool
    symbol: str
    lots: float = 0.0
    risk_usd: float = 0.0
    budget_usd: float = 0.0
    min_lot_risk_usd: float = 0.0
    reason: str = ""

    def __str__(self):
        if self.ok:
            return (f"{self.symbol}: {self.lots:.2f} lots, risk "
                    f"${self.risk_usd:.2f} (budget ${self.budget_usd:.2f})")
        return f"{self.symbol}: REFUSED - {self.reason}"


def size_position(spec: SymbolSpec, entry: float, stop: float,
                  budget_usd: float) -> SizingResult:
    """Lot size inside budget, floored to lot step. REFUSES (ok=False)
    when even the minimum lot risks more than the budget."""
    dist = abs(entry - stop)
    if dist <= 0:
        return SizingResult(False, spec.symbol, budget_usd=budget_usd,
                            reason="stop distance is zero")
    if budget_usd <= 0:
        return SizingResult(False, spec.symbol, budget_usd=budget_usd,
                            reason="risk budget is zero/negative")
    per_lot = spec.risk_per_lot(entry, stop)
    min_risk = per_lot * spec.min_lot
    if min_risk > budget_usd + 1e-9:
        return SizingResult(
            False, spec.symbol, budget_usd=budget_usd,
            min_lot_risk_usd=min_risk,
            reason=(f"minimum lot {spec.min_lot:.2f} risks "
                    f"${min_risk:.2f} at this stop, over the "
                    f"${budget_usd:.2f} cap. Tighten stop, raise cap "
                    "knowingly, use a cent account, or skip the trade."))
    raw = budget_usd / per_lot
    lots = math.floor(raw / spec.lot_step + 1e-9) * spec.lot_step
    lots = round(min(lots, spec.max_lot), 8)
    if lots < spec.min_lot - 1e-9:
        return SizingResult(False, spec.symbol, budget_usd=budget_usd,
                            min_lot_risk_usd=min_risk,
                            reason="computed lots below minimum lot")
    return SizingResult(True, spec.symbol, lots=lots,
                        risk_usd=spec.risk_at_lots(entry, stop, lots),
                        budget_usd=budget_usd, min_lot_risk_usd=min_risk,
                        reason="ok")


# ------------------------------------------------------- signal bridge ----
@dataclass
class Signal:
    symbol: str
    side: int                 # +1 buy limit, -1 sell limit
    price: float              # limit entry at SEV level
    sl: float                 # just beyond the wick
    tp1: float
    tp2: float
    lots: float
    risk_usd: float = 0.0
    model: str = ""           # SNRC1/SNRC2/QM/QMC/QMM
    grade: str = ""           # A/B
    magic: int = 20261211
    partial_frac: float = 0.5
    created_utc: str = ""
    expires_utc: str = ""
    id: str = ""

    def validate(self) -> list[str]:
        errs = []
        if self.side not in (1, -1):
            errs.append("side must be +1/-1")
        if self.side == 1 and not (self.sl < self.price < self.tp1 <= self.tp2):
            errs.append("buy needs sl < price < tp1 <= tp2")
        if self.side == -1 and not (self.sl > self.price > self.tp1 >= self.tp2):
            errs.append("sell needs sl > price > tp1 >= tp2")
        if self.lots <= 0:
            errs.append("lots must be positive (sizer refusal = no signal)")
        return errs

    def finalize(self, ttl_hours: float = 24.0) -> "Signal":
        now = datetime.now(timezone.utc)
        self.created_utc = now.isoformat(timespec="seconds")
        self.expires_utc = (now + timedelta(hours=ttl_hours)).isoformat(
            timespec="seconds")
        raw = json.dumps([self.symbol, self.side, self.price, self.sl,
                          self.tp1, self.tp2, self.created_utc],
                         sort_keys=True)
        self.id = hashlib.sha256(raw.encode()).hexdigest()[:16]
        return self

    def to_dict(self) -> dict:
        d = asdict(self)
        d["side_name"] = "buy_limit" if self.side == 1 else "sell_limit"
        d["source"] = "sev-trading-bot signal bridge"
        d["warning"] = ("Demo/paper validate first. EA must re-check "
                        "spread, stops level, margin and daily caps.")
        return d


def write_signal(signal: Signal, path: str | Path) -> str:
    """Write one JSON signal for the MT5 EA / terminal-side reader.
    Refuses invalid signals. Atomic replace so the EA never reads a
    half-written file."""
    errs = signal.validate()
    if errs:
        raise ValueError("invalid signal: " + "; ".join(errs))
    if not signal.id:
        signal.finalize()
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(signal.to_dict(), indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, p)
    return str(p)


def read_signal(path: str | Path) -> Signal:
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    keep = {k: d[k] for k in Signal.__dataclass_fields__ if k in d}
    sig = Signal(**keep)
    errs = sig.validate()
    if errs:
        raise ValueError("invalid signal file: " + "; ".join(errs))
    return sig


def signal_from_order(order: dict, symbol: str, profile: AccountProfile,
                      spec_overrides: dict | None = None) -> Signal:
    """SEV order dict -> sized Signal. Raises ValueError with the
    refusal reason when min-lot risk exceeds the $ cap."""
    spec = get_spec(symbol, spec_overrides)
    entry, stop = order["price"], order["sl"]
    sized = size_position(spec, entry, stop, profile.risk_budget_usd())
    if not sized.ok:
        raise ValueError(str(sized))
    side = order["side"]
    risk_dist = abs(entry - stop)
    return Signal(
        symbol=spec.symbol, side=side, price=entry, sl=stop,
        tp1=order.get("tp1") or entry + side * 1.5 * risk_dist,
        tp2=order.get("tp2") or entry + side * 3.0 * risk_dist,
        lots=sized.lots, risk_usd=round(sized.risk_usd, 4),
        model=order.get("model", ""), grade=order.get("grade", ""),
        magic=profile.magic,
        partial_frac=order.get("partial_frac", 0.5)).finalize()


def default_config() -> dict:
    profile = AccountProfile()
    return {
        "broker": "Exness MT5",
        "symbols": list(DEFAULT_SYMBOLS),
        "specs": {k: asdict(v) for k, v in SPECS.items()},
        "account": asdict(profile),
        "cascade_default": cascade_for(profile.storyline_tf),
        "cascades": DEFAULT_CASCADES,
        "engulfing_kinds": list(DEFAULT_ENGULFING_KINDS),
        "hidden_engulfing": "OFF (owner decision; definition pending)",
        "warnings": profile.warnings(),
    }
