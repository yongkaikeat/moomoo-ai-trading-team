# Strategy

Volatility-targeted cross-sectional momentum on an 18-ETF universe, with a downside
hedge sleeve and a risk-on/risk-off regime switch. Every number below is read from
`config.yaml`; this document explains why those numbers exist and what would make
them wrong.

## 1. Thesis

Three claims, each falsifiable:

1. **Trend persists at the sector and asset-class level over 1-3 months.** Ranked on
   risk-adjusted 20- and 60-session returns, the strongest ETFs keep outperforming
   for weeks. This is the classic cross-sectional momentum result, and it is the claim
   the evidence in §9 rejects for this window.
2. **Equalising risk beats equalising capital.** Inverse-volatility weights scaled to
   an 8% annualised portfolio vol stop one high-beta sector from dominating the book,
   and they make the strategy's drawdown comparable across regimes.
3. **A small tail hedge is cheaper than the drawdown it prevents.** In risk-off, SH
   (1x inverse S&P 500) is held inside a hard 15% NAV cap and a 0.75% NAV stop budget,
   so the worst case is bounded and known in advance.

Claim 3 is measurable on its own terms: the sleeve must improve Sharpe or drawdown.
It currently does neither (§9), which is recorded rather than papered over.

## 2. Universe and eligibility

18 ranked ETFs: SPY, QQQ, IWM, DIA, five sectors plus XLRE/XLC, TLT, IEF, GLD.
SGOV is the cash proxy; SH is the hedge. Nothing outside `universe.trading_symbols`
can be ordered — the gate rejects it on `O1`.

Eligibility is applied every rebalance, not once:

| Test | Threshold | Source |
| --- | --- | --- |
| Share price | >= USD 1.00 | handbook §2, applied to ETFs as an internal extension |
| Market cap / AUM | >= USD 500m | handbook §2, AUM as the ETF proxy; internal extension |
| History | 60 sessions for covariance, 20 for vol, 14 for ATR | internal |
| Trend | close > SMA50 | internal |

An ineligible name is **dropped**, never replaced by the next-ranked name with worse
quality. `config.yaml: eligibility.drop_ineligible_instead_of_padding`.

## 3. Signal

```
score = mean( r20 / vol20 , r60 / vol20 )
```

where `r20`/`r60` are simple returns over 20 and 60 sessions and `vol20` is the
annualised realised volatility of daily returns over 20 sessions. Dividing by vol is
what turns raw return into risk-adjusted momentum; without it the ranking is a
leveraged bet on whatever moved most.

Selection:

1. Regime gate: if SPY's close is at or below its 100-day SMA, the book is **risk-off**.
2. In risk-off, only `defensive_eligible` members (TLT, IEF, GLD, SGOV) may be held,
   and total gross is capped at 30% NAV.
3. In risk-on, every eligible name competes; take the top 4.
4. If fewer than 3 tickers survive, pad with SGOV then IEF at 5% NAV each, so the book
   is never a single-name bet while it is invested. If nothing survives, hold cash —
   all-cash is legal, and the handbook sets no minimum-ticker rule (`docs/COMPETITION_RULES.md` D5).

## 4. Position sizing

1. Inverse-vol weights across the selected names.
2. Scale the vector so the estimated portfolio vol — 60-session covariance — equals
   `target_annual_volatility` (8%).
3. Clip any single weight at 25% NAV (the handbook allows 40%; we take 25%).
4. Never re-lever after clipping: a haircut means the book runs below 8% vol, not that
   the remaining names get bigger.
5. Size in whole shares against the **limit price the gate will charge**, floor, not
   the mid. This is not a detail: floating at the mid put a 100%-gross plan 10 bps over
   the cash line, and put the hedge 0.015% over its 15% cap.
6. **Ticker floor.** Any invested book holds at least three distinct tickers, counting the
   hedge sleeve (`competition_rules.min_distinct_tickers`, gate check `P2`). If the momentum
   sleeve plus the hedge would leave fewer, the planner pads with `SGOV` then `IEF` at 5% NAV
   each, inside the risk-off gross cap. A book that is entirely in cash is never padded: the
   floor is a condition on being invested, not a reason to invest.

## 5. Hedge sleeve

| Rule | Value |
| --- | --- |
| Instrument | SH, the only inverse product permitted (`internal.only_inverse_product`) |
| When | regime is risk-off, and the sleeve is not disabled |
| Size | `min(15% NAV, 0.75% NAV / (2.5 x ATR%))` — whichever binds first |
| Exit | regime flips to risk-on; trailing stop; or cumulative sleeve loss >= 1% of starting NAV, which disables the sleeve for the rest of the window |
| Coexistence | never held alongside an equity ETF (`P1`) |

SH resets daily. A multi-day holding tracks -1x the *daily* return, not -1x the
cumulative return, so the sleeve is a hedge against the next few sessions, not a
short position. That is why it is capped at 15% and carries a hard loss budget rather
than being scaled up when the regime looks worse.

## 5A. AI risk overlay

The AI risk overlay was added on 2026-11-17, mid-competition-window, and has not been
tested by the backtest. It is therefore constrained to be risk-reducing only: it may
scale every target weight down and block new entries in named symbols, but it cannot
increase a position, add a symbol, delay a stop, or block a sell or hedge-sleeve exit.

The planner reads `state/overlay.json` (or the active configured state directory). A
missing, invalid, or expired file defaults to no effect: multiplier 1.0 and no blocked
entries. Every run records the applied/default decision, and maintains a non-executing
shadow no-overlay book in `logs/shadow_no_overlay.jsonl` for later comparison.

## 6. Exits

- **Trailing stop:** 2.5 x ATR(14) below the highest close since entry, checked against
  the session low. A gap through the stop fills at the open, not at the stop price.
- **Stop budget:** a single stop may not risk more than 0.75% of NAV, which caps
  position size on high-ATR names before the trade exists.
- **Membership exit:** a name that falls out of the selection is sold at the next
  rebalance, not held "until it recovers".
- **Hedge first:** on a flip to risk-on, SH is sold before any equity is bought, so the
  book never holds both (`P1`) even for one order.

## 7. Rebalance cadence

Checked at 10:00 ET each session. A rebalance is triggered by any of: a membership
change, a hedge state change, any weight drifting more than 2% of NAV from target, or a new or
changed approved cut (`rebalance_multiplier` in the strategy state; a person's decision, not price noise).
Otherwise the book is left alone. This is deliberately not a daily rebalance: at 5 bps
per side, turnover is the dominant cost (§9).

## 8. End of window

The handbook ranks on the final regular-session close and excludes after-hours trades that
day; 27 November is a 13:00 ET early close. The plan was a flatten at 12:30 ET. On 26 Nov the
operator dropped it (`strategy.end_of_window.flatten_enabled: false`): the book is held through
the close, and the value at it is the competition result, which the dashboard marks. The runs
then go on as a demo, outside the competition, until the 10 Dec close.

## 9. What the evidence actually says

Backtest 2019-01-01 to 2026-11-17, 1980 sessions, 5 bps per side, fills at the next
open. Full tables in `reports/BACKTEST.md` and `reports/DIAGNOSIS.md`.

| Variant | Total | Sharpe | MaxDD |
| --- | --- | --- | --- |
| A. Core, no hedge | 6.7% | 0.18 | -11.4% |
| **B. Core + hedge (gate candidate)** | **8.0%** | **0.20** | **-11.4%** |
| C. Core + hedge, handbook fees | 2.7% | 0.09 | -12.6% |
| SPY buy & hold | 231.4% | 0.89 | -33.7% |

The gate needs Sharpe >= 0.70. The strategy delivers 0.20. Three findings, in order of
size:

1. **Turnover eats the return.** 64x annual turnover at 5 bps a side is about 3.2% a
   year of friction. Setting cost to zero takes the run from 8.0% to 22.2%.
2. **The trailing stops lose money in this window.** Disabling them takes the same book
   from 8.0% to 22.2%, because 2.5 x ATR produces 1035 stop-outs in 1399 traded
   sessions on a 43% gross book.
3. **The ranking has no edge here.** Cross-sectional Spearman IC against 20-session
   forward returns is negative for every momentum score tested — ours -0.119, r60
   -0.188, r20 -0.167, SMA-distance -0.225 — while 5-session reversal is +0.159. The
   selected basket lags the universe mean by 0.25% per 20 sessions and beats SPY 46% of
   the time.

The third finding is the real one. Costs and stops are the amplifier; the sign of the
signal is the cause. Cross-sectional momentum does not pay on this 18-ETF universe over
this window, and no re-parameterisation of the same score changes that.

### The verdict stays FAIL; the operator overrode what to do about it

The gate is reported as **FAIL** in this document, in the README, in `reports/BACKTEST.md`
and on the deck, and it is not described as passed anywhere. What changed on 2026-11-17 is
the decision that follows from it: the operator chose to trade the accepted variant B,
unchanged, through the competition window.

- **Why.** An entry with no fills scores nothing on risk-adjusted return and produces no run
  history for the Cloud Agent criterion. Our own diagnosis puts expectancy at +3.1 bps per
  trip with a profit factor of 1.06 — near flat, not negative — and the risk stack bounds the
  loss: 0.75% of NAV per stop, a 5% peak-drawdown halt, a 15% hedge sleeve, cash never
  negative.
- **What did not change.** No parameter, threshold or universe member. Sharpe 0.20, max
  drawdown -11.4%, 1980 sessions, 5 bps per side — the same numbers this section reports.
- **Where it is recorded.** `backtest.gate.on_fail: operator_override` with its date and
  reason in `config.yaml`, and row 2 of `reports/DECISIONS.md`. Nothing in the code reads
  that key to relax a limit; it is provenance for a human choice, and the thresholds sit
  next to it unchanged.

## 10. Pre-registered invalidation

These were written before the run, not after:

- 60-session rolling IC of the score below zero at two consecutive quarterly reviews.
- Sleeve effect: if adding the sleeve lowers Sharpe **or** raises max drawdown, the
  sleeve is not kept. Measured: Sharpe +0.03, drawdown +0.03% worse. It fails this test
  on its own terms and is kept only because the strategy as a whole is not being traded.
- Realised vol outside 0.5x-1.5x the 8% target over a rolling 60 sessions.
- Turnover above 40x annualised with no corresponding IC.

## 11. Next hypothesis (not implemented, not parameter-tuned)

The IC table points the other way: short-horizon reversal is positive where momentum is
negative. A v2 would be a different strategy, not a different parameter — rank on 5-day
reversal within the same eligible universe, keep vol targeting and the risk stack, and
re-run the identical gate. It would need its own pre-registration and its own
out-of-sample holdout; a change made after seeing this result is not out-of-sample.

Until that decision is taken, the honest state of this repository is: the machinery is
verified, the strategy is not.

## 12. The organisers' playbook: what we took, what we declined

Slide 1 of the 2026-11-17 briefing ("Strategy Considerations for the 8.5-day window")
suggests four families. It is a menu, not a mandate. Each row records the decision and the
reason, so an omission reads as a choice rather than an oversight.

| Suggested | Stance | Reason |
| --- | --- | --- |
| ETFs: macro / index trend-following | **Adopted as the core** | SPY against its 100-day SMA sets risk-on/off; 20- and 60-day momentum rank the universe cross-sectionally; inverse-vol sizing to an 8% target (§§3-4) |
| ETFs: opening-range breakouts (ORB) | **Declined** | ORB is an intraday entry built from the first 30 minutes. This system decides on daily bars and has no intraday stream it has verified; claiming an intraday edge from a daily engine would be a story, not a test |
| ETFs: long/short sector pairs | **Declined (short leg)** | The short leg needs margin, and cash may never go negative (`K1`, `G11`). A pair with the short leg removed is a sector tilt, which the cross-sectional rank already produces |
| Stocks: catalyst reactions, intraday mean-reversion, shorting overextended names | **Declined** | The universe is ETFs. Single-name news is not in our data; mean-reversion is the §11 hypothesis, not an implemented result; shorting fails the same cash rule |
| Leveraged / inverse ETFs: intraday momentum, tactical hedging without borrow fees | **Half adopted: `SH` only** | The brief names inverse ETFs as a legitimate hedge with no stock-borrow fee, which is what the hedge sleeve does (§5). Leveraged 2x/3x products are declined: their daily reset turns a multi-day hold into a path-dependent bet the sizing does not model, and the gross cap already reaches the same exposure without them |
| Options: vertical spreads, iron condors, debit spreads | **Declined** | Eligible in the competition, excluded by our rules. No pricing model, greeks or chain handling is verified anywhere in this repo, and the gate carries no option checks. Adding them now would be unverified machinery presented as strategy |

What the menu does not settle is the question the backtest already answered: none of these
families has a positive measured edge here. Picking a different one would not fix that by
itself; it needs its own pre-registration and holdout (§11), which is the next piece of
work rather than a parameter to turn.

