---
name: diagnose-performance
description: >-
  Attribute a backtest result to costs, churn or signal quality using one-setting-at-a-time
  variants and cross-sectional information coefficient. Use when a number moves, when the
  gate fails, or before proposing a strategy change. Never turns a diagnostic into a
  config change.
version: 1.1.0
---

# Diagnose performance

Answers "why is the number what it is" with attribution, not with a new parameter.
Every variant runs the same code on the same bars with exactly one setting overridden
in memory; `config.yaml` is never written.

Commands use `python3`, the interpreter in a QCA sandbox. On the laptop, run them with `.venv/bin/python`.

## Steps

1. **Re-establish the target.** The gate verdict is variant B and nothing else:

   ```bash
   sed -n 1,12p reports/BACKTEST.md
   ```

2. **Run the attribution.** Variants: no slippage, handbook fees, no stops, no drift
   rebalance, and the combined "no stops+drift+slip" ceiling.

   ```bash
   python3 -m tools.diag_bt
   ```

   This prints the variant table, the IC block, and rewrites `reports/DIAGNOSIS.md`.

3. **Read the gap in fixable order.** Cost first, churn second, signal last. Each row
   must move the number by an amount explainable by what it removed.

   ```bash
   sed -n 1,45p reports/DIAGNOSIS.md
   ```

4. **Check the ranking has any edge at all** before blaming execution:

   ```bash
   grep -n "Signal information coefficient" -A 10 reports/DIAGNOSIS.md
   ```

5. **Report** the baseline, the largest single contributor, and whether the residual is
   signal or plumbing. A negative IC is a research finding, not a bug to patch.

## Current reading (2026-11-17)

| Variant | Total | Sharpe |
| --- | --- | --- |
| B baseline | 8.0% | 0.20 |
| no slippage | 22.2% | 0.49 |
| handbook fees | 2.7% | 0.09 |
| no stops | 22.2% | 0.42 |
| no drift rebalance | 3.6% | 0.11 |
| no stops+drift+slip | 48.6% | 0.81 |

Findings: costs are structural at 64x annual turnover; the trailing stops and the 2%
drift rebalance each cost more than they save; and the cross-sectional IC of the score
is negative (`r/vol` -0.119, `sma distance` -0.225, `r5 reversal` +0.159). Only the
combined ceiling clears the gate, and it clears it by **deleting three risk controls** —
so it is a ceiling, not a candidate.

## Rules of evidence

- One setting changes per run. A variant that differs by two things attributes nothing.
- The ceiling variant is labelled a ceiling in every document. Never quote it as the
  strategy's performance.
- Diagnostics are read-only with respect to `config.yaml`, `strategy/` and `risk/`.
- Re-running after a code change and getting identical numbers is the expected result
  when the change is neutral; a moved number needs an explanation before it is believed.

## Stop and ask when

| Signal | Why |
| --- | --- |
| a diagnostic variant would pass the gate | the gate is failed by risk controls, so passing means removing them; that is a design decision for the operator |
| IC changes sign when the horizon changes | the ranking is unstable; do not claim an edge from one horizon |
| a variant moves a number it should not touch | the override leaked, or the change was not the one claimed |
| the fix for a finding is a parameter value | that is tuning to pass, which the brief forbids |
