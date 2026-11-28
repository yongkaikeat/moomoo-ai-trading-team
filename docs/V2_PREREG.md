# V2 Pre-Registration: Five-Day Reversal Hypothesis

Pre-registered: 2026-11-17T08:07:43Z

Commit timestamp is evidence. This file must not be edited after results exist; add an addendum instead.

## Hypothesis

The five-day reversal signal (IC +0.159 on the 2019–2026 sample per `reports/DIAGNOSIS.md`) may outperform the cross-sectional momentum signal (IC −0.119 on the same sample) as a portfolio selection criterion.

## Signal Definition

Rank the same eligible universe on **negative 5-session return** (that is, buy recent losers). Select the top 4 names. Everything else is identical to the live momentum strategy:

- Same inverse-volatility sizing with 60-session covariance
- Same 8% annualized volatility target
- Same per-name cap (25%), position count cap (5), and gross cap (100% risk-on, 30% risk-off)
- Same SH hedge sleeve (15% cap, 0.75% stop budget, 2.5x ATR, disabled at 1% cumulative loss)
- Same trailing-stop exits (2.5x ATR(14))
- Same trend filter (SMA50) and regime filter (SPY SMA100)
- Same three-ticker floor padding (SGOV, IEF at 5% each)
- Full risk gate stack (all 29 order checks plus P1–P4 plan checks)

## Success Criteria

Evaluate the strategy on the **holdout period** with 5 bps per side transaction costs and handbook fees ($0.99 per order plus $0.000166 per share sold, capped at $8.30 per trade):

1. Holdout Sharpe ratio ≥ 0.70
2. Holdout maximum drawdown ≤ 12%

Both conditions must be met. A failure is reported as a failure.

## Periods

- In-sample: 2019-01-01 to 2026-11-17 (the period where the reversal IC was measured)
- Holdout: 2010-01-01 to 2018-12-31

Universe members without price history in a given year are excluded that year. The exclusions will be documented in `reports/V2_RESEARCH.md`.

## Methodology

The v2 strategy will be implemented as `strategy/reversal.py`, selectable via a `strategy.name` config key (default: `momentum`). It will reuse the existing sizing, hedge, gate, and backtest engine unchanged. No momentum code path will be modified.

Results for both v1 (momentum) and v2 (reversal) will be computed on both in-sample and holdout periods and compared against these pre-registered criteria.
