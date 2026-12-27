import copy
import datetime
import io
import json
import os
import random
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT, FIX

P = load("trader-portfolio", "portfolio")
manual = load("trader-broker", "manual")
TV = os.path.join(FIX, "trader-portfolio", "tv-2026-12-24.json")
SUNDAY = datetime.date(2026, 12, 27)
NOW = "2026-12-27 12:00"


def cfg(**over):
    with open(os.path.join(ROOT, "trader-portfolio", "config.example.json")) as fh:
        c = json.load(fh)
    c.update(over)
    return c


def universe():
    with open(os.path.join(ROOT, "trader-portfolio", "universe.example.json")) as fh:
        return json.load(fh)["instruments"]


def m(close=100.0, k=(50, 50, 50, 50, 50), sma200d=90.0, sma200w=80.0, atr=5.0, vol=5e6, date="2026-12-24"):
    return {"close": close, "k": list(k), "d": 50, "sma200d": sma200d, "sma200w": sma200w, "atr_w": atr,
            "avg_volume": vol, "date": date, "week_end": "2026-12-25"}


BUY = (30, 15, 10, 9, 8)        # crossed 20 this week
NEAR = (15, 10, 9, 8, 7)        # under 20 and rising
GOOD = {"revenue_growth_pct": 50, "net_income_ttm": 1e6, "cash": 100, "free_cash_flow_month": -5,
        "period_end": "2026-09-30"}


def sigs(**over):
    out = {"VWCE": m(), "EUNA": m(close=5.0, sma200d=4.9, sma200w=4.8, atr=0.02)}
    out.update(over)
    return out


def plan(state=None, s=None, facts=None, today=SUNDAY, amount=500.0, c=None, fx=1.25):
    c = c or cfg()
    state = P.new_state(c) if state is None else state
    pl = P.build_plan(state, c, universe(), s or sigs(), facts or {}, fx, today, amount)
    return pl, P.check(pl, state, c, universe(), s or sigs(), today), state


def buys(pl):
    return dict((o["symbol"], o["plan"]["cost_base"]) for o in pl["orders"] if o["side"] == "buy")


def run(argv, mod=P):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = mod.main(argv)
    return code, out.getvalue(), err.getvalue()


class Indicators(unittest.TestCase):
    def test_rsi_is_wilders(self):
        # 14 moves: 7 up of 1, 7 down of 1 -> RSI 50. Then one move of +2: avg gain (0.5*13+2)/14, loss 0.5*13/14
        closes = [100.0]
        for i in range(14):
            closes.append(closes[-1] + (1 if i % 2 == 0 else -1))
        closes.append(closes[-1] + 2)
        r = P.rsi(closes)
        self.assertIsNone(r[13])
        self.assertAlmostEqual(r[14], 50.0)
        self.assertAlmostEqual(r[15], 100 - 100 / (1 + 8.5 / 6.5))

    def test_stoch_rsi_against_the_definition(self):
        rng, closes = random.Random(3), [100.0]
        for _ in range(120):
            closes.append(closes[-1] * (1 + rng.uniform(-0.04, 0.04)))
        r, (k, d) = P.rsi(closes), P.stoch_rsi(closes)

        def raw(i):
            w = r[i - 13:i + 1]
            return 100 * (r[i] - min(w)) / (max(w) - min(w))
        self.assertAlmostEqual(k[-1], sum(raw(i) for i in (118, 119, 120)) / 3)
        self.assertAlmostEqual(d[-1], sum(k[-3:]) / 3)

    def test_the_open_week_and_todays_bar_are_left_out(self):
        day, daily = datetime.date(2024, 1, 1), []
        while day <= datetime.date(2026, 12, 23):
            if day.weekday() < 5:
                daily.append({"date": day, "o": 1.0, "h": 2.0, "l": 0.5, "c": 1.0 + len(daily) / 1000.0, "v": 10})
            day += datetime.timedelta(days=1)
        got = P.measure(daily, datetime.date(2026, 12, 23))      # a Wednesday
        self.assertEqual((got["date"], got["week_end"]), ("2026-12-22", "2026-12-18"))
        self.assertEqual(P.measure(daily, SUNDAY)["week_end"], "2026-12-25")

    def test_yahoo_bars_with_holes(self):
        doc = {"chart": {"result": [{"meta": {"gmtoffset": 3600}, "timestamp": [1766995200, 1767081600],
               "indicators": {"quote": [{"open": [1, None], "high": [2, None], "low": [0.5, None],
                                         "close": [1.5, None], "volume": [9, None]}]}}]}}
        self.assertEqual(len(P.parse_yahoo(json.dumps(doc), "X")), 1)
        with self.assertRaises(P.PortfolioError):
            P.parse_yahoo('{"chart": {"result": null}}', "X")


class Signal(unittest.TestCase):
    def st(self, **kw):
        return P.signal(m(**kw), cfg())[0]

    def test_cross_setup_and_trend(self):
        self.assertEqual(self.st(k=BUY), "buy")
        self.assertEqual(self.st(k=(45, 30, 15, 10, 9)), "buy")        # crossed last week, still valid
        self.assertEqual(self.st(k=(60, 50, 40, 30, 25, 10)), "wait")  # crossed five weeks ago
        self.assertEqual(self.st(k=(85, 30, 15, 10, 9)), "wait")       # already overbought
        self.assertEqual(self.st(k=NEAR), "near")
        self.assertEqual(self.st(k=(10, 15, 9, 8, 7)), "wait")         # still falling
        self.assertEqual(self.st(k=BUY, sma200d=101), "wait")          # under the 200-day average
        self.assertEqual(P.signal(None, cfg())[0], "none")

    def test_exits(self):
        pos = {"stop": 90.0}
        self.assertIsNone(P.exit_reason(m(), pos, cfg()))
        self.assertIn("stop", P.exit_reason(m(close=90.0), pos, cfg()))
        down = (70, 85, 90, 90, 90)
        self.assertIsNone(P.exit_reason(m(k=down), pos, cfg()))        # trend intact: hold
        self.assertIn("K perdió 80", P.exit_reason(m(k=down, sma200d=101), pos, cfg()))


class Money(unittest.TestCase):
    def test_first_month_is_split_by_target_and_half_waits(self):
        pl, risk, st = plan()
        self.assertEqual(pl["split"], {"core": 300, "bonds": 100, "stocks": 75, "small": 25})
        got = buys(pl)
        self.assertAlmostEqual(got["VWCE"], 150, delta=0.02)
        self.assertAlmostEqual(got["EUNA"], 50, delta=0.02)
        self.assertEqual(set(got), {"VWCE", "EUNA"})
        self.assertEqual(risk["block"], 0)

    def test_a_signal_spends_it_all(self):
        self.assertAlmostEqual(buys(plan(s=sigs(VWCE=m(k=BUY)))[0])["VWCE"], 300, delta=0.02)

    def test_the_most_underweight_bucket_goes_first(self):
        # 1200 in the portfolio after paying in 200: the ETF is 120 short, bonds 40, stocks 30, small 10
        v = {"core": 600.0, "bonds": 200.0, "stocks": 150.0, "small": 50.0}
        self.assertEqual(P.split_contribution(v, cfg(), 200), {"core": 120, "bonds": 40, "stocks": 30, "small": 10})
        self.assertEqual(P.split_contribution(dict(v, bonds=0.0), cfg(), 100), {"bonds": 100})

    def test_planning_twice_does_not_pay_in_twice(self):
        c = cfg()
        _, _, st = plan(c=c)
        plan(state=st, c=c)
        self.assertAlmostEqual(sum(l["amount"] for l in st["lots"]), 500)
        plan(state=st, c=c, amount=300.0)              # changed their mind before buying
        self.assertAlmostEqual(sum(l["amount"] for l in st["lots"]), 300)

    def test_after_the_fill_the_other_half_waits_and_then_expires(self):
        c = cfg()
        pl, _, st = plan(c=c)
        q = next(o for o in pl["orders"] if o["symbol"] == "VWCE")["qty"]
        P.apply_fill(st, c, universe(), pl["orders"], "VWCE", "buy", float(q), 100.0, 1.25, SUNDAY)
        self.assertNotIn("VWCE", buys(plan(state=st, c=c)[0]))         # same month: nothing more to do
        self.assertAlmostEqual(sum(l["amount"] for l in P.lots_of(st, "core")), 150, delta=0.02)
        jan, feb = datetime.date(2027, 1, 24), datetime.date(2027, 2, 28)
        self.assertNotIn("VWCE", buys(plan(state=copy.deepcopy(st), c=c, amount=0.0, today=jan)[0]))
        got = buys(plan(state=copy.deepcopy(st), c=c, amount=0.0, today=feb)[0])
        self.assertGreaterEqual(got["VWCE"], 149.9)                    # two months later it is spent anyway

    def test_with_an_older_half_waiting_a_second_plan_still_buys_nothing(self):
        c = cfg()
        st, jan = P.new_state(c), datetime.date(2027, 1, 24)
        s = sigs(VWCE=m(close=170.36, date="2027-01-22"), EUNA=m(close=4.8929, sma200d=4.8, date="2027-01-22"))
        for day in (SUNDAY, jan):
            pl, _, _ = plan(state=st, c=c, s=s, today=day)
            self.assertIn("VWCE", buys(pl))
            for o in pl["orders"]:
                P.apply_fill(st, c, universe(), pl["orders"], o["symbol"], "buy", float(o["qty"]),
                             s[o["symbol"]]["close"], 1.25, day)
            self.assertEqual(plan(state=st, c=c, s=s, today=day)[0]["orders"], [])

    def test_stock_money_that_expires_goes_to_the_etf(self):
        c = cfg()
        _, _, st = plan(c=c)
        pl, _, _ = plan(state=st, c=c, amount=0.0, today=datetime.date(2027, 2, 28))
        self.assertEqual(P.lots_of(st, "stocks"), [])
        self.assertAlmostEqual(buys(pl)["VWCE"], 400, delta=0.05)      # 300 + 75 + 25
        self.assertTrue(any("pasan al ETF global" in n for n in pl["notes"]))


class Stocks(unittest.TestCase):
    def test_signal_buys_with_a_two_atr_stop_and_the_exchange_rate(self):
        pl, risk, _ = plan(s=sigs(MSFT=m(k=BUY)), facts={"MSFT": GOOD})
        o = next(o for o in pl["orders"] if o["symbol"] == "MSFT")
        self.assertEqual((o["qty"], o["stop_loss_stop_price"]), ("0.9375", "90.00"))   # 75 EUR = 93.75 USD
        self.assertEqual(risk["block"], 0)

    def test_setup_buys_half_and_a_signal_goes_before_a_setup(self):
        pl, _, _ = plan(s=sigs(MSFT=m(k=NEAR)), facts={"MSFT": GOOD})
        self.assertAlmostEqual(buys(pl)["MSFT"], 37.5, delta=0.02)
        pl, _, _ = plan(s=sigs(MSFT=m(k=NEAR), KO=m(k=BUY)), facts={"MSFT": GOOD, "KO": GOOD})
        self.assertIn("KO", buys(pl))
        self.assertNotIn("MSFT", buys(pl))

    def test_five_percent_cap(self):
        pl, risk, _ = plan(s=sigs(MSFT=m(k=BUY)), facts={"MSFT": GOOD}, amount=20000.0)
        self.assertLessEqual(buys(pl)["MSFT"], 0.05 * pl["cap_base"])
        c = cfg()
        st = P.new_state(c)
        st["positions"]["MSFT"] = {"bucket": "stocks", "currency": "USD", "sector": "tech", "shares": 375.0,
                                   "avg_price": 100.0, "cost_base": 30000.0, "stop": 95.0, "name": "Microsoft"}
        pl, _, _ = plan(state=st, c=c, s=sigs(MSFT=m(k=BUY)), facts={"MSFT": GOOD})
        self.assertNotIn("MSFT", buys(pl))

    def test_bad_accounts_extended_price_and_wide_stop_are_out(self):
        c = cfg()
        b, ins = c["buckets"]["stocks"], {"symbol": "MSFT"}

        def bad(meas, f):
            return P.quality(ins, meas, f, b, c, SUNDAY)[0]
        self.assertEqual(bad(m(), GOOD), [])
        self.assertEqual(len(bad(m(), dict(GOOD, net_income_ttm=-1, revenue_growth_pct=-3))), 2)
        self.assertIn("extendida", bad(m(sma200w=45.0), GOOD)[0])
        self.assertIn("stop", bad(m(atr=11.0), GOOD)[0])
        self.assertIn("ATR", bad(m(atr=None), GOOD)[0])
        self.assertEqual(P.quality(ins, m(), None, b, c, SUNDAY)[1][0][:19], "cuentas sin verific")

    def test_small_caps_need_every_number(self):
        c = cfg()
        b, ins = c["buckets"]["small"], {"symbol": "INOD"}

        def bad(f, **kw):
            return P.quality(ins, m(**kw), f, b, c, SUNDAY)[0]
        self.assertEqual(bad(GOOD), [])                                 # 100 of cash, burns 5: 20 months
        self.assertEqual(len(bad(None)), 2)
        self.assertEqual(len(bad(GOOD, vol=900000)), 1)
        self.assertEqual(len(bad(dict(GOOD, revenue_growth_pct=25))), 1)
        self.assertEqual(len(bad(dict(GOOD, free_cash_flow_month=-9))), 1)
        self.assertEqual(len(bad(dict(GOOD, period_end="2026-03-31"))), 2)   # stale accounts count as missing
        self.assertEqual(P.runway_months({"cash": 1, "free_cash_flow_month": 0}), float("inf"))

    def test_cash_and_burn_from_sec_facts(self):
        def dur(start, end, val):
            return {"start": start, "end": end, "val": val, "form": "10-Q", "filed": end, "accn": end}

        def node(rows):
            return {"units": {"USD": rows}}
        cf = {"facts": {"us-gaap": {
            "Revenues": node([dur("2025-07-01", "2025-09-30", 100), dur("2026-07-01", "2026-09-30", 150)]),
            "CashAndCashEquivalentsAtCarryingValue": node([{"end": "2026-06-30", "val": 9}, {"end": "2026-09-30", "val": 70}]),
            "ShortTermInvestments": node([{"end": "2026-09-30", "val": 30}]),
            "NetCashProvidedByUsedInOperatingActivities": node([
                dur("2026-07-01", "2026-09-30", 5), dur("2026-01-01", "2026-09-30", -800)]),
            "PaymentsToAcquirePropertyPlantAndEquipment": node([dur("2026-01-01", "2026-09-30", 100)])}}}
        r = P.sec_numbers(cf)
        self.assertEqual((r["revenue_growth_pct"], r["cash"], r["period_end"]), (50.0, 100, "2026-09-30"))
        self.assertAlmostEqual(r["free_cash_flow_month"], -900 / (272 / 30.44), delta=1)


class SellAndRebalance(unittest.TestCase):
    def held(self, sym, bucket, shares, **kw):
        p = {"bucket": bucket, "currency": "EUR", "sector": "x", "shares": shares, "avg_price": 100.0,
             "cost_base": shares * 100.0, "name": sym}
        p.update(kw)
        return p

    def test_stop_sells_all_and_the_money_returns_to_its_bucket(self):
        c = cfg()
        st = P.new_state(c)
        st["positions"] = {"SAP": self.held("SAP", "stocks", 2.0, stop=105.0), "VWCE": self.held("VWCE", "core", 8.0)}
        pl, risk, _ = plan(state=st, c=c, s=sigs(SAP=m()), amount=0.0)
        o = pl["orders"][0]
        self.assertEqual((o["side"], o["symbol"], o["qty"]), ("sell", "SAP", "2"))
        self.assertNotIn("stop_loss_stop_price", o)
        P.apply_fill(st, c, universe(), pl["orders"], "SAP", "sell", 2.0, 100.0, 1.25, SUNDAY)
        self.assertNotIn("SAP", st["positions"])
        self.assertAlmostEqual(sum(l["amount"] for l in P.lots_of(st, "stocks")), 200)

    def test_band_of_five_points(self):
        def orders(core, today=SUNDAY):
            c = cfg()
            st = P.new_state(c)
            st["positions"] = {"VWCE": self.held("VWCE", "core", core),
                               "EUNA": dict(self.held("EUNA", "bonds", (100 - core) * 20.0), avg_price=5.0)}
            st["positions"]["EUNA"]["shares"] = (80 - core) * 20.0
            st["positions"]["SAP"] = self.held("SAP", "stocks", 15.0, stop=50.0)
            st["positions"]["SIE"] = self.held("SIE", "small", 5.0, stop=50.0)
            pl, risk, _ = plan(state=st, c=c, s=sigs(SAP=m(), SIE=m()), amount=0.0, today=today)
            return [(o["side"], o["symbol"], float(o["qty"])) for o in pl["orders"]]
        self.assertEqual(orders(64), [])
        self.assertEqual(orders(66), [("sell", "VWCE", 6.0)])
        self.assertEqual(orders(64, datetime.date(2027, 1, 24)), [("sell", "VWCE", 4.0)])   # once a year, to target

    def test_waiting_cash_moves_before_anything_is_sold(self):
        c = cfg()
        st = P.new_state(c)
        st["positions"] = {"VWCE": self.held("VWCE", "core", 60.0)}
        st["lots"] = [{"bucket": "core", "month": "2026-12", "original": 1000.0, "amount": 1000.0},
                      {"bucket": "bonds", "month": "2026-12", "original": 1000.0, "amount": 1000.0},
                      {"bucket": "stocks", "month": "2026-12", "original": 1500.0, "amount": 1500.0},
                      {"bucket": "small", "month": "2026-12", "original": 500.0, "amount": 500.0}]
        pl, _, _ = plan(state=st, c=c, amount=0.0)
        self.assertEqual([o for o in pl["orders"] if o["side"] == "sell"], [])
        self.assertAlmostEqual(sum(l["amount"] for l in P.lots_of(st, "bonds")), 2000)
        self.assertAlmostEqual(sum(l["amount"] for l in st["lots"]), 4000)

    def test_check_blocks_old_prices_and_open_candles(self):
        s = sigs(VWCE=m(date="2026-12-10"))
        self.assertEqual(plan(s=s)[1]["results"][0]["verdict"], "BLOCK")
        s = sigs(VWCE=dict(m(), week_end="2027-01-01"))
        self.assertIn("no está cerrada", plan(s=s)[1]["results"][0]["reasons"][0])

    def test_a_cheap_etf_is_not_blocked_by_cent_rounding(self):
        s = sigs(EUNA=m(close=5.0051, k=BUY, sma200d=4.9))       # shown as 5.01, 4,000 EUR of it
        self.assertEqual(plan(s=s, amount=20000.0)[1]["block"], 0)

    def test_bad_fills_are_refused(self):
        c, st = cfg(), P.new_state(cfg())
        for args in (("NOPE", "buy", 1.0, 1.0), ("VWCE", "sell", 1.0, 1.0), ("VWCE", "buy", 0.0, 1.0)):
            with self.assertRaises(P.PortfolioError):
                P.apply_fill(st, c, universe(), [], args[0], args[1], args[2], args[3], 1.25, SUNDAY)


class EndToEnd(unittest.TestCase):
    """TradingView's real closed week of 21-24 December 2026."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.base = ["--dir", self.tmp, "--now", NOW]
        self.assertEqual(run(["init"] + self.base)[0], 0)

    def f(self, name):
        return os.path.join(self.tmp, name)

    def test_december_plan_ticket_and_fill(self):
        run(["signals", "--tv", TV] + self.base)
        code, out, _ = run(["plan", "--write"] + self.base)
        self.assertEqual(code, 0)
        with open(self.f("orders.json")) as fh:
            orders = json.load(fh)["orders"]
        self.assertEqual([(o["symbol"], o["qty"]) for o in orders], [("VWCE", "0.8804"), ("EUNA", "10.2188")])
        self.assertIn("MSFT: descartada (sin ATR para poner el stop)", out)
        code, out, _ = run(["--orders", self.f("orders.json"), "--risk", self.f("risk.json"), "--config",
                            self.f("config.json"), "--out-dir", self.tmp, "--write", "--now", NOW], manual)
        self.assertEqual(code, 0)
        self.assertIn("COMPRA 0.8804 VWCE a mercado", out)
        self.assertIn("OK: trader-portfolio PASS hoy", out)
        self.assertIn("IE00BK5BQT80", out)
        self.assertIn("Modo PAPER", out)
        self.assertNotIn("Day trade", out)
        self.assertNotIn("$", out.replace("importe de $ a", ""))
        code, out, _ = run(["fill", "--symbol", "VWCE", "--side", "buy", "--qty", "0.8804", "--price", "170.36"] + self.base)
        self.assertIn("149.98 EUR", out)
        self.assertIn("VWCE: 0.8804", run(["status"] + self.base)[1])

    def test_looking_writes_nothing(self):
        run(["signals", "--tv", TV] + self.base)
        before = sorted(os.listdir(self.tmp))
        run(["plan"] + self.base)
        self.assertEqual(sorted(os.listdir(self.tmp)), before)

    def test_tradingview_week_that_is_still_open_is_refused(self):
        code, _, err = run(["signals", "--tv", TV, "--dir", self.tmp, "--now", "2026-12-24 12:00"])
        self.assertEqual(code, 1)
        self.assertIn("not closed", err)

    def test_the_example_files(self):
        c, seen = cfg(), set()
        self.assertIs(c["paper"], True)
        P.check_config(c)
        for i in universe():
            self.assertIn(i["bucket"], c["buckets"])
            self.assertIn(i["currency"], ("EUR", "USD"))
            self.assertNotIn(i["symbol"], seen)
            seen.add(i["symbol"])


if __name__ == "__main__":
    unittest.main()
