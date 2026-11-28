# Moomoo x Qoder — an AI trading team with a person in the loop

A team of five AI agents on Qoder Cloud Agents runs a Moomoo paper portfolio of US ETFs for the
Moomoo x Qoder AI Agent Trading Competition. Each morning an AI research agent reads Moomoo's
economic calendar and news and recommends taking less risk, with its sources; a person approves
it in Slack, or nothing changes. Fixed Python rules decide every signal, size and order, and every
order has to pass `risk/gate.py` before it exists. Paper trading with virtual money: every result
is simulated and nothing here is investment advice.

**Status:** live on Qoder Cloud Agents since the cutover of 19 Nov 2026 (`AGENTS.md` §5), on the
competition paper account `5829882`. The backtest gate still **FAILS** (Sharpe 0.20 against 0.70,
[reports/BACKTEST.md](reports/BACKTEST.md)); trading runs under a dated operator override
([reports/DECISIONS.md](reports/DECISIONS.md) rows 2 and 4).

**Competition result** at the 27 Nov 2026 13:00 ET close: **$100,630.26, +0.63%**, against
−1.52% for the S&P 500 from the same $100,000 start. The submission, with the trading log, the
fills, the results and the demo, is in [submission/README.md](submission/README.md). The runs
continue as a demo until 10 Dec on the
[public dashboard](https://yongkaikeat.github.io/moomoo-dashboard/).

## Start here

| If you want to know | Read |
| --- | --- |
| how the whole system works, in plain words | [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md) |
| the five agents: live prompts, models, tools, skills, and how to reuse them | [agents/README.md](agents/README.md) |
| the eight reusable skills and how they are packaged and pinned | [skills/README.md](skills/README.md) |
| every script: what it does, who may run it, what it changes | [tools/README.md](tools/README.md) |
| the presentation deck, slide by slide | [slides/OUTLINE.md](slides/OUTLINE.md) |

## Quickstart

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

.venv/bin/python -m backtest.run --offline      # 2019-2026, four variants, writes reports/
.venv/bin/python -m tools.run_session           # one paper session: plan -> gate -> log (dry run)
.venv/bin/python -m tools.report                # reports/PERFORMANCE.md from the logs
.venv/bin/python -m tools.build_dashboard       # dashboard/index.html from the logs
.venv/bin/python -m pytest -q                   # the suite (count under Layout, below)
```

`--offline` reads `data/cache/*.csv` and never calls the network. Drop it to
refresh from the public chart endpoint (research only; see below).

Then open `dashboard/index.html` in a browser. It is a single static file with the
data inlined, so it works from `file://` with no server and no build step.

## Commands

| Command | Does | Writes |
| --- | --- | --- |
| `python -m backtest.run [--offline]` | four-variant backtest plus the gate verdict | `reports/BACKTEST.md`, `logs/backtest_*.{csv,json}` |
| `python -m tools.diag_bt` | one-setting-at-a-time decomposition and signal IC | `reports/DIAGNOSIS.md` |
| `python -m tools.run_session [--as-of DATE]` | one session through the real planner and gate | `logs/decisions.jsonl`, `logs/equity.csv`, `state/*.json` |
| `python -m tools.run_session --broker moomoo` | the same session against the live paper account (dry run) | same, plus MCP reads |
| `python -m tools.report [--session DATE]` | performance or per-session report | `reports/PERFORMANCE.md`, `reports/session-<date>.md` |
| `python -m tools.build_dashboard` | static dashboard | `dashboard/index.html` |
| `python -m tools.agent_local plan <deployment>` | map one QCA deployment to Qoder CLI 1.1.89 without running it | — |
| `python -m tools.agent_local gate` | require fresh Qoder-backed Docker E2E evidence for all six deployments | — |
| `python -m pytest -q` | the suite | — |
| `touch KILL` | engages the kill switch on the next evaluation | `logs/incidents.jsonl` |

The local E2E gate uses Qoder CLI 1.1.89 and `QODER_PERSONAL_ACCESS_TOKEN` from the gitignored
`.env`. Its saved evidence names the backend, CLI version and event-schema version; results from
before the migration are rejected. Only the operator runs `agent_local run` or `e2e`, inside an
approved schedule slot.

## Layout

```
config.yaml            every threshold, fee and universe member. No magic numbers in code.
settings.py            strict loader: a looser internal limit than the handbook is a startup error.
strategy/              signals, sizing, hedge sleeve, regime, state, deterministic order planner
risk/                  gate (per-order + plan), monitor (ladder), kill switch, journal, limit registry
broker/                adapter interface; mock broker; Moomoo MCP adapter + transport; ledger; runner
backtest/              data cache, event-driven engine, metrics, four-variant runner
tools/                 run_session, report, build_dashboard, diag_bt, moomoo_auth,
                       flatten_rehearsal, qca_runs, package_skills
tests/                 309 tests; every limit in risk/limits.py must be covered or the suite fails
agents/                agent templates (orchestrator, risk officer, execution, research, reporter)
skills/                SKILL.md workflows, including research and dashboard refresh
dist/skills/           reproducible QCA zip archives + upload/pin manifest
agent_config/          mcp_tools.json: the tool names read back from tools/list
docs/                  COMPETITION_RULES, STRATEGY, RISK, ARCHITECTURE, RUNBOOK, MCP_CAPABILITIES, QCA_DEPLOYMENT
dashboard/             template.html + generated index.html
slides/                14-slide evidence-backed presentation outline
logs/ reports/ state/  append-only evidence: decisions, fills, equity, incidents, reports
```

## How an order comes to exist

```
account + bars + quotes
      -> strategy.plan_session        (signals, sizing, hedge, exits; deterministic)
      -> risk.monitor.evaluate        (kill triggers, ladders, entries blocked)
      -> risk.gate.run                (29 per-order checks, threaded through a working book)
      -> risk.gate.check_plan         (P1-P4, plan-level consistency)
      -> broker.place_order           (only if every check passed and not a dry run)
      -> risk.journal                 (decision, fill, equity rows)
```

An agent can read any of these artefacts. It cannot add, resize, skip or reorder an
order: `strategy/engine.py` is the only module that creates one, and `broker/runner.py`
places only what the gate approved.

## Status

**Backtest gate: FAIL.** Gate needs Sharpe >= 0.70 and max drawdown <= 12%; variant B
delivers Sharpe **0.20** with max drawdown **-11.4%** over 2019-01-01 to 2026-11-17
(1980 sessions), against SPY at Sharpe 0.89 and +231.4%.

No parameter was tuned to move the number. The operator override changes the action after
the verdict, not the verdict itself. Two genuine defects were found and fixed before the
verdict was recorded — a cost
that was charged twice, and two sizing calculations that measured a position at the
mid while the gate charges the limit — and both are described in
[reports/DIAGNOSIS.md](reports/DIAGNOSIS.md) and [docs/RISK.md](docs/RISK.md).

**The gate is overridden, not passed.** On 2026-11-17 the operator decided to trade the
accepted variant B, unchanged, for the competition window, and to keep reporting the gate
as **FAIL** everywhere: an entry with no fills scores nothing on risk-adjusted return and
produces no run history for the Cloud Agent criterion, expected P&L is near flat by our own
diagnosis (+3.1 bps per trip, profit factor 1.06), and the risk stack bounds the loss. The
record is `backtest.gate.on_fail: operator_override` in `config.yaml` plus row 2 of
[reports/DECISIONS.md](reports/DECISIONS.md). Nothing in the code reads that key to relax a
limit, and no threshold moved.

**Moomoo MCP: connected, paper-only, and order-authorised.** The remote MCP at
`https://mcp.moomoo.com/mcp` answers (104 tools, OAuth + PKCE), and
`broker/moomoo_mcp_client.py` maps the seven required capabilities onto names returned by
`tools/list`. The grant includes `trade:write`; the dedicated challenge account appears as
*Moomoo x Qoder AI Paper Trading Agent Challenge* and is bound locally as `5829882`.
After the operator reset the historical `K_not_competition` latch, `A1`, `A2`, and `A3`
were clean. The backtest gate remains FAIL under the dated override.

The discarded pre-live dry runs remain under `logs/archive/2026-11-17-prelive/` and are
excluded from performance. Since the cloud cutover of 19 Nov, the QCA Memory Store holds the
competition journal, so `logs/` in this repository stops at the cutover. The copy of the store's
logs up to the 27 Nov cut-off is in [submission/logs/](submission/logs/): 19 fills and 1,483
decision rows.

**Rehearsing elsewhere, without touching the record.** `--broker moomoo --rehearsal`
remains an isolated proof path against one *declared* non-competition paper account: the
expected label is swapped in memory, rows go to `logs/rehearsal/` and `state/rehearsal/`
with their own kill latch, an undeclared `acc_id` is refused before a broker exists, and
orders are refused unless `account.rehearsal_orders_allowed` is true. Competition logs and
control state are never touched. See
[docs/RUNBOOK.md](docs/RUNBOOK.md) §0.1 and [reports/REHEARSAL.md](reports/REHEARSAL.md).

**Data.** Backtests use the public Yahoo chart endpoint, cached to `data/cache/`.
It is research only: handbook §11 says the simulation's own records prevail, so live
decisions must read marks from the Moomoo MCP.

## Rules this system must never break

- Paper only, and only the dedicated competition paper account (`A1`, `A2`).
- Long only, ETFs only, no leverage, no margin, no options; `SH` is the only inverse product.
- Cash, not buying power, must never go negative (`K1`).
- Limit orders only, inside 10 bps of mid, inside the permitted 04:00-20:00 ET session (`O3`, `O4`, `O6`).
- 12 executed orders a day internally, 200 is the handbook ceiling (`N1`, `N2`).
- No credentials in code, logs or prompts. No Reset Card, ever: a reset restores
  control state only, never virtual funds.
- The kill switch is manual-reset and stays engaged until a human clears it.

## Documentation

| Document | Read it for |
| --- | --- |
| [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md) | the whole system in plain words: the day, the AI team, the approval, the cloud, results |
| [docs/COMPETITION_RULES.md](docs/COMPETITION_RULES.md) | the handbook, transcribed, plus every divergence from the working brief |
| [docs/STRATEGY.md](docs/STRATEGY.md) | thesis, signal, sizing, hedge sleeve, exits, and what would invalidate it |
| [docs/RISK.md](docs/RISK.md) | every check, every preset, what each one costs, and the reset semantics |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | module boundaries and the determinism line |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | what to do at 09:40, what to do when the kill switch fires |
| [docs/MCP_CAPABILITIES.md](docs/MCP_CAPABILITIES.md) | what the Moomoo MCP must expose before anything goes live |
| [docs/QCA_DEPLOYMENT.md](docs/QCA_DEPLOYMENT.md) | how the agent runs on Qoder Cloud Agents: what to create, in what order, and what blocks it |
| [docs/EVIDENCE.md](docs/EVIDENCE.md) | cloud resource/run ids, credits, refusal transcripts and remaining evidence gaps |
| [AGENTS.md](AGENTS.md) | the agent roster, permissions, pinned versions and every change |
| [agents/](agents/README.md) | reference-ready agent templates, generated from the live configuration |
| [skills/](skills/README.md) | packaged workflows, including session, research and dashboard refresh |
| [tools/](tools/README.md) | every script, who may run it and what it changes |
| [slides/OUTLINE.md](slides/OUTLINE.md) | the submission deck, slide by slide |
