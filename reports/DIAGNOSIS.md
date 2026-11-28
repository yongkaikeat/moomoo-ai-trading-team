# Backtest diagnosis

Why the gate number is what it is. Every row below runs the same code on the
same bars; only one setting changes at a time. None of these settings is used
for the gate verdict — that is variant B in `reports/BACKTEST.md`, unmodified.

| Variant | Total | CAGR | Sharpe | MaxDD | Vol | Turnover | Trades | Stop-outs | Avg gross |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B baseline | 8.0% | 1.0% | 0.20 | -11.4% | 5.6% | 64.3x | 5138 | 1035 | 43.1% |
| no slippage | 22.2% | 2.6% | 0.49 | -8.5% | 5.5% | 64.0x | 5102 | 1015 | 43.2% |
| handbook fees | 2.7% | 0.3% | 0.09 | -12.6% | 5.6% | 64.3x | 5149 | 1035 | 43.2% |
| no stops | 22.2% | 2.6% | 0.42 | -11.0% | 6.6% | 48.9x | 4857 | 0 | 54.1% |
| no drift rebalance | 3.6% | 0.5% | 0.11 | -12.4% | 5.6% | 63.3x | 4874 | 1032 | 43.0% |
| no stops+drift+slip | 48.6% | 5.2% | 0.81 | -7.3% | 6.5% | 47.4x | 4391 | 0 | 53.6% |

## What the variants say

1. **Costs are structural.** 64x annual turnover at 5 bps per side is about 3.2% a year of pure friction. Removing slippage takes the run from 8.0% to 22.2%.
2. **The trailing stops lose money here.** With stops off, the same book returns 22.2% instead of 8.0%, because the 2.5 x ATR trail takes 1035 stop-outs in 1399 traded sessions on a 43% gross book.
3. **The drift rebalance is not the problem.** Raising the drift threshold to 100% barely changes turnover (63x), so the churn comes from membership changes and stop re-entries, not from weight banding.
4. **The ranking has no edge in this window.** Cross-sectional IC over the 1980-session window is slightly negative for every momentum score tested (table below), and the selected basket underperforms the universe mean by -0.25% per 20 sessions, beating SPY 46% of the time.

## Round-trip expectancy

Expectancy per closed lot, costs included: `(win rate x avg win) - (loss rate x avg loss)`,
computed by FIFO-matching every sell against the buy that funded it in the trade log. This is
the number that decides whether trading *more often* helps or hurts: frequency only pays if
expectancy per trade survives the cost of one more round trip.

| Variant | Trips/session | Win rate | Avg win | Avg loss | Expectancy/trip | bps of entry | Profit factor | Expectancy/session |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A, no sleeve | 1.78 | 55.2% | $74.70 | -$87.74 | **+$1.89** | +2.6 | 1.05 | $3.38 |
| **B, gate candidate** | 1.79 | 55.2% | $76.15 | -$88.88 | **+$2.26** | +3.1 | 1.06 | $4.05 |
| C, handbook fees | 1.80 | 52.5% | $76.37 | -$82.73 | **+$0.75** | +1.1 | 1.02 | $1.34 |
| D, live overlay | 0.28 | 52.9% | $50.82 | -$67.12 | **-$4.72** | -7.7 | 0.85 | -$1.31 |
| B without stops (sensitivity, not a candidate) | 1.89 | 56.0% | $78.15 | -$85.92 | **+$5.94** | +10.7 | 1.16 | $11.19 |

2019-01-01 to 2026-11-17, 1980 sessions, USD 100,000 start.

Four things this table settles:

1. **Expectancy is positive; the gate failure is not a negative edge.** Variant B earns +3.1 bps
   per trip after 5 bps per side. The gate fails on Sharpe 0.20, which says the edge is small
   *relative to its own noise* — a different statement from "there is no edge", and the two are
   routinely conflated.
2. **Cost is most of the gross edge.** Working back from +3.1 bps net against 10 bps of
   round-trip friction, gross is about 13 bps per trip: friction takes roughly three quarters.
   Under the handbook fee schedule (C) the net figure falls again, to +1.1 bps.
3. **Frequency is therefore the wrong lever.** More trades multiply a 13 bps gross edge against
   a 10 bps cost. A day-trading variant of this book would need roughly double the gross edge
   per trip before the extra trades turned positive. That is the measured reason the brief's
   intraday suggestions were declined, not a stylistic preference.
4. **The stop is the largest single drag.** Rebalance exits add +$56,535 across 1996 trips
   (avg +$28.32); 1555 trailing-stop exits give back -$48,518 (avg -$31.20, 44% of all trips,
   37.6% win rate). Deleting the stop lifts expectancy to +$5.94 and the profit factor to 1.16 —
   and still leaves Sharpe 0.42, below the 0.70 gate. Deleting a risk control to improve a
   metric is not a candidate for trading, as the table above already notes.

Eight sessions at this rate is about 14 round trips, roughly **+$32 expected on $100,000**,
against a daily swing of about **+/-$350**. The edge is real and an order of magnitude smaller
than one day's noise — which is why the window's return is closer to a coin flip than a forecast,
and why the other 75% of the score is where the work pays.

## What raising the risk budget does (measured 2026-11-17)

Asked whether to take more risk for the event-heavy competition week. Three profiles, same
bars, same code path. `stop` is `strategy.exit.max_stop_loss_pct_nav` — the most a single
stop-out may cost, which also caps position size. "8-session" columns are the distribution
over all overlapping eight-session windows in the sample (n=1973).

| Profile | Total | Vol | Sharpe | MaxDD | Avg gross | Expectancy/trip | Worst 8 sess | Best 8 sess | P(>+3% in 8) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| current: 8% target, 0.75% stop, top4 / 25% | +8.0% | 5.6% | 0.20 | -11.4% | 43% | **+$2.26** | -4.34% | +4.48% | 0.3% |
| mid: 12% target, 1.10% stop, top4 / 30% | +7.8% | 7.3% | 0.17 | -15.3% | 55% | +$2.17 | -4.55% | +6.12% | 1.0% |
| max: 14% target, 1.40% stop, top3 / 33% | +4.2% | 8.1% | 0.11 | -21.4% | 55% | +$1.59 | -4.71% | +6.79% | 1.9% |

**More risk does not produce more edge here.** Doubling the risk budget raises realised volatility
by 45%, nearly doubles the maximum drawdown, cuts Sharpe by 15-45% and *lowers* total return,
while expectancy per trip falls as well. The reason is structural: the edge is ~+3 bps per trade
and does not scale with position size, but the stop-out and the friction do. Raising the risk
budget buys a wider right tail (P(>+3% in eight sessions) rises from 0.3% to 1.9%) by paying for
it in drawdown and in the risk-adjusted metric the competition scores.

Two facts behind the numbers, worth separating:

- **The book runs below its own target.** Realised volatility is 5.6% against an 8% target,
  because two clips bind before it does: the 25% single-name cap and the 0.75%-of-NAV stop
  budget. Average gross exposure is 43%, not 100%. So "more risk" partly means *restoring the
  risk the strategy already intends*, not adding a new appetite — and even that lowers Sharpe
  (0.20 to 0.17), because the extra return does not arrive.
- **Gap risk is not in these numbers.** The trailing stop is evaluated on daily bars; a market
  that gaps through it fills at the open. On a single-stock catalyst day (an index member printing
  after the close) the 0.75%-per-position budget is an intention, not a guarantee. Concentration
  into such a date raises exactly the loss the budget cannot cap.

## Signal information coefficient (20-session forward return)

| Score | IC |
| --- | --- |
| ours r/vol | -0.119 |
| r60 | -0.188 |
| r20 | -0.167 |
| 12-1 | +0.014 |
| sma distance | -0.225 |
| r5 reversal | +0.159 |

All momentum scores are negative and short-horizon reversal is positive, so the failure is in the strategy family, not in the score implementation: the same period rewards mean reversion on this 18-ETF universe, not cross-sectional momentum.

For scale, the fully cost-free, stop-free, drift-free version of the same book returns 48.6% (Sharpe 0.81) — that number is a ceiling reached only by deleting three risk controls, and it is not a candidate for trading.
