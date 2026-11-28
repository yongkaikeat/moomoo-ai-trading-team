# Submission: an AI trading team with a person in the loop

Five AI agents on Qoder Cloud Agents ran a Moomoo paper portfolio of US ETFs from 17 Nov to the
27 Nov 2026 close. An AI analyst recommends less risk each morning, and a person approves or
ignores it in Slack. Fixed Python rules make every order, and a separate risk gate checks each
order before it reaches Moomoo. Paper trading with virtual money: every result is simulated.

**Result at the 27 Nov 13:00 ET close: $100,630.26, +0.63%.** The S&P 500 (SPY), from the same
$100,000 start, ended at $98,476.92, −1.52%.

## Where each required item is

| The organiser asked for | Where it is |
| --- | --- |
| Presentation deck | `deck.pdf` in this folder |
| Runnable trading-agent package | the repository: [`agents/`](../agents/README.md) (each agent's live system prompt, model, tools and skills, word for word), [`skills/`](../skills/README.md) (8 skills), [`agent_config/qca_spec.json`](../agent_config/qca_spec.json) (the cloud deployments and their schedules), [`tools/`](../tools/README.md), and the [Quickstart](../README.md#quickstart) |
| Strategy explanation | [`docs/STRATEGY.md`](../docs/STRATEGY.md); deck slides 02 and 03 |
| Risk limits | [`docs/RISK.md`](../docs/RISK.md) (24 limits, 9 kill triggers, 29 order checks); `risk:` in [`config.yaml`](../config.yaml); deck slides 06 and 07 |
| Log of trading decisions | [`logs/decisions.jsonl`](logs/decisions.jsonl): 1,483 rows (every plan check, gate decision, AI advice and human approval) |
| Trade fills | [`logs/fills.jsonl`](logs/fills.jsonl): 19 fills |
| Results | [`logs/equity.csv`](logs/equity.csv): the portfolio value at each run; [`logs/benchmark.csv`](logs/benchmark.csv): SPY at each run; the table below |
| Demo | [`demo/dashboard.png`](demo/dashboard.png): the dashboard with the result at the cut-off; [`demo/slack-approval.png`](demo/slack-approval.png): the AI recommends a 15% cut on 23 Nov, the operator replies `approve`, and the next run uses it; [`demo/slack-failure.png`](demo/slack-failure.png): a run blocked by bad Moomoo data on 24 Nov, the skipped runs after it, and the first normal run after the fix; the [live dashboard](https://yongkaikeat.github.io/moomoo-dashboard/) |
| What worked, what failed, and why | the two sections below; deck Appendix G; the full change log in [`AGENTS.md`](../AGENTS.md) §5 |

The public repository is a one-commit snapshot of the private repository that the cloud runs
clone, so the commit IDs quoted in `AGENTS.md` and the docs refer to that private history.

The logs are a copy of the cloud store, the only source of trading state since 19 Nov. They end
with the 13:00 ET run on 27 Nov, which recorded the result. The runs continue after it as a demo
until 10 Dec and do not count. The SPY base (the 16 Nov close) and the SPY prices before 19 Nov
are in [`data/spy_marks.csv`](../data/spy_marks.csv).

## Result

| Item | Value | Source |
| --- | --- | --- |
| Portfolio at the cut-off | $100,630.26, +0.63% (+$630.26) | `logs/equity.csv`, last row (13:02:05 ET) |
| S&P 500, same start | $98,476.92, −1.52% (SPY 739.95 to 728.68) | `logs/benchmark.csv`, `data/spy_marks.csv` |
| Difference | 2.15 percentage points ahead | computed |
| Largest fall from a peak | 0.88% (from $101,512.56 on 25 Nov) | `logs/equity.csv` |
| The S&P 500's largest fall in the same period | 6.95% | `logs/benchmark.csv`, `data/spy_marks.csv` |
| Fills | 19: 11 buys, 8 sells, $18.92 in fees | `logs/fills.jsonl` |
| AI recommendations that reached a decision | 7: 2 approved, 0 changed, 0 rejected, 5 not answered | `logs/decisions.jsonl`, `overlay_approval` rows |
| Orders that the gate stopped | 22, all on 17 Nov | `logs/decisions.jsonl`, `gate_veto` rows |
| Kill switch and halts | 1 kill switch event, 0 halts | `logs/decisions.jsonl`, `logs/incidents.jsonl` |

The strategy did not pass its own backtest gate (Sharpe 0.20 against 0.70,
[`reports/BACKTEST.md`](../reports/BACKTEST.md)). It traded under a dated operator override,
recorded in [`reports/DECISIONS.md`](../reports/DECISIONS.md). Eight trading days do not prove an
edge.

## What worked

- **Protection held as stocks fell.** Bonds, Treasury bills and SH (which rises when the S&P 500
  falls) kept the largest fall to 0.88%, while the S&P 500 fell as much as 6.95%.
- **A person decided every change of risk.** On 23 Nov the operator approved the AI's 15% cut
  before the open, and the next runs sold it. On 24 Nov the operator approved a return to the
  normal plan, and the runs bought back. The 5 unanswered recommendations changed nothing, as the
  rules say.
- **The gate stopped orders that broke a rule.** All 22 stopped orders were on the first day:
  the kill switch was on (A3), the time was outside 04:00–20:00 ET (O4), the price was too far
  from the market (O6), or the same order had already been sent (R3). No order was stopped after
  that day.
- **The kill switch stopped trading on bad data.** On 17 Nov at 05:01 ET a daily price bar was
  missing, so the kill switch sold to cash. A person reset it at 06:17 ET, after a review of the
  fix. No agent can reset it.
- **The cloud ran without a person.** Since 19 Nov, scheduled runs on Qoder Cloud Agents have
  checked the portfolio every 30 minutes, from 03:00 to 19:30 ET since 20 Nov. On 27 Nov all 36
  runs completed without an error.

## What failed, and why

| Date (ET) | What failed | Why | Fix |
| --- | --- | --- | --- |
| 18 Nov | 17 checks did not run | the laptop that ran them lost its internet connection | trading moved to Qoder Cloud Agents on 19 Nov |
| 18 Nov, night | one manual cloud run cost 22.73 credits | after a failed test, an agent started a diagnosis by itself | each job message forbids a diagnosis; a failure posts to Slack and stops |
| 19 Nov 10:00 | a run kept the state lock, and later runs skipped | it compared a fresh Moomoo grant with a rounded time and judged it outdated | the same rounding on both sides; a person can release a stopped run |
| 20 Nov 10:00 | a run kept the lock | a state file was saved as a list, which the checkpoint refuses | the file is an object; a four-day test checks every state file |
| 23 Nov 05:00 | an order filled, but no run recorded it | an agent ended the session while the order waited in thin pre-market trading | orders stop waiting 240 s after a run starts; a person can record a broker fill |
| 23 Nov 06:30–07:30 | 3 checks were blocked | new code reached the cloud before the operator pinned it | code is pushed just after a run starts, so the pin is in place before the next run |
| 23 Nov 11:30 | a Moomoo read error kept the lock | the run kept the lock after any unexpected error | a failed read is asked once more; with nothing pending, the run frees the lock |
| 24 Nov 03:45 | the operator's reply was not read | Slack split a long request into two messages | the request stays under 3,500 characters |
| 24 Nov 14:00 | one check sent nothing | an agent ran the laptop command instead of the cloud command | the laptop command refuses to run in the cloud |
| 24 Nov 16:00 | a run stopped | Moomoo sent a daily bar whose close was outside its own range | such a bar is widened and logged |
| 25 Nov 03:30 | a run reported a false failure | a cloud storage read lagged a completed write | the read is repeated while it shows an older version |

The code fixes have regression tests. Each cloud run starts with the full test suite (572 tests
on 27 Nov) and stops if one test fails.
