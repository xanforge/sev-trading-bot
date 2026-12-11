"""SEV (Structure Engulfing Volume) unified strategy — Blxkhearted Xvn's rules.

Pipeline (no storyline = no trade):
  1. Storyline: HTF fresh key level tapped, wick rejection, close back
     beyond the level, then external breakout 1-2 TFs lower.
     (Reuses snr_backtest.htf_sweep + build_storylines.)
  2. Engulfing zones (normal / OC / failed) in storyline direction =
     institutional participation zones price returns to. Hidden
     engulfing is DISABLED by owner decision (2026-12-11) pending an
     exact definition; enable only via explicit kinds/flag.
  3. Entry models two TFs lower: SNRC1, SNRC2, QM, QMC, QMM.
     LIMIT entry at the level; stop just beyond the wick (+ buffer).
  4. CRT (Candle Range Theory) target frame: HTF candle range swept on
     one side -> expansion toward the opposite side if unobstructed.
  5. Volume-profile grading A / B / no-trade (POC/HVN/LVN). Without
     volume data the grade is neutral B, never A.
  6. TP1 before opposing HVN/level (partial + breakeven), TP2 opposing
     key level / CRT extreme. Risk manager gates every order.

APPROXIMATIONS FLAGGED FOR USER CONFIRMATION:
  * Hidden engulfing: OFF by default (owner: ignore for now). The
    approximation code remains behind an explicit flag only.
  * Engulfing zone boundaries: engulfed candle body (default).
  * OC engulfing: open-close gap engulfing (current open beyond prior
    close, current close beyond prior open, bodies not fully engulfing).
"""
from __future__ import annotations

import os
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import backtest as bt


# --------------------------------------------------------------- engulfing ----
@dataclass
class Zone:
    side: int            # +1 bullish zone (buy), -1 bearish zone (sell)
    zl: float
    zh: float
    inval: float         # invalidation extreme beyond the zone
    t_arm: datetime
    kind: str            # normal | oc | failed | hidden
    index: int = 0


def engulfing_zones(series: dict, kinds=("normal", "oc", "failed")) -> list[Zone]:
    """Detect engulfing zones. series needs o/h/l/c and ct (close times);
    falls back to ts if ct missing."""
    o, h, l, c = series["o"], series["h"], series["l"], series["c"]
    ct = series.get("ct") or series["ts"]
    zones: list[Zone] = []
    for k in range(1, len(c)):
        o1, c1, o2, c2 = o[k - 1], c[k - 1], o[k], c[k]
        body1 = (min(o1, c1), max(o1, c1))
        bull_prev, bear_prev = c1 > o1, c1 < o1
        bull, bear = c2 > o2, c2 < o2
        normal_bull = bear_prev and bull and o2 <= c1 and c2 >= o1
        normal_bear = bull_prev and bear and o2 >= c1 and c2 <= o1
        if "normal" in kinds and normal_bull:
            zones.append(Zone(1, body1[0], body1[1], min(l[k], l[k - 1]), ct[k], "normal", k))
            continue
        if "normal" in kinds and normal_bear:
            zones.append(Zone(-1, body1[0], body1[1], max(h[k], h[k - 1]), ct[k], "normal", k))
            continue
        # OC: open-close gap engulfing without full body engulf.
        if "oc" in kinds:
            if bear_prev and bull and o2 < c1 and c2 > o1 and not normal_bull:
                zones.append(Zone(1, body1[0], body1[1], min(l[k], l[k - 1]), ct[k], "oc", k))
                continue
            if bull_prev and bear and o2 > c1 and c2 < o1 and not normal_bear:
                zones.append(Zone(-1, body1[0], body1[1], max(h[k], h[k - 1]), ct[k], "oc", k))
                continue
        # Failed: engulfing attempt that closes back inside prior body.
        if "failed" in kinds:
            if bear_prev and h[k] > o1 and c2 < o1 and c2 > c1:
                # Bullish attempt failed -> zone flips bearish participation.
                zones.append(Zone(-1, body1[0], body1[1], h[k], ct[k], "failed", k))
                continue
            if bull_prev and l[k] < o1 and c2 > o1 and c2 < c1:
                zones.append(Zone(1, body1[0], body1[1], l[k], ct[k], "failed", k))
                continue
        # Hidden (APPROXIMATION, confirm with user): wick engulfs prior
        # body, own body inside prior range, close beyond prior midpoint.
        if "hidden" in kinds:
            mid = (o1 + c1) / 2.0
            if bear_prev and l[k] <= c1 and body1[0] <= o2 <= body1[1] \
                    and body1[0] <= c2 <= body1[1] and c2 > mid and bull:
                zones.append(Zone(1, body1[0], body1[1], l[k], ct[k], "hidden", k))
            elif bull_prev and h[k] >= c1 and body1[0] <= o2 <= body1[1] \
                    and body1[0] <= c2 <= body1[1] and c2 < mid and bear:
                zones.append(Zone(-1, body1[0], body1[1], h[k], ct[k], "hidden", k))
    return zones


# ------------------------------------------------------------ entry models ----
@dataclass
class Setup:
    model: str           # SNRC1 | SNRC2 | QM | QMC | QMM
    side: int
    level: float         # limit entry level
    wick_extreme: float  # stop goes just beyond this
    index: int           # candle index where setup confirmed
    note: str = ""


def _crossings(c, level, side):
    """Indices where close crosses level in trade direction (bull: up)."""
    out = []
    for i in range(1, len(c)):
        if side == 1 and c[i - 1] < level <= c[i]:
            out.append(i)
        elif side == -1 and c[i - 1] > level >= c[i]:
            out.append(i)
    return out


def detect_snrc1(series, level, side):
    """Clean break-and-retest: body break, pullback touch, close away."""
    o, h, l, c = series["o"], series["h"], series["l"], series["c"]
    for b in _crossings(c, level, side):
        for i in range(b + 1, min(len(c), b + 30)):
            touched = l[i] <= level if side == 1 else h[i] >= level
            away = c[i] > level if side == 1 else c[i] < level
            broken = c[i] < level if side == 1 else c[i] > level
            if touched and away:
                wick = min(l[b:i + 1]) if side == 1 else max(h[b:i + 1])
                return Setup("SNRC1", side, level, wick, i, "clean break-retest")
            if broken and not touched:
                break
    return None


def detect_snrc2(series, level, side):
    """Inducement/oscillation: >=2 crossings around level, higher low
    (bull) / lower high (bear), retest, continuation close."""
    h, l, c = series["h"], series["l"], series["c"]
    crosses = _crossings(c, level, side) + _crossings(c, level, -side)
    crosses = sorted(set(crosses))
    if len(crosses) < 3:
        return None
    # Oscillation window: first to last crossing within 40 bars.
    for start in range(len(crosses)):
        window = [x for x in crosses[start:] if x - crosses[start] <= 40]
        if len(window) < 3:
            continue
        i0, i1 = window[0], window[-1]
        # Higher low / lower high inside oscillation.
        mid = (i0 + i1) // 2
        if side == 1:
            hl = min(l[mid:i1 + 1]) > min(l[i0:mid + 1]) if mid > i0 else False
        else:
            hl = max(h[mid:i1 + 1]) < max(h[i0:mid + 1]) if mid > i0 else False
        if not hl:
            continue
        for i in range(i1, min(len(c), i1 + 20)):
            touched = l[i] <= level * 1.001 if side == 1 else h[i] >= level * 0.999
            cont = c[i] > level if side == 1 else c[i] < level
            if touched and cont:
                wick = min(l[i0:i + 1]) if side == 1 else max(h[i0:i + 1])
                return Setup("SNRC2", side, level, wick, i,
                             "inducement oscillation + HL retest")
    return None


def _pivots_close(c):
    lows, highs = [], []
    for i in range(1, len(c) - 1):
        if c[i] < c[i - 1] and c[i] < c[i + 1]:
            lows.append((i, c[i]))
        elif c[i] > c[i - 1] and c[i] > c[i + 1]:
            highs.append((i, c[i]))
    return lows, highs


def detect_qm(series, side):
    """Quasimodo: lower low (head sweep) -> higher high (structure
    break) -> return to QM/base level. Bearish mirrored."""
    h, l, c = series["h"], series["l"], series["c"]
    lows, highs = _pivots_close(c)
    if side == 1:
        for a in range(len(lows) - 1):
            (i1, p1), (i2, p2) = lows[a], lows[a + 1]
            if p2 >= p1:
                continue  # need lower low (head)
            between = [(i, p) for i, p in highs if i1 < i < i2]
            if not between:
                continue
            qm_level = between[-1][1]  # left shoulder / base
            # Higher high after head.
            for i in range(i2 + 1, min(len(c), i2 + 40)):
                if c[i] > qm_level:
                    # Return to QM level.
                    for j in range(i + 1, min(len(c), i + 40)):
                        if l[j] <= qm_level and c[j] >= qm_level:
                            return Setup("QM", 1, qm_level, p2, j,
                                         "LL sweep, HH break, QM retest")
                    break
    else:
        for a in range(len(highs) - 1):
            (i1, p1), (i2, p2) = highs[a], highs[a + 1]
            if p2 <= p1:
                continue
            between = [(i, p) for i, p in lows if i1 < i < i2]
            if not between:
                continue
            qm_level = between[-1][1]
            for i in range(i2 + 1, min(len(c), i2 + 40)):
                if c[i] < qm_level:
                    for j in range(i + 1, min(len(c), i + 40)):
                        if h[j] >= qm_level and c[j] <= qm_level:
                            return Setup("QM", -1, qm_level, p2, j,
                                         "HH sweep, LL break, QM retest")
                    break
    return None


def detect_qmc(series, side):
    """Quasimodo Continuation: QM structure + ascending trendline of
    higher lows (bull) confluent with horizontal level at pullback."""
    qm = detect_qm(series, side)
    if qm is None:
        return None
    c, l, h = series["c"], series["l"], series["h"]
    lows, highs = _pivots_close(c)
    pts = lows if side == 1 else highs
    pts = [(i, p) for i, p in pts if i < qm.index]
    if len(pts) < 2:
        return None
    (i1, p1), (i2, p2) = pts[-2], pts[-1]
    if i2 == i1:
        return None
    slope = (p2 - p1) / (i2 - i1)
    if side == 1 and slope <= 0:
        return None
    if side == -1 and slope >= 0:
        return None
    tl_at = p1 + slope * (qm.index - i1)
    tol = max(abs(qm.level) * 0.002, 1e-9)
    if abs(tl_at - qm.level) <= tol * 5:
        return Setup("QMC", side, qm.level, qm.wick_extreme, qm.index,
                     "QM + trendline confluence")
    return None


def detect_qmm(series, level, side, deep_atr_mult=1.0, atr_value=None):
    """Quasimodo Manipulation: deep sweep beyond level, reclaim close,
    retest, continuation."""
    h, l, c = series["h"], series["l"], series["c"]
    rng = atr_value or (max(h) - min(l)) / max(len(c), 1) * 5
    deep = deep_atr_mult * rng
    for i in range(len(c)):
        swept = (l[i] < level - deep) if side == 1 else (h[i] > level + deep)
        if not swept:
            continue
        for j in range(i, min(len(c), i + 20)):
            reclaim = c[j] > level if side == 1 else c[j] < level
            if reclaim:
                for k in range(j + 1, min(len(c), j + 30)):
                    touched = l[k] <= level if side == 1 else h[k] >= level
                    cont = c[k] > level if side == 1 else c[k] < level
                    if touched and cont:
                        wick = min(l[i:k + 1]) if side == 1 else max(h[i:k + 1])
                        return Setup("QMM", side, level, wick, k,
                                     "deep manipulation sweep + reclaim")
                break
    return None


def detect_entry_models(series, level, side, models=("SNRC1", "SNRC2", "QM", "QMC", "QMM")):
    """Run requested detectors; return setups found (may be empty)."""
    out = []
    if "SNRC1" in models:
        s = detect_snrc1(series, level, side)
        if s: out.append(s)
    if "SNRC2" in models:
        s = detect_snrc2(series, level, side)
        if s: out.append(s)
    if "QMC" in models:
        s = detect_qmc(series, side)
        if s: out.append(s)
    if "QM" in models:
        s = detect_qm(series, side)
        if s: out.append(s)
    if "QMM" in models:
        s = detect_qmm(series, level, side)
        if s: out.append(s)
    return out


# --------------------------------------------------------- volume profile ----
@dataclass
class VolumeProfile:
    poc: float
    hvn: list = field(default_factory=list)   # (lo, hi) high-volume nodes
    lvn: list = field(default_factory=list)   # (lo, hi) low-volume nodes
    has_volume: bool = False


def volume_profile(series, bins: int = 24) -> VolumeProfile:
    vols = series.get("v") or []
    if not vols or sum(vols) <= 0:
        mid = series["c"][-1] if series["c"] else 0.0
        return VolumeProfile(poc=mid, has_volume=False)
    lo, hi = min(series["l"]), max(series["h"])
    if hi <= lo:
        return VolumeProfile(poc=lo, has_volume=False)
    width = (hi - lo) / bins
    buckets = [0.0] * bins
    for i in range(len(series["c"])):
        # Distribute candle volume across its range.
        a = max(0, min(bins - 1, int((series["l"][i] - lo) / width)))
        b = max(0, min(bins - 1, int((series["h"][i] - lo) / width)))
        share = vols[i] / (b - a + 1)
        for x in range(a, b + 1):
            buckets[x] += share
    poc_bin = max(range(bins), key=lambda x: buckets[x])
    poc = lo + (poc_bin + 0.5) * width
    mean_v = sum(buckets) / bins
    hvn = [(lo + i * width, lo + (i + 1) * width)
           for i, v in enumerate(buckets) if v >= 1.3 * mean_v]
    lvn = [(lo + i * width, lo + (i + 1) * width)
           for i, v in enumerate(buckets) if v <= 0.5 * mean_v]
    return VolumeProfile(poc=poc, hvn=hvn, lvn=lvn, has_volume=True)


def _in_nodes(price, nodes):
    return any(a <= price <= b for a, b in nodes)


def grade_setup(side, entry, stop, tp1, profile: VolumeProfile,
                storyline_complete=True, first_test=True, extra_confluence=False):
    """A / B / NO_TRADE grading per SEV + volume-profile integration."""
    if not storyline_complete:
        return "NO_TRADE"
    risk = abs(entry - stop)
    if risk <= 0:
        return "NO_TRADE"
    rr1 = side * (tp1 - entry) / risk if tp1 else 0
    if tp1 and rr1 < 1.0:
        return "NO_TRADE"  # opposing obstacle blocks before 1R
    if not profile.has_volume:
        return "B"  # neutral: never A without volume evidence
    at_hvn = _in_nodes(entry, profile.hvn)
    at_poc = abs(entry - profile.poc) <= risk
    at_lvn = _in_nodes(entry, profile.lvn)
    if at_lvn and not at_hvn and not at_poc:
        return "NO_TRADE"  # level with no volume support
    # LVN corridor toward TP1: mostly thin between entry and tp1.
    corridor_lvn = False
    if tp1:
        lo, hi = min(entry, tp1), max(entry, tp1)
        corridor_lvn = any(a >= lo and b <= hi for a, b in profile.lvn)
    if (at_hvn or at_poc) and first_test and corridor_lvn and rr1 >= 1.5 \
            and extra_confluence:
        return "A"
    if at_hvn or at_poc:
        return "A" if (first_test and rr1 >= 1.5) else "B"
    return "B"


# --------------------------------------------------------------------- CRT ----
def crt_frame(htf_series, index=-1):
    """Candle Range Theory frame from an HTF candle: range extremes.
    Sweep of one side -> target is the opposite side."""
    h, l = htf_series["h"][index], htf_series["l"][index]
    return {"range_high": h, "range_low": l, "mid": (h + l) / 2.0}


def crt_target(side, frame):
    return frame["range_high"] if side == 1 else frame["range_low"]


# ------------------------------------------------------------- risk manager ----
@dataclass
class RiskManager:
    equity: float = 10.0           # owner account ~$10 (Exness)
    risk_pct: float = 0.5          # % of equity (percent mode only)
    risk_mode: str = "fixed"       # "fixed" USD/trade | "percent"
    fixed_risk_usd: float = 0.25   # $10 acct: 1%=$0.10 is unusable
    max_daily_loss_r: float = 2.0  # stop for the day at -2R
    max_daily_loss_usd: float = 0.50  # hard $ cap (fixed mode)
    max_trades_day: int = 2
    max_open: int = 1
    kill_switch_file: str | None = None
    _day: object = None
    _day_r: float = 0.0
    _day_usd: float = 0.0
    _day_trades: int = 0
    _open: int = 0

    def killed(self) -> bool:
        if os.environ.get("SEV_KILL_SWITCH") == "1":
            return True
        return bool(self.kill_switch_file and os.path.exists(self.kill_switch_file))

    def _roll_day(self, when: datetime):
        day = when.date()
        if self._day != day:
            self._day, self._day_r, self._day_trades = day, 0.0, 0
            self._day_usd = 0.0

    def can_trade(self, when: datetime) -> tuple[bool, str]:
        self._roll_day(when)
        if self.killed():
            return False, "kill switch active"
        if self.risk_mode == "fixed" and \
                self._day_usd <= -abs(self.max_daily_loss_usd):
            return False, (f"daily loss cap "
                           f"-${abs(self.max_daily_loss_usd):.2f} hit")
        if self._day_r <= -abs(self.max_daily_loss_r):
            return False, f"daily loss limit {-abs(self.max_daily_loss_r)}R hit"
        if self._day_trades >= self.max_trades_day:
            return False, "max trades/day reached"
        if self._open >= self.max_open:
            return False, "max open positions reached"
        return True, "ok"

    def risk_budget_usd(self) -> float:
        if self.risk_mode == "percent":
            return self.equity * self.risk_pct / 100.0
        return self.fixed_risk_usd

    def position_size(self, entry: float, stop: float) -> float:
        """Units such that stop-out loses the risk budget. For MT5
        lots use exness.size_position (min-lot refusal); this unit
        size is for paper/backtest accounting."""
        dist = abs(entry - stop)
        if dist <= 0:
            return 0.0
        return self.risk_budget_usd() / dist

    def record_open(self, when: datetime):
        self._roll_day(when)
        self._day_trades += 1
        self._open += 1

    def record_close(self, when: datetime, r_multiple: float):
        self._roll_day(when)
        budget = self.risk_budget_usd()
        self._day_r += r_multiple
        self._day_usd += r_multiple * budget
        self._open = max(0, self._open - 1)
        self.equity += r_multiple * budget


# -------------------------------------------------------------- SEV orders ----
def sev_orders(data, a, htf, ltf, snr):
    """Build SEV orders compatible with snr_backtest.simulate().

    data: snr.Data; a: argparse namespace (see snr main defaults +
    sev_* options); snr: the snr_backtest module (storyline reuse).
    Returns (orders, storylines).
    """
    H = data.get(htf)
    events, _ = snr.htf_sweep(H, a)
    stories = snr.build_storylines(data, ltf, events, a)
    if not stories:
        return [], stories
    from .exness import cascade_for
    entry_tf = getattr(a, "sev_entry_tf", None) or cascade_for(htf)["entry"]
    if not data.ok(entry_tf):
        entry_tf = ltf
    E = data.get(entry_tf)
    if "ct" not in E:
        E["ct"] = snr.closes(E, entry_tf)
    kinds = ["normal", "oc", "failed"]
    if getattr(a, "sev_hidden_engulfing", False):
        kinds.append("hidden")  # opt-in only; owner default OFF
    zones = engulfing_zones(E, kinds=tuple(kinds))
    profile = volume_profile(data.get(htf))
    frame = crt_frame(H)
    risk_mgr = RiskManager(
        equity=getattr(a, "start_equity", 10.0),
        risk_pct=getattr(a, "sev_risk_pct", 0.5),
        risk_mode=getattr(a, "sev_risk_mode", "fixed"),
        fixed_risk_usd=getattr(a, "sev_fixed_risk_usd", 0.25),
        max_daily_loss_r=getattr(a, "sev_max_daily_loss_r", 2.0),
        max_daily_loss_usd=getattr(a, "sev_max_daily_loss_usd", 0.50),
        max_trades_day=getattr(a, "sev_max_trades_day", 2),
        kill_switch_file=getattr(a, "sev_kill_file", None),
    )
    models = tuple(m.strip().upper() for m in
                   getattr(a, "sev_models", "SNRC1,SNRC2,QM,QMC,QMM").split(",") if m.strip())
    buf = getattr(a, "buf_pips", 5.0) * a.pip
    ttl = timedelta(minutes=bt.TF_MIN[htf] * a.ttl)
    orders = []
    for gi, s in enumerate(stories):
        side = s["side"]
        # Engulfing zone in storyline direction, armed before/at story.
        zone = next((z for z in zones if z.side == side
                     and z.t_arm <= s["start"] + ttl), None)
        level_candidates = []
        for nm in ("qm", "gap", "sbr", "apex"):
            if s.get(nm) is not None:
                level_candidates.append(s[nm])
        if zone is not None:
            level_candidates.append((zone.zl + zone.zh) / 2.0)
        if not level_candidates:
            continue
        # Entry-model detection on entry TF slice after storyline start.
        i0 = bisect_left(E["ts"], s["start"])
        sub = {k: E[k][max(0, i0 - 60):] for k in ("ts", "o", "h", "l", "c", "v")
               if k in E}
        setups = []
        for lvl in level_candidates:
            setups += detect_entry_models(sub, lvl, side, models)
        if not setups:
            # No entry model = no trade (SEV discipline). Record nothing.
            continue
        setup = setups[0]
        entry = setup.level
        if side == 1 and entry >= s["bo_close"]:
            continue
        if side == -1 and entry <= s["bo_close"]:
            continue
        stop = setup.wick_extreme - side * buf
        # Minimum stop distance: avoid absurd RR from a wick hugging entry.
        atr_e = bt.atr(E["h"], E["l"], E["c"], 14)
        min_dist = max(buf, 0.25 * (atr_e[-1] if atr_e else 0), abs(entry) * 0.0005)
        if side * (entry - stop) < min_dist:
            stop = entry - side * min_dist
        # Targets: TP1 nearest opposing level/HVN edge, TP2 CRT/level.
        targets = [t for t in s["targets"] if side * (t - entry) > 0]
        tp2 = targets[min(1, len(targets) - 1)] if targets else crt_target(side, frame)
        if side * (tp2 - entry) <= 0:
            tp2 = entry + side * getattr(a, "rr", 3.0) * abs(entry - stop)
        tp1 = targets[0] if targets else entry + side * 1.5 * abs(entry - stop)
        if side * (tp1 - entry) <= 0 or abs(tp1 - entry) >= abs(tp2 - entry):
            tp1 = entry + side * min(1.5 * abs(entry - stop),
                                     abs(tp2 - entry) * 0.5)
        grade = grade_setup(side, entry, stop, tp1, profile,
                            storyline_complete=True,
                            extra_confluence=zone is not None)
        if grade == "NO_TRADE":
            continue
        ok, _why = risk_mgr.can_trade(s["start"])
        if not ok:
            continue
        exp = min(s["end"], s["start"] + ttl)
        od = snr.new_order(side, "limit", entry, stop, s["start"], exp,
                           ("sev", gi), f"SEV-{setup.model}-{grade}", a,
                           [tp1, tp2], "levels", "rr", 0)
        od["tp1"] = tp1
        od["tp2"] = tp2
        od["partial_frac"] = getattr(a, "sev_partial_frac", 0.5)
        od["grade"] = grade
        od["model"] = setup.model
        od["engulfing"] = zone.kind if zone else None
        od["position_size"] = risk_mgr.position_size(entry, stop)
        orders.append(od)
        risk_mgr.record_open(s["start"])
        risk_mgr.record_close(s["start"], 0.0)  # backtest: sequential anyway
    return orders, stories
