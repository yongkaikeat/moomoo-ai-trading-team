---
name: refresh-dashboard
description: >-
  Rebuild PERFORMANCE.md, the per-session report and dashboard/index.html from the logs.
  Use after a session, at the weekly review, or before showing the system to anyone. Reads
  logs, never writes them; index.html is generated and must not be hand-edited. In QCA the
  session command rebuilds and publishes the dashboard after each run.
version: 1.1.0
---

# Refresh the dashboard and reports

Three artifacts, one source of truth: `logs/`. The order matters, because the reports
are what a reader checks the dashboard against.

**In QCA** the session command (`tools.run_cloud_session`, Python) rebuilds the dashboard
from the run's logs and publishes it after every run. An agent does not rebuild or publish
it there; it reads the page or `logs/`. These steps are for the laptop.

Commands use `python3`, the interpreter in a QCA sandbox. On the laptop, run them with `.venv/bin/python`.

## Steps

1. **Reports first.** Both files are generated from `Journal`:

   ```bash
   python3 -m tools.report
   python3 -m tools.report --session 2026-11-16
   ```

   Writes `reports/PERFORMANCE.md` and `reports/session-<date>.md`.

2. **Then the dashboard.** It inlines the payload into a single file so it opens over
   `file://` with no server:

   ```bash
   python3 -m tools.build_dashboard
   ```

3. **Verify the payload actually parses.** A silent JSON error shows up as a blank page.

   ```bash
   python3 - <<'PY'
   import json, re, pathlib
   html = pathlib.Path("dashboard/index.html").read_text()
   raw = re.search(r'id="payload"[^>]*>(.*?)</script>', html, re.S).group(1)
   p = json.loads(raw)
   print("source", p["source"], "| live points", len(p["series"]),
         "| comparison series", len(p["comparison"]["series"]),
         "| gate", (p.get("backtest") or {}).get("verdict"))
   print("overlay decisions", len(p["overlay"]["history"]),
         "| fills", len(p["fills"]), "| incidents", len(p["incidents"]))
   PY
   ```

4. **Cross-check the two artifacts agree** on the number a reader will quote first:

   ```bash
   head -20 reports/PERFORMANCE.md
   grep -o 'gate [A-Z]*' dashboard/index.html | head -1
   ```

5. **Open it** (on the laptop).

   ```bash
   open dashboard/index.html
   ```

## What the dashboard is allowed to show

- `source=live`: at least one competition-window equity row exists. Headline figures come
  from the latest row on or after 2026-11-17; one session is explicitly a point, not a curve.
- `source=none`: no competition-window live mark exists. The page renders comparison
  placeholders rather than borrowing the historical backtest.
- The comparison chart reads live, no-overlay and SPY sources independently. A missing
  file produces an unavailable note, never a fabricated zero.
- The competition result is the value at the 27 Nov 13:00 ET close. After that time, a
  banner and a line on the graph show it, and the later points are labelled a demo that
  does not count.
- The overlay panel reads multiplier, blocked-symbol rationale and cumulative live-minus-
  no-overlay P&L from logs. The P&L difference stays pending until both books have marks.

Live-only fields (regime, hedge, cash, positions, gross, last plan) are suppressed when
no competition-window live mark exists.

## Rules

- `dashboard/index.html` is generated. Change `dashboard/template.html` instead, and keep
  the `__PAYLOAD__` placeholder exactly once — the build substitutes it.
- Reports are built from logs only. If a number is missing from the log, fix the logging
  in the same commit as the report code, never by typing the number into the page.
- The footer gate verdict comes from `logs/backtest_summary.json`; it is not a manual
  label. If it disagrees with `reports/BACKTEST.md`, the summary is stale — re-run
  `run-backtest`.

## Stop and ask when

| Signal | Why |
| --- | --- |
| the payload does not parse | the template or an f-string broke the JSON; nothing on the page is trustworthy |
| the page shows a comparison line with no source marks | missing files must render an unavailable note, not a fabricated series |
| headline NAV differs from the last row of `logs/equity.csv` | a state file is being trusted over the log |
| the footer verdict differs from `reports/BACKTEST.md` | re-run the backtest before showing either |
