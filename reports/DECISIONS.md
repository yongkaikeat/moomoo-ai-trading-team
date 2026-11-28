# Decision log

Append-only. One row per decision that changes what the agent is allowed to do, who took
it, and where the reasoning lives. A row here is not a licence to edit a risk threshold:
`config.yaml` still has to say the same thing, and `settings.validate()` still runs.

| # | Date | Decision | Decided by | Reasoning | Where it lives |
| --- | --- | --- | --- | --- | --- |
| 1 | 2026-11-17 | Keep the risk budget at an 8% vol target, 0.75% stop budget, top 4, 25% single-asset cap — despite an event-heavy competition week | Operator | Three budgets measured on identical bars: the looser two cut return and Sharpe while nearly doubling drawdown (mid: Sharpe 0.17, DD -15.3%; max: 0.11, -21.4%). Rejected on evidence, not caution | `docs/RISK.md` §8, `reports/DIAGNOSIS.md` |
| 2 | 2026-11-17 | Trade variant B unchanged for the competition window while the backtest gate reads **FAIL** (Sharpe 0.20 vs 0.70 floor) | Operator | An entry with no fills scores nothing on risk-adjusted return and produces no run history for the Cloud Agent criterion. Expected P&L is near flat by our own diagnosis (+3.1 bps per trip, profit factor 1.06) and the risk stack bounds the loss. The gate is never described as passed | `config.yaml` `backtest.gate.on_fail`, `README.md`, `docs/STRATEGY.md`, `slides/OUTLINE.md` |
| 3 | 2026-11-17 | Bind trading scope to the competition paper account `5829882` and record its title as the one the transport returns | Operator | After joining the challenge, a read-only account list shows a new account titled *Moomoo x Qoder AI Paper Trading Agent Challenge*, `market_id 100`, NAV 100,000, no positions. The app menu names the same competition differently, and `A2` / `K_not_competition` compare the *transport* title, so the config asserts that string and not the menu's. The operator made the config edit, reset the kill latch at 14:57, and the first dry run then showed `A1`/`A2` clean. No other account is reachable: the check is exact equality, not a prefix or a list | `config.yaml` `account.competition_account_label`, `state/kill_state.json`, `docs/RUNBOOK.md` §0 |


| 4 | 2026-11-17 | **GO LIVE.** Live order placement on the competition paper account is authorised; `schedules.enabled` flips to `true`. First live session armed for 04:05 ET, inside the 04:00-20:00 ET window, because a run at 02:05 ET would only be vetoed by `O4` | Operator | Preceded by: the account bound and confirmed (row 3), the kill latch reset by the operator at 14:57, a dry run with `A1`/`A2`/`A3`/`O6` all clear and 4/4 plan checks, and 276 green tests. Paper only; the venue stays `sim`; no schedule outside this one armed run is created by it. The plan it authorises is the one the dry run showed: SH 446, IEF 55, SGOV 49, ~24.9% NAV, ~75k cash left | `config.yaml` `schedules.enabled`, `logs/armed_first_session.sh`, `tests/test_config.py` |
| 5 | 2026-11-19 | **Retire the live v2 shadow.** The cloud and local runners no longer run the five-day reversal shadow, and the dashboard no longer shows it | Operator | The pre-registered holdout already failed (Sharpe -0.74 against 0.70, drawdown 31.0% against 12%), so the shadow could not change the verdict. Its own kill switch had held it in cash since 2026-11-17 17:28 UTC+8, its log grew at every run, and an error in it could leave the cloud store locked. The backtest code and every file it wrote stay as evidence | `reports/V2_RESEARCH.md` addendum, `logs/shadow_v2/`, `state/shadow_v2/`, `AGENTS.md` §5 |
| 6 | 2026-11-19 | **The AI researches the news; a person approves.** At pre-market the research analyst reads public headlines (`tools/news.py`) and recommends a cut with its sources. The recommendation reaches the rules only if a person approves it in Slack before 09:55 ET; the person may choose a different cut from 0 to 100% in steps of 5. No reply, a rejection or anything else keeps the normal plan | Operator | Advice from news cannot be backtested, so a person checks it before it changes the book; with that check the cap of 50% less risk is no longer needed. The fixed rules still make every order, and the no-overlay shadow measures what each approved cut changed | `tools/approval.py`, `tools/news.py`, `config.yaml` `approval`, `docs/RUNBOOK.md` §1, `AGENTS.md` §3 rule 8 |

## What a row may not do

- It may not change a strategy parameter, a risk threshold or a universe member. Those are
  code-and-config changes with their own review, not log entries.
- It may not reset the kill switch. That is the operator's action, by hand, and it is
  recorded in `state/kill_state.json` (`docs/RUNBOOK.md` §4).
- It may not stand in for "GO LIVE". The first order and the first order-capable schedule
  need that word, spoken after this row exists.
