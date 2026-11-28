# Performance report

- Generated: 2026-11-17T16:41:46+08:00
- Source: `logs/equity.csv`, `logs/decisions.jsonl`, `logs/fills.jsonl`

## Current controls

- Kill switch: **clear**
- Schedules: **enabled**
- Competition execution is authorised for account `5829882`; rehearsal and mock rows remain outside this report.

## Competition window

- Window start: **2026-11-17**
- Sessions: **1** (2026-11-17 to 2026-11-17)
- NAV: **100,000.00** to **100,000.00** (+0.00%)
- Max drawdown: **0.00%**
- Best day: +0.00% on 2026-11-17; worst day: +0.00% on 2026-11-17
- Average gross exposure: 0.0%; halted equity writes: 0; historical equity writes with kill engaged: 2

## Weekly returns

Friday marks, per handbook §10.

| Week ending | NAV | Return |
| --- | --- | --- |
| 2026-11-17 | 100,000.00 | +0.00% |

## Risk activity

No incidents logged.

Gate vetoes: **12** (3 symbols)
- A3: 9
- O4: 9
- O6: 2

## Decisions by rule

| Rule | Count | Approved | Vetoed |
| --- | --- | --- | --- |
| risk.gate | 12 | 0 | 12 |
| P1 | 4 | 4 | 0 |
| P2 | 4 | 4 | 0 |
| P3 | 4 | 4 | 0 |
| P4 | 4 | 4 | 0 |
| state.account_scope | 1 | 0 | 0 |
| manual_reset_only | 1 | 0 | 0 |

## Fills

No fills logged. Every session so far has been a dry run.

## Backtest baseline

- Backtest window: 2019-01-02 to 2026-11-16 (1980 sessions)
- Sharpe **0.20** (gate needs 0.70), max drawdown **-11.40%** (gate allows 12%)
- Full comparison, including the cost and stop decomposition: `reports/BACKTEST.md` and `reports/DIAGNOSIS.md`.

## Archived, not counted

- `logs/archive/2026-11-17-prelive/` — its `README.md` says why
