#!/usr/bin/env python3
"""Manual order tickets for eToro and Trading 212 (trader-broker). Standard library only.

This tool never talks to a broker and never places anything. It turns each
order in trader/orders.json (written by trader-budget, checked by trader-risk)
into a short ticket you type into eToro or Trading 212 yourself:

  ticker, buy/sell, shares, order type, entry, stop, target, risk in $ (and
  in EUR if you give the EUR/USD rate), reward to risk, the highest entry that
  still keeps you inside your max loss, and the exact fields to fill in each
  broker. Trading 212 Invest cannot attach a stop to the buy, so its ticket
  has the stop as a separate step.

    python3 manual.py                              # both brokers, every order, Markdown
    python3 manual.py --broker etoro --index 1     # one order, eToro fields
    python3 manual.py --broker t212 --eurusd 1.08  # risk in EUR as well
    python3 manual.py --json                       # the same tickets as JSON
    python3 manual.py --write                      # -> trader/manual_ticket.md + .json

Paper by default: while "paper" is true in trader/config.json the ticket says
to use eToro's Virtual Portfolio or Trading 212's Practice account. An order
that trader-risk has not passed today is marked NO COLOCAR.

Education and tooling, not financial advice.
"""

import argparse
import datetime
import json
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ticket as T  # noqa: E402  (same folder: fingerprint, risk verdicts, clock, files)

BROKERS = ("etoro", "t212")
BROKER_NAMES = {"etoro": "eToro", "t212": "Trading 212"}
ALIASES = {"etoro": "etoro", "t212": "t212", "trading212": "t212", "trading 212": "t212", "both": "both",
           "ambos": "both"}
AVISO = ("Verifica el precio actual en el broker antes de colocar la orden. Los datos de esta skill "
         "(Yahoo) pueden ir con retraso y el precio puede haberse movido.")


class ManualError(Exception):
    pass


# ---------------------------------------------------------------- numbers

def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _p(v):
    return "%.2f" % v


def _qty(v):
    f = float(v)
    return str(int(f)) if f == int(f) else ("%f" % f).rstrip("0").rstrip(".")


def _usd(v):
    return "$%s" % "{:,.2f}".format(v)


def _cash(v, currency):
    return _usd(v) if currency == "USD" else "%s %s" % ("{:,.2f}".format(v), currency)


def _eur(v):
    return "%s EUR" % "{:,.2f}".format(v)


def madrid_offset(utc):
    """Hours from UTC for Madrid: +2 in summer time, +1 otherwise.
    EU rule: from 01:00 UTC on the last Sunday of March to 01:00 UTC on the last Sunday of October."""
    def last_sunday(year, month):
        d = datetime.date(year, month + 1, 1) - datetime.timedelta(days=1)
        return d - datetime.timedelta(days=(d.weekday() - 6) % 7)
    y = utc.year
    start = datetime.datetime.combine(last_sunday(y, 3), datetime.time(1, 0))
    end = datetime.datetime.combine(last_sunday(y, 10), datetime.time(1, 0))
    return 2 if start <= utc < end else 1


def ny_to_madrid(day, hhmm):
    """"2026-10-19", "15:55" (New York) -> "21:55" (Madrid)."""
    try:
        local = datetime.datetime.strptime("%s %s" % (day, hhmm), "%Y-%m-%d %H:%M")
    except ValueError:
        return None
    utc = T.eastern_to_utc(local)
    return (utc + datetime.timedelta(hours=madrid_offset(utc))).strftime("%H:%M")


# ---------------------------------------------------------------- the ticket

def levels(order):
    """(entry, stop, target) for the order: the limit price or the plan's entry, the bracket legs or the plan's."""
    plan = order.get("plan") or {}
    if str(order.get("type", "market")) == "limit" and _f(order.get("limit_price")):
        entry = _f(order["limit_price"])
    else:
        entry = _f(plan.get("entry"))
    stop = _f(order.get("stop_loss_stop_price")) or _f(plan.get("stop"))
    target = _f(order.get("take_profit_limit_price")) or _f(plan.get("target"))
    return entry, stop, target


def max_entry(side, stop, qty, cap):
    """The worst entry that still keeps qty x |entry - stop| within the max loss per trade."""
    if not (stop and qty and cap):
        return None
    room = cap / qty
    if side == "buy":
        return math.floor(round((stop + room) * 100, 6)) / 100.0
    return math.ceil(round((stop - room) * 100, 6)) / 100.0


def build(order, idx, cfg, risk, today, brokers, eurusd=None):
    side = str(order.get("side", "")).lower()
    if side not in ("buy", "sell"):
        raise ManualError("order %d has no side buy or sell" % idx)
    sym = str(order.get("symbol", "")).upper()
    qty = _f(order.get("qty"))
    if qty is None:
        raise ManualError("order %d has no qty (a ticket in dollars cannot be typed in shares)" % idx)
    typ = str(order.get("type", "market"))
    entry, stop, target = levels(order)
    plan = order.get("plan") or {}
    monthly = plan.get("horizon") == "monthly"         # trader-portfolio: a long-term holding, not a day trade
    currency = str(plan.get("currency") or "USD").upper()
    closing = side == "sell" and stop is None          # flatten: sells what you hold
    short = side == "sell" and stop is not None        # a sell with a stop above is a short entry

    rps = round(abs(entry - stop), 2) if entry and stop else None
    risk_usd = round(qty * int(round(rps * 100)) / 100.0, 2) if rps is not None else None
    reward = round(abs(target - entry), 2) if entry and target else None
    rr = round(reward / rps, 2) if reward is not None and rps else None
    risk_eur = round(risk_usd / eurusd, 2) if risk_usd is not None and eurusd and currency == "USD" else None
    cap = _f(cfg.get("max_loss_per_trade_usd"))
    worst = None if closing else max_entry(side, stop, qty, cap)

    fp = T.fingerprint(order)
    rv, why = T.risk_verdict(risk, fp, today)
    checker = "trader-portfolio" if monthly else "trader-risk"
    if rv is None:
        if monthly:
            why = "las comprobaciones no son de hoy o la orden ha cambiado; repite portfolio.py plan --write"
        ok, status = False, "NO COLOCAR: " + why
    elif rv.get("verdict") != "PASS":
        ok, status = False, "NO COLOCAR: %s la bloquea: %s" % (checker, "; ".join(rv.get("reasons", [])))
    else:
        ok, status = True, "OK: %s PASS hoy" % checker

    flat_by = plan.get("flat_by") or cfg.get("flat_by") or "15:55"
    flat_madrid = ny_to_madrid(today, flat_by)
    paper = bool(cfg.get("paper", True))

    avisos = [AVISO]
    if worst is not None and entry is not None:
        word = "por encima" if side == "buy" else "por debajo"
        avisos.append("No entres si el precio está %s de %s: tu pérdida al stop superaría %s. "
                      "Si se ha ido, recalcula (exit.py plan, size.py) en vez de forzarla."
                      % (word, _p(worst), _usd(cap)))
    if typ == "market" and entry is not None:
        avisos.append("Orden a mercado: se ejecuta al precio que haya, no a %s exacto." % _p(entry))
    if stop is not None or not monthly:
        avisos.append("Un stop no es una garantía: con un hueco o un mercado rápido puede ejecutarse peor.")
    if short:
        avisos.append("Es una venta en corto: Trading 212 Invest no la permite y en eToro sería un CFD. "
                      "La config la prohíbe salvo allow_short.")
    if monthly:
        avisos.append("Inversión a largo plazo: no se cierra en el día. Comprueba el ISIN o la bolsa, porque el "
                      "mismo ticker puede ser otro valor en tu bróker.")
    elif not closing:
        avisos.append("Day trade: cierra lo que siga abierto antes de las %s Nueva York%s."
                      % (flat_by, (" (%s hora de Madrid)" % flat_madrid) if flat_madrid else ""))
    if paper:
        avisos.append("Modo PAPER (\"paper\": true): colócala en la cuenta demo, no en la real "
                      "(eToro: Virtual Portfolio; Trading 212: cuenta Practice).")

    t = {"index": idx, "symbol": sym, "side": side, "accion": "VENTA" if side == "sell" else "COMPRA",
         "closing": closing, "qty": qty, "order_type": typ, "time_in_force": order.get("time_in_force", "day"),
         "entry": entry, "stop": stop, "target": target, "currency": currency, "horizon": plan.get("horizon"),
         "isin": plan.get("isin"), "risk_per_share": rps, "risk_usd": risk_usd,
         "eurusd": eurusd, "risk_eur": risk_eur, "reward_risk": rr, "max_entry": worst,
         "max_loss_per_trade_usd": cap, "flat_by": flat_by, "flat_by_madrid": flat_madrid,
         "paper": paper, "risk_ok": ok, "status": status, "fingerprint": fp, "why": order.get("why", ""),
         "avisos": avisos, "brokers": {}}
    t["resumen"] = summary(t)
    for b in brokers:
        t["brokers"][b] = (etoro_fields if b == "etoro" else t212_fields)(t)
    return t


def _order_words(t):
    if t["order_type"] == "limit":
        return "límite a %s" % _p(t["entry"])
    return "a mercado"


def _etoro_legs(t):
    stop, target = t["stop"], t["target"]
    if t["horizon"] == "monthly" and stop is None:
        return "Deja sin poner el Stop Loss y el Take Profit: esta posición solo se vende al reequilibrar."
    if t["horizon"] == "monthly" and target is None:
        return "Stop Loss: elige 'tasa' (no importe) y pon %s. Take Profit: déjalo sin poner." % _p(stop)
    return ("Stop Loss y Take Profit: elige 'tasa' (no importe) y pon %s y %s."
            % (_p(stop) if stop is not None else "-", _p(target) if target is not None else "-"))


def etoro_fields(t):
    q = _qty(t["qty"])
    if t["closing"]:
        return {"campos": {"Activo": t["symbol"], "Acción": "Cerrar posición (total o %s unidades)" % q},
                "pasos": ["Cartera > %s > Cerrar. Si tienes más de %s unidades, cierra solo %s." % (t["symbol"], q, q),
                          "Confirma y apunta el precio de cierre."]}
    campos = {
        "Activo": t["symbol"],
        "Operación": "COMPRAR (Buy)" if t["side"] == "buy" else "VENDER (Sell)",
        "Importe en": "Unidades: %s" % q,
        "Apalancamiento": "X1 (acción real, sin CFD)",
        "Orden": ("A mercado (Abrir operación)" if t["order_type"] != "limit"
                  else "Orden con tasa fijada: %s" % _p(t["entry"])),
    }
    if t["stop"] is not None:
        campos["Stop Loss"] = "por tasa: %s" % _p(t["stop"])
    if t["target"] is not None:
        campos["Take Profit"] = "por tasa: %s" % _p(t["target"])
    pasos = ["Busca %s y pulsa Comerciar/Trade." % t["symbol"],
             "Cambia el importe de $ a Unidades y escribe %s." % q,
             "Comprueba que el apalancamiento es X1.",
             _etoro_legs(t),
             "Revisa el precio actual (aviso de abajo) y abre la operación %s." % _order_words(t)]
    return {"campos": campos, "pasos": pasos,
            "nota": ("Si el mercado está cerrado, eToro la convierte en orden para la apertura."
                     if t["horizon"] == "monthly" else
                     "eToro pone el stop y el objetivo en la misma orden; si el mercado está cerrado la "
                     "convierte en orden para la apertura.")}


def t212_fields(t):
    q = _qty(t["qty"])
    if t["closing"]:
        return {"campos": {"Instrumento": t["symbol"], "Acción": "Vender %s (orden de mercado)" % q},
                "pasos": ["Cancela antes cualquier orden Stop o Límite pendiente sobre %s: bloquea las acciones."
                          % t["symbol"],
                          "Vender > Orden de mercado > Cantidad %s > Confirmar." % q]}
    buy = "Comprar" if t["side"] == "buy" else "Vender"
    out = "Vender" if t["side"] == "buy" else "Comprar"
    campos = {
        "Cuenta": "Invest (no CFD)",
        "Instrumento": t["symbol"],
        "Paso 1, entrada": "%s, %s, cantidad %s" % (buy, "orden límite a %s" % _p(t["entry"])
                                                  if t["order_type"] == "limit" else "orden de mercado", q),
    }
    if t["stop"] is not None:
        campos["Paso 2, stop (APARTE)"] = "%s, orden Stop, cantidad %s, precio stop %s" % (out, q, _p(t["stop"]))
    if t["target"] is not None:
        campos["Paso 3, objetivo"] = "alerta de precio en %s" % _p(t["target"])
    pasos = ["Busca %s en la cuenta Invest." % t["symbol"],
             "Paso 1: %s." % campos["Paso 1, entrada"]]
    if t["stop"] is not None:
        pasos.append("Paso 2, en cuanto se ejecute la entrada: %s. En Trading 212 el stop NO va en la "
                     "orden de compra; hasta que lo pongas no tienes protección." % campos["Paso 2, stop (APARTE)"])
    if t["target"] is not None:
        pasos.append("Paso 3: crea una alerta de precio en %s. Trading 212 Invest bloquea las acciones con el "
                     "stop pendiente, así que no admite a la vez una venta límite al objetivo. Cuando suene: "
                     "cancela el stop y %s %s a mercado (o límite a %s)."
                     % (_p(t["target"]), "vende" if t["side"] == "buy" else "compra", q, _p(t["target"])))
    if t["horizon"] == "monthly":
        return {"campos": campos, "pasos": pasos}
    return {"campos": campos, "pasos": pasos,
            "nota": "Si tu app ya deja poner el stop y la venta límite a la vez, pon ambas y sáltate la alerta."}


# ---------------------------------------------------------------- rendering

def summary(t):
    """One line to copy: COMPRA 8 TSLA a mercado | stop 358.32 | objetivo 370.04 | riesgo $46.88 | R:R 1:1"""
    parts = ["%s %s %s %s" % (t["accion"], _qty(t["qty"]), t["symbol"], _order_words(t))]
    if t["stop"] is not None:
        parts.append("stop %s" % _p(t["stop"]))
    if t["target"] is not None:
        parts.append("objetivo %s" % _p(t["target"]))
    if t["risk_usd"] is not None:
        parts.append("riesgo %s" % _cash(t["risk_usd"], t["currency"]))
    if t["reward_risk"] is not None:
        parts.append("R:R 1:%s" % ("%.2f" % t["reward_risk"]).rstrip("0").rstrip("."))
    return " | ".join(parts)


def render(t, total):
    lines = ["## Orden %d de %d: %s %s %s" % (t["index"], total, t["accion"], _qty(t["qty"]), t["symbol"]), ""]
    lines.append("**%s**" % t["status"])
    lines.append("")
    lines.append("`%s`" % summary(t))
    lines.append("")
    lines.append("> " + AVISO)
    lines.append("")
    rows = [("Ticker", t["symbol"] + (" (ISIN %s)" % t["isin"] if t["isin"] else "")), ("Operación", t["accion"] + (" (cerrar posición)" if t["closing"] else "")),
            ("Acciones", _qty(t["qty"])), ("Tipo de orden", _order_words(t))]
    if t["entry"] is not None:
        rows.append(("Precio de entrada", _p(t["entry"]) + (" (referencia)" if t["order_type"] != "limit" else "")))
    if t["stop"] is not None:
        rows.append(("Stop", _p(t["stop"])))
    if t["target"] is not None:
        rows.append(("Objetivo", _p(t["target"])))
    if t["risk_usd"] is not None:
        risk = "%s (%s x %s)" % (_cash(t["risk_usd"], t["currency"]), _qty(t["qty"]), _p(t["risk_per_share"]))
        if t["risk_eur"] is not None:
            risk += ", unos %s a %s USD/EUR" % (_eur(t["risk_eur"]), t["eurusd"])
        elif t["currency"] == "USD":
            risk += ", pasa --eurusd para verlo en EUR"
        rows.append(("Riesgo al stop", risk))
    if t["reward_risk"] is not None:
        rows.append(("R:R", "1 : %s" % ("%.2f" % t["reward_risk"]).rstrip("0").rstrip(".")))
    if t["max_entry"] is not None:
        rows.append(("Entrada máxima" if t["side"] == "buy" else "Entrada mínima", _p(t["max_entry"])))
    lines.append("| campo | valor |")
    lines.append("| --- | --- |")
    for k, v in rows:
        lines.append("| %s | %s |" % (k, v))
    if t["why"]:
        lines += ["", "Por qué: " + t["why"]]
    for b, f in t["brokers"].items():
        lines += ["", "### %s" % BROKER_NAMES[b], ""]
        for k, v in f["campos"].items():
            lines.append("- %s: %s" % (k, v))
        lines.append("")
        for n, p in enumerate(f["pasos"], 1):
            lines.append("%d. %s" % (n, p))
        if f.get("nota"):
            lines += ["", "_%s_" % f["nota"]]
    lines += ["", "### Antes de colocar", ""]
    for a in t["avisos"]:
        lines.append("- " + a)
    return "\n".join(lines)


def render_all(tickets, today):
    head = ["# Ticket de orden manual, %s" % today, "",
            "Esta herramienta no envía nada: tú colocas la orden a mano. Educación y herramientas, "
            "no asesoramiento financiero.", "", ""]
    body = "\n\n".join(render(t, len(tickets)) for t in tickets)
    return "\n".join(head) + body + "\n"


# ---------------------------------------------------------------- command

def main(argv=None):
    ap = argparse.ArgumentParser(description="Manual order tickets for eToro / Trading 212. Never places orders.")
    ap.add_argument("--broker", help="etoro, t212 or both (default: manual_broker in the config, else both)")
    ap.add_argument("--index", type=int, help="only order N")
    ap.add_argument("--eurusd", type=float, help="USD per 1 EUR (e.g. 1.08), to show the risk in EUR")
    ap.add_argument("--json", action="store_true", help="print JSON instead of Markdown")
    ap.add_argument("--write", action="store_true", help="also write trader/manual_ticket.md and .json")
    ap.add_argument("--out-dir", default="trader")
    ap.add_argument("--orders", default="trader/orders.json")
    ap.add_argument("--config", default="trader/config.json")
    ap.add_argument("--risk", default="trader/state/risk.json")
    ap.add_argument("--now", help="pretend it is this New York time, e.g. \"2026-10-19 10:15\"")
    ap.add_argument("--today", help="YYYY-MM-DD (default: today in New York)")
    a = ap.parse_args(argv)
    try:
        doc = T.read_json(a.orders, "orders file (run trader-budget first)")
        orders = doc.get("orders", doc) if isinstance(doc, dict) else doc
        if not isinstance(orders, list) or not orders:
            raise ManualError("no orders in %s" % a.orders)
        cfg = T.read_json(a.config, "config", required=False) or {}
        risk = T.read_json(a.risk, "risk check", required=False)
        now, today = T._clock(a)
        b = ALIASES.get(str(a.broker or cfg.get("manual_broker") or "both").strip().lower())
        if not b:
            raise ManualError("--broker wants etoro, t212 or both")
        brokers = BROKERS if b == "both" else (b,)
        eurusd = a.eurusd if a.eurusd is not None else _f(cfg.get("eurusd"))
        if eurusd is not None and eurusd <= 0:
            raise ManualError("--eurusd wants a positive rate like 1.08")
        if a.index is not None:
            T._pick(orders, a.index)
            picks = [(a.index, orders[a.index - 1])]
        else:
            picks = list(enumerate(orders, 1))
        tickets = [build(o, i, cfg, risk, today, brokers, eurusd) for i, o in picks]
    except (ManualError, T.TicketError) as e:
        print("manual.py: %s" % e, file=sys.stderr)
        return 1
    out = {"created_by": "trader-broker/manual.py", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
           "date": today, "paper": bool(cfg.get("paper", True)), "brokers": list(brokers),
           "placed": False, "aviso": AVISO,
           "note": "Ticket para colocar a mano. Esta herramienta no envía órdenes.", "tickets": tickets}
    md = render_all(tickets, today)
    print(json.dumps(out, indent=2, ensure_ascii=False) if a.json else md, end="" if not a.json else "\n")
    if a.write:
        T.write_json(os.path.join(a.out_dir, "manual_ticket.json"), out)
        with open(os.path.join(a.out_dir, "manual_ticket.md"), "w", encoding="utf-8") as fh:
            fh.write(md)
        print("\nEscrito en %s y %s." % (os.path.join(a.out_dir, "manual_ticket.md"),
                                         os.path.join(a.out_dir, "manual_ticket.json")),
              file=sys.stderr if a.json else sys.stdout)
    return 0 if all(t["risk_ok"] for t in tickets) else 2


if __name__ == "__main__":
    sys.exit(main())
