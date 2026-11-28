---
name: run-backtest
description: >-
  Run the four-variant backtest over cached daily bars and produce the gate verdict. Use to
  re-establish the reported numbers, verify a code change did not move them, or after any
  change to strategy/ or risk/. Never tune a parameter to pass the gate.
version: 1.1.0
---

# Run the backtest

Four variants on identical data, one verdict:

| Variant | What it is |
| --- | --- |
| A | core strategy, no hedge sleeve, 5 bps/side |
| B | core + hedge sleeve, 5 bps/side — **the gate candidate** |
| C | core + sleeve, handbook fee schedule |
| D | core + sleeve + live-only risk overlay |

Commands use `python3`, the interpreter in a QCA sandbox. On the laptop, run them with `.venv/bin/python`.

## Steps

1. **Run offline.** The cache lives in `data/cache/*.csv`; offline mode never calls the
   network.

   ```bash
   python3 -m backtest.run --offline
   ```

   Exit code 0 means PASS, 1 means FAIL. A FAIL is a result, not an error.

2. **Read the verdict, then the table.**

   ```bash
   sed -n 1,30p reports/BACKTEST.md
   ```

   Gate thresholds: Sharpe >= 0.70, max drawdown <= 12%, evaluated on B.

3. **Sanity-check the plumbing** before believing any number:

   ```bash
   python3 -c "import json;d=json.load(open('logs/backtest_summary.json'));\
print({k:(v['metrics']['sharpe'],v['metrics']['max_drawdown'],v['trades']) for k,v in d.items()})"
   ```

   B and A must differ only by the sleeve. C must be worse than B (fees are positive).
   D must have far lower vol than B (the overlay truncates exposure).

4. **Refresh only when you mean to.** `--refresh` re-downloads and overwrites the cache;
   it changes every number. Do it deliberately and note the date.

5. **Report** the verdict in the first line, with the file that proves it.

## Rules of evidence

- One setting changes at a time. `tools.diag_bt` exists for exactly that; use
  `diagnose-performance` instead of adding flags here.
- Never report the best of several runs as "the result".
- Never edit `reports/BACKTEST.md` by hand; it is generated.
- A variant that passes only by deleting a risk control (no stops, no costs) is not a
  candidate. `reports/DIAGNOSIS.md` labels that ceiling explicitly.

## Known state (2026-11-17)

Verdict **FAIL**: B returns 8.0% total, CAGR 1.0%, vol 5.6%, Sharpe 0.20, max drawdown
-11.4%, turnover 64.3x, 5138 trades, 1035 stop-outs. SPY: +231.4%, Sharpe 0.89, max
drawdown -33.7%.

## Stop and ask when

| Signal | Why |
| --- | --- |
| a metric moved after a change that should not affect it | the change was not neutral, or the cache changed |
| `! missing data for [...]` | the window is incomplete; every number is suspect |
| the verdict flips after a parameter change | that is tuning to pass, and it is forbidden by the brief |
| variant C beats variant B | fees cannot be negative; the cost model is wrong |
