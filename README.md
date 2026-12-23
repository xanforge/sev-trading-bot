# SEV Trading Bot

**Structure Engulfing Volume** — Blxkhearted Xvn's SEV rules as a
backtester, paper trader, and Exness MT5 Expert Advisor. First markets:
**XAUUSD** and **GER40**. Pure Python standard library + native MQL5 EA.

> ⚠️ **Not financial advice. No guaranteed returns.** Trading is risky
> and most retail traders lose money. Demo → backtest on your own data
> → paper → Exness **demo** EA → only then consider live. Synthetic
> demo data is fictional; backtest performance does not predict results.

## Owner decisions baked in (2026-12-11)

- **Broker: Exness (MT5).** First markets **XAUUSD, GER40**.
- **Account ~$10:** 1% risk = $0.10 is below minimum-lot reality, so
  default risk is **fixed $0.25/trade** (2.5%), **hard daily loss cap
  $0.50**, **max 2 trades/day**, and a **min-lot check that REFUSES**
  any trade whose minimum lot risks more than the cap.
- **Hidden engulfing: OFF** (ignored for now, definition pending).
  Normal / OC / failed engulfings only; hidden is opt-in flag only.
- **Cascade:** storyline HTF → breakout 1–2 TF lower → entry models
  2 TF lower. Defaults: `D1→H4→H1`, `H4→H1→M15`, `H1→M15→M5`
  (configurable; M30 skipped in the practical ladder).

### $10 account warning — read this

On a $10 **standard** account, 0.01 lot XAUUSD with a $5 stop risks
**$5 (50% of the account)**; a $10 stop risks all of it. GER40's
minimum lot is often **0.07–0.10** (not 0.01), which is usually worse.
An **Exness Standard Cent account is strongly recommended** — balance
in cents, symbols often suffixed `m` (e.g. `XAUUSDm`), lot granularity
~100× finer. Verify GER40 is offered on the cent account, and verify
every spec in MT5: Market Watch → symbol → **Specification**.
Expect the sizer to refuse many setups. Never widen risk to "make it fit".

Assumed specs (configurable, verify!): XAUUSD contract 100 oz/lot,
min/step 0.01, tick 0.01, tick value $1/lot → 0.01 lot = $1 per $1
gold move. GER40 contract 1 unit/lot, tick 0.01, tick value $0.01/lot
→ 1.00 lot = $1 per 1 point, min lot default 0.10 (conservative).

## The SEV pipeline (no storyline = no trade)

1. **Storyline** — HTF fresh key level tapped, wick rejection, close
   back beyond, then external breakout 1–2 TFs lower.
2. **Engulfing zones** — normal / OC / failed in storyline direction
   (hidden OFF). Zone = engulfed body.
3. **Entry models** 2 TFs lower — **SNRC1, SNRC2, QM, QMC, QMM**.
   **Limit entry at the level, stop just beyond the wick.**
4. **CRT frame** — HTF candle range swept one side → target other side.
5. **Volume-profile grading** A / B / no-trade (POC/HVN/LVN; MT5 tick
   volume is broker feed volume, not exchange volume). No volume = B max.
6. **Exits** — TP1 partial + breakeven, TP2 opposing level / CRT extreme.
7. **Risk manager** — fixed-$ caps above, kill switch
   (`SEV_KILL_SWITCH=1`, `--sev-kill-file`, EA `InpKillSwitch`).

## Quickstart (Python)

```bash
./sev-trading-bot demo                  # fictional synthetic + $10 sizing examples
./sev-trading-bot config                # Exness defaults as JSON
./sev-trading-bot sizing --symbol XAUUSD --entry 2650 --sl 2645
#   -> REFUSED: min lot risks $5.00 over the $0.25 cap (exit 3)
./sev-trading-bot sizing --symbol XAUUSD --entry 2650 --sl 2649.80
#   -> 0.01 lots, risk $0.20
./sev-trading-bot backtest data.csv --strategy sev --htf H4
./sev-trading-bot paper data.csv --strategy sev --htf H4 --symbol XAUUSD
python3 snr_backtest.py data.csv --strategy msnr --htf D1  # original CLI
```

Backtest CSV: one lower-TF file (M5/M15/H1) exported from MT5
(Tools → History Center / symbol export); higher TFs are resampled.

## Exness MT5 execution — two honest paths

The Python `MetaTrader5` package only works attached to a locally
running **Windows** MT5 terminal, so it is not used here. Instead:

### A. Native MQL5 Expert Advisor (recommended)

`mql5/SEV_Trading_Bot.mq5` implements storyline, engulfing zones,
SNRC1 + QM entries, limit orders, SL beyond wick, TP1 partial + BE,
TP2, fixed-$ risk with min-lot refusal (using live MT5 tick value, so
cent accounts work naturally), daily caps, kill switch, magic number,
XAUUSD/GER40 symbol guard. SNRC2/QMC/QMM live in the Python
backtester for now; add to the EA after demo validation.

**It has NOT been compiled or tested in MT5 by its author** (no
terminal in the build environment). You must compile and demo-test it:

1. Open Exness MT5 on Windows PC or VPS. **Phone MT5 cannot run EAs**;
   24/7 running needs the terminal on (PC/VPS — Exness offers VPS
   options; check conditions).
2. File → Open Data Folder → `MQL5/Experts/` → copy
   `SEV_Trading_Bot.mq5` there.
3. Open it in MetaEditor → **Compile** (F7). Fix/report any errors.
4. Strategy Tester (Ctrl+R): EA + XAUUSD (or GER40), timeframe M15
   (entry TF), model "Every tick based on real ticks" if available,
   deposit **10 USD** (or cent equivalent), run months of data.
   Check: refusals in Journal, daily cap behaviour, TP1 partial + BE.
5. Attach to a **demo** chart (H4 storyline / H1 breakout / M15 entry
   inputs; chart TF itself can be M15), enable Algo Trading, watch
   Journal/Experts logs for at least 1–2 weeks of setups.
6. Only then consider live cent account, smallest risk, kill switch
   understood. One EA instance per symbol chart.

### B. Python JSON signal-file bridge

```bash
./sev-trading-bot signal --symbol XAUUSD --side buy \
  --price 2650 --sl 2649.80 --tp1 2650.30 --tp2 2650.60 \
  --model SNRC1 --grade B --out signals/sev_signal.json
```

Writes validated, sized JSON (refuses min-lot violations, writes
nothing). Copy/sync it into MT5's `MQL5/Files/` folder and set EA
input `InpUseSignalFile=true`; the EA places it once per signal id,
re-checking spread/caps/min-lot in the terminal. Paper mode is
unchanged and remains the default everywhere in Python.

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v   # 39 tests
./sev-trading-bot demo
python3 scripts/build_zipapp.py && ./dist/sev-trading-bot.pyz demo
```

## Layout

```
src/sev_trading_bot/
  exness.py        XAUUSD/GER40 specs, cascade, $10 sizing/refusal,
                   account profile, JSON signal bridge
  sev.py           SEV strategy, entry models, grading, risk manager
  backtest.py      CSV loader, resampler, ATR, stats
  snr_backtest.py  original msnr/ems/alchemist (+ sev) strategies
  engine.py        paper engine, data fetch, Telegram notify
  cli.py           demo/config/sizing/signal/backtest/paper/...
mql5/SEV_Trading_Bot.mq5   native Exness MT5 EA (compile + demo first)
signals/                   signal-bridge output folder
```

## Services

Built by **Blxkhearted Xvn (XanForge)** — Python automation: Telegram
bots, API integrations, workflow automation. Pilot projects $150–$250.
Contact: business contact via https://xanforge.github.io/contact.html · github.com/xanforge

MIT License. Trading involves substantial risk of loss.
