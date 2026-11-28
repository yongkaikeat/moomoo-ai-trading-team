# V2 Five-Day Reversal Research

## Pre-registration and method

The hypothesis and success criteria were committed before these results in commit `7c9454a` (`2026-11-17T08:08:35Z`). This report does not change `docs/V2_PREREG.md`.

- In-sample: 2019-01-01 through 2026-11-17; 1,980 available sessions (2019-01-02 through 2026-11-16).
- Holdout: 2010-01-01 through 2018-12-31; 2,264 available sessions (2010-01-04 through 2018-12-31).
- Data: cached Yahoo adjusted daily OHLC, used for research only, with a one-year warmup.
- v1: existing 20/60-session volatility-adjusted momentum ranking.
- v2: negative five-session return ranking; the same eligible universe, top four, SMA50 trend filter, SPY SMA100 regime filter, sizing, hedge sleeve, padding, and exits as v1.
- Execution: signal at the close and fill at the next open, whole shares.
- Costs: 5 bps per side price impact plus handbook fees of $0.99 per order and $0.000166 per share sold, capped at $8.30 per trade.

The in-sample v1 result reproduces the existing handbook-fee variant C: 2.7% total return, 0.09 Sharpe, -12.6% maximum drawdown, and 5,149 trades.

## Results

| Strategy | Period | Total return | Sharpe | Max drawdown | Trades |
| --- | --- | ---: | ---: | ---: | ---: |
| v1 momentum | In-sample | 2.7% | 0.09 | -12.6% | 5,149 |
| v1 momentum | Holdout | 12.6% | 0.27 | -17.0% | 5,471 |
| v2 five-day reversal | In-sample | -27.5% | -0.74 | -30.8% | 6,760 |
| v2 five-day reversal | Holdout | -30.5% | -0.74 | -31.0% | 7,750 |

## Signal information coefficient

IC is the pooled correlation between each score and 20-session forward return on cross-sections sampled every 20 sessions. Each observation requires 260 prior sessions, matching the in-sample methodology in `reports/DIAGNOSIS.md`. A member without a bar on the first benchmark session of a year is excluded from that year's IC cross-sections.

| Strategy score | In-sample IC | Holdout IC |
| --- | ---: | ---: |
| v1 momentum | -0.119 | -0.102 |
| v2 negative five-session return | +0.159 | +0.183 |

The reversal score has positive IC in both periods, but the complete tradable strategy loses money in both periods. Positive rank information did not survive the unchanged portfolio construction, exits, and transaction costs. The v2 run also traded more frequently: 6,760 versus 5,149 in-sample trades and 7,750 versus 5,471 holdout trades.

## Holdout data availability

No unavailable ETF was backfilled or replaced:

| Member | First cached session | Holdout treatment |
| --- | --- | --- |
| XLRE | 2015-10-08 | Unavailable before inception; insufficient indicator history kept it out until 2016. |
| XLC | 2018-06-19 | Unavailable before inception; usable only after its required indicator history accrued late in 2018. |
| SGOV | 2020-06-01 | Absent for the entire holdout; unavailable as the first padding/cash-proxy choice, leaving IEF as the configured fallback. |

All other configured members have cached history from the 2009 warmup onward. In annual terms, XLRE, XLC, and SGOV were unavailable in 2010-2014; XLRE was only partially available after October 2015; XLC and SGOV were unavailable in 2016-2017; XLC was partially available after June 2018; and SGOV remained unavailable throughout.

## Pre-registered verdict

The v2 holdout criteria required both:

1. Sharpe ratio at least 0.70: **FAIL** (-0.74).
2. Maximum drawdown no greater than 12%: **FAIL** (31.0%).

**Overall verdict: FAIL.** The five-day reversal strategy fails both pre-registered holdout criteria. It is not a promotion candidate, and the criteria or implementation were not changed after observing the result.

## Limitations

The backtest assumes full fills at the next open and does not model the handbook's 20x-volume matching ceiling or partial fills. Yahoo data is research-only; Moomoo simulation records remain authoritative for live activity. These limitations do not rescue the result: v2 misses the Sharpe threshold by 1.44 and exceeds the drawdown ceiling by 19.0 percentage points.

## Addendum, 2026-11-19: the live shadow is retired

The live shadow ran v2 on the live session's prices from 2026-11-17, with simulated fills and no
orders. Its own data-integrity kill switch engaged at 2026-11-17 17:28 UTC+8 (`K_missing_bar`), and
it stayed in cash at $99,957.78 for 68 of its 69 marks. On 2026-11-19 the operator retired it
(`reports/DECISIONS.md` row 5): the holdout verdict above was already final, so the shadow could not
change it. Its six simulated fills and every mark stay in `logs/shadow_v2/` and `state/shadow_v2/` as
evidence; nothing writes there now. The backtest that produced the verdict
(`strategy/reversal.py`, `backtest/run.py`) is unchanged and still reproduces it. This addendum
adds to the report; the pre-registration and the verdict are not edited.
