# Reusable skills

Eight skills, each a self-contained folder with one `SKILL.md`: a workflow an agent follows
step by step, with the exact commands, the stop conditions and what it must never do. They are
packaged one zip per skill and uploaded to Qoder Cloud Agents, where each agent pins an
immutable server-assigned version, so an upload can never change a running agent's behaviour.

| Skill | What it does | Used by | Use it when | Local version | QCA pin |
| --- | --- | --- | --- | --- | --- |
| [run-session](run-session/SKILL.md) | runs one trading session end to end (monitor, plan, gate, journal) and reports it; in QCA, the persistent cloud command | orchestrator, execution-trader | every scheduled job | 1.2.0 | `1795668235529127` |
| [reconcile-ledger](reconcile-ledger/SKILL.md) | rebuilds the fill ledger from `logs/fills.jsonl` and proves it matches the broker's positions and cash | execution-trader | before the open, after a partial fill, on an `A5` veto or `K_ledger_mismatch` | 1.1.0 | `1795668234897581` |
| [audit-risk-gate](audit-risk-gate/SKILL.md) | checks every limit is registered, tested and enforced at the right threshold against the competition rules | risk-officer | after changing `risk/` or `config.yaml`, before GO LIVE, for the risk section of the submission | 1.1.0 | `1795668200407177` |
| [kill-switch-drill](kill-switch-drill/SKILL.md) | rehearses the kill switch in a scratch folder: stop, latch, refused reset, audited operator reset | risk-officer | before GO LIVE, after touching `risk/`, at each weekly review | 1.1.0 | `1795668234735773` |
| [run-backtest](run-backtest/SKILL.md) | runs the four-variant backtest on cached daily bars and produces the gate verdict | orchestrator, research-analyst | to reproduce the reported numbers or after any change to `strategy/` or `risk/` | 1.1.0 | `1795668235374833` |
| [diagnose-performance](diagnose-performance/SKILL.md) | attributes a result to costs, churn or signal quality with one-setting-at-a-time variants and the information coefficient | research-analyst, reporter | when a number moves, when the gate fails, before proposing a change | 1.1.0 | `1795668234594954` |
| [research-hypothesis](research-hypothesis/SKILL.md) | a pre-registered research loop: hypothesis, implementation behind a selector, in-sample, one holdout run, comparative report, a recommendation to the operator | research-analyst | for every proposed signal or material strategy change | 1.1.0 | `1795668235236550` |
| [refresh-dashboard](refresh-dashboard/SKILL.md) | rebuilds `reports/PERFORMANCE.md`, the session report and `dashboard/index.html` from the logs | reporter | after a session, at the weekly review, before showing the system | 1.1.0 | `1795668235065826` |

The research loop worked as designed once already: the v2 five-day reversal hypothesis was
pre-registered (`docs/V2_PREREG.md`), failed its holdout (Sharpe -0.74 against 0.70 required), and
was never promoted; its shadow was retired once the verdict was final (`reports/V2_RESEARCH.md`).

## Package, upload and pin

```bash
.venv/bin/python -m tools.package_skills        # one zip per skill + dist/skills/manifest.json (sha256, versions)
```

1. Upload each zip to QCA; record the server-assigned id and immutable version in the manifest.
2. Pin that version on the agent that uses it (`agent_config/qca_spec.json` → `python -m tools.qca_deploy apply --confirm`).
3. `tools/agent_local.py` loads the same sha-checked archives into its local container, so a local
   run uses exactly the uploaded skill.

The local frontmatter `version` identifies archive content; the QCA version is what an agent runs.
Edit a skill, bump its frontmatter version, package, upload, then pin the new QCA version.

## Reuse a skill elsewhere

Each folder stands alone. For Qoder IDE, copy it to `.qoder/skills/<name>/SKILL.md` in the target
project and adapt the commands. For Qoder Cloud Agents, package and upload it through the process
above. Keep the sections that make a skill safe to hand to an agent: **when to use it**, **the exact
commands**, **stop and ask when**, and **never**.
