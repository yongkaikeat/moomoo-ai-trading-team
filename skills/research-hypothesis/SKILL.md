---
name: research-hypothesis
description: >-
  Run a pre-registered strategy-research loop from hypothesis through implementation,
  in-sample and holdout evaluation, comparative reporting, and a recommendation to the
  operator. Use for every proposed signal, strategy family, or material strategy change.
version: 1.1.0
---

# Research a strategy hypothesis

Treat every hypothesis as a falsifiable experiment. Freeze the claim and evaluation
protocol before inspecting results, reuse the production risk stack, and report a miss as
a miss. Passing research permits a recommendation to the operator only; it never authorizes
trading.

## 1. Pre-register before code or backtests

Create a dedicated pre-registration document, modeled on `docs/V2_PREREG.md`, and commit
it before implementing the strategy or running its backtest. Record the commit hash in the
research report. Stop if the document or its pre-implementation commit is missing.

The pre-registration must contain:

- hypothesis and economic rationale;
- exact signal formula, lookback, ranking direction, filters, tie-breaking, and timing;
- fixed universe and data source;
- inherited components: sizing, hedge, gate, costs, execution assumptions, and risk stack;
- in-sample start/end dates;
- untouched holdout start/end dates;
- primary metric and exact pass threshold;
- secondary metrics and guardrails, including drawdown and turnover;
- live-strategy comparator and comparison method;
- treatment of missing data, fees, slippage, and corporate actions;
- permitted implementation corrections versus forbidden parameter changes;
- explicit outcomes: pass, fail, or invalid experiment.

After this commit, never change the hypothesis, periods, thresholds, or parameters in
response to a result. A genuinely new specification requires a new pre-registration and a
new experiment identifier.

## 2. Implement behind a selector

Add the strategy behind a configuration selector. Keep the current live strategy as the
default. The new strategy may define signal computation and selection, but must reuse the
existing sizing, hedge, risk monitor, pre-trade gate, execution assumptions, and backtest
engine.

Required implementation evidence:

- deterministic tests for signal direction, ranking, filters, and insufficient history;
- dispatch tests proving both the live and candidate selectors reach the intended code;
- no candidate-specific relaxation of gate or risk checks;
- no edits to pre-registered parameters after seeing performance;
- a green full test suite before evaluation.

## 3. Evaluate in-sample

Run the candidate and live strategy on the exact pre-registered in-sample period with the
same universe, data, costs, and risk assumptions. Save commands, configuration selector,
code commit, data cutoff, and results.

Report at least total return, annualized return, volatility, Sharpe, maximum drawdown,
turnover, order count, exposure, and gate verdict. Do not declare success yet: the holdout
remains untouched.

## 4. Evaluate the holdout once

Run the unchanged candidate on the exact pre-registered holdout period with the same
parameters and machinery. Compare the primary metric and every guardrail directly with
the frozen criteria.

Evaluation protocol:

1. `pass` only when the primary threshold and every mandatory guardrail pass in holdout;
2. `fail` when any mandatory criterion misses, even if in-sample results are strong;
3. `invalid` only for a documented data or implementation defect that affects the frozen
   experiment; fix the defect without changing the hypothesis, then rerun both periods;
4. never move the holdout boundary, tune on holdout, substitute a friendlier metric, or
   average away a failed criterion;
5. preserve all failed results and label them plainly.

## 5. After a pass: a recommendation, not a deployment

The live shadow runner was retired on 2026-11-19 (`reports/DECISIONS.md` row 5), so there
is no shadow to deploy to. A pass allows a written recommendation to the operator. Only the
operator changes the live strategy, with the gate re-run and the decision recorded in
`reports/DECISIONS.md`.

If a shadow is ever rebuilt for observation, it must:

- use a dedicated virtual ledger with an explicit starting balance;
- use dedicated state, risk state, target weights, kill latch, decisions, fills, and equity
  history;
- use the same signal selector, sizing, hedge, monitor, and gate as evaluated;
- consume the live session's captured bars and quotes, without a second trading path;
- simulate approved fills at the documented price and label every fill and equity series as
  simulated;
- mark positions to current quotes each session;
- run after the live session so it cannot alter the live plan;
- keep its kill latch independent from the live latch;
- expose no real order-placement capability.

The shadow adapter must not advertise `place_order`, must refuse direct calls to
`place_order`, and must reject construction with any real or order-capable broker adapter.
An explicit automated test proving that refusal is mandatory. Never add credentials,
account ids, or a network order client to the shadow scope.

## 6. Write the comparative research report

Create one report for the experiment with this structure:

1. experiment id, title, status, pre-registration path, pre-registration commit, code
   commit, and data cutoff;
2. frozen hypothesis, signal definition, parameters, periods, and pass/fail criteria;
3. implementation summary and proof that production sizing, hedge, gate, costs, and risk
   were reused;
4. in-sample table: candidate versus live strategy;
5. holdout table: candidate versus live strategy;
6. criterion-by-criterion verdict with observed value, threshold, and pass/fail;
7. robustness and data-quality notes that do not introduce post-hoc tuning;
8. the recommendation, and what the operator must decide;
9. conclusion: pass, fail, or invalid, followed by the permitted next action;
10. reproducibility commands and artifact paths.

The comparison table must use identical columns and assumptions for both strategies.
Distinguish statistical evidence from narrative rationale. Include losing and failed
variants rather than selecting only favorable runs.

## Completion gates

The loop is complete only when all are true:

- pre-registration predates implementation and backtesting;
- implementation and full tests are green;
- in-sample and holdout use frozen parameters;
- the report evaluates every pre-registered criterion;
- failed criteria are reported as failures;
- if a shadow was rebuilt: its files are isolated from live files, and its
  order-placement refusal test passes;
- no live strategy selector or trading authorization changed.

Stop and ask if a requested action would rewrite the pre-registration, inspect or tune on
holdout before the frozen in-sample run, weaken a gate, share live state with shadow state,
or give the shadow any real order-placement capability.
