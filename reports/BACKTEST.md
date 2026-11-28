# Backtest report

- Window: **2019-01-01 to 2026-11-17** (1980 sessions)
- Data: yahoo_chart_api (Free public source, backtesting only. Adjusted OHLC (splits and dividends).) — backtesting only; live marks come from the Moomoo MCP, whose records prevail (handbook §11).
- Execution model: signal at the close, fill at the next open, whole shares. Variant B charges 5 bps per side as price impact, applied once to the fill price. Variant C adds the handbook platform fee ($0.99 per order plus $0.000166 per share sold, capped at $8.30) on top of the same impact.
- Stops: 2.5 x ATR(14) trailing, checked against the session low and the open (gap-downs fill at the open).

## Gate

Gate thresholds: Sharpe >= 0.70, max drawdown <= 12%, evaluated on variant B.

**Verdict: FAIL** — Sharpe 0.20 < 0.70

## Results

| Variant | Total | CAGR | Vol | Sharpe | Sortino | MaxDD | Calmar | Turnover |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A. Core, no hedge sleeve | 6.7% | 0.8% | 5.6% | 0.18 | 0.24 | -11.4% | 0.07 | 63.73x |
| B. Core + hedge sleeve (gate candidate) | 8.0% | 1.0% | 5.6% | 0.20 | 0.28 | -11.4% | 0.09 | 64.30x |
| C. Core + sleeve, handbook fees | 2.7% | 0.3% | 5.6% | 0.09 | 0.12 | -12.6% | 0.03 | 64.29x |
| D. Core + sleeve + live risk overlay | -2.6% | -0.3% | 1.8% | -0.18 | -0.24 | -5.2% | -0.06 | 8.81x |
| SPY buy & hold | 231.4% | 16.5% | 19.2% | 0.89 | 1.26 | -33.7% | 0.49 | 0.00x |

Variant B total return 8.0%, 1980 sessions, hit rate 47.1%, worst day -1.75%, best day 1.37%.

## Hedge sleeve

Adding the sleeve changed Sharpe by +0.03 and max drawdown by +0.03%. It makes the strategy worse on at least one of those measures, which per the brief must be raised before the sleeve is kept.

Sleeve realised P&L: USD -1,048. Stop-outs: 1035. Entry blocks: 345. Correlation caps: 121.

## Caveats

- live-only overlays (daily-loss halt, drawdown ladder, underperformance halt) are excluded from this return series; see docs/RISK.md §4 for why
- Backtest fills assume the entire order fills at the open; the handbook's 20x volume matching rule and partial fills are not modelled. Live partials are handled in execution.
- The window is 2019-2026, which includes two regime breaks. Results after 2026-11-16 are out of sample with respect to the competition window.
- Where the gate fails, `reports/DIAGNOSIS.md` decomposes the result into cost, stop churn and signal information coefficient, one setting at a time.

## Trades

5138 trades in variant B, USD 51,990,987 notional.
