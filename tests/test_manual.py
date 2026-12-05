import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT, FIX

manual = load("trader-broker", "manual")
check = load("trader-risk", "check")

CFG_PATH = os.path.join(ROOT, "trader-budget", "config.example.json")
ORDERS_PATH = os.path.join(FIX, "trader-risk", "orders-tsla.json")
NOW = "2026-10-19 10:15"
TODAY = "2026-10-19"


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = manual.main(argv)
    return code, out.getvalue(), err.getvalue()


def tsla(**over):
    with open(ORDERS_PATH) as fh:
        o = json.load(fh)["orders"][0]
    o.update(over)
    return o


class Numbers(unittest.TestCase):
    def test_the_reel_ticket(self):
        t = manual.build(tsla(), 1, {"max_loss_per_trade_usd": 50, "paper": True}, None, TODAY, ("etoro", "t212"),
                         eurusd=1.08)
        self.assertEqual((t["symbol"], t["accion"], t["qty"], t["order_type"]), ("TSLA", "COMPRA", 8.0, "market"))
        self.assertEqual((t["entry"], t["stop"], t["target"]), (364.18, 358.32, 370.04))
        self.assertEqual((t["risk_per_share"], t["risk_usd"], t["risk_eur"], t["reward_risk"]),
                         (5.86, 46.88, 43.41, 1.0))
        # 358.32 + 50 / 8 = 364.57: above that, 8 shares lose more than $50 at the stop
        self.assertEqual(t["max_entry"], 364.57)
        self.assertEqual(t["resumen"],
                         "COMPRA 8 TSLA a mercado | stop 358.32 | objetivo 370.04 | riesgo $46.88 | R:R 1:1")
        self.assertEqual((t["flat_by"], t["flat_by_madrid"]), ("15:55", "21:55"))

    def test_madrid_and_new_york_change_clocks_on_different_days(self):
        self.assertEqual(manual.ny_to_madrid("2026-10-19", "15:55"), "21:55")
        self.assertEqual(manual.ny_to_madrid("2026-10-28", "15:55"), "20:55")  # Madrid back to winter, NY not yet
        self.assertEqual(manual.ny_to_madrid("2026-12-07", "15:55"), "21:55")
        self.assertEqual(manual.ny_to_madrid("2026-03-10", "15:55"), "20:55")  # NY on summer time, Madrid not yet

    def test_limit_entry_and_reward_risk(self):
        o = tsla(type="limit", limit_price="364.00", take_profit_limit_price="375.64")
        t = manual.build(o, 1, {}, None, TODAY, ("etoro",))
        self.assertEqual((t["entry"], t["risk_per_share"], t["reward_risk"]), (364.0, 5.68, 2.05))
        self.assertIsNone(t["max_entry"])           # no max loss in the config, no ceiling
        self.assertIsNone(t["risk_eur"])
        self.assertEqual(t["brokers"]["etoro"]["campos"]["Orden"], "Orden con tasa fijada: 364.00")

    def test_a_flatten_sell_is_a_close(self):
        o = {"symbol": "TSLA", "side": "sell", "qty": "8", "type": "market", "time_in_force": "day"}
        t = manual.build(o, 1, {}, None, TODAY, ("etoro", "t212"))
        self.assertTrue(t["closing"])
        self.assertIsNone(t["risk_usd"])
        self.assertIn("Cerrar posición", t["brokers"]["etoro"]["campos"]["Acción"])
        self.assertIn("Cancela antes", t["brokers"]["t212"]["pasos"][0])

    def test_a_short_is_flagged(self):
        o = tsla(side="sell", stop_loss_stop_price="370.04", take_profit_limit_price="358.32")
        t = manual.build(o, 1, {"max_loss_per_trade_usd": 50}, None, TODAY, ("t212",))
        self.assertIn("venta en corto", " ".join(t["avisos"]))
        self.assertEqual(t["max_entry"], 363.79)   # a short: not below 370.04 - 6.25

    def test_dollar_orders_are_refused(self):
        with self.assertRaises(manual.ManualError):
            manual.build({"symbol": "AAPL", "side": "buy", "notional": "1250", "type": "market"}, 1, {}, None,
                         TODAY, ("etoro",))


class Brokers(unittest.TestCase):
    def setUp(self):
        self.t = manual.build(tsla(), 1, {"max_loss_per_trade_usd": 50}, None, TODAY, ("etoro", "t212"))

    def test_etoro_has_stop_and_target_in_the_order(self):
        e = self.t["brokers"]["etoro"]["campos"]
        self.assertEqual(e["Importe en"], "Unidades: 8")
        self.assertIn("X1", e["Apalancamiento"])
        self.assertEqual((e["Stop Loss"], e["Take Profit"]), ("por tasa: 358.32", "por tasa: 370.04"))

    def test_t212_puts_the_stop_apart(self):
        f = self.t["brokers"]["t212"]
        self.assertEqual(f["campos"]["Paso 1, entrada"], "Comprar, orden de mercado, cantidad 8")
        self.assertEqual(f["campos"]["Paso 2, stop (APARTE)"], "Vender, orden Stop, cantidad 8, precio stop 358.32")
        text = " ".join(f["pasos"])
        self.assertIn("el stop NO va en la orden de compra", text)
        self.assertIn("alerta de precio en 370.04", text)


class Cli(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.orders = os.path.join(self.d, "orders.json")
        shutil.copy(ORDERS_PATH, self.orders)
        self.cfg = os.path.join(self.d, "config.json")
        shutil.copy(CFG_PATH, self.cfg)
        self.risk = os.path.join(self.d, "state", "risk.json")

    def tearDown(self):
        shutil.rmtree(self.d)

    def args(self, *extra):
        return list(extra) + ["--orders", self.orders, "--config", self.cfg, "--risk", self.risk,
                              "--now", NOW, "--out-dir", self.d]

    def run_risk(self):
        with redirect_stdout(io.StringIO()):
            return check.main(["--orders", self.orders, "--config", self.cfg,
                               "--portfolio", os.path.join(self.d, "pf.json"), "--prices", os.path.join(self.d, "x"),
                               "--state", os.path.join(self.d, "state", "broker.json"), "--now", NOW,
                               "--out", self.risk])

    def test_not_placed_before_the_risk_check(self):
        code, text, _ = run(self.args())
        self.assertEqual(code, 2)
        self.assertIn("NO COLOCAR", text)

    def test_markdown_after_a_pass(self):
        self.assertEqual(self.run_risk(), 0)
        code, text, _ = run(self.args("--broker", "t212", "--eurusd", "1.08"))
        self.assertEqual(code, 0)
        self.assertIn("OK: trader-risk PASS hoy", text)
        self.assertIn("| Riesgo al stop | $46.88 (8 x 5.86), unos 43.41 EUR a 1.08 USD/EUR |", text)
        self.assertIn("| R:R | 1 : 1 |", text)
        self.assertIn("| Entrada máxima | 364.57 |", text)
        self.assertIn("### Trading 212", text)
        self.assertNotIn("### eToro", text)
        self.assertIn("Verifica el precio actual", text)
        self.assertIn("Modo PAPER", text)
        self.assertIn("21:55 hora de Madrid", text)

    def test_write_json_and_md(self):
        self.run_risk()
        code, _, _ = run(self.args("--write", "--broker", "etoro"))
        self.assertEqual(code, 0)
        with open(os.path.join(self.d, "manual_ticket.json")) as fh:
            doc = json.load(fh)
        self.assertIs(doc["placed"], False)
        self.assertIs(doc["paper"], True)
        self.assertEqual(doc["brokers"], ["etoro"])
        t = doc["tickets"][0]
        self.assertTrue(t["risk_ok"])
        self.assertEqual(t["risk_usd"], 46.88)
        self.assertIn("Verifica el precio", doc["aviso"])
        with open(os.path.join(self.d, "manual_ticket.md"), encoding="utf-8") as fh:
            self.assertIn("COMPRA 8 TSLA", fh.read())

    def test_json_on_stdout(self):
        code, text, _ = run(self.args("--json", "--broker", "trading212"))
        doc = json.loads(text)
        self.assertEqual(list(doc["tickets"][0]["brokers"]), ["t212"])

    def test_bad_broker_and_bad_index(self):
        code, _, err = run(self.args("--broker", "alpaca"))
        self.assertEqual(code, 1)
        self.assertIn("--broker", err)
        code, _, err = run(self.args("--index", "3"))
        self.assertEqual(code, 1)
        self.assertIn("no order 3", err)


if __name__ == "__main__":
    unittest.main()
