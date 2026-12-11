#!/usr/bin/env python3
"""
snr_backtest.py - backtests of three SnR-style systems (pure Python, Termux friendly).
Needs backtest.py in the same folder (it reuses the CSV loader, resampler and stats).

  --strategy msnr       Malaysian SnR: fresh level -> rejection -> lower-TF breakout
                        = "storyline", then HNS entries (APEX / QM / GAP / SBR)
  --strategy ems        EMS Trinity: MSNR storyline bias + HTF engulfing zone
                        + SMC entry (liquidity sweep then break of structure)
  --strategy alchemist  Alchemist SnR: storyline bias + strong S/R + trendline
                        3rd touch with HTF POI (level / FVG) confluence

Give it ONE lower-timeframe CSV (M5 / M15 / H1). Every higher timeframe is resampled.
The lowest timeframe in the file is also the execution / confirmation timeframe.

EXAMPLES
  python snr_backtest.py EURUSD_M15.csv --strategy msnr --htf D1
  python snr_backtest.py EURUSD_M15.csv --strategy msnr --htf W1,D1,H4 --spread-pips 1
  python snr_backtest.py EURUSD_M15.csv --strategy ems --htf W1 --smc-tf H4
  python snr_backtest.py EURUSD_M15.csv --strategy alchemist --htf D1 --entry-tf H1

  --htf is the timeframe the storyline starts on (rejection of a fresh level).
  The breakout timeframe defaults to one step below it, ladder:
  MN1 > W1 > D1 > H4 > H1 > M30 > M15 > M5 > M1.   Several --htf values are run
  one after another with a summary table at the end.

IMPORTANT - these are my coded interpretations of the PDFs. Chart reading is partly
subjective, so a few things are simplified (see the notes printed by --help-rules).
"""
import argparse
import os
import statistics
import sys
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime, timedelta
from types import SimpleNamespace

try:
    from . import backtest as bt
except ImportError:  # run as loose script beside backtest.py
    import backtest as bt

LADDER = ["MN1", "W1", "D1", "H4", "H1", "M30", "M15", "M5", "M1"]
INF_T = datetime.max

RULES = """
RULES AS CODED
Levels (all strategies): line-chart (close) pivots. A-shape = peak close = resistance,
  V-shape = trough close = support. Fresh until a later wick touches it. A wick touch that
  closes back = REJECTION (level becomes unfresh). A body close through it = break: the
  level flips (R<->S) and is fresh again. Max 2 uses (--max-uses).
Storyline: rejection candle on HTF, then on the next-lower TF a body close through the last
  opposite pivot that existed BEFORE the touch (external breakout). Active from the later of
  (breakout close, rejection candle close) until the HTF level is body-broken or an opposite
  storyline starts.
MSNR entries: APEX = peak close of the head (limit, no confirmation). QM = left-shoulder
  pivot, SBR/RBS = the broken pivot, GAP = open-close level between them. QM/GAP/SBR need a
  confirmation: after the level is touched, a close through the last micro-pivot on the
  execution TF, then market entry at the next open. SL 30 pips apex / 20 pips others,
  BE at +30 pips, TP = nearest fresh HTF level (or 200 pips).
EMS: bullish/bearish engulfing on --eg-tf in the storyline direction; zone = engulfed body.
  Price returns into the zone; on --smc-tf it must sweep a swing high/low and then close
  through the opposite swing (BOS). Entry at the next open (or --ems-entry retrace limit).
  SL beyond the sweep, TP = --rr x risk (3R by default).
Alchemist: strong resistance/support = swing that took liquidity then broke structure;
  trendline = line through an earlier extreme and that swing; entry on the 3rd touch/reject
  of the line. Confluence = trendline (1) + HTF level or FVG nearby (+1). --min-conf 2
  requires both. Not coded: 45-60 degree rule, engulfing-touch rule, obstacles, breaker
  block entries.
"""


# ------------------------------------------------------------------ helpers ----
def step_down(tf, n):
    return LADDER[min(LADDER.index(tf) + n, len(LADDER) - 1)]


def closes(d, tf):
    ts = d["ts"]
    if tf == "MN1":
        return [ts[i + 1] if i + 1 < len(ts) else ts[i] + timedelta(days=31)
                for i in range(len(ts))]
    dm = timedelta(minutes=bt.TF_MIN[tf])
    return [t + dm for t in ts]


def pivots(c):
    lows, highs = [], []
    for i in range(1, len(c) - 1):
        if c[i] < c[i - 1] and c[i] < c[i + 1]:
            lows.append((i + 1, c[i], i))      # (confirm index, price, source index)
        elif c[i] > c[i - 1] and c[i] > c[i + 1]:
            highs.append((i + 1, c[i], i))
    return lows, highs


def swings(h, l, n):
    sh, sl = [], []
    for i in range(n, len(h) - n):
        if h[i] > max(h[i - n:i]) and h[i] >= max(h[i + 1:i + n + 1]):
            sh.append((i + n, h[i], i))
        if l[i] < min(l[i - n:i]) and l[i] <= min(l[i + 1:i + n + 1]):
            sl.append((i + n, l[i], i))
    return sh, sl


def prep(d, flip, swing_n=0):
    """flip=+1: original prices. flip=-1: mirrored (so 'bearish logic' also serves buys)."""
    if flip == 1:
        o, h, l, c = d["o"], d["h"], d["l"], d["c"]
    else:
        o = [-x for x in d["o"]]
        h = [-x for x in d["l"]]
        l = [-x for x in d["h"]]
        c = [-x for x in d["c"]]
    lows, highs = pivots(c)
    X = {"ts": d["ts"], "ct": d["ct"], "o": o, "h": h, "l": l, "c": c, "flip": flip,
         "lows": lows, "highs": highs, "lc": [p[0] for p in lows],
         "hc": [p[0] for p in highs]}
    if swing_n:
        X["sh"], X["sl"] = swings(h, l, swing_n)
        X["shc"] = [p[0] for p in X["sh"]]
        X["slc"] = [p[0] for p in X["sl"]]
    return X


class Data:
    def __init__(self, base, shift):
        self.base, self.shift = base, shift
        self.bmin = bt.base_minutes(base)
        self.btf = min(bt.TF_MIN, key=lambda k: abs(bt.TF_MIN[k] - self.bmin))
        self.series, self.preps = {}, {}

    def ok(self, tf):
        return bt.TF_MIN[tf] >= self.bmin * 0.99

    def get(self, tf):
        if tf not in self.series:
            if abs(bt.TF_MIN[tf] - self.bmin) < 1:
                d = dict(self.base)
            else:
                d = bt.resample(self.base, tf, self.shift)
            d["ct"] = closes(d, tf)
            self.series[tf] = d
        return self.series[tf]

    def prep(self, tf, flip, swing_n=0):
        key = (tf, flip, swing_n)
        if key not in self.preps:
            self.preps[key] = prep(self.get(tf), flip, swing_n)
        return self.preps[key]

    def base_series(self):
        return self.get(self.btf)


# ------------------------------------------------------------ level lifecycle ----
def htf_sweep(H, a):
    """Walk the HTF candles; return (rejection events, all levels ever created)."""
    h, l, c, ct, ts = H["h"], H["l"], H["c"], H["ct"], H["ts"]
    n = len(c)
    levels, events, allv = [], [], []
    for k in range(n):
        new = []
        for lv in levels:
            if lv["dead"] or lv["born"] >= k:
                continue
            p = lv["price"]
            if lv["kind"] == "R":
                if h[k] >= p:
                    if c[k] > p:
                        lv["kind"], lv["fresh"] = "S", True
                    elif lv["fresh"]:
                        lv["fresh"] = False
                        lv["uses"] += 1
                        new.append((lv, -1))
            else:
                if l[k] <= p:
                    if c[k] < p:
                        lv["kind"], lv["fresh"] = "R", True
                    elif lv["fresh"]:
                        lv["fresh"] = False
                        lv["uses"] += 1
                        new.append((lv, 1))
        for lv, side in new:
            p = lv["price"]
            if lv["uses"] >= a.max_uses:
                lv["dead"] = True
            if side == -1:
                tg = sorted((x["price"] for x in levels if x is not lv and x["fresh"]
                             and not x["dead"] and x["price"] < p), reverse=True)
            else:
                tg = sorted(x["price"] for x in levels if x is not lv and x["fresh"]
                            and not x["dead"] and x["price"] > p)
            inval = INF_T
            for k2 in range(k + 1, n):
                if (side == -1 and c[k2] > p) or (side == 1 and c[k2] < p):
                    inval = ct[k2]
                    break
            events.append({"k": k, "side": side, "price": p, "t0": ts[k], "t1": ct[k],
                           "targets": tg, "inval": inval})
        if k >= 2:
            x0, x1, x2 = c[k - 2], c[k - 1], c[k]
            kind = "R" if (x1 > x0 and x1 > x2) else ("S" if (x1 < x0 and x1 < x2) else None)
            if kind and not any((not lv["dead"]) and abs(lv["price"] - x1) < 1e-9
                                for lv in levels):
                levels.append({"price": x1, "kind": kind, "fresh": True, "uses": 0,
                               "born": k, "dead": False})
                allv.append((ct[k], x1, kind))
        if k % 100 == 99:
            for lv in levels:
                if lv["born"] < k - a.level_lookback:
                    lv["dead"] = True
            levels = [lv for lv in levels if not lv["dead"]]
    return events, allv


def fvgs(H):
    h, l, ct = H["h"], H["l"], H["ct"]
    out = []
    for k in range(2, len(h)):
        if l[k] > h[k - 2]:
            out.append((ct[k], h[k - 2], l[k]))
        elif h[k] < l[k - 2]:
            out.append((ct[k], h[k], l[k - 2]))
    return out


def make_poi(allv, fv, a):
    lt = [x[0] for x in allv]
    ft = [x[0] for x in fv]

    def hit(price, tol, t):
        hi = bisect_right(lt, t)
        for q in range(max(0, hi - a.poi_n), hi):
            if abs(allv[q][1] - price) <= tol:
                return True
        hi = bisect_right(ft, t)
        for q in range(max(0, hi - a.poi_n), hi):
            if fv[q][1] - tol <= price <= fv[q][2] + tol:
                return True
        return False
    return hit


# ----------------------------------------------------------------- storylines ----
def bearish_story(X, level, t0, t1, inval, a):
    """Works in 'bearish space'. For buys the caller passes mirrored data."""
    ts, o, h, c = X["ts"], X["o"], X["h"], X["c"]
    n = len(c)
    j0, j1 = bisect_left(ts, t0), min(bisect_left(ts, t1), n)
    j = None
    for q in range(j0, j1):
        if h[q] >= level:
            j = q
            break
    if j is None or j < 3:
        return None
    ref, pos, tries = None, bisect_right(X["lc"], j - 1) - 1, 0
    while pos >= 0 and tries < 25:
        conf, p, src = X["lows"][pos]
        if p < c[j - 1] and min(c[conf:j]) >= p:
            ref = (p, src)
            break
        pos -= 1
        tries += 1
    if ref is None:
        return None
    rp, rsrc = ref
    bo = None
    for q in range(j, min(n, j + a.bo_window)):
        if ts[q] >= inval:
            return None
        if c[q] < rp:
            bo = q
            break
    if bo is None:
        return None
    apex_h = max(h[rsrc:bo + 1])
    apex = apex_h if a.apex_basis == "high" else max(c[rsrc:bo + 1])
    qm = qsrc = None
    pos, tries = bisect_right(X["hc"], rsrc) - 1, 0
    while pos >= 0 and tries < 10:
        conf, p, src = X["highs"][pos]
        if rp < p < apex:
            qm, qsrc = p, src
            break
        pos -= 1
        tries += 1
    gap = None
    if qm is not None:
        for q in range(qsrc, rsrc):
            if c[q] < o[q] and c[q + 1] < o[q + 1] and rp < o[q + 1] < qm:
                gap = o[q + 1]
                break
    return {"ref": rp, "apex": apex, "apex_h": apex_h, "qm": qm, "gap": gap,
            "bo": bo, "bo_close": c[bo]}


def build_storylines(data, ltf, events, a):
    L = data.get(ltf)
    Xp, Xm = data.prep(ltf, 1), data.prep(ltf, -1)
    out = []
    for ev in events:
        X = Xp if ev["side"] == -1 else Xm
        f = X["flip"]
        r = bearish_story(X, ev["price"] * f, ev["t0"], ev["t1"], ev["inval"], a)
        if r is None:
            continue

        def cv(v):
            return None if v is None else v * f
        out.append({"side": ev["side"], "start": max(L["ct"][r["bo"]], ev["t1"]),
                    "end": ev["inval"], "level": ev["price"], "targets": ev["targets"],
                    "sbr": cv(r["ref"]), "apex": cv(r["apex"]), "apex_h": cv(r["apex_h"]),
                    "qm": cv(r["qm"]), "gap": cv(r["gap"]), "bo_close": cv(r["bo_close"])})
    out.sort(key=lambda s: s["start"])
    for i, s in enumerate(out):
        for j in range(i + 1, len(out)):
            if out[j]["side"] != s["side"]:
                s["end"] = min(s["end"], out[j]["start"])
                break
    return out


class Bias:
    def __init__(self, stories):
        self.s = sorted(stories, key=lambda x: x["start"])
        self.st = [x["start"] for x in self.s]

    def get(self, t):
        i = bisect_right(self.st, t) - 1
        for q in range(i, max(i - 8, -1), -1):
            if self.s[q]["end"] > t:
                return self.s[q]
        return None


# --------------------------------------------------------------------- orders ----
def new_order(side, kind, price, sl, t_arm, expiry, group, tag, a, targets=(),
              tp_mode="rr", fallback="rr", be=0):
    return {"side": side, "kind": kind, "price": price, "sl": sl, "t_arm": t_arm,
            "expiry": expiry, "group": group, "tag": tag, "targets": list(targets),
            "tp_mode": tp_mode, "fallback": fallback, "be": be}


def msnr_orders(data, a, htf, ltf, bias_w):
    H = data.get(htf)
    events, _ = htf_sweep(H, a)
    st = build_storylines(data, ltf, events, a)
    ttl = timedelta(minutes=bt.TF_MIN[htf] * a.ttl)
    orders = []
    for gi, s in enumerate(st):
        side = s["side"]
        if bias_w is not None:
            g = bias_w.get(s["start"])
            if g is None or g["side"] != side:
                continue
        exp = min(s["end"], s["start"] + ttl)
        cands = []
        if "apex" in a.entries:
            cands.append(("apex", s["apex"], a.sl_apex, "limit"))
        for nm in ("qm", "gap", "sbr"):
            if nm in a.entries and s.get(nm) is not None:
                cands.append((nm, s[nm], a.sl_other,
                              "confirm" if a.confirm == "bo" else "limit"))
        for nm, price, slp, kind in cands:
            if (side == -1 and price <= s["bo_close"]) or (side == 1 and price >= s["bo_close"]):
                continue
            sl = price - side * slp * a.pip
            orders.append(new_order(side, kind, price, sl, s["start"], exp, ("m", gi), nm, a,
                                    s["targets"], a.tp_mode, "pips", a.be))
    return orders, st


def engulf_zones(E, a):
    o, h, l, c, ct = E["o"], E["h"], E["l"], E["c"], E["ct"]
    zs = []
    for k in range(1, len(c)):
        o1, c1, o2, c2 = o[k - 1], c[k - 1], o[k], c[k]
        if c1 > o1 and c2 < o2 and o2 >= c1 and c2 <= o1:
            if a.eg_mode == "range" and not (h[k] >= h[k - 1] and l[k] <= l[k - 1]):
                continue
            zl, zh = (o1, c1) if a.eg_zone == "body" else (l[k - 1], h[k - 1])
            zs.append({"side": -1, "zl": min(zl, zh), "zh": max(zl, zh),
                       "inval": max(h[k], h[k - 1]), "t_arm": ct[k]})
        elif c1 < o1 and c2 > o2 and o2 <= c1 and c2 >= o1:
            if a.eg_mode == "range" and not (h[k] >= h[k - 1] and l[k] <= l[k - 1]):
                continue
            zl, zh = (o1, c1) if a.eg_zone == "body" else (l[k - 1], h[k - 1])
            zs.append({"side": 1, "zl": min(zl, zh), "zh": max(zl, zh),
                       "inval": min(l[k], l[k - 1]), "t_arm": ct[k]})
    return zs


def smc_setup(X, zlo, inval, t_arm, a):
    """Bearish space: price enters zone, sweeps a swing high, then closes below a swing low."""
    ts, h, l, c = X["ts"], X["h"], X["l"], X["c"]
    n = len(c)
    i0 = bisect_left(ts, t_arm)
    t = None
    for q in range(i0, min(n, i0 + a.zone_ttl)):
        if c[q] > inval:
            return None
        if h[q] >= zlo:
            t = q
            break
    if t is None:
        return None
    sh, shc, slw, slc = X["sh"], X["shc"], X["sl"], X["slc"]
    for q in range(t, min(n, t + a.smc_window)):
        if c[q] > inval:
            return None
        ih, il = bisect_right(shc, q - 1) - 1, bisect_right(slc, q - 1) - 1
        if ih < 0 or il < 0:
            continue
        h0 = sh[ih][1]
        if not (h[q] > h0 and (not a.sweep_close or c[q] <= h0)):
            continue
        l0, tries = None, 0
        while il >= 0 and tries < 6:
            if slw[il][1] < c[q]:
                l0 = slw[il][1]
                break
            il -= 1
            tries += 1
        if l0 is None:
            continue
        for b in range(q, min(n, q + a.bos_window)):
            if c[b] > inval:
                break
            if c[b] < l0:
                return {"b": b, "sweep": max(h[q:b + 1]), "low": min(l[q:b + 1])}
    return None


def ems_orders(data, a, htf, ltf, smc_tf):
    E = data.get(a.eg_tf or htf)
    S = data.get(smc_tf)
    bias, st = None, []
    if a.bias != "off":
        events, _ = htf_sweep(data.get(htf), a)
        st = build_storylines(data, ltf, events, a)
        bias = Bias(st)
    orders = []
    for gi, z in enumerate(engulf_zones(E, a)):
        story = bias.get(z["t_arm"]) if bias else None
        if bias is not None and (story is None or story["side"] != z["side"]):
            continue
        flip = -z["side"]
        X = data.prep(smc_tf, flip, a.swing_n)
        zlo = z["zl"] if flip == 1 else -z["zh"]
        r = smc_setup(X, zlo, z["inval"] * flip, z["t_arm"], a)
        if r is None:
            continue
        side = z["side"]
        sweep_raw, low_raw = r["sweep"] * flip, r["low"] * flip
        sl = sweep_raw - side * a.buf_pips * a.pip
        t_arm = S["ct"][r["b"]]
        tg = story["targets"] if story else []
        if a.ems_entry == "retrace":
            pt = r["low"] + a.retrace * (r["sweep"] - r["low"])
            exp = t_arm + timedelta(minutes=a.limit_ttl * bt.TF_MIN[smc_tf])
            orders.append(new_order(side, "limit", pt * flip, sl, t_arm, exp, ("e", gi),
                                    "ems", a, tg, a.tp_mode, "rr", a.be))
        else:
            orders.append(new_order(side, "market", None, sl, t_arm, INF_T, ("e", gi),
                                    "ems", a, tg, a.tp_mode, "rr", a.be))
    return orders, st


def alch_orders(data, a, htf, ltf, etf):
    H = data.get(htf)
    events, allv = htf_sweep(H, a)
    st = build_storylines(data, ltf, events, a)
    bias = Bias(st) if a.bias != "off" else None
    poi = make_poi(allv, fvgs(H), a)
    E = data.get(etf)
    atr = bt.atr(E["h"], E["l"], E["c"], a.atr_period)
    orders = []
    for flip, side in ((1, -1), (-1, 1)):
        X = data.prep(etf, flip, a.swing_n)
        h, c, ct = X["h"], X["c"], X["ct"]
        sh, slw = X["sh"], X["sl"]
        slsrc = [x[2] for x in slw]
        n = len(c)
        for i2 in range(1, len(sh)):
            conf2, p2, src2 = sh[i2]
            if p2 <= sh[i2 - 1][1]:
                continue                      # strong level must take the previous high
            p1 = src1 = None
            for j in range(i2 - 2, max(-1, i2 - 2 - a.tl_swings), -1):
                if sh[j][1] > p2 and src2 - sh[j][2] >= 3:
                    p1, src1 = sh[j][1], sh[j][2]
                    break
            if p1 is None:
                continue
            il = bisect_left(slsrc, src2) - 1
            if il < 0 or slw[il][2] <= src1:
                continue
            lx = slw[il][1]
            bo = None
            for q in range(src2 + 1, min(n, src2 + 1 + a.bo_bars)):
                if h[q] > p2:
                    break
                if c[q] < lx:
                    bo = q
                    break
            if bo is None:
                continue
            story = bias.get(ct[bo]) if bias else None
            if bias is not None and (story is None or story["side"] != side):
                continue
            slope = (p2 - p1) / (src2 - src1)
            for q in range(bo + 1, min(n, bo + 1 + a.touch_bars)):
                ln = p1 + slope * (q - src1)
                at = atr[q] if atr[q] else 10 * a.pip
                if h[q] > p2 or c[q] > ln:
                    break                     # line or strong level broken
                if h[q] >= ln:                # 3rd touch + rejection close
                    conf = 1 + (1 if poi(ln * flip, a.poi_atr * at, ct[q]) else 0)
                    if conf >= a.min_conf:
                        slt = max(h[q], ln) + a.buf_pips * a.pip
                        slt = max(slt, c[q] + a.min_risk_atr * at)
                        orders.append(new_order(
                            side, "market", None, slt * flip, ct[q], INF_T,
                            ("a", flip, i2), "conf%d" % conf, a,
                            story["targets"] if story else [], a.tp_mode, "rr", a.be))
                    break
    return orders, st


# ----------------------------------------------------------------- simulation ----
def find_fill(data, B, od, a):
    ts, o, h, l = B["ts"], B["o"], B["h"], B["l"]
    n = len(ts)
    i0, i1 = bisect_left(ts, od["t_arm"]), min(bisect_left(ts, od["expiry"]), n)
    s = od["side"]
    if od["kind"] == "market":
        return (i0, o[i0], False) if i0 < n else None
    p = od["price"]
    if od["kind"] == "limit":
        for i in range(i0, i1):
            if s == -1 and h[i] >= p:
                e = max(p, o[i])
                return i, e, o[i] < p
            if s == 1 and l[i] <= p:
                e = min(p, o[i])
                return i, e, o[i] > p
        return None
    # confirm: wait for the level to be touched, then a micro structure break
    X = data.prep(data.btf, -s)
    f = X["flip"]
    lvl, slt = p * f, od["sl"] * f
    xh, xc = X["h"], X["c"]
    t = None
    for i in range(i0, i1):
        if xh[i] >= slt:
            return None
        if xh[i] >= lvl:
            t = i
            break
    if t is None or t < 3:
        return None
    ref, pos, tries = None, bisect_right(X["lc"], t - 1) - 1, 0
    while pos >= 0 and tries < 20:
        conf, pp, src = X["lows"][pos]
        if pp < xc[t - 1] and min(xc[conf:t]) >= pp:
            ref = pp
            break
        pos -= 1
        tries += 1
    if ref is None:
        return None
    for q in range(t, min(i1, n, t + a.confirm_window)):
        if xh[q] >= slt:
            return None
        if xc[q] < ref:
            return (q + 1, o[q + 1], False) if q + 1 < n else None
    return None


def resolve_tp(od, entry, sl, a):
    s, risk, mode = od["side"], abs(entry - sl), od["tp_mode"]
    if mode == "levels":
        for p in od["targets"]:
            if s * (p - entry) >= a.tp_min_rr * risk:
                return p
        mode = od["fallback"]
    if mode == "pips":
        return entry + s * a.tp_pips * a.pip
    return entry + s * a.rr * risk


def manage(B, i, entry, sl0, tp, s, be_pips, partial, a):
    o, h, l, c = B["o"], B["h"], B["l"], B["c"]
    n, sl, moved, bed = len(c), sl0, False, be_pips * a.pip
    for k in range(i, n):
        first = (k == i and partial)          # filled mid-candle: only SL is trusted
        if s == -1:
            if h[k] >= sl:
                return k, max(sl, o[k]), "BE" if moved else "SL"
            if not first and l[k] <= tp:
                return k, tp, "TP"
            if bed and not moved and not first and l[k] <= entry - bed:
                sl, moved = entry, True
        else:
            if l[k] <= sl:
                return k, min(sl, o[k]), "BE" if moved else "SL"
            if not first and h[k] >= tp:
                return k, tp, "TP"
            if bed and not moved and not first and h[k] >= entry + bed:
                sl, moved = entry, True
    return n - 1, c[n - 1], "EOD"


def manage_partial(B, i, entry, sl0, tp1, tp2, s, frac, partial, a, risk):
    """TP1 partial + move stop to breakeven, remainder to TP2.
    Conservative: stop checked before targets each candle."""
    o, h, l, c = B["o"], B["h"], B["l"], B["c"]
    n, sl, taken = len(c), sl0, False
    r_partial = 0.0
    for k in range(i, n):
        first = (k == i and partial)
        if s == -1:
            if h[k] >= sl:
                ex = max(sl, o[k])
                r = r_partial + (1 - frac if taken else 1) * s * (ex - entry) / risk
                return k, ex, "BE" if taken else "SL", r - a.cost / risk
            if not first and not taken and l[k] <= tp1:
                taken, sl = True, entry
                r_partial = frac * s * (tp1 - entry) / risk
            if not first and l[k] <= tp2:
                r = r_partial + (1 - frac if taken else 1) * s * (tp2 - entry) / risk
                return k, tp2, "TP2" if taken else "TP", r - a.cost / risk
        else:
            if l[k] <= sl:
                ex = min(sl, o[k])
                r = r_partial + (1 - frac if taken else 1) * s * (ex - entry) / risk
                return k, ex, "BE" if taken else "SL", r - a.cost / risk
            if not first and not taken and h[k] >= tp1:
                taken, sl = True, entry
                r_partial = frac * s * (tp1 - entry) / risk
            if not first and h[k] >= tp2:
                r = r_partial + (1 - frac if taken else 1) * s * (tp2 - entry) / risk
                return k, tp2, "TP2" if taken else "TP", r - a.cost / risk
    ex = c[n - 1]
    r = r_partial + (1 - frac if taken else 1) * s * (ex - entry) / risk
    return n - 1, ex, "EOD", r - a.cost / risk


def simulate(data, orders, a):
    B = data.base_series()
    fills = []
    for od in orders:
        f = find_fill(data, B, od, a)
        if f:
            fills.append((f[0], od, f))
    fills.sort(key=lambda x: x[0])
    trades, last, taken = [], -1, set()
    for i, od, f in fills:
        if i <= last or (not a.multi and od["group"] in taken):
            continue
        entry, partial = f[1], f[2]
        s, sl = od["side"], od["sl"]
        risk = abs(entry - sl)
        if s * (entry - sl) <= 0 or risk < a.min_risk_pips * a.pip:
            continue
        tp = od.get("tp2") or resolve_tp(od, entry, sl, a)
        if od.get("tp1") and od.get("partial_frac"):
            k, ex, why, r = manage_partial(B, i, entry, sl, od["tp1"], tp, s,
                                           od["partial_frac"], partial, a, risk)
        else:
            k, ex, why = manage(B, i, entry, sl, tp, s, od["be"], partial, a)
            r = s * (ex - entry) / risk - a.cost / risk
        trades.append({"entry_time": B["ts"][i], "exit_time": B["ts"][k],
                       "side": "LONG" if s == 1 else "SHORT", "entry": entry, "exit": ex,
                       "sl": sl, "tp": tp, "r": r, "bars": k - i + 1, "reason": why,
                       "tag": od["tag"], "planned": abs(tp - entry) / risk})
        taken.add(od["group"])
        last = k
    return trades


# --------------------------------------------------------------------- report ----
def report(title, info, trades, a):
    line = "=" * 56
    print("\n" + line + "\n" + title + "\n" + line)
    print(info)
    if not trades:
        print("\nNo trades generated.")
        return None
    planned = statistics.median(t["planned"] for t in trades)
    ns = SimpleNamespace(rr=planned, risk=a.risk, start_equity=a.start_equity)
    st = bt.compute_stats(trades, ns)
    print("\n-- Trade results")
    print("Trades:            %d  (W %d / L %d / BE %d)"
          % (st["trades"], st["wins"], st["losses"], st["breakeven"]))
    print("Win rate:          %.2f%%   (break-even at %.1f%% for the median %.1fR target)"
          % (st["win_rate"], st["be_wr"], planned))
    print("\n-- R multiples")
    print("Median planned RR: %.2f" % planned)
    print("Avg win (R):       %+.3f" % st["avg_win_r"])
    print("Avg loss (R):      %+.3f" % st["avg_loss_r"])
    print("Avg RR achieved:   %s   (avg win / avg loss)"
          % ("n/a" if st["payoff"] is None else "%.2f" % st["payoff"]))
    print("Mean R / trade:    %+.3f   (expectancy)" % st["mean_r"])
    print("Median R:          %+.3f" % st["median_r"])
    print("Total R:           %+.2f" % st["total_r"])
    print("Best / worst R:    %+.2f / %+.2f" % (st["best_r"], st["worst_r"]))
    print("\n-- Quality / risk")
    print("Profit factor:     %s" % bt.fmt_pf(st["pf"]))
    print("SQN:               %.2f" % st["sqn"])
    print("Max drawdown:      %.2f R  /  %.2f%% (compounded at %.2f%% risk)"
          % (st["max_dd_r"], st["max_dd_pct"], a.risk))
    print("Max win/loss run:  %d / %d" % (st["win_streak"], st["loss_streak"]))
    print("Avg candles held:  %.1f (execution TF)" % st["avg_bars"])
    print("Equity:            {:,.0f} -> {:,.0f}".format(a.start_equity, st["end_equity"]))

    def split(label, key):
        g = defaultdict(list)
        for t in trades:
            g[key(t)].append(t["r"])
        print("\n-- By " + label)
        for k in sorted(g):
            rs = g[k]
            print("%-7s n=%-5d win%%=%-6.1f meanR=%+.3f totalR=%+.2f"
                  % (k, len(rs), sum(r > 0 for r in rs) / len(rs) * 100,
                     statistics.mean(rs), sum(rs)))
    split("entry type", lambda t: t["tag"])
    split("side", lambda t: t["side"])
    split("exit year", lambda t: t["exit_time"].year)
    ex = defaultdict(int)
    for t in trades:
        ex[t["reason"]] += 1
    print("\nExits: " + ", ".join("%s=%d" % kv for kv in sorted(ex.items())))
    return st


# ----------------------------------------------------------------------- main ----
def auto_pip(c):
    p = statistics.median(c[:5000])
    return 1e-4 if p < 5 else 1e-2 if p < 500 else 0.1 if p < 5000 else 1.0


def run_one(data, a, htf):
    ltf = a.ltf or step_down(htf, 1)
    need = [htf, ltf]
    smc = etf = None
    if a.strategy == "ems":
        smc = a.smc_tf or step_down(htf, 2)
        need += [smc, a.eg_tf or htf]
    if a.strategy == "alchemist":
        etf = a.entry_tf or step_down(htf, 1)
        need.append(etf)
    bad = [t for t in need if not data.ok(t)]
    if bad:
        print("\nSkipping htf=%s: %s is lower than the file's own timeframe (%s)."
              % (htf, ",".join(bad), data.btf))
        return None, None
    bias_w = None
    if a.strategy == "msnr" and a.weekly_filter and htf not in ("W1", "MN1"):
        if data.ok("W1") and data.ok("D1"):
            ev, _ = htf_sweep(data.get("W1"), a)
            bias_w = Bias(build_storylines(data, "D1", ev, a))
    if a.strategy == "sev":
        from .exness import cascade_for
        from .sev import sev_orders
        casc = cascade_for(htf)
        bo_tf = a.ltf or casc["breakout"][0]  # breakout 1 TF lower
        orders, st = sev_orders(data, a, htf, bo_tf, sys.modules[__name__])
        title = ("SEV | storyline %s -> breakout %s -> entry %s | "
                 "models %s" % (htf, bo_tf,
                                getattr(a, "sev_entry_tf", None) or casc["entry"],
                                a.sev_models))
    elif a.strategy == "msnr":
        orders, st = msnr_orders(data, a, htf, ltf, bias_w)
        title = "MSNR | storyline %s->%s | %s" % (htf, ltf, ",".join(a.entries))
    elif a.strategy == "ems":
        orders, st = ems_orders(data, a, htf, ltf, smc)
        title = "EMS | bias %s->%s | engulf %s | SMC %s" % (htf, ltf, a.eg_tf or htf, smc)
    else:
        orders, st = alch_orders(data, a, htf, ltf, etf)
        title = "ALCHEMIST | bias %s->%s | entry %s" % (htf, ltf, etf)
    trades = simulate(data, orders, a)
    B = data.base_series()
    info = ("Execution TF: %s  |  candles {:,}  {} -> {}".format(
        len(B["c"]), B["ts"][0].date(), B["ts"][-1].date()) % data.btf)
    info += "\nStorylines found: %d  |  orders: %d  |  trades: %d" % (
        len(st), len(orders), len(trades))
    info += "\npip=%g  SL/TP per strategy  cost=%.2f pips  risk=%.2f%%" % (
        a.pip, a.cost / a.pip, a.risk)
    st_ = report(title, info, trades, a)
    return trades, st_


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file")
    ap.add_argument("--strategy", choices=["msnr", "ems", "alchemist", "sev"])
    ap.add_argument("--help-rules", action="store_true", help="print the coded rules")
    ap.add_argument("--htf", default="D1", help="comma list, e.g. W1,D1,H4")
    ap.add_argument("--ltf", help="breakout TF (default: one step below htf)")
    ap.add_argument("--smc-tf", help="EMS: structure TF (default: two steps below htf)")
    ap.add_argument("--eg-tf", help="EMS: engulfing TF (default: htf)")
    ap.add_argument("--entry-tf", help="Alchemist: entry TF (default: one below htf)")
    ap.add_argument("--pip", type=float, help="price size of 1 pip (auto if omitted)")
    ap.add_argument("--spread-pips", type=float, default=0.0)
    ap.add_argument("--commission-pips", type=float, default=0.0)
    ap.add_argument("--risk", type=float, default=1.0, help="risk %% per trade")
    ap.add_argument("--start-equity", type=float, default=10000.0)
    ap.add_argument("--from", dest="date_from")
    ap.add_argument("--to", dest="date_to")
    ap.add_argument("--shift-hours", type=float, default=0.0)
    ap.add_argument("--trades-out")
    ap.add_argument("--bias", choices=["on", "off"], default="on", help="EMS/Alchemist")
    ap.add_argument("--multi", action="store_true",
                    help="allow several entries per setup (default: first only)")
    ap.add_argument("--max-uses", type=int, default=2)
    ap.add_argument("--bo-window", type=int, default=60, help="breakout search, LTF candles")
    ap.add_argument("--level-lookback", type=int, default=800)
    ap.add_argument("--ttl", type=int, default=10, help="order life, in HTF candles")
    ap.add_argument("--atr-period", type=int, default=14)
    ap.add_argument("--min-risk-pips", type=float, default=2.0)
    ap.add_argument("--tp", dest="tp_mode", choices=["levels", "pips", "rr"])
    ap.add_argument("--tp-pips", type=float, default=200)
    ap.add_argument("--tp-min-rr", type=float, default=2.0)
    ap.add_argument("--rr", type=float, default=3.0)
    ap.add_argument("--be-pips", type=float, help="msnr default 30, others off")
    ap.add_argument("--buf-pips", type=float, default=5.0)
    # msnr
    ap.add_argument("--entries", default="apex,qm,gap,sbr")
    ap.add_argument("--confirm", choices=["bo", "none"], default="bo")
    ap.add_argument("--confirm-window", type=int, default=48)
    ap.add_argument("--sl-apex", type=float, default=30)
    ap.add_argument("--sl-other", type=float, default=20)
    ap.add_argument("--apex-basis", choices=["close", "high"], default="close")
    ap.add_argument("--weekly-filter", action="store_true",
                    help="msnr: only take storylines that agree with the weekly storyline")
    # ems
    ap.add_argument("--eg-mode", choices=["body", "range"], default="body")
    ap.add_argument("--eg-zone", choices=["body", "range"], default="body")
    ap.add_argument("--swing-n", type=int, default=2)
    ap.add_argument("--zone-ttl", type=int, default=60)
    ap.add_argument("--smc-window", type=int, default=30)
    ap.add_argument("--bos-window", type=int, default=20)
    ap.add_argument("--no-sweep-close", dest="sweep_close", action="store_false")
    ap.add_argument("--ems-entry", choices=["bos", "retrace"], default="bos")
    ap.add_argument("--retrace", type=float, default=0.5)
    ap.add_argument("--limit-ttl", type=int, default=12)
    # alchemist
    ap.add_argument("--tl-swings", type=int, default=8)
    ap.add_argument("--bo-bars", type=int, default=30)
    ap.add_argument("--touch-bars", type=int, default=40)
    ap.add_argument("--poi-atr", type=float, default=0.5)
    ap.add_argument("--poi-n", type=int, default=150)
    ap.add_argument("--min-conf", type=int, default=2, choices=[1, 2])
    ap.add_argument("--min-risk-atr", type=float, default=0.5)
    # sev
    ap.add_argument("--sev-entry-tf",
                    help="SEV entry TF (default: cascade, 2 below storyline)")
    ap.add_argument("--sev-models", default="SNRC1,SNRC2,QM,QMC,QMM")
    ap.add_argument("--sev-risk-mode", choices=["fixed", "percent"],
                    default="fixed", help="fixed USD/trade (default, $10 acct)")
    ap.add_argument("--sev-fixed-risk-usd", type=float, default=0.25)
    ap.add_argument("--sev-risk-pct", type=float, default=0.5)
    ap.add_argument("--sev-max-daily-loss-r", type=float, default=2.0)
    ap.add_argument("--sev-max-daily-loss-usd", type=float, default=0.50)
    ap.add_argument("--sev-max-trades-day", type=int, default=2)
    ap.add_argument("--sev-hidden-engulfing", action="store_true",
                    help="opt-in only; hidden engulfing OFF by default")
    ap.add_argument("--sev-partial-frac", type=float, default=0.5)
    ap.add_argument("--sev-kill-file", help="if this file exists, SEV takes no trades")
    a = ap.parse_args()
    if a.help_rules:
        print(RULES)
        return
    if not a.strategy:
        ap.error("--strategy is required")

    base = bt.load_csv(a.file)
    base = bt.slice_dates(base, a.date_from, a.date_to)
    a.pip = a.pip or auto_pip(base["c"])
    a.cost = (a.spread_pips + a.commission_pips) * a.pip
    a.entries = [x.strip().lower() for x in a.entries.split(",") if x.strip()]
    if a.be_pips is None:
        a.be_pips = 30 if a.strategy == "msnr" else 0
    if a.tp_mode is None:
        a.tp_mode = {"msnr": "levels", "ems": "rr", "alchemist": "levels", "sev": "levels"}[a.strategy]
    data = Data(base, a.shift_hours)
    print("File timeframe ~%s, pip size %g" % (data.btf, a.pip))
    htfs = [x.strip().upper() for x in a.htf.split(",") if x.strip()]
    for t in htfs:
        if t not in bt.TF_MIN:
            sys.exit("Unknown timeframe " + t)
    summary, allt = [], []
    for htf in htfs:
        trades, st = run_one(data, a, htf)
        if trades is None:
            continue
        summary.append((htf, st))
        for t in trades:
            t["htf"] = htf
        allt += trades
    if len(summary) > 1:
        print("\n" + "=" * 56)
        print("%-4s %7s %7s %8s %9s %6s %8s"
              % ("HTF", "Trades", "Win%", "MeanR", "TotalR", "PF", "MaxDD_R"))
        for htf, st in summary:
            if st is None:
                print("%-4s no trades" % htf)
            else:
                print("%-4s %7d %7.1f %+8.3f %+9.1f %6s %8.1f"
                      % (htf, st["trades"], st["win_rate"], st["mean_r"], st["total_r"],
                         bt.fmt_pf(st["pf"]), st["max_dd_r"]))
    if a.trades_out and allt:
        import csv
        with open(a.trades_out, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["htf", "entry_time", "exit_time", "side", "tag", "entry", "exit",
                        "sl", "tp", "r", "bars", "reason"])
            for t in allt:
                w.writerow([t["htf"], t["entry_time"], t["exit_time"], t["side"], t["tag"],
                            round(t["entry"], 6), round(t["exit"], 6), round(t["sl"], 6),
                            round(t["tp"], 6), round(t["r"], 4), t["bars"], t["reason"]])
        print("\nTrades saved: " + a.trades_out)


if __name__ == "__main__":
    main()
