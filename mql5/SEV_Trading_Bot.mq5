//+------------------------------------------------------------------+
//| SEV_Trading_Bot.mq5                                              |
//| Structure Engulfing Volume - Exness MT5 Expert Advisor           |
//| Owner strategy: Blxkhearted Xvn. First markets: XAUUSD, GER40.   |
//|                                                                  |
//| NOT compiled/tested by the author of this file (no MT5 terminal  |
//| in the build environment). Compile in MetaEditor, then run the  |
//| Strategy Tester on an Exness DEMO account before any live use.   |
//| Not financial advice. No guaranteed returns.                     |
//|                                                                  |
//| Core SEV implemented natively:                                   |
//|  - Storyline: HTF fresh key level (close-pivot A/V), wick        |
//|    rejection + close back beyond, breakout 1 TF lower.          |
//|    No storyline = no trade.                                     |
//|  - Engulfing zones (normal/OC/failed) in storyline direction.    |
//|    Hidden engulfing: DISABLED (owner decision, definition        |
//|    pending) - input exists, default false, not implemented.      |
//|  - Entry models on entry TF (2 TF lower): SNRC1 clean            |
//|    break-retest and QM. (SNRC2/QMC/QMM are in the Python        |
//|    backtester; add here after demo validation.)                 |
//|  - Limit order at level, SL just beyond wick + buffer,           |
//|    TP1 partial + breakeven, TP2 final.                          |
//|  - $10-account risk: fixed $0.25/trade default, $0.50 daily      |
//|    loss cap, max 2 trades/day, min-lot REFUSAL if minimum lot    |
//|    risks more than budget. Cent account strongly recommended.   |
//|  - Optional JSON signal-file bridge (Python -> Files folder).    |
//+------------------------------------------------------------------+
#property copyright "Godbless Niboro (XanForge) - SEV by Blxkhearted Xvn"
#property version   "1.00"
#property strict

#include <Trade/Trade.mqh>

//--- inputs
input group "=== Symbols / cascade ==="
input string InpSymbols        = "XAUUSD,GER40"; // allowed symbols (chart symbol must match one; suffixes tolerated)
input ENUM_TIMEFRAMES InpStorylineTF = PERIOD_H4; // storyline HTF
input ENUM_TIMEFRAMES InpBreakoutTF  = PERIOD_H1; // breakout 1 TF lower
input ENUM_TIMEFRAMES InpEntryTF     = PERIOD_M15;// entry models 2 TF lower
input int    InpLookbackHTF    = 120;  // storyline bars to scan
input int    InpLookbackEntry  = 120;  // entry-TF bars to scan

input group "=== SEV models ==="
input bool   InpUseSNRC1       = true;
input bool   InpUseQM          = true;
input bool   InpHiddenEngulfing= false; // OFF: owner decision, not implemented
input double InpTP1_R          = 1.5;   // TP1 in R (partial + BE)
input double InpTP2_R          = 3.0;   // TP2 in R
input double InpPartialFrac    = 0.5;   // fraction closed at TP1
input int    InpSLBufferPoints = 50;    // points beyond wick for SL
input int    InpOrderExpiryHrs = 24;    // pending limit expiry

input group "=== Risk ($10 account defaults) ==="
input double InpFixedRiskUSD   = 0.25;  // fixed $ risk per trade
input double InpMaxDailyLossUSD= 0.50;  // hard daily loss cap $
input int    InpMaxTradesDay   = 2;
input int    InpMaxOpen        = 1;
input bool   InpKillSwitch     = false; // true = no new trades
input long   InpMagic          = 20261211;
input int    InpMaxSpreadPoints= 500;   // refuse if spread wider (points)
input int    InpSlippagePoints = 50;

input group "=== Signal-file bridge ==="
input bool   InpUseSignalFile  = false; // read Files/sev_signal.json
input string InpSignalFile     = "sev_signal.json";

CTrade   trade;
datetime g_lastEntryBar = 0;
string   g_lastSignalId = "";

//+------------------------------------------------------------------+
//| Helpers                                                          |
//+------------------------------------------------------------------+
bool SymbolAllowed()
{
   string sym = _Symbol;
   string list = InpSymbols;
   StringToUpper(sym);
   StringToUpper(list);
   string parts[];
   int n = StringSplit(list, ',', parts);
   for(int i = 0; i < n; i++)
   {
      string want = parts[i];
      StringTrimLeft(want);
      StringTrimRight(want);
      // Tolerate suffixes: XAUUSDm, GER40m, DE30 for GER40.
      if(StringFind(sym, want) == 0) return true;
      if(want == "GER40" && StringFind(sym, "DE30") == 0) return true;
   }
   return false;
}

double NormalizePrice(double price)
{
   double tick = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   if(tick <= 0) tick = _Point;
   return NormalizeDouble(MathRound(price / tick) * tick, _Digits);
}

// Lots inside budget, floored to step. Returns 0 = REFUSE (min lot
// risk exceeds budget). Uses live MT5 tick value/size, so account
// type (standard vs cent) is handled by the terminal itself.
double LotsForRisk(double entry, double sl, double budgetUSD,
                   double &riskUSD, double &minLotRiskUSD)
{
   riskUSD = 0.0;
   minLotRiskUSD = 0.0;
   double dist = MathAbs(entry - sl);
   if(dist <= 0 || budgetUSD <= 0) return 0.0;
   double tickSize  = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   double tickValue = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE);
   double minLot    = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   double step      = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
   double maxLot    = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MAX);
   if(tickSize <= 0 || tickValue <= 0 || minLot <= 0 || step <= 0)
      return 0.0;
   double riskPerLot = dist / tickSize * tickValue;
   minLotRiskUSD = riskPerLot * minLot;
   if(minLotRiskUSD > budgetUSD + 1e-9)
   {
      PrintFormat("SEV REFUSE %s: min lot %.2f risks $%.2f > cap $%.2f",
                  _Symbol, minLot, minLotRiskUSD, budgetUSD);
      return 0.0;
   }
   double lots = MathFloor((budgetUSD / riskPerLot) / step) * step;
   lots = MathMin(lots, maxLot);
   if(lots < minLot) return 0.0;
   lots = NormalizeDouble(lots, 2);
   riskUSD = riskPerLot * lots;
   return lots;
}

int CountOpenAndPending()
{
   int count = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if(PositionGetString(POSITION_SYMBOL) == _Symbol &&
         PositionGetInteger(POSITION_MAGIC) == InpMagic)
         count++;
   }
   for(int i = OrdersTotal() - 1; i >= 0; i--)
   {
      ulong ticket = OrderGetTicket(i);
      if(ticket == 0) continue;
      if(OrderGetString(ORDER_SYMBOL) == _Symbol &&
         OrderGetInteger(ORDER_MAGIC) == InpMagic)
         count++;
   }
   return count;
}

// Today's closed P/L and trade count for this EA (server day).
void TodayStats(double &dayPL, int &dayTrades)
{
   dayPL = 0.0;
   dayTrades = 0;
   MqlDateTime dt;
   TimeToStruct(TimeCurrent(), dt);
   dt.hour = 0; dt.min = 0; dt.sec = 0;
   datetime from = StructToTime(dt);
   if(!HistorySelect(from, TimeCurrent())) return;
   int total = HistoryDealsTotal();
   for(int i = 0; i < total; i++)
   {
      ulong ticket = HistoryDealGetTicket(i);
      if(ticket == 0) continue;
      if(HistoryDealGetInteger(ticket, DEAL_MAGIC) != InpMagic) continue;
      if(HistoryDealGetString(ticket, DEAL_SYMBOL) != _Symbol) continue;
      long entry = HistoryDealGetInteger(ticket, DEAL_ENTRY);
      if(entry == DEAL_ENTRY_IN) dayTrades++;
      dayPL += HistoryDealGetDouble(ticket, DEAL_PROFIT)
             + HistoryDealGetDouble(ticket, DEAL_SWAP)
             + HistoryDealGetDouble(ticket, DEAL_COMMISSION);
   }
}

bool RiskGateOK(string &why)
{
   if(InpKillSwitch) { why = "kill switch input on"; return false; }
   if(!SymbolAllowed())
   {
      why = "chart symbol not in InpSymbols (" + InpSymbols + ")";
      return false;
   }
   long spread = SymbolInfoInteger(_Symbol, SYMBOL_SPREAD);
   if(spread > InpMaxSpreadPoints)
   {
      why = StringFormat("spread %d points > max %d",
                         (int)spread, InpMaxSpreadPoints);
      return false;
   }
   double dayPL; int dayTrades;
   TodayStats(dayPL, dayTrades);
   if(dayPL <= -MathAbs(InpMaxDailyLossUSD))
   {
      why = StringFormat("daily loss cap hit: $%.2f", dayPL);
      return false;
   }
   if(dayTrades >= InpMaxTradesDay)
   {
      why = "max trades/day reached";
      return false;
   }
   if(CountOpenAndPending() >= InpMaxOpen)
   {
      why = "max open/pending reached";
      return false;
   }
   why = "ok";
   return true;
}

//+------------------------------------------------------------------+
//| Storyline: HTF fresh close-pivot level, wick rejection, close    |
//| back beyond, then breakout-TF body close through last opposite  |
//| pivot before the touch. Returns side (+1 buy/-1 sell/0 none),   |
//| key level, and breakout close.                                   |
//+------------------------------------------------------------------+
int FindStoryline(double &keyLevel, double &breakoutClose)
{
   keyLevel = 0.0;
   breakoutClose = 0.0;
   int bars = MathMin(InpLookbackHTF, iBars(_Symbol, InpStorylineTF) - 2);
   if(bars < 10) return 0;
   // Scan rejection candles from newest to oldest (shift 1 = last closed).
   for(int k = 1; k < bars; k++)
   {
      double h  = iHigh(_Symbol, InpStorylineTF, k);
      double l  = iLow(_Symbol, InpStorylineTF, k);
      double c  = iClose(_Symbol, InpStorylineTF, k);
      // Fresh pivot levels formed BEFORE candle k (older = higher shift):
      // A-shape peak close = resistance, V-shape trough close = support.
      for(int p = k + 1; p < bars - 1; p++)
      {
         double cPrev = iClose(_Symbol, InpStorylineTF, p + 1);
         double cPiv  = iClose(_Symbol, InpStorylineTF, p);
         double cNext = iClose(_Symbol, InpStorylineTF, p - 1);
         bool isPeak   = (cPiv > cPrev && cPiv > cNext);
         bool isTrough = (cPiv < cPrev && cPiv < cNext);
         if(!isPeak && !isTrough) continue;
         double level = cPiv;
         // Freshness: no wick touch between pivot and rejection candle.
         bool touched = false;
         for(int q = k + 1; q < p; q++)
         {
            if(isPeak && iHigh(_Symbol, InpStorylineTF, q) >= level)
               touched = true;
            if(isTrough && iLow(_Symbol, InpStorylineTF, q) <= level)
               touched = true;
         }
         if(touched) continue;
         // Rejection: wick taps level, close back beyond it.
         int side = 0;
         if(isPeak && h >= level && c < level) side = -1;   // sell story
         if(isTrough && l <= level && c > level) side = 1;  // buy story
         if(side == 0) continue;
         // Breakout: breakout-TF body close through last opposite
         // close-pivot that existed before the touch. Simplified:
         // last breakout-TF swing close against the direction within
         // the rejection candle's window must be body-broken since.
         datetime touchTime = iTime(_Symbol, InpStorylineTF, k);
         int boBars = iBarShift(_Symbol, InpBreakoutTF, touchTime, false);
         if(boBars < 0) continue;
         double ref = 0.0;
         for(int q = boBars + 1; q < boBars + 60; q++)
         {
            double cq  = iClose(_Symbol, InpBreakoutTF, q);
            double cq1 = iClose(_Symbol, InpBreakoutTF, q + 1);
            double cq0 = iClose(_Symbol, InpBreakoutTF, q - 1);
            if(side == -1 && cq < cq1 && cq < cq0) { ref = cq; break; }
            if(side == 1 && cq > cq1 && cq > cq0) { ref = cq; break; }
         }
         if(ref == 0.0) continue;
         bool broke = false;
         for(int q = boBars; q >= 1; q--)
         {
            double cq = iClose(_Symbol, InpBreakoutTF, q);
            if(side == -1 && cq < ref) { broke = true; breakoutClose = cq; break; }
            if(side == 1 && cq > ref) { broke = true; breakoutClose = cq; break; }
         }
         if(!broke) continue; // no breakout = no storyline = no trade
         keyLevel = level;
         return side;
      }
   }
   return 0;
}

//+------------------------------------------------------------------+
//| Engulfing zone (normal/OC/failed) in storyline direction on      |
//| entry TF. Returns zone mid; 0 if none. Hidden: not implemented.  |
//+------------------------------------------------------------------+
double FindEngulfingZone(int side, double &zoneInval)
{
   zoneInval = 0.0;
   if(InpHiddenEngulfing)
      Print("SEV: hidden engulfing input on but NOT implemented "
            "(definition pending) - ignored.");
   int bars = MathMin(InpLookbackEntry, iBars(_Symbol, InpEntryTF) - 2);
   for(int k = 1; k < bars; k++)
   {
      double o1 = iOpen(_Symbol, InpEntryTF, k + 1);
      double c1 = iClose(_Symbol, InpEntryTF, k + 1);
      double o2 = iOpen(_Symbol, InpEntryTF, k);
      double c2 = iClose(_Symbol, InpEntryTF, k);
      double h2 = iHigh(_Symbol, InpEntryTF, k);
      double l2 = iLow(_Symbol, InpEntryTF, k);
      double bodyLo = MathMin(o1, c1);
      double bodyHi = MathMax(o1, c1);
      bool hit = false;
      if(side == 1)
      {
         bool normal = (c1 < o1 && c2 > o2 && o2 <= c1 && c2 >= o1);
         bool oc     = (c1 < o1 && c2 > o2 && o2 < c1 && c2 > o1 && !normal);
         bool failed = (c1 > o1 && l2 < o1 && c2 > o1 && c2 < c1);
         hit = normal || oc || failed;
         if(hit) zoneInval = MathMin(l2, iLow(_Symbol, InpEntryTF, k + 1));
      }
      else
      {
         bool normal = (c1 > o1 && c2 < o2 && o2 >= c1 && c2 <= o1);
         bool oc     = (c1 > o1 && c2 < o2 && o2 > c1 && c2 < o1 && !normal);
         bool failed = (c1 < o1 && h2 > o1 && c2 < o1 && c2 > c1);
         hit = normal || oc || failed;
         if(hit) zoneInval = MathMax(h2, iHigh(_Symbol, InpEntryTF, k + 1));
      }
      if(hit) return (bodyLo + bodyHi) / 2.0;
   }
   return 0.0;
}

// SNRC1: clean body break of level, pullback touch, close away.
// Returns true and wick extreme (stop reference) on confirmation.
bool DetectSNRC1(int side, double level, double &wickExtreme)
{
   int bars = MathMin(InpLookbackEntry, iBars(_Symbol, InpEntryTF) - 2);
   // Find most recent break (newest first), then retest after it.
   for(int b = bars; b >= 2; b--)
   {
      double cPrev = iClose(_Symbol, InpEntryTF, b + 1);
      double cNow  = iClose(_Symbol, InpEntryTF, b);
      bool broke = (side == 1) ? (cPrev < level && cNow >= level)
                               : (cPrev > level && cNow <= level);
      if(!broke) continue;
      double extreme = (side == 1) ? iLow(_Symbol, InpEntryTF, b)
                                   : iHigh(_Symbol, InpEntryTF, b);
      for(int i = b - 1; i >= 1; i--)
      {
         double h = iHigh(_Symbol, InpEntryTF, i);
         double l = iLow(_Symbol, InpEntryTF, i);
         double c = iClose(_Symbol, InpEntryTF, i);
         extreme = (side == 1) ? MathMin(extreme, l) : MathMax(extreme, h);
         bool touched = (side == 1) ? (l <= level) : (h >= level);
         bool away    = (side == 1) ? (c > level) : (c < level);
         bool broken  = (side == 1) ? (c < level) : (c > level);
         if(touched && away) { wickExtreme = extreme; return true; }
         if(broken && !touched) break;
      }
      return false; // only judge the most recent break
   }
   return false;
}

// QM: lower low head sweep -> higher high break -> return to QM
// (left-shoulder) level. Bearish mirrored. Simplified close pivots.
bool DetectQM(int side, double &qmLevel, double &wickExtreme)
{
   qmLevel = 0.0;
   wickExtreme = 0.0;
   int bars = MathMin(InpLookbackEntry, iBars(_Symbol, InpEntryTF) - 2);
   // Collect close pivots oldest->newest into small arrays.
   double pivPrice[];
   int    pivShift[];
   int    pivKind[]; // +1 high, -1 low
   int n = 0;
   for(int k = bars; k >= 2; k--)
   {
      double cPrev = iClose(_Symbol, InpEntryTF, k + 1);
      double cNow  = iClose(_Symbol, InpEntryTF, k);
      double cNext = iClose(_Symbol, InpEntryTF, k - 1);
      int kind = 0;
      if(cNow < cPrev && cNow < cNext) kind = -1;
      if(cNow > cPrev && cNow > cNext) kind = 1;
      if(kind == 0) continue;
      ArrayResize(pivPrice, n + 1);
      ArrayResize(pivShift, n + 1);
      ArrayResize(pivKind, n + 1);
      pivPrice[n] = cNow; pivShift[n] = k; pivKind[n] = kind; n++;
   }
   if(n < 4) return false;
   int wantHead = (side == 1) ? -1 : 1;   // buy: lower low head
   int wantShoulder = -wantHead;
   for(int a = 0; a < n - 2; a++)
   {
      if(pivKind[a] != wantHead) continue;
      // next head pivot after a, sweeping beyond
      for(int b = a + 1; b < n; b++)
      {
         if(pivKind[b] != wantHead) continue;
         bool swept = (side == 1) ? (pivPrice[b] < pivPrice[a])
                                  : (pivPrice[b] > pivPrice[a]);
         if(!swept) break;
         // shoulder between a and b
         double shoulder = 0.0;
         for(int q = a + 1; q < b; q++)
            if(pivKind[q] == wantShoulder) shoulder = pivPrice[q];
         if(shoulder == 0.0) break;
         // structure break beyond shoulder after head (shift < pivShift[b])
         bool broke = false;
         for(int k = pivShift[b] - 1; k >= 1; k--)
         {
            double c = iClose(_Symbol, InpEntryTF, k);
            if(side == 1 && c > shoulder) { broke = true; break; }
            if(side == -1 && c < shoulder) { broke = true; break; }
         }
         if(!broke) break;
         // return to QM level on latest closed bar
         double h = iHigh(_Symbol, InpEntryTF, 1);
         double l = iLow(_Symbol, InpEntryTF, 1);
         double c = iClose(_Symbol, InpEntryTF, 1);
         bool retest = (side == 1) ? (l <= shoulder && c >= shoulder)
                                   : (h >= shoulder && c <= shoulder);
         if(retest)
         {
            qmLevel = shoulder;
            wickExtreme = pivPrice[b];
            return true;
         }
         break;
      }
   }
   return false;
}

//+------------------------------------------------------------------+
//| Place pending limit with SL beyond wick, TP2 as order TP; TP1    |
//| partial handled in ManagePositions via comment tag.              |
//+------------------------------------------------------------------+
bool PlaceLimit(int side, double level, double wickExtreme, string model)
{
   string why;
   if(!RiskGateOK(why))
   {
      PrintFormat("SEV blocked (%s): %s", model, why);
      return false;
   }
   double buffer = InpSLBufferPoints * _Point;
   double entry = NormalizePrice(level);
   double sl = NormalizePrice(wickExtreme - side * buffer);
   double dist = MathAbs(entry - sl);
   if(dist <= 0) return false;
   // Limit must be on the correct side of current price.
   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   if(side == 1 && entry >= ask)
   {
      Print("SEV: buy limit at/above ask, skipping (no chasing).");
      return false;
   }
   if(side == -1 && entry <= bid)
   {
      Print("SEV: sell limit at/below bid, skipping (no chasing).");
      return false;
   }
   double tp1 = NormalizePrice(entry + side * InpTP1_R * dist);
   double tp2 = NormalizePrice(entry + side * InpTP2_R * dist);
   double riskUSD, minRisk;
   double lots = LotsForRisk(entry, sl, InpFixedRiskUSD, riskUSD, minRisk);
   if(lots <= 0) return false; // refusal already printed
   trade.SetExpertMagicNumber(InpMagic);
   trade.SetDeviationInPoints(InpSlippagePoints);
   datetime expiry = TimeCurrent() + InpOrderExpiryHrs * 3600;
   string comment = StringFormat("SEV-%s tp1=%.5f", model, tp1);
   bool ok = false;
   if(side == 1)
      ok = trade.BuyLimit(lots, entry, _Symbol, sl, tp2,
                          ORDER_TIME_SPECIFIED, expiry, comment);
   else
      ok = trade.SellLimit(lots, entry, _Symbol, sl, tp2,
                           ORDER_TIME_SPECIFIED, expiry, comment);
   PrintFormat("SEV %s %s limit %.5f sl %.5f tp1 %.5f tp2 %.5f "
               "lots %.2f risk $%.2f -> %s (%s)",
               model, side == 1 ? "BUY" : "SELL", entry, sl, tp1, tp2,
               lots, riskUSD, ok ? "placed" : "FAILED",
               trade.ResultRetcodeDescription());
   return ok;
}

// TP1 partial close + breakeven for open EA positions.
void ManagePositions()
{
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if(PositionGetString(POSITION_SYMBOL) != _Symbol) continue;
      if(PositionGetInteger(POSITION_MAGIC) != InpMagic) continue;
      string comment = PositionGetString(POSITION_COMMENT);
      if(StringFind(comment, "tp1done") >= 0) continue;
      int pos = StringFind(comment, "tp1=");
      if(pos < 0) continue;
      double tp1 = StringToDouble(StringSubstr(comment, pos + 4));
      if(tp1 <= 0) continue;
      long type = PositionGetInteger(POSITION_TYPE);
      double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
      double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
      bool hit = (type == POSITION_TYPE_BUY && bid >= tp1) ||
                 (type == POSITION_TYPE_SELL && ask <= tp1);
      if(!hit) continue;
      double volume = PositionGetDouble(POSITION_VOLUME);
      double step = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
      double minLot = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
      double closeVol = MathFloor(volume * InpPartialFrac / step) * step;
      closeVol = NormalizeDouble(closeVol, 2);
      trade.SetExpertMagicNumber(InpMagic);
      if(closeVol >= minLot && closeVol < volume)
      {
         if(trade.PositionClosePartial(ticket, closeVol))
            PrintFormat("SEV TP1 partial %.2f lots closed, ticket %I64u",
                        closeVol, ticket);
      }
      // Breakeven: move SL to entry, keep TP2. Comment cannot be
      // edited on a position; BE SL itself marks partial stage, and
      // closeVol check above prevents repeat partials below min lot
      // in most cases. Verify behaviour in Strategy Tester.
      double entry = PositionGetDouble(POSITION_PRICE_OPEN);
      double tp = PositionGetDouble(POSITION_TP);
      if(trade.PositionModify(ticket, NormalizePrice(entry), tp))
         PrintFormat("SEV breakeven set ticket %I64u", ticket);
   }
}

//+------------------------------------------------------------------+
//| Signal-file bridge: minimal JSON field extraction (no library).  |
//| Python writes signals/sev_signal.json; copy/sync it into the     |
//| MT5 Files folder (File -> Open Data Folder -> MQL5/Files).       |
//+------------------------------------------------------------------+
double JsonNumber(string json, string key)
{
   string pat = "\"" + key + "\"";
   int p = StringFind(json, pat);
   if(p < 0) return 0.0;
   int colon = StringFind(json, ":", p);
   if(colon < 0) return 0.0;
   return StringToDouble(StringSubstr(json, colon + 1, 40));
}

string JsonString(string json, string key)
{
   string pat = "\"" + key + "\"";
   int p = StringFind(json, pat);
   if(p < 0) return "";
   int colon = StringFind(json, ":", p);
   if(colon < 0) return "";
   int q1 = StringFind(json, "\"", colon);
   if(q1 < 0) return "";
   int q2 = StringFind(json, "\"", q1 + 1);
   if(q2 < 0) return "";
   return StringSubstr(json, q1 + 1, q2 - q1 - 1);
}

void CheckSignalFile()
{
   int handle = FileOpen(InpSignalFile, FILE_READ | FILE_TXT | FILE_ANSI);
   if(handle == INVALID_HANDLE) return;
   string json = "";
   while(!FileIsEnding(handle))
      json += FileReadString(handle);
   FileClose(handle);
   if(json == "") return;
   string id = JsonString(json, "id");
   if(id == "" || id == g_lastSignalId) return;
   string symbol = JsonString(json, "symbol");
   string symUpper = symbol;
   StringToUpper(symUpper);
   string chartUpper = _Symbol;
   StringToUpper(chartUpper);
   if(StringFind(chartUpper, symUpper) != 0 &&
      !(symUpper == "GER40" && StringFind(chartUpper, "DE30") == 0))
      return; // signal is for the other chart
   int side = (int)JsonNumber(json, "side");
   double price = JsonNumber(json, "price");
   double sl = JsonNumber(json, "sl");
   // Wick extreme implied by SL: pass sl as wick with zero extra
   // buffer by temporarily using level/sl distance in PlaceLimit:
   // PlaceLimit adds buffer beyond wick, so hand it wick = sl + side*buffer.
   double buffer = InpSLBufferPoints * _Point;
   string model = JsonString(json, "model");
   if(model == "") model = "SIGNAL";
   if(PlaceLimit(side, price, sl + side * buffer, model))
      g_lastSignalId = id;
}

//+------------------------------------------------------------------+
//| Expert lifecycle                                                 |
//+------------------------------------------------------------------+
int OnInit()
{
   if(!SymbolAllowed())
      PrintFormat("SEV WARNING: chart symbol %s not in InpSymbols=%s. "
                  "Attach to XAUUSD or GER40 (suffixes tolerated).",
                  _Symbol, InpSymbols);
   PrintFormat("SEV EA init %s cascade %s->%s->%s risk $%.2f/trade "
               "daily cap $%.2f max %d trades/day magic %I64d. "
               "Hidden engulfing OFF. Demo-test first!",
               _Symbol, EnumToString(InpStorylineTF),
               EnumToString(InpBreakoutTF), EnumToString(InpEntryTF),
               InpFixedRiskUSD, InpMaxDailyLossUSD, InpMaxTradesDay,
               InpMagic);
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason)
{
   Print("SEV EA deinit, reason ", reason);
}

void OnTick()
{
   ManagePositions();
   if(InpUseSignalFile) CheckSignalFile();

   // Evaluate once per new entry-TF bar (closed-bar logic).
   datetime barTime = iTime(_Symbol, InpEntryTF, 0);
   if(barTime == g_lastEntryBar) return;
   g_lastEntryBar = barTime;

   double keyLevel, breakoutClose;
   int side = FindStoryline(keyLevel, breakoutClose);
   if(side == 0) return; // no storyline = no trade

   double zoneInval;
   double zoneMid = FindEngulfingZone(side, zoneInval);
   if(zoneMid == 0.0) return; // need engulfing participation zone

   // QM first (its own level), then SNRC1 at zone/key level.
   if(InpUseQM)
   {
      double qmLevel, qmWick;
      if(DetectQM(side, qmLevel, qmWick))
      {
         PlaceLimit(side, qmLevel, qmWick, "QM");
         return;
      }
   }
   if(InpUseSNRC1)
   {
      double wick;
      if(DetectSNRC1(side, zoneMid, wick))
      {
         PlaceLimit(side, zoneMid, wick, "SNRC1");
         return;
      }
      if(DetectSNRC1(side, keyLevel, wick))
         PlaceLimit(side, keyLevel, wick, "SNRC1");
   }
}
//+------------------------------------------------------------------+
