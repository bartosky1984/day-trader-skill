---
name: trader-portfolio
description: >-
  Monthly Portfolio. Not day trading: a long-term portfolio of ETFs, bonds,
  stocks and a few small caps fed with a fixed amount every month. Finds what
  to buy this month, puts the money in the most underweight bucket, times the
  purchase with the weekly Stochastic RSI and the 200-day average, sets the
  stop of each stock, rebalances, and writes a ticket for eToro or Trading 212
  that the user types in by hand. Nothing is placed. Use when the user says
  "cartera mensual", "qué compro este mes", "invertir mes a mes", "aportación
  mensual", "reequilibra la cartera", "busca acciones, bonos y ETF", "monthly
  portfolio", "what do I buy this month" or "rebalance".
argument-hint: "[monthly amount in EUR]"
---

# trader-portfolio

The other skills buy and sell the same day. This one buys once a month and
holds. It has its own folder, `trader/monthly/`, so a day trade never touches
the long-term money or the other way round. Speak to the user in the language
they use; the plan and the ticket come out in Spanish.

`${CLAUDE_SKILL_DIR}` below is this skill's folder. It needs `trader-broker`
and `trader-analyst` next to it.

```bash
python3 "${CLAUDE_SKILL_DIR}/portfolio.py" init                       # config.json + universe.json
python3 "${CLAUDE_SKILL_DIR}/portfolio.py" signals                    # Yahoo -> signals.json
python3 "${CLAUDE_SKILL_DIR}/portfolio.py" fundamentals               # SEC -> fundamentals.json
python3 "${CLAUDE_SKILL_DIR}/portfolio.py" plan                       # look, change nothing
python3 "${CLAUDE_SKILL_DIR}/portfolio.py" plan --write               # book the month, write the orders
python3 "${CLAUDE_SKILL_DIR}/portfolio.py" fill --symbol VWCE --side buy --qty 0.88 --price 170.36
python3 "${CLAUDE_SKILL_DIR}/portfolio.py" status
```

## What it reads and writes

All in `trader/monthly/` (change it with `--dir`):

| file | what |
| --- | --- |
| `config.json` | the amount, the targets and the rules (from `config.example.json`) |
| `universe.json` | what it may buy (from `universe.example.json`) |
| `signals.json` | price, weekly K and D, 200-day and 200-week averages, weekly ATR, volume, EURUSD |
| `fundamentals.json` | revenue growth, 12-month profit, cash and burn |
| `portfolio.json` | holdings, plus the cash waiting in each bucket |
| `plan.md`, `plan.json`, `orders.json`, `risk.json` | this month's plan, its orders and the PASS or BLOCK of each |
| `manual_ticket.md` | what the user types into the broker (`trader-broker/manual.py` writes it) |

## The rules

**Buckets.** 60 % global stock ETF (VWCE), 20 % global bonds hedged to euros
(EUNA), 15 % large companies (5 % each at most), 5 % small-cap tech (2.5 %
each at most). During the first year the caps are measured on 12 months of
contributions, because 5 % of the first month would be too small to buy.

**Where the money goes.** The contribution fills the biggest gap first.

**When.** A signal is all three, on a closed weekly candle:

1. Stoch RSI (K 3, D 3, RSI 14, Stoch 14): K crossed up through 20 in the last 4 weeks.
2. K is still between 20 and 80.
3. The price is above its 200-day average. The 200-week average is only used to
   leave out what is more than 100 % above it.

With a signal the bucket spends everything it has waiting. Without one it
spends half and the other half waits up to 2 months, then it is spent anyway.
Time in the market matters more than the perfect week.

**Stocks** are only bought on a signal (all) or when K is under 20 and rising
with the price above the 200-day average (half). Money that finds no stock in
2 months goes to the global ETF. Out: a 12-month loss, falling revenue, a
sector that already has 2 positions, or a stop more than 20 % away.

**Small caps** need every number, and a missing one counts as a no: over 1
million shares a day, revenue growing more than 25 %, cash for 12 months at
the current burn, a stop no more than 50 % away (a full stop on a 2.5 %
position is 1.25 % of the portfolio).

**Selling.** Stocks: the stop (2 weekly ATR under the purchase price), or K
falling through 80 with the price under the 200-day average. ETFs and bonds:
only to rebalance.

**Rebalancing.** In January, or when a bucket is more than 5 points over its
target. Waiting cash moves first and only then is something sold. The global
ETF stands in for stocks when none qualifies, so it is only trimmed when all
the equity together is over its target.

These are rules of thumb, not a tested edge. Nobody has backtested them here.
Say so if the user asks how well they work.

## Steps, once a month

Best at the weekend: the weekly candle is closed.

1. First time only: `init`, then ask for the monthly amount and write it in
   `monthly_contribution`. The 500 in the example is not their number.
2. `signals`. If Yahoo is not reachable and a TradingView connector is, see below.
3. `fundamentals`. The SEC asks who you are: `sec_user_agent` in
   `trader/config.json` or the `SEC_USER_AGENT` variable. Never fill in the
   user's email without asking them. It covers US companies. For the rest, or
   for a new filing the SEC feed does not have yet, add the row by hand from
   the company's own report, with its `source`:

   ```json
   {"companies": {"INOD": {"period_end": "2026-09-30", "revenue_growth_pct": 52.9,
     "net_income_ttm": null, "cash": 163967000, "free_cash_flow_month": 8086000, "source": "Q3 2026 press release"}}}
   ```
4. `plan`, and show it: what is bought, why, what was left out and why. Then
   check the news of any stock in it with `/trader-news`.
5. When the user agrees, `plan --write`. It books the contribution once a
   month: running it again does not pay in twice.
6. The ticket. Only orders marked PASS are to be placed:

   ```bash
   python3 "${CLAUDE_SKILL_DIR}/../trader-broker/manual.py" --config trader/monthly/config.json \
     --orders trader/monthly/orders.json --risk trader/monthly/risk.json --out-dir trader/monthly --write
   ```
7. The user places them by hand and says the units and the price. Record each
   one with `fill` (`--eurusd` for the rate the broker used, `--stop` if they
   placed another stop). What is not recorded still counts as waiting cash.
8. After a sale, run `plan` again: its money is back in the bucket.

The checks here replace `/trader-risk` for these orders. Its limits (entry
window, trades a day, out by the close) are for day trades.

## Prices from TradingView

Ask the connector for the last quote and these columns, for the `tv` symbols
in `universe.json` plus `FX:EURUSD`, in one batch of up to 50: `close`,
`Stoch.RSI.K|1W`, `Stoch.RSI.D|1W`, `Stoch.RSI.K[1]|1W` to
`Stoch.RSI.K[4]|1W`, `SMA200`, `SMA200|1W`, `ATR|1W`,
`average_volume_30d_calc`. Only do it at the weekend: during the week the
weekly column is a candle that is still open, and the tool refuses it. Save:

```json
{"week_end": "2026-12-25", "date": "2026-12-24",
 "rows": {"XETR:VWCE": {"close": 170.36, "Stoch.RSI.K|1W": 40.2, "Stoch.RSI.K[1]|1W": 39.2, "SMA200": 163.18}}}
```

`week_end` is the Friday of the closed week and `date` the day of the price.
Then `signals --tv rows.json`. A column that is missing is a no for stocks,
never a guess.

## Example: December 2026

500 EUR on Sunday the 27th, real Yahoo prices and SEC accounts. No ETF had a
signal, so half waits: 0.8804 VWCE (149.98 EUR) and 10.2188 EUNA (50.00 EUR).
Siemens had crossed 20 two weeks before and was 0.2 % above its 200-day
average: 0.2845 SIE (74.98 EUR), stop 229.12, with a warning to read its
accounts first because the SEC does not have them. The five small caps passed
on growth and cash, but all of them were under their 200-day average, so
their 25 EUR wait.

## Finding new names

`universe.json` is a list to edit, not the whole market. To look for more,
search for small caps whose last report grew more than 25 % and add them with
their `yahoo` and `tv` symbols: the numbers decide, not the list. Only EUR and
USD. ETFs have to be UCITS, because EU brokers do not sell US ones to retail
clients. The same ticker can be another company on another exchange, so check
the ISIN in the broker.

## What it never does

It never places an order, never raises a cap, never lowers a stop, never buys
with leverage, options or CFDs, and never says what the portfolio will earn.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Paper by default (`"paper": true`): the ticket says to use the demo account. Going live is the
  user's own decision, in their own config.
- The user places every order. Never record a `fill` they have not told you about, and get an
  explicit yes before `plan --write`.
- A stop can fill well under its price across a gap. Selling an ETF or a stock can be taxed.
- Yahoo prices are free, unofficial and can lag. The broker's price is the one that counts.
