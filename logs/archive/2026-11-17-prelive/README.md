# Archived: pre-live records, 2026-11-17

Everything here was produced **before** the broker was pointed at a legitimate account, and
none of it is a competition result. It is kept because it is the only evidence that the
account guard fired on a real broker instead of on a mock.

## What the two equity rows are

`equity.csv` has two rows for session 2026-11-16, both from dry runs:

| Row | `nav` | `kill` | What it was |
| --- | --- | --- | --- |
| 1 | 100,000 | False | mock broker (`python -m tools.run_session`) — a rehearsal, not the competition |
| 2 | 1,000,000 | True | live MCP dry run against account 4866255 "US Margin Account [Paper Trading]" |

Row 2 has `day_pnl_pct = 9.0` (+900%). **That number is an artifact, not a return.** The
state store carried `day_start_nav = 100,000` and `peak_nav = 100,000` from row 1 and the
live account happened to hold 1,000,000. No position was ever opened: both rows show
`gross = 0`, `positions = 0`.

Had the next run been against a real 100,000 competition account, it would have inherited
`peak_nav = 1,000,000`, read a −90% drawdown and tripped `M4` on its first session. That is
why `strategy/state.py` now carries `account_id` and `rebase_for_account()`, and why the
next run against any such account re-bases instead of inheriting; see
`tests/test_state_scope.py`.

## Why the kill switch fired

`incidents.jsonl` holds one incident: `K_not_competition` at 2026-11-17T11:20:21+08:00.
`risk/monitor.py` compares the broker account label against
`account.competition_account_label`. "US Margin Account [Paper Trading]" is not
"Qoder AI Trading Agent Challenge Paper Trading Account VC", so the monitor cancelled
nothing (there was nothing open), flattened nothing (there was nothing held), paused
schedules and latched the kill switch. That is the designed behaviour, not a fault.

**The latch is still engaged.** `state/kill_state.json` was deliberately *not* archived:
it is live control state, and its `reason` field still reads `K_not_competition` with an
empty `resets` list. The incident record that justified it now lives in this folder, so
read the two together.

## Files

| File | Why it is here |
| --- | --- |
| `equity.csv`, `decisions.jsonl`, `incidents.jsonl` | the two rows above, the 10 decisions behind them, the one incident |
| `session_result.json` | still the **mock** run's payload — the live run wrote no JSON |
| `strategy_state.json`, `risk_state.json`, `target_weights.json` | live state carrying `peak_nav = 1,000,000`, `version: 1` (pre-`account_id`) |
| `session-2026-11-16.md` | report generated from those logs before they were archived |

## What is *not* here

`logs/backtest_equity.csv` and `logs/backtest_summary.json` stayed in `logs/`: they are the
2019-2026 backtest, unaffected by any of this, and still the source of the gate verdict
(**FAIL**, Sharpe 0.20 against a 0.70 threshold).

## How to read this folder later

Do not splice these rows into a competition record. If you ever need a combined view, treat
row 1 as a mock and row 2 as an account-identity test with zero exposure, and discard their
P&L columns entirely.
