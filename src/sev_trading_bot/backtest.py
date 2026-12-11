"""backtest.py — the missing dependency for snr_backtest.py, implemented.

CSV loader (common OHLCV formats), timeframe resampler (MN1..M1),
ATR, and trade statistics. Pure standard library.

Series format used across the project (dict of parallel lists):
    {"ts": [datetime], "o": [], "h": [], "l": [], "c": [], "v": []}
"""
from __future__ import annotations

import csv
import math
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path

TF_MIN = {
    "MN1": 43200, "W1": 10080, "D1": 1440, "H4": 240, "H1": 60,
    "M30": 30, "M15": 15, "M5": 5, "M1": 1,
}
LADDER = ["MN1", "W1", "D1", "H4", "H1", "M30", "M15", "M5", "M1"]

_TS_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M",
    "%Y.%m.%d %H:%M:%S", "%Y.%m.%d %H:%M", "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M",
    "%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y",
)


def parse_ts(value) -> datetime:
    """Parse a timestamp: epoch s/ms, ISO, or common broker formats."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    s = str(value).strip()
    # Epoch seconds / milliseconds.
    try:
        num = float(s)
        if num > 1e11:  # milliseconds
            num /= 1000.0
        if num > 1e8:  # plausible epoch seconds
            return datetime.fromtimestamp(num, tz=timezone.utc).replace(tzinfo=None)
    except ValueError:
        pass
    s_clean = s.replace("Z", "").strip()
    if "." in s_clean and "T" in s_clean:  # fractional seconds
        s_clean = s_clean.split(".")[0]
    for fmt in _TS_FORMATS:
        try:
            return datetime.strptime(s_clean, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s_clean).replace(tzinfo=None)
    except ValueError:
        raise ValueError(f"Unrecognised timestamp: {value!r}") from None


def _pick(row: dict, names) -> str | None:
    for n in names:
        if n in row and row[n] not in (None, ""):
            return row[n]
    return None


def load_csv(path) -> dict:
    """Load an OHLCV CSV in common formats.

    Handles: header/no-header, comma/semicolon/tab delimiters,
    separate Date+Time columns, MT4/MT5 exports (<DATE> <TIME> <OPEN>...),
    Binance/TradingView style, epoch or formatted timestamps,
    optional volume. Rows are sorted by time; duplicates dropped.
    """
    text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise ValueError(f"Empty CSV: {path}")
    delim = max((",", ";", "\t"), key=lambda d: lines[0].count(d))
    rows = list(csv.reader(lines, delimiter=delim))
    header = [c.strip().strip("<>").lower() for c in rows[0]]
    has_header = any(h in ("open", "high", "low", "close", "date", "time",
                            "timestamp", "datetime") for h in header)
    data_rows = rows[1:] if has_header else rows

    idx = {}
    if has_header:
        for i, h in enumerate(header):
            idx.setdefault(h, i)
    def col(names, default=None):
        for n in names:
            if n in idx:
                return idx[n]
        return default

    i_ts = col(("timestamp", "datetime", "date_time", "time", "date"), 0)
    i_date = col(("date",))
    i_time = col(("time",))
    # MT5: <DATE> <TIME> separate; generic: single timestamp column.
    separate_dt = has_header and i_date is not None and i_time is not None \
        and i_date != i_time and col(("timestamp", "datetime")) is None
    i_o = col(("open", "o"), 1 if not separate_dt else 2)
    i_h = col(("high", "h"), i_o + 1)
    i_l = col(("low", "l"), i_o + 2)
    i_c = col(("close", "c", "adj close", "adj_close"), i_o + 3)
    i_v = col(("volume", "vol", "tickvol", "tick_volume", "v"))

    out = {"ts": [], "o": [], "h": [], "l": [], "c": [], "v": []}
    seen = set()
    parsed = []
    for r in data_rows:
        if len(r) <= max(i_o, i_h, i_l, i_c):
            continue
        try:
            if separate_dt:
                ts = parse_ts(f"{r[i_date].strip()} {r[i_time].strip()}")
            else:
                ts = parse_ts(r[i_ts])
            o, h, l, c = (float(r[i_o]), float(r[i_h]),
                          float(r[i_l]), float(r[i_c]))
            v = float(r[i_v]) if i_v is not None and i_v < len(r) and r[i_v] else 0.0
        except (ValueError, IndexError):
            continue
        if ts in seen:
            continue
        seen.add(ts)
        parsed.append((ts, o, h, l, c, v))
    parsed.sort(key=lambda x: x[0])
    for ts, o, h, l, c, v in parsed:
        out["ts"].append(ts); out["o"].append(o); out["h"].append(h)
        out["l"].append(l); out["c"].append(c); out["v"].append(v)
    if not out["ts"]:
        raise ValueError(f"No OHLCV rows parsed from {path}")
    return out


def slice_dates(series: dict, date_from=None, date_to=None) -> dict:
    lo = parse_ts(date_from) if date_from else None
    hi = parse_ts(date_to) + timedelta(days=1) if date_to else None
    keep = [i for i, t in enumerate(series["ts"])
            if (lo is None or t >= lo) and (hi is None or t < hi)]
    return {k: [series[k][i] for i in keep] for k in ("ts", "o", "h", "l", "c", "v")
            if k in series} | ({"v": [0.0] * len(keep)} if "v" not in series else {})


def base_minutes(series: dict) -> float:
    """Median candle spacing in minutes."""
    ts = series["ts"]
    if len(ts) < 2:
        return 1.0
    diffs = sorted((ts[i + 1] - ts[i]).total_seconds() / 60.0
                   for i in range(min(len(ts) - 1, 500)))
    diffs = [d for d in diffs if d > 0]
    return statistics.median(diffs) if diffs else 1.0


def _bucket_start(ts: datetime, tf: str, shift_hours: float = 0.0) -> datetime:
    t = ts + timedelta(hours=shift_hours)
    if tf == "MN1":
        b = t.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    elif tf == "W1":
        b = (t - timedelta(days=t.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0)
    elif tf == "D1":
        b = t.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        mins = TF_MIN[tf]
        epoch = datetime(1970, 1, 1)
        total = int((t - epoch).total_seconds() // 60)
        b = epoch + timedelta(minutes=(total // mins) * mins)
    return b - timedelta(hours=shift_hours)


def resample(series: dict, tf: str, shift_hours: float = 0.0) -> dict:
    """Resample a series up to timeframe tf (MN1..M1)."""
    if tf not in TF_MIN:
        raise ValueError(f"Unknown timeframe {tf!r}")
    out = {"ts": [], "o": [], "h": [], "l": [], "c": [], "v": []}
    cur_key = None
    vols = series.get("v") or [0.0] * len(series["ts"])
    for i, ts in enumerate(series["ts"]):
        key = _bucket_start(ts, tf, shift_hours)
        if key != cur_key:
            cur_key = key
            out["ts"].append(key)
            out["o"].append(series["o"][i]); out["h"].append(series["h"][i])
            out["l"].append(series["l"][i]); out["c"].append(series["c"][i])
            out["v"].append(vols[i])
        else:
            out["h"][-1] = max(out["h"][-1], series["h"][i])
            out["l"][-1] = min(out["l"][-1], series["l"][i])
            out["c"][-1] = series["c"][i]
            out["v"][-1] += vols[i]
    return out


def atr(highs, lows, closes, period: int = 14) -> list:
    """Wilder ATR; leading values use expanding mean of true range."""
    n = len(closes)
    out = [0.0] * n
    if n == 0:
        return out
    trs = []
    for i in range(n):
        if i == 0:
            trs.append(highs[i] - lows[i])
        else:
            trs.append(max(highs[i] - lows[i],
                           abs(highs[i] - closes[i - 1]),
                           abs(lows[i] - closes[i - 1])))
    prev = None
    for i, tr in enumerate(trs):
        if i < period:
            prev = statistics.mean(trs[:i + 1])
        else:
            prev = (prev * (period - 1) + tr) / period
        out[i] = prev
    return out


def fmt_pf(pf) -> str:
    if pf is None:
        return "n/a"
    if math.isinf(pf):
        return "inf (no losses)"
    return f"{pf:.2f}"


def compute_stats(trades, cfg=None) -> dict:
    """Trade statistics. trades: list of dicts with 'r' (R multiple),
    optional 'bars'. cfg: namespace with rr, risk (%/trade), start_equity."""
    rr = getattr(cfg, "rr", 3.0) or 3.0
    risk_pct = getattr(cfg, "risk", 1.0) or 1.0
    equity = float(getattr(cfg, "start_equity", 10000.0) or 10000.0)
    rs = [float(t["r"]) for t in trades]
    n = len(rs)
    if n == 0:
        return {"trades": 0, "wins": 0, "losses": 0, "breakeven": 0,
                "win_rate": 0.0, "be_wr": 100.0 / (1 + rr), "avg_win_r": 0.0,
                "avg_loss_r": 0.0, "payoff": None, "mean_r": 0.0,
                "median_r": 0.0, "total_r": 0.0, "best_r": 0.0, "worst_r": 0.0,
                "pf": None, "sqn": 0.0, "max_dd_r": 0.0, "max_dd_pct": 0.0,
                "win_streak": 0, "loss_streak": 0, "avg_bars": 0.0,
                "end_equity": equity, "equity_curve": [equity]}
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r < 0]
    gross_win, gross_loss = sum(wins), -sum(losses)
    pf = (gross_win / gross_loss) if gross_loss > 0 else (
        math.inf if gross_win > 0 else None)
    # Drawdown in R and compounded %.
    cum = peak = max_dd_r = 0.0
    eq = peak_eq = equity
    max_dd_pct = 0.0
    curve = [equity]
    for r in rs:
        cum += r
        peak = max(peak, cum)
        max_dd_r = max(max_dd_r, peak - cum)
        eq *= (1 + r * risk_pct / 100.0)
        eq = max(eq, 0.0)
        peak_eq = max(peak_eq, eq)
        if peak_eq > 0:
            max_dd_pct = max(max_dd_pct, (peak_eq - eq) / peak_eq * 100.0)
        curve.append(eq)
    # Streaks.
    win_streak = loss_streak = cur_w = cur_l = 0
    for r in rs:
        if r > 0:
            cur_w += 1; cur_l = 0
        elif r < 0:
            cur_l += 1; cur_w = 0
        else:
            cur_w = cur_l = 0
        win_streak = max(win_streak, cur_w)
        loss_streak = max(loss_streak, cur_l)
    mean_r = statistics.mean(rs)
    stdev = statistics.pstdev(rs) if n > 1 else 0.0
    sqn = (mean_r / stdev * math.sqrt(min(n, 100))) if stdev > 0 else 0.0
    avg_win = statistics.mean(wins) if wins else 0.0
    avg_loss = statistics.mean(losses) if losses else 0.0
    return {
        "trades": n, "wins": len(wins), "losses": len(losses),
        "breakeven": n - len(wins) - len(losses),
        "win_rate": len(wins) / n * 100.0,
        "be_wr": 100.0 / (1 + rr),
        "avg_win_r": avg_win, "avg_loss_r": avg_loss,
        "payoff": (avg_win / abs(avg_loss)) if avg_loss else None,
        "mean_r": mean_r, "median_r": statistics.median(rs),
        "total_r": sum(rs), "best_r": max(rs), "worst_r": min(rs),
        "pf": pf, "sqn": sqn, "max_dd_r": max_dd_r,
        "max_dd_pct": max_dd_pct, "win_streak": win_streak,
        "loss_streak": loss_streak,
        "avg_bars": statistics.mean([t.get("bars", 0) for t in trades]),
        "end_equity": eq, "equity_curve": curve,
        "expectancy_r": mean_r,
    }
