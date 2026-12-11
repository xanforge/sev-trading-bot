"""sev-trading-bot CLI.

Commands:
  demo                     synthetic end-to-end backtest + paper run
  config                   Exness XAUUSD/GER40 $10-account defaults
  sizing --symbol XAUUSD --entry P --sl P [--budget 0.25]
  signal --symbol XAUUSD --side buy --price P --sl P --tp1 P --tp2 P
         [--out signals/sev_signal.json]   JSON bridge for MT5 EA
  backtest FILE --strategy sev|msnr|ems|alchemist [--htf H4] ...
  paper FILE --strategy sev   paper-trade orders over a CSV
  sample [--out file]      write fictional sample CSV
  fetch SYMBOL [--interval 15m] [--out file]   public Binance klines
  rules                    print coded rules

Broker: Exness MT5, first markets XAUUSD + GER40. Live execution is
the native MQL5 EA (mql5/SEV_Trading_Bot.mq5) on a Windows/VPS MT5
terminal, or the JSON signal bridge. Phone MT5 cannot run EAs.
Default is always paper/demo. Not financial advice.
"""
from __future__ import annotations

import argparse
import json
import sys
from types import SimpleNamespace

from . import backtest as bt
from . import snr_backtest as snr
from .engine import (PaperEngine, fetch_binance_klines, synthetic_series,
                     telegram_notify, write_csv)
from .exness import (AccountProfile, Signal, cascade_for, default_config,
                     get_spec, size_position, write_signal)
from .sev import RiskManager

SEV_RULES = """
SEV RULES AS CODED (Structure Engulfing Volume)
1. Storyline: HTF fresh key level tap + wick rejection + close back
   beyond, then external breakout 1-2 TFs lower. No breakout = no trade.
2. Engulfing zones in storyline direction: normal / OC / failed.
   Zone = engulfed body. Hidden engulfing is OFF by owner decision
   (ignore for now; opt-in flag only, definition pending).
3. Cascade: storyline HTF -> breakout 1-2 TF lower -> entry 2 TF
   lower (D1->H4->H1, H4->H1->M15, H1->M15->M5; configurable).
   Entry models 2 TFs lower: SNRC1 clean break-retest, SNRC2
   inducement/oscillation + higher-low retest, QM, QMC (QM + trendline
   confluence), QMM (deep manipulation sweep + reclaim).
   LIMIT entry at level, stop just beyond the wick + buffer.
4. CRT frame: HTF candle range swept one side -> target opposite side.
5. Volume-profile grade A/B/no-trade (POC/HVN/LVN). No volume = B max.
   TP1 before opposing level/HVN (partial + breakeven), TP2 opposing
   key level / CRT extreme.
6. Risk ($10 Exness acct): fixed $0.25/trade, hard daily cap $0.50,
   max 2 trades/day, min-lot check REFUSES trades over cap, kill
   switch (SEV_KILL_SWITCH=1 or --sev-kill-file). Cent account
   strongly recommended; 1% of $10 = $0.10 is below min-lot reality.
7. Markets: XAUUSD + GER40 first. Verify specs in MT5 Specification.
Paper/demo by default. Not financial advice. No guaranteed returns.
"""


def _args_namespace(strategy="sev", htf="D1", **over):
    """Namespace with every attribute snr_backtest strategies expect."""
    a = SimpleNamespace(
        strategy=strategy, htf=htf, ltf=None, smc_tf=None, eg_tf=None,
        entry_tf=None, pip=0.01, spread_pips=0.0, commission_pips=0.0,
        risk=0.5, start_equity=10.0, date_from=None, date_to=None,
        shift_hours=0.0, trades_out=None, bias="on", multi=False,
        max_uses=2, bo_window=60, level_lookback=800, ttl=10,
        atr_period=14, min_risk_pips=2.0, tp_mode="levels", tp_pips=200,
        tp_min_rr=1.0, rr=3.0, be_pips=0, buf_pips=5.0,
        entries=["apex", "qm", "gap", "sbr"], confirm="bo",
        confirm_window=48, sl_apex=30, sl_other=20, apex_basis="close",
        weekly_filter=False, eg_mode="body", eg_zone="body", swing_n=2,
        zone_ttl=60, smc_window=30, bos_window=20, sweep_close=True,
        ems_entry="bos", retrace=0.5, limit_ttl=12, tl_swings=8,
        bo_bars=30, touch_bars=40, poi_atr=0.5, poi_n=150, min_conf=2,
        min_risk_atr=0.5, cost=0.0,
        sev_entry_tf=None, sev_models="SNRC1,SNRC2,QM,QMC,QMM",
        sev_risk_mode="fixed", sev_fixed_risk_usd=0.25,
        sev_risk_pct=0.5, sev_max_daily_loss_r=2.0,
        sev_max_daily_loss_usd=0.50, sev_max_trades_day=2,
        sev_hidden_engulfing=False,
        sev_partial_frac=0.5, sev_kill_file=None, be=0,
    )
    for k, v in over.items():
        setattr(a, k, v)
    return a


def _run_backtest(series, strategy, htf):
    a = _args_namespace(strategy=strategy, htf=htf)
    a.pip = snr.auto_pip(series["c"])
    a.cost = 0.0
    if strategy == "msnr":
        a.be_pips = 30
    data = snr.Data(series, 0.0)
    trades, stats = snr.run_one(data, a, htf)
    return trades or [], stats


def cmd_demo(_args) -> int:
    print("SEV Trading Bot — DEMO (fictional synthetic data, paper only)")
    print("Broker: Exness MT5 | markets: XAUUSD, GER40 | acct ~$10")
    print("Not financial advice. No guaranteed returns.\n")
    profile = AccountProfile()
    for w in profile.warnings():
        print("WARNING:", w)
    print("\n$10 sizing examples (budget $0.25/trade):")
    for sym, entry, sl in (("XAUUSD", 2650.0, 2649.80),
                           ("XAUUSD", 2650.0, 2645.0),
                           ("GER40", 19500.0, 19475.0)):
        print(" ", size_position(get_spec(sym), entry, sl,
                                 profile.risk_budget_usd()),
              f"(entry {entry}, sl {sl})")
    print("Cascade H4:", cascade_for("H4"), "| D1:", cascade_for("D1"))
    print()
    series = synthetic_series(n=6000, seed=42)
    for strategy in ("sev", "msnr", "ems", "alchemist"):
        trades, _stats = _run_backtest(series, strategy, "D1")
        print(f"[{strategy}] trades={len(trades)}")
    # Paper run with SEV orders.
    a = _args_namespace(strategy="sev")
    a.pip = snr.auto_pip(series["c"])
    data = snr.Data(series, 0.0)
    from .sev import sev_orders
    orders, stories = sev_orders(data, a, "D1", cascade_for("D1")["breakout"][0], snr)
    engine = PaperEngine(risk=RiskManager(equity=10.0))
    for od in orders:
        engine.submit(od)
    trades = engine.run_series(data.base_series())
    print(f"\nPaper: storylines={len(stories)} orders={len(orders)} "
          f"trades={len(trades)} equity={engine.risk.equity:,.2f}")
    for line in engine.journal[:10]:
        print(" ", line)
    telegram_notify(f"SEV demo done: {len(trades)} paper trades (fictional data)")
    return 0


def cmd_backtest(args) -> int:
    # Delegate full option surface to the preserved snr_backtest CLI.
    argv = [args.file, "--strategy", args.strategy, "--htf", args.htf]
    argv += args.extra
    old = sys.argv
    try:
        sys.argv = ["snr_backtest.py"] + argv
        snr.main()
    finally:
        sys.argv = old
    return 0


def cmd_paper(args) -> int:
    series = bt.load_csv(args.file)
    a = _args_namespace(strategy=args.strategy, htf=args.htf)
    a.pip = snr.auto_pip(series["c"])
    data = snr.Data(series, 0.0)
    if args.strategy == "sev":
        from .sev import sev_orders
        orders, stories = sev_orders(data, a, args.htf,
                                     cascade_for(args.htf)["breakout"][0], snr)
    elif args.strategy == "msnr":
        orders, stories = snr.msnr_orders(data, a, args.htf,
                                          snr.step_down(args.htf, 1), None)
    elif args.strategy == "ems":
        orders, stories = snr.ems_orders(data, a, args.htf,
                                         snr.step_down(args.htf, 1),
                                         snr.step_down(args.htf, 2))
    else:
        orders, stories = snr.alch_orders(data, a, args.htf,
                                          snr.step_down(args.htf, 1),
                                          snr.step_down(args.htf, 1))
    engine = PaperEngine(risk=RiskManager(
        equity=args.equity, risk_mode="fixed",
        fixed_risk_usd=args.fixed_risk_usd, risk_pct=args.risk_pct,
        max_daily_loss_usd=args.max_daily_loss_usd,
        max_trades_day=2))
    for od in orders:
        engine.submit(od)
    trades = engine.run_series(data.base_series())
    for line in engine.journal:
        print(line)
    st = bt.compute_stats(trades, SimpleNamespace(rr=3.0, risk=args.risk_pct,
                                                  start_equity=args.equity))
    print(f"\nPaper {args.strategy}: storylines={len(stories)} orders={len(orders)} "
          f"trades={st['trades']} win%={st['win_rate']:.1f} "
          f"meanR={st['mean_r']:+.3f} PF={bt.fmt_pf(st['pf'])} "
          f"equity={engine.risk.equity:,.2f}")
    return 0


def cmd_config(_args) -> int:
    print(json.dumps(default_config(), indent=2))
    return 0


def cmd_sizing(args) -> int:
    overrides = {}
    if args.min_lot is not None:
        overrides["min_lot"] = args.min_lot
    spec = get_spec(args.symbol, overrides or None)
    result = size_position(spec, args.entry, args.sl, args.budget)
    print(result)
    print(f"spec assumption: contract={spec.contract_size} "
          f"min_lot={spec.min_lot} step={spec.lot_step} "
          f"tick={spec.tick_size} tick_value/lot={spec.tick_value_per_lot}")
    print("Verify in MT5: Market Watch -> symbol -> Specification.")
    return 0 if result.ok else 3


def cmd_signal(args) -> int:
    profile = AccountProfile(equity=args.equity,
                             fixed_risk_usd=args.budget)
    overrides = {"min_lot": args.min_lot} if args.min_lot is not None else None
    spec = get_spec(args.symbol, overrides)
    sized = size_position(spec, args.price, args.sl,
                          profile.risk_budget_usd())
    if not sized.ok:
        print(sized)
        print("No signal written.")
        return 3
    sig = Signal(symbol=spec.symbol,
                 side=1 if args.side == "buy" else -1,
                 price=args.price, sl=args.sl, tp1=args.tp1, tp2=args.tp2,
                 lots=sized.lots, risk_usd=round(sized.risk_usd, 4),
                 model=args.model, grade=args.grade,
                 magic=profile.magic).finalize(ttl_hours=args.ttl_hours)
    path = write_signal(sig, args.out)
    print(f"Signal {sig.id} written: {path}")
    print(json.dumps(sig.to_dict(), indent=2))
    print("EA reads this from MT5 Files folder if InpUseSignalFile=true; "
          "copy/sync the file there. Demo-test first.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="sev-trading-bot", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("demo", help="synthetic end-to-end demo (paper)")
    sub.add_parser("rules", help="print coded rules")
    sub.add_parser("config", help="Exness XAUUSD/GER40 $10 defaults (JSON)")
    p = sub.add_parser("sizing", help="lot sizing with min-lot refusal")
    p.add_argument("--symbol", default="XAUUSD", choices=["XAUUSD", "GER40"])
    p.add_argument("--entry", type=float, required=True)
    p.add_argument("--sl", type=float, required=True)
    p.add_argument("--budget", type=float, default=0.25)
    p.add_argument("--min-lot", type=float, default=None,
                   help="override from MT5 Specification")
    p = sub.add_parser("signal", help="write JSON signal for MT5 EA bridge")
    p.add_argument("--symbol", default="XAUUSD", choices=["XAUUSD", "GER40"])
    p.add_argument("--side", default="buy", choices=["buy", "sell"])
    p.add_argument("--price", type=float, required=True)
    p.add_argument("--sl", type=float, required=True)
    p.add_argument("--tp1", type=float, required=True)
    p.add_argument("--tp2", type=float, required=True)
    p.add_argument("--equity", type=float, default=10.0)
    p.add_argument("--budget", type=float, default=0.25)
    p.add_argument("--min-lot", type=float, default=None)
    p.add_argument("--model", default="")
    p.add_argument("--grade", default="")
    p.add_argument("--ttl-hours", type=float, default=24.0)
    p.add_argument("--out", default="signals/sev_signal.json")
    p = sub.add_parser("backtest", help="backtest a CSV (extra flags pass through)")
    p.add_argument("file")
    p.add_argument("--strategy", default="sev",
                   choices=["sev", "msnr", "ems", "alchemist"])
    p.add_argument("--htf", default="D1")
    p.add_argument("extra", nargs=argparse.REMAINDER)
    p = sub.add_parser("paper", help="paper-trade a CSV")
    p.add_argument("file")
    p.add_argument("--strategy", default="sev",
                   choices=["sev", "msnr", "ems", "alchemist"])
    p.add_argument("--htf", default="H4")
    p.add_argument("--symbol", default="XAUUSD", choices=["XAUUSD", "GER40"])
    p.add_argument("--equity", type=float, default=10.0)
    p.add_argument("--fixed-risk-usd", type=float, default=0.25)
    p.add_argument("--max-daily-loss-usd", type=float, default=0.50)
    p.add_argument("--risk-pct", type=float, default=0.5)
    p = sub.add_parser("sample", help="write fictional sample CSV")
    p.add_argument("--out", default="examples/sample_m15.csv")
    p.add_argument("--candles", type=int, default=6000)
    p = sub.add_parser("fetch", help="fetch public Binance klines to CSV (no key)")
    p.add_argument("symbol", nargs="?", default="BTCUSDT")
    p.add_argument("--interval", default="15m")
    p.add_argument("--limit", type=int, default=1000)
    p.add_argument("--out", default="examples/binance_klines.csv")
    args = ap.parse_args(argv)
    if args.cmd in (None, "demo"):
        return cmd_demo(args)
    if args.cmd == "config":
        return cmd_config(args)
    if args.cmd == "sizing":
        return cmd_sizing(args)
    if args.cmd == "signal":
        return cmd_signal(args)
    if args.cmd == "rules":
        print(snr.RULES)
        print(SEV_RULES)
        return 0
    if args.cmd == "backtest":
        return cmd_backtest(args)
    if args.cmd == "paper":
        return cmd_paper(args)
    if args.cmd == "sample":
        series = synthetic_series(n=args.candles)
        print("Wrote fictional sample:", write_csv(series, args.out))
        return 0
    if args.cmd == "fetch":
        series = fetch_binance_klines(args.symbol, args.interval, args.limit)
        print(f"Fetched {len(series['ts'])} candles:", write_csv(series, args.out))
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
