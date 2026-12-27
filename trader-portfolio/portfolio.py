#!/usr/bin/env python3
"""Monthly portfolio for trader-portfolio. Standard library only.

A long-term portfolio of ETFs, bonds and stocks fed with a fixed amount every
month. It decides which bucket gets the money (the most underweight), when to
buy (weekly Stochastic RSI plus the 200-day average), and when to sell. It
never talks to a broker: it writes orders that trader-broker/manual.py turns
into a ticket the user types into eToro or Trading 212.

    python3 portfolio.py init                         # trader/monthly/config.json + universe.json
    python3 portfolio.py signals                      # Yahoo daily bars -> trader/monthly/signals.json
    python3 portfolio.py signals --tv rows.json       # the same file from TradingView columns
    python3 portfolio.py fundamentals                 # SEC facts -> trader/monthly/fundamentals.json
    python3 portfolio.py plan                         # look, change nothing
    python3 portfolio.py plan --write                 # book the month, write orders.json + risk.json
    python3 portfolio.py fill --symbol VWCE --side buy --qty 1.76 --price 170.4
    python3 portfolio.py status

The money. Every bucket has a queue of lots (month, original, amount): cash
that is already assigned to it and not spent yet. A bucket is worth its
holdings plus its lots.

  1. the contribution fills the biggest gap to target first, then the next
  2. with a buy signal the bucket spends all its lots
  3. without one it spends half of each lot and keeps the other half for up to
     hold_months; after that it is spent anyway
  4. stocks and small caps are only bought on a signal (all) or a setup that
     is about to give one (half). Their lots that expire go to the core ETF

Signal, on CLOSED weekly candles: Stoch RSI (K 3, D 3, RSI 14, Stoch 14)
crossed up through 20 in the last lookback_weeks, K is still between 20 and
80, and the price is above its 200-day average.
"""

import argparse
import datetime
import json
import math
import os
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "trader-broker"))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "trader-analyst"))
try:
    import ticket as T   # fingerprint, clock, JSON files: the same ones manual.py uses
    import facts as F    # SEC company facts
except ImportError as e:
    sys.exit("portfolio.py needs the trader-broker and trader-analyst folders next to this one (%s)" % e)

YAHOO_HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")
UA = "Mozilla/5.0 (compatible; day-trader-skill)"
PAUSE = 0.4
MONTH_DAYS = 30.44
FACTS_MAX_AGE_DAYS = 200
EPS = 1e-6
ES = {"core": "ETF global", "bonds": "Bonos", "stocks": "Acciones", "small": "Small caps"}
STATUS_ES = {"buy": "SEÑAL", "near": "cerca", "wait": "sin señal", "none": "sin datos"}


class PortfolioError(Exception):
    pass


# ---------------------------------------------------------------- indicators

def sma(xs, n):
    return [None if i + 1 < n or None in xs[i + 1 - n:i + 1] else sum(xs[i + 1 - n:i + 1]) / float(n)
            for i in range(len(xs))]


def rma(xs, n):
    """Wilder's average, seeded with the plain mean of the first n values."""
    out, avg = [], None
    for i, x in enumerate(xs):
        if i + 1 == n:
            avg = sum(xs[:n]) / float(n)
        elif i + 1 > n:
            avg = (avg * (n - 1) + x) / float(n)
        out.append(avg)
    return out


def rsi(closes, n=14):
    diffs = [b - a for a, b in zip(closes, closes[1:])]
    up, down = rma([max(d, 0.0) for d in diffs], n), rma([max(-d, 0.0) for d in diffs], n)
    out = [None]
    for u, d in zip(up, down):
        out.append(None if u is None else 100.0 if d == 0 else 100.0 - 100.0 / (1.0 + u / d))
    return out


def stoch_rsi(closes, k=3, d=3, rsi_len=14, stoch_len=14):
    """(K, D) as TradingView's built-in Stoch RSI draws them."""
    r, raw = rsi(closes, rsi_len), []
    for i in range(len(r)):
        win = r[max(0, i + 1 - stoch_len):i + 1]
        if len(win) < stoch_len or None in win:
            raw.append(None)
            continue
        lo, hi = min(win), max(win)
        raw.append(0.0 if hi == lo else 100.0 * (r[i] - lo) / (hi - lo))
    ks = sma(raw, k)
    return ks, sma(ks, d)


def atr(bars, n=14):
    trs = [b["h"] - b["l"] if i == 0 else
           max(b["h"], bars[i - 1]["c"]) - min(b["l"], bars[i - 1]["c"]) for i, b in enumerate(bars)]
    return rma(trs, n)


def week_friday(day):
    return day + datetime.timedelta(days=4 - day.weekday())


def closed_weeks(daily, today):
    """Daily bars -> weekly bars, without the week that is still trading."""
    weeks = {}
    for b in daily:
        fri = week_friday(b["date"])
        w = weeks.get(fri)
        if w is None:
            weeks[fri] = {"date": fri, "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"]}
        else:
            w["h"], w["l"], w["c"] = max(w["h"], b["h"]), min(w["l"], b["l"]), b["c"]
    return [weeks[f] for f in sorted(weeks) if f < today]


def measure(daily, today):
    """The numbers the plan needs, from daily bars (oldest first)."""
    daily = [b for b in daily if b["date"] < today]
    weeks = closed_weeks(daily, today)
    if len(daily) < 200 or len(weeks) < 40:
        raise PortfolioError("only %d daily bars: not enough history" % len(daily))
    wc = [w["c"] for w in weeks]
    ks, ds = stoch_rsi(wc)
    vols = [b["v"] for b in daily[-30:] if b.get("v") is not None]

    def r(x, n=4):
        return None if x is None else round(x, n)
    return {"close": r(daily[-1]["c"]), "date": daily[-1]["date"].isoformat(),
            "k": [r(x, 2) for x in reversed(ks[-9:])], "d": r(ds[-1], 2),
            "sma200d": r(sma([b["c"] for b in daily], 200)[-1]), "sma200w": r(sma(wc, 200)[-1]),
            "atr_w": r(atr(weeks)[-1]), "avg_volume": int(sum(vols) / len(vols)) if vols else None,
            "week_end": weeks[-1]["date"].isoformat()}


# ---------------------------------------------------------------- data

def parse_yahoo(text, sym):
    try:
        res = json.loads(text)["chart"]["result"][0]
        q, off = res["indicators"]["quote"][0], res["meta"].get("gmtoffset", 0)
        out = []
        for i, ts in enumerate(res["timestamp"]):
            o, h, l, c = (q[x][i] for x in ("open", "high", "low", "close"))
            if None in (o, h, l, c):
                continue
            day = (datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=ts + off)).date()
            out.append({"date": day, "o": o, "h": h, "l": l, "c": c, "v": q["volume"][i]})
        return out
    except (ValueError, KeyError, IndexError, TypeError):
        raise PortfolioError("Yahoo has no usable daily bars for %s" % sym)


def yahoo_daily(sym, offline=None):
    if offline:
        try:
            with open(os.path.join(offline, "yahoo-%s.json" % sym), encoding="utf-8") as fh:
                return parse_yahoo(fh.read(), sym)
        except OSError:
            raise PortfolioError("no offline file for %s" % sym)
    err = None
    for host in YAHOO_HOSTS:
        url = "https://%s/v8/finance/chart/%s?range=10y&interval=1d" % (host, urllib.parse.quote(sym))
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=30) as r:
                return parse_yahoo(r.read().decode("utf-8", "replace"), sym)
        except (urllib.error.URLError, OSError) as e:
            err = e
    raise PortfolioError("could not read %s from Yahoo: %s" % (sym, err))


TV_COLUMNS = (["close", "Stoch.RSI.K|1W", "Stoch.RSI.D|1W"] + ["Stoch.RSI.K[%d]|1W" % i for i in range(1, 5)] +
              ["SMA200", "SMA200|1W", "ATR|1W", "average_volume_30d_calc"])


def from_tv(doc, instruments, today):
    """Rows of TV_COLUMNS keyed by EXCHANGE:TICKER -> signals. Only right when the last weekly
    candle is closed, so the doc must say which week and day it is: {"week_end", "date", "rows"}."""
    rows = doc.get("rows")
    if not isinstance(rows, dict) or not doc.get("week_end") or not doc.get("date"):
        raise PortfolioError("--tv wants {\"week_end\": \"YYYY-MM-DD\", \"date\": \"YYYY-MM-DD\", \"rows\": {...}}")
    if doc["week_end"] >= today.isoformat():
        raise PortfolioError("the TradingView week %s is not closed yet: run it at the weekend" % doc["week_end"])
    out, errors = {}, []
    for ins in instruments:
        r = rows.get(ins["tv"])
        if not r or T._f(r.get("close")) is None:
            errors.append("%s: not in the TradingView rows" % ins["symbol"])
            continue
        ks = [T._f(r.get("Stoch.RSI.K|1W"))] + [T._f(r.get("Stoch.RSI.K[%d]|1W" % i)) for i in range(1, 5)]
        while ks and ks[-1] is None:
            ks.pop()
        out[ins["symbol"]] = {
            "close": T._f(r["close"]), "date": doc["date"], "week_end": doc["week_end"], "k": ks,
            "d": T._f(r.get("Stoch.RSI.D|1W")), "sma200d": T._f(r.get("SMA200")),
            "sma200w": T._f(r.get("SMA200|1W")), "atr_w": T._f(r.get("ATR|1W")),
            "avg_volume": T._f(r.get("average_volume_30d_calc"))}
    fx = T._f((rows.get("FX:EURUSD") or {}).get("close"))
    return out, fx, errors


def sec_numbers(cf):
    """Growth, profit and cash runway from one SEC companyfacts document."""
    a = F.analyse(cf)
    row = a["rows"][0]
    out = {"period_end": row["end"], "revenue_growth_pct": row["revenue_yoy"],
           "net_income_ttm": a["ttm"].get("net_income"), "source": "SEC XBRL"}

    def newest(concept):
        fs = [f for f in F.facts_for(cf, concept, "USD") if "start" not in f]
        return max(fs, key=lambda f: (f["end"], f.get("filed", ""))) if fs else None
    cash = newest("CashAndCashEquivalentsAtCarryingValue")
    if cash:
        total = cash["val"]
        for c in ("ShortTermInvestments", "MarketableSecuritiesCurrent",
                  "AvailableForSaleSecuritiesDebtSecuritiesCurrent"):
            extra = newest(c)
            if extra and extra["end"] == cash["end"]:
                total += extra["val"]
                break
        out["cash"] = total

    def flow(concept, period=None):
        per = F.periods(F.facts_for(cf, concept, "USD"))
        if period:
            return per.get(period), period
        keys = [k for k in per if (F._date(k[1]) - F._date(k[0])).days <= 380]
        if not keys:
            return None, None
        end = max(k[1] for k in keys)
        best = min(k for k in keys if k[1] == end)   # the longest period: year to date
        return per[best], best
    ocf, period = flow("NetCashProvidedByUsedInOperatingActivities")
    if ocf:
        capex, _ = flow("PaymentsToAcquirePropertyPlantAndEquipment", period)
        months = (F._date(period[1]) - F._date(period[0])).days / MONTH_DAYS
        out["free_cash_flow_month"] = round((ocf["val"] - (capex["val"] if capex else 0)) / months)
    return out


def runway_months(f):
    """Months the cash lasts at the current burn. inf when it burns nothing, None when unknown."""
    cash, flow = T._f(f.get("cash")), T._f(f.get("free_cash_flow_month"))
    if cash is None or flow is None:
        return None
    return float("inf") if flow >= 0 else round(cash / -flow, 1)


# ---------------------------------------------------------------- rules

def signal(m, cfg):
    """("buy" | "near" | "wait" | "none", why in Spanish)"""
    s = cfg["signal"]
    lo, hi = s["oversold"], s["overbought"]
    ks = (m or {}).get("k") or []
    if len(ks) < 2 or None in ks[:2] or m.get("close") is None or m.get("sma200d") is None:
        return "none", "faltan datos"
    trend = 100.0 * (m["close"] / m["sma200d"] - 1)
    where = "%+.1f %% sobre la media de 200 días" % trend
    if trend <= 0:
        return "wait", "K %.1f, tendencia rota (%s)" % (ks[0], where)
    n = min(int(s["lookback_weeks"]), len(ks) - 1)
    ago = next((i for i in range(n) if ks[i] is not None and ks[i + 1] is not None
                and ks[i] > lo >= ks[i + 1]), None)
    if ago is not None and lo < ks[0] < hi:
        when = "esta semana" if ago == 0 else "hace %d semana%s" % (ago, "" if ago == 1 else "s")
        return "buy", "K cruzó %g %s (K %.1f), %s" % (lo, when, ks[0], where)
    if ks[0] <= lo and ks[0] > ks[1]:
        return "near", "K %.1f bajo %g y subiendo, %s" % (ks[0], lo, where)
    return "wait", "K %.1f sin cruce de %g, %s" % (ks[0], lo, where)


def exit_reason(m, pos, cfg):
    """Why a stock has to be sold, or None. ETFs and bonds never come here."""
    if not m or m.get("close") is None:
        return None
    if pos.get("stop") and m["close"] <= pos["stop"]:
        return "stop: cierre %.2f en o bajo %.2f" % (m["close"], pos["stop"])
    ks, hi = m.get("k") or [], cfg["signal"]["overbought"]
    n = min(int(cfg["signal"]["lookback_weeks"]), len(ks) - 1)
    crossed = any(ks[i] is not None and ks[i + 1] is not None and ks[i] < hi <= ks[i + 1] for i in range(n))
    if crossed and m.get("sma200d") and m["close"] < m["sma200d"]:
        return "K perdió %g con el precio bajo la media de 200 días" % hi
    return None


def quality(ins, m, f, b, cfg, today):
    """([reasons it is out], [warnings]). A small cap with a number missing is out."""
    bad, warn = [], []
    small = "min_revenue_growth_pct" in b
    if f and f.get("period_end") and (today - F._date(f["period_end"])).days > FACTS_MAX_AGE_DAYS:
        f = None
    f = f or {}
    growth, profit = T._f(f.get("revenue_growth_pct")), T._f(f.get("net_income_ttm"))
    if small:
        vol, run = T._f(m.get("avg_volume")), runway_months(f)
        if vol is None or vol < b["min_avg_volume"]:
            bad.append("volumen medio %s, mínimo %s" % ("sin dato" if vol is None else "{:,.0f}".format(vol),
                                                         "{:,.0f}".format(b["min_avg_volume"])))
        if growth is None or growth <= b["min_revenue_growth_pct"]:
            bad.append("crecimiento de ingresos %s, mínimo %g %%"
                       % ("sin dato" if growth is None else "%.0f %%" % growth, b["min_revenue_growth_pct"]))
        if run is None or run < b["min_runway_months"]:
            bad.append("caja %s, mínimo %g meses" % ("sin dato" if run is None else "para %.0f meses" % run,
                                                     b["min_runway_months"]))
    else:
        if profit is not None and profit <= 0:
            bad.append("pierde dinero en los últimos 12 meses")
        if growth is not None and growth < 0:
            bad.append("ingresos cayendo %.0f %%" % growth)
        if profit is None or growth is None:
            warn.append("cuentas sin verificar: revisa beneficio e ingresos antes de comprar")
    if m.get("sma200w"):
        above = 100.0 * (m["close"] / m["sma200w"] - 1)
        if above > cfg["signal"]["max_above_sma200w_pct"]:
            bad.append("%.0f %% sobre su media de 200 semanas: demasiado extendida" % above)
    if not m.get("atr_w"):
        bad.append("sin ATR para poner el stop")
    else:
        pct = 100.0 * cfg["stop_atr"] * m["atr_w"] / m["close"]
        if pct > b["max_stop_pct"]:
            bad.append("el stop quedaría a un %.0f %%, máximo %g %%" % (pct, b["max_stop_pct"]))
    return bad, warn


# ---------------------------------------------------------------- the money

def new_state(cfg):
    return {"currency": cfg["currency"], "positions": {}, "lots": [], "months": {}, "fills": []}


def month_index(month):
    y, m = month.split("-")
    return int(y) * 12 + int(m)


def in_base(value, currency, fx):
    if currency == "EUR":
        return value
    if currency == "USD":
        if not fx:
            raise PortfolioError("no EURUSD rate: run signals again or pass --eurusd")
        return value / fx
    raise PortfolioError("only EUR and USD instruments are supported, not %s" % currency)


def lots_of(state, bucket):
    return sorted((l for l in state["lots"] if l["bucket"] == bucket), key=lambda l: l["month"])


def add_lot(state, bucket, month, amount):
    if amount > EPS:
        state["lots"].append({"bucket": bucket, "month": month, "original": round(amount, 2),
                              "amount": round(amount, 2)})


def free_part(lot, month, cfg):
    """What a lot spends without a signal: down to half of it, or all of it once it has expired."""
    if month_index(month) - month_index(lot["month"]) >= cfg["hold_months"]:
        return lot["amount"]
    return max(0.0, lot["amount"] - lot["original"] / 2.0)


def take(state, bucket, amount, month, cfg):
    """Spend from a bucket's lots, oldest first: the free part of each one, then the waiting halves.
    That order keeps a second plan in the same month from buying again. Returns what is not covered."""
    left = amount
    for part in (lambda l: free_part(l, month, cfg), lambda l: l["amount"]):
        for l in lots_of(state, bucket):
            use = min(left, part(l))
            l["amount"], left = round(l["amount"] - use, 2), left - use
    state["lots"] = [l for l in state["lots"] if l["amount"] > 0.004]
    return round(max(left, 0.0), 2)


def bucket_values(state, cfg, sigs, fx):
    out = dict((b, 0.0) for b in cfg["buckets"])
    for sym, p in state["positions"].items():
        m = sigs.get(sym)
        price = m["close"] if m else p["avg_price"]
        out[p["bucket"]] += in_base(p["shares"] * price, p["currency"], fx)
    for l in state["lots"]:
        out[l["bucket"]] += l["amount"]
    return out


def split_contribution(values, cfg, amount):
    """The biggest gap (in money, after adding the contribution) is filled first."""
    total = sum(values.values()) + amount
    gaps = sorted(((total * b["target_pct"] / 100.0 - values[n], n) for n, b in cfg["buckets"].items()),
                  key=lambda g: -g[0])
    out, left = {}, amount
    for gap, n in gaps:
        give = round(min(max(gap, 0.0), left), 2)
        if give > 0:
            out[n], left = give, round(left - give, 2)
    if left > 0:
        out[gaps[0][1]] = round(out.get(gaps[0][1], 0) + left, 2)
    return out


def due(lots, status, month, cfg):
    """What a bucket spends this month out of its lots."""
    total = sum(l["amount"] for l in lots)
    if status == "buy":
        spend = total
    else:
        spend = sum(free_part(l, month, cfg) for l in lots)
    if spend < 1:
        return 0.0                                # cents left over from rounding the units
    if spend < cfg["min_order"]:
        spend = cfg["min_order"] if total >= cfg["min_order"] else 0.0
    return round(spend, 2)


def book_month(state, cfg, sigs, fx, month, amount):
    """Assign the contribution to buckets, once a month. Asking again with another amount redoes it
    until something from this month has been bought."""
    done = state["months"].get(month)
    if done:
        if abs(done["contribution"] - amount) < 0.005:
            return None
        if done.get("fills"):
            return "este mes ya tiene compras apuntadas: la aportación sigue siendo %.2f" % done["contribution"]
        for b, v in done["split"].items():
            take_month(state, b, month, v)
    split = split_contribution(bucket_values(state, cfg, sigs, fx), cfg, amount)
    for b, v in split.items():
        add_lot(state, b, month, v)
    state["months"][month] = {"contribution": amount, "split": split, "fills": 0}
    return None


def take_month(state, bucket, month, amount):
    for l in state["lots"]:
        if l["bucket"] == bucket and l["month"] == month and amount > 0:
            use = min(l["amount"], amount)
            l["amount"], amount = round(l["amount"] - use, 2), round(amount - use, 2)
    state["lots"] = [l for l in state["lots"] if l["amount"] > 0.004]


# ---------------------------------------------------------------- the plan

def quantity(amount, price, currency, fx, fractional):
    q = amount / in_base(price, currency, fx)
    return math.floor(q * 10000 + EPS) / 10000.0 if fractional else math.floor(q + EPS)


def make_order(ins, side, qty, m, stop, why, plan):
    o = {"symbol": ins["symbol"], "side": side, "qty": T._str_num(qty), "type": "market", "time_in_force": "day"}
    p = {"horizon": "monthly", "currency": ins["currency"], "entry": round(m["close"], 2),
         "name": ins["name"], "isin": ins.get("isin")}
    if stop is not None:
        o["stop_loss_stop_price"] = "%.2f" % stop
        p["stop"] = round(stop, 2)
    p.update(plan)
    o["why"], o["plan"] = why, p
    return o


def pick(ins_list, state, sigs, facts, cfg, bucket, today):
    """Stocks of a bucket that may be bought now, best first, and why the rest are out."""
    b = cfg["buckets"][bucket]
    held = dict((s, p) for s, p in state["positions"].items() if p["bucket"] == bucket)
    sectors = {}
    for p in held.values():
        sectors[p.get("sector")] = sectors.get(p.get("sector"), 0) + 1
    good, out = [], []
    for ins in ins_list:
        m = sigs.get(ins["symbol"])
        st, why = signal(m, cfg)
        if st not in ("buy", "near"):
            continue
        bad, warn = quality(ins, m, facts.get(ins["symbol"]), b, cfg, today)
        if ins["symbol"] in cfg.get("blocked", []):
            bad.append("bloqueada en la config")
        if ins["symbol"] not in held:
            if len(held) >= b["max_positions"]:
                bad.append("ya hay %d posiciones" % len(held))
            if sectors.get(ins["sector"], 0) >= b["max_per_sector"]:
                bad.append("ya hay %d de %s" % (sectors[ins["sector"]], ins["sector"]))
        row = {"ins": ins, "m": m, "status": st, "why": why, "warn": warn, "bad": bad}
        if bad:
            out.append(row)
        else:
            good.append(row)
    # signal before setup, a sector not held yet before a repeat, then the K closest to its cross
    lo = cfg["signal"]["oversold"]
    good.sort(key=lambda r: (r["status"] != "buy", sectors.get(r["ins"]["sector"], 0),
                             abs(r["m"]["k"][0] - lo), r["ins"]["symbol"]))
    return good, out


def build_plan(state, cfg, universe, sigs, facts, fx, today, amount):
    """Books the month in state and returns the plan. Nothing here is saved or sent."""
    month = today.isoformat()[:7]
    by_sym = dict((i["symbol"], i) for i in universe)
    notes, orders = [], []
    missing = [s for s in state["positions"] if s not in sigs]
    if missing:
        notes.append("sin precio actual para %s: valorado al precio de compra" % ", ".join(sorted(missing)))
    note = book_month(state, cfg, sigs, fx, month, amount)
    if note:
        notes.append(note)

    # exits first: the money comes back to the same bucket when the sale is recorded
    selling = set()
    for sym, p in sorted(state["positions"].items()):
        if cfg["buckets"][p["bucket"]]["kind"] != "stock":
            continue
        why = exit_reason(sigs.get(sym), p, cfg)
        if why:
            selling.add(sym)
            orders.append(make_order(by_sym.get(sym) or dict(p, symbol=sym), "sell", p["shares"], sigs[sym], None,
                                     "salida: " + why, {"bucket": p["bucket"], "to_bucket": p["bucket"]}))

    # expired stock money goes to the core ETF
    core = next(n for n in cfg["buckets"] if cfg["buckets"][n]["kind"] == "etf")
    picks = {}
    for name, b in cfg["buckets"].items():
        if b["kind"] != "stock":
            continue
        good, out = pick([i for i in universe if i["bucket"] == name and i["symbol"] not in selling],
                         state, sigs, facts, cfg, name, today)
        picks[name] = (good, out)
        if not good:
            for l in state["lots"]:
                if l["bucket"] == name and month_index(month) - month_index(l["month"]) >= cfg["hold_months"]:
                    l["bucket"] = core
                    notes.append("%.2f %s de %s llevaban %d meses sin candidata: pasan al ETF global"
                                 % (l["amount"], cfg["currency"], ES.get(name, name), cfg["hold_months"]))

    # rebalance: every year, or when a bucket is too far over its target
    values = bucket_values(state, cfg, sigs, fx)
    total = sum(values.values())
    band = cfg["rebalance_band_pts"]
    yearly = today.month == cfg["rebalance_month"] and not state.get("rebalanced_%d" % today.year)
    limit = 1.0 if yearly else band
    over = {}

    def points(names):
        return sum(100.0 * values[x] / total - cfg["buckets"][x]["target_pct"] for x in names) if total else 0.0
    # the core ETF stands in for stocks while no stock qualifies, so it is only too big when all equity is
    equity = [core] + [x for x in cfg["buckets"] if cfg["buckets"][x]["kind"] == "stock"]
    for n in cfg["buckets"]:
        pts = min(points([n]), points(equity)) if n == core else points([n])
        if pts > limit:
            over[n] = total * pts / 100.0
    for n in sorted(over, key=lambda x: -over[x]):
        gaps = dict((x, total * cfg["buckets"][x]["target_pct"] / 100.0 - values[x]) for x in values)
        to = max(gaps, key=lambda x: gaps[x])
        excess = over[n]
        waiting = min(excess, sum(l["amount"] for l in lots_of(state, n)))
        if waiting >= 0.01:                       # cash not spent yet moves for free, before any sale
            take(state, n, waiting, month, cfg)
            add_lot(state, to, month, waiting)
            excess -= waiting
            values[n] -= waiting
            values[to] += waiting
        held = sorted(((in_base(p["shares"] * sigs[s]["close"], p["currency"], fx), s)
                       for s, p in state["positions"].items()
                       if p["bucket"] == n and s in sigs and s not in selling), reverse=True)
        for worth, s in held:
            cut = min(excess, worth)
            if cut < cfg["min_order"]:
                break
            p, m = state["positions"][s], sigs[s]
            q = min(p["shares"], quantity(cut, m["close"], p["currency"], fx, cfg["fractional"]))
            if q <= 0:
                continue
            orders.append(make_order(by_sym.get(s) or dict(p, symbol=s), "sell", q, m, None,
                                     "reequilibrio: %s pesa %.1f %% y su objetivo es %g %%"
                                     % (ES.get(n, n), 100.0 * values[n] / total, cfg["buckets"][n]["target_pct"]),
                                     {"bucket": n, "to_bucket": to, "rebalance": True}))
            selling.add(s)
            excess -= cut

    # buys
    cap_base = max(total, 12.0 * amount)          # year one: caps on a year of contributions
    info = {}
    for n, b in cfg["buckets"].items():
        lots = lots_of(state, n)
        have = sum(l["amount"] for l in lots)
        row = {"value": round(values[n], 2), "pct": round(100.0 * values[n] / total, 1) if total else 0.0,
               "target": b["target_pct"], "cash": round(have, 2), "spend": 0.0, "status": None, "why": ""}
        info[n] = row
        if b["kind"] == "etf":
            ins = next((i for i in universe if i["bucket"] == n and i["symbol"] not in cfg.get("blocked", [])), None)
            m = sigs.get(ins["symbol"]) if ins else None
            row["status"], row["why"] = signal(m, cfg)
            if not m:
                notes.append("sin precio de %s: su dinero espera" % (ins["symbol"] if ins else ES.get(n, n)))
                continue
            row["symbol"] = ins["symbol"]
            todo = [(ins, m, row["status"], row["why"], [], None)]
        else:
            good, out = picks[n]
            row["out"] = [{"symbol": r["ins"]["symbol"], "status": r["status"], "why": "; ".join(r["bad"])}
                          for r in out]
            row["candidates"] = [{"symbol": r["ins"]["symbol"], "status": r["status"], "why": r["why"]} for r in good]
            row["status"] = good[0]["status"] if good else "wait"
            row["why"] = good[0]["why"] if good else "ninguna candidata cumple"
            todo = [(r["ins"], r["m"], r["status"], r["why"], r["warn"], b["max_position_pct"]) for r in good]
        if not todo or any(o["side"] == "sell" and o["plan"]["bucket"] == n and o["plan"].get("rebalance")
                           for o in orders):
            continue
        left = due(lots, row["status"], month, cfg)
        slots = b.get("max_positions", 1) - sum(1 for p in state["positions"].values() if p["bucket"] == n)
        for ins, m, st, why, warn, cap in todo:
            if left < cfg["min_order"] or st != row["status"] or ins["symbol"] in selling:
                break
            held = state["positions"].get(ins["symbol"])
            if cap is not None and not held and slots <= 0:
                continue
            spend = left
            if cap is not None:
                now = in_base(held["shares"] * m["close"], ins["currency"], fx) if held else 0.0
                spend = min(left, cap_base * cap / 100.0 - now)
            if spend < cfg["min_order"]:
                continue
            q = quantity(spend, m["close"], ins["currency"], fx, cfg["fractional"])
            if q <= 0:
                notes.append("%s: %.2f %s no llega para una unidad, espera" % (ins["symbol"], spend, cfg["currency"]))
                continue
            stop = m["close"] - cfg["stop_atr"] * m["atr_w"] if b["kind"] == "stock" else None
            if stop is not None and held and held.get("stop"):
                stop = max(stop, held["stop"])    # adding never lowers a stop
            text = "%s: %s (%s)" % (ES.get(n, n), STATUS_ES[st], why)
            if warn:
                text += ". OJO: " + "; ".join(warn)
            cost = round(in_base(q * m["close"], ins["currency"], fx), 2)
            orders.append(make_order(ins, "buy", q, m, stop, text,
                                     {"bucket": n, "sector": ins["sector"], "cost_base": cost, "signal": st}))
            row["spend"] = round(row["spend"] + cost, 2)
            left -= spend
            slots -= 0 if held else 1
    dates = [m["date"] for m in sigs.values()]
    weeks = [m["week_end"] for m in sigs.values()]
    return {"created_by": "trader-portfolio/portfolio.py", "date": today.isoformat(), "month": month,
            "currency": cfg["currency"], "contribution": state["months"][month]["contribution"],
            "split": state["months"][month]["split"], "total": round(total, 2), "cap_base": round(cap_base, 2),
            "eurusd": fx, "data_date": max(dates) if dates else None, "week_end": max(weeks) if weeks else None,
            "yearly_rebalance": yearly, "paper": bool(cfg.get("paper", True)), "buckets": info, "orders": orders,
            "notes": notes}


# ---------------------------------------------------------------- the checks

def check(plan, state, cfg, universe, sigs, today):
    """PASS or BLOCK per order, in the shape trader-risk writes and manual.py reads.
    trader-risk itself holds day-trading limits (entry window, trades a day, flat by the close)."""
    known = dict((i["symbol"], i) for i in universe)
    funds = dict((n, sum(l["amount"] for l in lots_of(state, n))) for n in cfg["buckets"])
    fx, results = plan["eurusd"], []
    for i, o in enumerate(plan["orders"], 1):
        p, sym, why = o["plan"], o["symbol"], []
        b, m, q = cfg["buckets"][p["bucket"]], sigs.get(sym) or {}, float(o["qty"])
        held = state["positions"].get(sym)
        age = (today - F._date(m["date"])).days if m.get("date") else None
        if age is None or age > cfg["max_signal_age_days"]:
            why.append("precio de hace %s días: repite signals" % age)
        if m.get("week_end") and m["week_end"] >= today.isoformat():
            why.append("la vela semanal no está cerrada")
        if o["side"] == "sell":
            if not held or q > held["shares"] + EPS:
                why.append("vendes más de lo que tienes")
        else:
            price = m.get("close") or p["entry"]          # entry is rounded to the cent
            cost = in_base(q * price, p["currency"], fx)
            funds[p["bucket"]] -= cost
            if sym not in known:
                why.append("no está en el universo")
            if sym in cfg.get("blocked", []):
                why.append("bloqueada en la config")
            if funds[p["bucket"]] < -0.05:
                why.append("no queda dinero asignado a %s" % ES.get(p["bucket"], p["bucket"]))
            if b["kind"] == "stock":
                now = in_base(held["shares"] * price, p["currency"], fx) if held else 0.0
                if now + cost > plan["cap_base"] * b["max_position_pct"] / 100.0 + 0.05:
                    why.append("supera el %g %% por valor" % b["max_position_pct"])
                if not p.get("stop") or not 0 < p["stop"] < p["entry"]:
                    why.append("sin stop válido por debajo del precio")
        results.append({"index": i, "symbol": sym, "side": o["side"], "kind": "entry" if o["side"] == "buy" else "exit",
                        "fingerprint": T.fingerprint(o), "verdict": "BLOCK" if why else "PASS", "reasons": why})
    return {"created_by": "trader-portfolio/portfolio.py", "results": results,
            "pass": sum(r["verdict"] == "PASS" for r in results),
            "block": sum(r["verdict"] == "BLOCK" for r in results)}


# ---------------------------------------------------------------- fills

def apply_fill(state, cfg, universe, orders, symbol, side, qty, price, fx, today, stop=None):
    """What the user really bought or sold. The order in orders.json says which bucket and stop."""
    sym = symbol.upper()
    if qty <= 0 or price <= 0:
        raise PortfolioError("a fill needs a positive qty and price")
    ins = next((i for i in universe if i["symbol"] == sym), None)
    o = next((x for x in orders if x["symbol"] == sym and x["side"] == side), None)
    pos, month = state["positions"].get(sym), today.isoformat()[:7]
    if side == "buy":
        if not ins:
            raise PortfolioError("%s is not in universe.json" % sym)
        cost = round(in_base(qty * price, ins["currency"], fx), 2)
        short = take(state, ins["bucket"], cost, month, cfg)
        if pos is None:
            pos = state["positions"][sym] = {"bucket": ins["bucket"], "name": ins["name"], "currency": ins["currency"],
                                             "sector": ins["sector"], "shares": 0.0, "avg_price": 0.0, "cost_base": 0.0}
        shares = round(pos["shares"] + qty, 6)
        pos["avg_price"] = round((pos["shares"] * pos["avg_price"] + qty * price) / shares, 4)
        pos["shares"], pos["cost_base"] = shares, round(pos["cost_base"] + cost, 2)
        new = stop if stop is not None else T._f(((o or {}).get("plan") or {}).get("stop"))
        if new is not None:
            pos["stop"] = max(new, pos.get("stop") or 0)
        note = "Faltaban %.2f %s en el cubo: compraste más de lo asignado." % (short, cfg["currency"]) if short > 1 else ""
    else:
        if pos is None or qty > pos["shares"] + EPS:
            raise PortfolioError("cannot sell %g %s: the portfolio holds %g" % (qty, sym, pos["shares"] if pos else 0))
        cost = round(in_base(qty * price, pos["currency"], fx), 2)
        plan = (o or {}).get("plan") or {}
        add_lot(state, plan.get("to_bucket") or pos["bucket"], month, cost)
        part = round(pos["cost_base"] * qty / pos["shares"], 2)
        note = "Resultado: %+.2f %s (los impuestos, aparte)." % (cost - part, cfg["currency"])
        pos["shares"], pos["cost_base"] = round(pos["shares"] - qty, 6), round(pos["cost_base"] - part, 2)
        if pos["shares"] <= EPS:
            del state["positions"][sym]
        if plan.get("rebalance"):
            state["rebalanced_%d" % today.year] = True
    state["fills"].append({"date": today.isoformat(), "symbol": sym, "side": side, "qty": qty, "price": price,
                           "eurusd": fx, "amount_base": cost})
    if month in state["months"]:
        state["months"][month]["fills"] += 1
    return cost, note


# ---------------------------------------------------------------- output

def render(plan, risk):
    c = plan["currency"]
    out = ["# Cartera mensual, %s%s" % (plan["month"], " (PAPER)" if plan["paper"] else ""), "",
           "Aportación %.2f %s. Cartera con la aportación: %.2f %s. Datos del %s, vela semanal cerrada el %s."
           % (plan["contribution"], c, plan["total"], c, plan["data_date"], plan["week_end"]), "",
           "| cubo | objetivo | peso | en espera antes | se compra ahora | señal |", "| --- | --- | --- | --- | --- | --- |"]
    for n, r in plan["buckets"].items():
        out.append("| %s | %g %% | %.1f %% | %.2f | %.2f | %s: %s |"
                   % (ES.get(n, n), r["target"], r["pct"], r["cash"], r["spend"], STATUS_ES[r["status"] or "none"], r["why"]))
    out += ["", "## Órdenes", ""]
    if not plan["orders"]:
        out.append("Ninguna: el dinero espera.")
    for o, r in zip(plan["orders"], risk["results"]):
        p = o["plan"]
        out.append("- **%s %s %s** a %.2f %s%s%s [%s]. %s" % (
            "COMPRA" if o["side"] == "buy" else "VENTA", o["qty"], o["symbol"], p["entry"], p["currency"],
            " = %.2f %s" % (p["cost_base"], c) if p.get("cost_base") else "",
            ", stop %.2f" % p["stop"] if p.get("stop") else "",
            r["verdict"] + (": " + "; ".join(r["reasons"]) if r["reasons"] else ""), o["why"]))
    for n, r in plan["buckets"].items():
        if r.get("candidates") or r.get("out"):
            out += ["", "## %s: señal o cerca" % ES.get(n, n), ""]
            out += ["- %s: %s, %s" % (x["symbol"], STATUS_ES[x["status"]], x["why"]) for x in r.get("candidates", [])]
            out += ["- %s: descartada (%s)" % (x["symbol"], x["why"]) for x in r.get("out", [])]
    if plan["notes"]:
        out += ["", "## Notas", ""] + ["- " + x for x in plan["notes"]]
    out += ["", "Educación y herramientas, no asesoramiento financiero. Nada se ha enviado a ningún bróker."]
    return "\n".join(out) + "\n"


def render_status(state, cfg, sigs, fx):
    values = bucket_values(state, cfg, sigs, fx)
    total, c = sum(values.values()), cfg["currency"]
    out = ["Cartera: %.2f %s" % (total, c)]
    for n, b in cfg["buckets"].items():
        out.append("  %-11s %9.2f  %5.1f %% (objetivo %g %%), en espera %.2f"
                   % (ES.get(n, n), values[n], 100.0 * values[n] / total if total else 0, b["target_pct"],
                      sum(l["amount"] for l in lots_of(state, n))))
    for s, p in sorted(state["positions"].items()):
        m = sigs.get(s) or {}
        out.append("  %s: %g a %.2f %s de media, último %s%s" % (
            s, p["shares"], p["avg_price"], p["currency"], m.get("close", "sin dato"),
            ", stop %.2f" % p["stop"] if p.get("stop") else ""))
    return "\n".join(out)


# ---------------------------------------------------------------- commands

def check_config(cfg):
    if cfg.get("currency") != "EUR":
        raise PortfolioError("the base currency has to be EUR")
    pct = sum(b["target_pct"] for b in cfg["buckets"].values())
    if abs(pct - 100) > 0.01:
        raise PortfolioError("bucket targets add up to %g, not 100" % pct)
    return cfg


def main(argv=None):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dir", default="trader/monthly", help="where the portfolio files live")
    common.add_argument("--now", help="pretend it is this New York time, e.g. \"2026-12-27 12:00\"")
    ap = argparse.ArgumentParser(description="Monthly portfolio: ETFs, bonds, stocks. Never places orders.")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("init", parents=[common], help="copy the example config and universe")
    s = sub.add_parser("signals", parents=[common], help="weekly Stoch RSI, averages and ATR per instrument")
    s.add_argument("--tv", metavar="FILE", help="read TradingView columns from this JSON instead of Yahoo")
    s.add_argument("--offline", metavar="DIR", help="read yahoo-SYMBOL.json files from here")
    s = sub.add_parser("fundamentals", parents=[common], help="growth, profit and cash from the SEC")
    s.add_argument("--user-agent")
    s.add_argument("--offline", metavar="DIR")
    s = sub.add_parser("plan", parents=[common], help="this month's orders")
    s.add_argument("--contribution", type=float)
    s.add_argument("--write", action="store_true", help="book the contribution and write the files")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("fill", parents=[common], help="record what you bought or sold")
    s.add_argument("--symbol", required=True)
    s.add_argument("--side", required=True, choices=["buy", "sell"])
    s.add_argument("--qty", required=True, type=float)
    s.add_argument("--price", required=True, type=float, help="in the instrument's own currency")
    s.add_argument("--eurusd", type=float, help="the rate your broker used (default: the one in signals.json)")
    s.add_argument("--stop", type=float, help="the stop you placed, if not the planned one")
    sub.add_parser("status", parents=[common], help="holdings and waiting cash")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 2

    def path(name):
        return os.path.join(a.dir, name)
    try:
        if a.cmd == "init":
            os.makedirs(a.dir, exist_ok=True)
            for src, dst in (("config.example.json", "config.json"), ("universe.example.json", "universe.json")):
                if os.path.exists(path(dst)):
                    print("%s ya existe, no lo toco" % path(dst))
                else:
                    shutil.copyfile(os.path.join(HERE, src), path(dst))
                    print("creado %s" % path(dst))
            return 0
        now = T.parse_now(a.now)
        today = T.to_eastern(now).date()
        cfg = check_config(T.read_json(path("config.json"), "config (run portfolio.py init)"))
        universe = T.read_json(path("universe.json"), "universe (run portfolio.py init)")["instruments"]
        if a.cmd == "signals":
            if a.tv:
                sigs, fx, errors = from_tv(T.read_json(a.tv, "TradingView file"), universe, today)
                source = "TradingView"
            else:
                sigs, errors, fx, source = {}, [], None, "Yahoo"
                for i, ins in enumerate(universe + [{"symbol": "EURUSD", "yahoo": "EURUSD=X"}]):
                    if i and not a.offline:
                        time.sleep(PAUSE)
                    try:
                        bars = yahoo_daily(ins["yahoo"], a.offline)
                        if ins["symbol"] == "EURUSD":
                            fx = round(bars[-1]["c"], 5) if bars else None
                        else:
                            sigs[ins["symbol"]] = measure(bars, today)
                    except PortfolioError as e:
                        errors.append("%s: %s" % (ins["symbol"], e))
            if not sigs:
                raise PortfolioError("no data at all. " + "; ".join(errors[:3]))
            T.write_json(path("signals.json"), {"created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "source": source,
                                                "eurusd": fx, "symbols": sigs, "errors": errors})
            for ins in universe:
                if ins["symbol"] in sigs:
                    st, why = signal(sigs[ins["symbol"]], cfg)
                    print("%-6s %-10s %s" % (ins["symbol"], STATUS_ES[st], why))
            for e in errors + ([] if fx else ["EURUSD: sin cambio, no se podrán comprar valores en USD"]):
                print("AVISO " + e, file=sys.stderr)
            return 1 if errors or not fx else 0
        if a.cmd == "fundamentals":
            ua = F.user_agent(a.user_agent)
            if not ua and not a.offline:
                raise PortfolioError(F.UA_HELP)
            fetch = F.Fetcher(ua, offline=a.offline)
            ciks = F.ticker_ciks(fetch)
            doc = T.read_json(path("fundamentals.json"), "fundamentals", required=False) or {"companies": {}}
            failed = 0
            for ins in universe:
                if cfg["buckets"][ins["bucket"]]["kind"] != "stock" or ins["currency"] != "USD":
                    continue      # a European listing can share its ticker with another US company
                cik = ciks.get(ins["symbol"], (None,))[0]
                try:
                    if not cik:
                        raise F.FactsError("no SEC CIK")
                    r = sec_numbers(fetch.json(F.FACTS_URL % cik, "companyfacts-CIK%s.json" % cik))
                    doc["companies"][ins["symbol"]] = r
                    print("%-6s %s ingresos %s %%, beneficio 12m %s, caja %s, flujo libre al mes %s" % (
                        ins["symbol"], r["period_end"], r["revenue_growth_pct"], r["net_income_ttm"], r.get("cash"),
                        r.get("free_cash_flow_month")))
                except F.FactsError as e:
                    failed += 1
                    print("AVISO %s: %s" % (ins["symbol"], e), file=sys.stderr)
            T.write_json(path("fundamentals.json"), doc)
            return 1 if failed else 0

        state = T.read_json(path("portfolio.json"), "portfolio", required=False) or new_state(cfg)
        sdoc = T.read_json(path("signals.json"), "signals (run portfolio.py signals)", required=a.cmd == "plan") or {}
        sigs, fx = sdoc.get("symbols", {}), T._f(sdoc.get("eurusd"))
        if a.cmd == "status":
            print(render_status(state, cfg, sigs, fx))
            return 0
        if a.cmd == "fill":
            orders = (T.read_json(path("orders.json"), "orders", required=False) or {}).get("orders", [])
            if a.eurusd is not None and a.eurusd <= 0:
                raise PortfolioError("--eurusd wants a positive rate like 1.08")
            cost, note = apply_fill(state, cfg, universe, orders, a.symbol, a.side, a.qty, a.price,
                                    a.eurusd or fx, today, a.stop)
            T.write_json(path("portfolio.json"), state)
            print("Apuntado: %s %g %s a %.2f = %.2f EUR. %s" % ("compra" if a.side == "buy" else "venta", a.qty,
                                                              a.symbol.upper(), a.price, cost, note))
            return 0
        amount = a.contribution if a.contribution is not None else T._f(cfg.get("monthly_contribution"))
        if amount is None or amount < 0:
            raise PortfolioError("monthly_contribution has to be zero or more")
        facts = (T.read_json(path("fundamentals.json"), "fundamentals", required=False) or {}).get("companies", {})
        plan = build_plan(state, cfg, universe, sigs, facts, fx, today, amount)
        risk = check(plan, state, cfg, universe, sigs, today)
        risk["date"], risk["checked_at"] = today.isoformat(), T.ny_iso(now)
        text = render(plan, risk)
        if a.write:
            T.write_json(path("portfolio.json"), state)
            T.write_json(path("plan.json"), plan)
            T.write_json(path("orders.json"), {"created_by": plan["created_by"], "date": plan["date"],
                                               "paper": plan["paper"], "orders": plan["orders"]})
            T.write_json(path("risk.json"), risk)
            with open(path("plan.md"), "w", encoding="utf-8") as fh:
                fh.write(text)
        print(json.dumps({"plan": plan, "risk": risk}, indent=2, ensure_ascii=False) if a.json else text)
        return 2 if risk["block"] else 0
    except (PortfolioError, T.TicketError, F.FactsError) as e:
        print("portfolio.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
