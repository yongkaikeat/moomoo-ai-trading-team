# Scripts

Every script runs as `python -m tools.<name>` from the project folder (`.venv/bin/python`
locally, `python3` in the QCA sandbox). "Who" says who may run it: **cloud** means the Python
command a QCA agent is told to run, **operator** means a person in a terminal (several refuse
to run without one), **dev** means anyone working on the code.

## Trading

| Script | What it does | Who | Changes |
| --- | --- | --- | --- |
| `run_cloud_session` | one restart-safe cloud session: restore the state from the QCA store, check code and config hashes, read broker history, plan, gate, place only approved orders, save, post to Slack, upload the dashboard. `--restore-only DIR` copies the state read-only; `--news FILE` writes Moomoo's calendar and news, read-only. Dry run unless `--execute` | cloud (execution-trader) | the QCA store, orders through the broker |
| `run_session` | one session from the laptop (mock or Moomoo, dry run by default) | dev, operator | `logs/`, `state/` |
| `local_schedule.sh` | the laptop timetable used before the cloud cutover (every 15 minutes, 05:00-19:45 ET); retired, kept for the record | operator | `logs/`, `state/` |

## The AI's research and the person's approval

| Script | What it does | Who | Changes |
| --- | --- | --- | --- |
| `news` | public headlines (Fed, inflation, jobs, yields, stocks, each fund held, Fed press releases); `moomoo_digest()` adds Moomoo's calendar and English news. Untrusted text: links only, never fails the run | cloud (research analyst) | nothing |
| `approval` | keeps the AI's advice as a recommendation and posts it to Slack with the money it would move; the first eligible run after a timely `approve` or `approve N` applies it, and the decision stays in force until replaced (`approve 0` returns to normal) | cloud (inside the session command) | `state/overlay.json`, a journal row, Slack |

## Reports, dashboard and Slack

| Script | What it does | Who | Changes |
| --- | --- | --- | --- |
| `report` | rebuilds the reports from the logs alone | cloud (reporter), dev | `reports/` |
| `build_dashboard` | builds `dashboard/index.html`; `--publish` uploads it to the public page | cloud (reporter, and the runner after each trading run), dev | `dashboard/`, the public page |
| `slack_notify` | one plain-words Slack message per run; `--failed DEPLOYMENT --reason TEXT` reports a run that stopped before trading (standard library only, so it works when the code cannot be imported) | cloud | Slack |

## Cloud operations (Qoder Cloud Agents)

| Script | What it does | Who | Changes |
| --- | --- | --- | --- |
| `qca_deploy` | `plan` compares `agent_config/qca_spec.json` with QCA; `apply --confirm` creates agent versions and updates deployments, keeping each deployment's status | operator | QCA agents and deployments |
| `qca_export` | writes `agent_config/qca_live.json`, the live agents, deployments and environment (GET only) | operator, dev | that file |
| `agent_cards` | writes the live part of each `agents/*.md` card from the export; `--check` fails on drift | dev | `agents/` |
| `agent_local` | runs a deployment in a local Linux container with Qoder CLI 1.1.89; `e2e` runs all six; `gate` must pass before a deploy. It accepts only matching Qoder backend/version/schema evidence, so the pre-migration results are rejected until a fresh valid-window E2E run | operator | `reports/LOCAL_E2E.json` |
| `cloud_admin` | `import` (the cutover), `pin` (accept new code), `enable` (orders on); terminal only | operator | the QCA store's control record |
| `cloud_checkpoint`, `qca_state` | the store: checksummed snapshots, append-only logs, single-writer ownership, secret checks | library | — |
| `qca_runs` | read-only run history for the dashboard | library | — |
| `qca_acceptance` | the two-sandbox, broker-free persistence test run on 2026-11-18 | operator | a validation store |

`agent_local` authenticates headlessly with a Qoder Personal Access Token in the gitignored `.env`
under `QODER_PERSONAL_ACCESS_TOKEN`; Docker receives it by name only. The run uses an empty
`--config-dir`, project-only settings, sha-checked skill archives under `.qoder/skills`, and a
normalized stream-json audit. Do not run `run` or `e2e` outside an operator-approved schedule slot.

## Broker, research and packaging

| Script | What it does | Who | Changes |
| --- | --- | --- | --- |
| `moomoo_auth` | `--status` shows the grant and the paper accounts; `--open` re-authorises (prints no token) | operator | the local token file |
| `flatten_rehearsal` | sells every position in the rehearsal account back to cash | operator | the rehearsal account |
| `diag_bt` | backtest diagnostics: one setting at a time, and the information coefficient | dev, research analyst | `reports/DIAGNOSIS.md` |
| `package_skills` | one reproducible zip per skill and `dist/skills/manifest.json` | dev | `dist/skills/` |

## Quick checks anyone can run

```bash
.venv/bin/python -m pytest -q                      # 520+ tests, offline
.venv/bin/python -m tools.run_session              # mock broker: plan + gate, nothing sent
.venv/bin/python -m backtest.run --offline         # the four-variant backtest and its gate verdict
.venv/bin/python -m tools.news                     # this morning's public headlines
.venv/bin/python -m tools.build_dashboard          # dashboard/index.html from the logs
.venv/bin/python -m tools.agent_cards --check      # the agent cards match the live QCA export
```
