# Guía rápida: de la señal a la orden que colocas tú (eToro / Trading 212)

Ejemplo real: **Tesla (TSLA), lunes 19 de octubre de 2026**, cuenta de 5.000 $,
pérdida máxima por operación 50 $. Las salidas de abajo son las que da la
skill con esos datos (`python3 -m unittest` las reproduce offline).

Nada de esto envía órdenes. Tú colocas la orden a mano, y en modo paper
(`"paper": true`) la pones en la cuenta demo.

## 0. Una sola vez: preparar la carpeta

```bash
mkdir -p trader
cp trader-budget/config.example.json trader/config.json
```

Edita `trader/config.json` con tu cuenta y tus límites: `budget`,
`max_loss_per_trade_usd` y `max_daily_loss_usd`. Deja `"paper": true`
mientras practicas.

Horario: la bolsa de EE. UU. abre a las 9:30 de Nueva York, que son las
15:30 en Madrid (unas pocas semanas al año la diferencia es de 5 horas).

## 1. Buscar candidatas (15:45 a 16:15 en Madrid)

```bash
python3 trader-scanner/scan.py universe      # una vez: lista de ~5.900 acciones
python3 trader-scanner/scan.py orb           # rupturas del rango de apertura
```

Verás una lista de acciones que han cerrado por encima de su rango de los
primeros 15 minutos. TSLA es una de ellas: rango 354.47 a 362.18.

Opcional: `python3 trader-news/news.py --tickers TSLA --hours 12` muestra
las noticias del día (por ejemplo, si presenta resultados esa semana).

## 2. Confirmar la entrada

```bash
python3 trader-entry/entry.py check TSLA --setup orb --write
```

```
Opening range 9:30-9:45: high $362.18, low $354.47 (3 of 3 bars).
TRIGGERED 10:15 AM at $364.18: the 10:10 bar (bar 8) closed above the range high $362.18 (+0.55%).
```

`TRIGGERED` es la señal para entrar. Si dice `waiting`, repite el comando o
usa `entry.py watch TSLA --every 30`.

## 3. Poner stop y objetivo antes de entrar

```bash
python3 trader-exit/exit.py plan --stop or-mid --target 1R --write
```

```
Entry   $364.18   Stop $358.32   Target $370.04
Risk a share $5.86   Reward:risk 1.0   Flat by 15:55 ET
```

Opcional: `python3 trader-timemachine/timemachine.py run --write` simula la
sesión 10.000 veces. En este caso sale casi una moneda al aire (29 % de
veces llega al objetivo y 26 % al stop).

## 4. Calcular el tamaño

```bash
python3 trader-budget/size.py --write
```

```
max loss  $50 / 5.86 risk a share  ->  8 shares  <- binds
Size: 8 shares of TSLA = $2,913.44. Max loss at the stop: 8 x 5.86 = $46.88.
```

## 5. Pasar el control de riesgo

```bash
python3 trader-risk/check.py
```

```
PASS  #1 buy TSLA 8 shares, entry
      max loss $46.88 (limit $50), reward:risk 1.00 (min 1)
```

Si sale `BLOCK`, **no hay operación**: el motivo aparece en la misma línea.

## 6. Generar el ticket para tu bróker

```bash
python3 trader-broker/manual.py --broker t212 --eurusd 1.08 --write
#                                 etoro | t212 | both
```

```
OK: trader-risk PASS hoy
COMPRA 8 TSLA a mercado | stop 358.32 | objetivo 370.04 | riesgo $46.88 | R:R 1:1

| Riesgo al stop  | $46.88 (8 x 5.86), unos 43.41 EUR a 1.08 USD/EUR |
| Entrada máxima  | 364.57 |
```

Lo guarda también en `trader/manual_ticket.md` y `trader/manual_ticket.json`.

**Antes de colocar:** mira el precio en tu bróker. Si TSLA está por encima
de **364.57**, no entres: con 8 acciones perderías más de 50 $ en el stop.

## 7. Colocarla a mano

**En eToro**
1. Busca TSLA y pulsa Trade. Cambia el importe de $ a **Unidades: 8**.
2. Apalancamiento **X1**, para comprar la acción real y no un CFD.
3. Stop Loss por tasa **358.32**. Take Profit por tasa **370.04**.
4. Abre la operación.

**En Trading 212 (cuenta Invest)**
1. Compra 8 TSLA con una orden de mercado.
2. En cuanto se ejecute, pon **aparte** una venta con orden Stop: 8 acciones
   a 358.32. Hasta que la pongas no estás protegido.
3. Crea una alerta de precio en 370.04. Cuando suene, cancela el stop y
   vende las 8 acciones.

## 8. Apuntar lo que has hecho

Con el precio real al que se ejecutó:

```bash
python3 trader-broker/ticket.py fill --symbol TSLA --side buy --qty 8 --price 364.20
```

```
Recorded buy 8 TSLA at $364.20 ... Cash now $2,086.40.
```

Y avisos para el stop, el objetivo y el cierre:

```bash
python3 trader-alerts/alerts.py add --from-plan
python3 trader-alerts/alerts.py check
```

## 9. Salir, siempre el mismo día

Cuando salte el stop o el objetivo, apunta la venta:

```bash
python3 trader-broker/ticket.py fill --symbol TSLA --side sell --qty 8 --price 370.04
```

Si a las **15:55 de Nueva York (21:55 en Madrid)** sigue abierta, ciérrala:

```bash
python3 trader-broker/ticket.py flatten --symbol TSLA
python3 trader-risk/check.py
python3 trader-broker/manual.py --broker t212
```

El ticket de cierre te dice qué hacer en cada bróker: en eToro, cerrar la
posición; en Trading 212, cancelar antes el stop pendiente y luego vender.
Después, apunta la venta con `fill`.

---

Con Claude Code no hace falta teclear todo esto: pide "busca rupturas", "plan
para TSLA", "dame el ticket para Trading 212" y la skill encadena los pasos.

Educación y herramientas, no asesoramiento financiero. La mayoría de quienes
hacen day trading pierden dinero.
