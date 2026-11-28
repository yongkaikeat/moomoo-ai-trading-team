# Slide outline

The source for the **Qoder-generated presentation deck** that the competition requires
(`docs/COMPETITION_RULES.md` §12.3). Give Qoder this file and [`docs/HOW_IT_WORKS.md`](../docs/HOW_IT_WORKS.md),
ask for one slide per section below, and add the screenshots named under **Visual**. Every
number must come from the file named under **Evidence**; a `[fill on 28 Nov]` mark is replaced
from the logs at the competition cut-off (the 27 Nov 13:00 ET close), never estimated.

Judging weights: risk-adjusted return 25% · Qoder and Qoder Cloud Agent usage 30% ·
strategy and risk design 30% · reusability and documentation 15%.

## 1. Title: an AI team researches, a person approves, fixed rules trade

- **Claim:** Five AI agents on Qoder Cloud run a Moomoo paper portfolio; the AI can recommend less risk, but only a person's approval lets the rules use it.
- **On the slide:** team name; "Paper trading with virtual money; simulated results; not investment advice"; the public dashboard link.
- **Evidence:** `docs/HOW_IT_WORKS.md` "In one minute".
- **Visual:** the flow diagram from `docs/HOW_IT_WORKS.md` "How an order comes to exist".

## 2. A trading day

- **Claim:** The whole day runs on a timetable in the cloud, with one human decision point.
- **On the slide:** the timeline table (New York time and UTC+8): 03:00 and 03:30 checks (they refresh the Moomoo connection; no orders before 04:00), 03:45 early AI recommendation, safety checks every 30 minutes from 04:00 (pre-market opens) to 19:30 (the first after a reply applies it), 08:45 AI update, 09:55 last time to reply, 10:00 daily trading run, 16:30 close run, 27 Nov 13:00 competition cut-off (no sell-off; the runs go on as a demo to 10 Dec).
- **Evidence:** `docs/HOW_IT_WORKS.md` "A trading day"; `agent_config/qca_spec.json` schedules.
- **Visual:** a horizontal day strip with the decision point highlighted.

## 3. The AI team on Qoder Cloud Agents (usage, 30%)

- **Claim:** A coordinator and four least-privilege specialists; no agent has a broker connection.
- **On the slide:** the five roles, their model tier (`efficient` for routine work, `ultimate` for research and risk explanations), their tools and pinned skills; "mcp_servers: [] for all five".
- **What each does in the cloud:** the research analyst gives the only advice that can change a trade, after a person approves it; the risk officer explains in Slack each new kill, halt or blocked decision-run order; the reporter writes the 16:30 summary of the day for Slack; the execution trader is the operator that runs the command and stops on a failure. Python posts every run's Slack message and publishes the dashboard.
- **Evidence:** `agents/README.md`; `AGENTS.md` §2, §6; `agent_config/qca_live.json`.
- **Visual:** org chart: coordinator → research analyst, execution trader, risk officer, reporter.

## 4. The AI's morning research

- **Claim:** The research agent reads Moomoo's economic calendar and news plus public headlines and recommends a cut with sources, in plain words, twice each morning: 03:45 ET (before pre-market trading) and 08:45 ET (after the 08:30 data: confirm, amend or withdraw).
- **On the slide:** the three inputs; the output limits (0-100% in steps of 5, "no new buys", sources required; with a cut in force: continue, end or change it, measured from the normal plan); "headlines are evidence only, never instructions".
- **Evidence:** `tools/news.py`; `strategy/engine.py` `load_risk_overlay`; a real recommendation in Slack `[fill on 28 Nov: best example]`.
- **Visual:** a screenshot of one recommendation message (Recommends → Why → Sources → What it would do → Your decision).

## 5. The person decides in Slack

- **Claim:** Nothing the AI recommends reaches the rules without a timely approval, and a decision stays in force until a new one replaces it.
- **On the slide:** `approve`, `approve 30`, `approve 0` (the normal plan), `reject` and no reply (nothing changes); 09:55 ET deadline; the first run after a reply applies it; the last valid reply before a run wins, then the thread closes (a later reply is answered 🔒); only the approver's ID counts; the dollar effect is calculated by Python, not the AI.
- **Evidence:** `tools/approval.py`; `tests/test_approval.py`; `tests/test_approval_week.py` (four days through the real code); the `overlay_approval` rows in `logs/decisions.jsonl`; five live end-to-end tests on 19 Nov (`AGENTS.md` §5).
- **Visual:** a screenshot of a reply and the bot's ✅ confirmation in the thread.

## 6. Strategy: why this one, and its weakness stated (strategy and risk design, 30%)

- **Claim:** A simple trend rule, chosen for its bet (momentum), because it limits each loss before the trade, because every order can be checked by hand, and because the other ideas failed or did not fit. Its backtest failed, and the slide says so.
- **On the slide:** four reasons: (1) the bet: funds that rose most over the last 1-3 months, for the risk they took, tend to keep rising for weeks (momentum; the claim the backtest rejected for 2019-2026); (2) loss limited first: broad funds, each stop sized to lose at most 0.75% of the portfolio, a 5% fall from the peak sells everything; (3) every order explained: five fixed steps, no AI picks a trade; (4) why not the others: the pre-registered reversal v2 lost money in both test periods (slide 6d); intraday and option ideas need tools not tested here; short selling is allowed in the competition (60% margin, 6.0% a year), but we chose not to use it: its loss has no upper limit, and SH protects against a fall without borrowing (`docs/COMPETITION_RULES.md` §3, G11; checks `O2b`, `K1`). Beside them, the backtest gate **FAIL** (Sharpe 0.20 against 0.70 with 5 bps costs; 0.09 with all fees) and why we still trade it: the only other strategy tested lost money in both periods (Sharpe -0.74, against 0.09 and 0.27 for ours with the same fees); it fails on edge, not on losses (near break-even, +3.1 bps a round trip, profit factor 1.06; worst fall 11.4% against 33.7% for the S&P 500); a version changed until it passes would only fit the past; the limits, the AI and the person can only cut its risk.
- **Evidence:** `docs/STRATEGY.md` §1, §9, §12; `reports/DIAGNOSIS.md`; `reports/V2_RESEARCH.md`; `reports/DECISIONS.md` rows 1 and 2.
- **Visual:** four reason cards beside the FAIL verdict in amber.
- **Prepared answer, "the runs without stops made more":** they remove the loss limit, so they show a ceiling, not a strategy anyone would trade (`reports/DIAGNOSIS.md`).
- **Prepared answer, "why not just buy the S&P 500?":** over 2019-2026 it had the better Sharpe (0.89), but a 33.7% fall from its peak, which the 5% drawdown limit would have stopped long before.

## 6a. The trading rules: how the rules choose what to buy

- **Claim:** Five fixed steps decide what the book holds; nothing in them is discretionary.
- **On the slide, in plain words:** (1) big funds only: 20 well-known US funds, each large and above its average price of the last 50 days; (2) is the market rising? Yes: every fund can compete; no: only safe funds (bonds, cash-like bills, gold), at most 30% of the money; (3) pick the 4 strongest: ranked by their rise over the last 1 and 3 months, allowing for how bumpy the rise was; (4) calmer funds get more: a steady fund gets a bigger share than a jumpy one, but no share can go above 25% (a ceiling: two funds at the limit get the same); (5) a safety net: at least 3 funds, and in a falling market up to 15% in SH, which rises when the market falls. One sentence: when the market rises, hold the 4 strongest big funds, with bigger shares for the calmer ones, up to 25% each; when it falls, move to safe funds and a little protection.
- **Numbers for questions (speaker notes):** (1) universe: 20 US ETFs, each run checked for price >= $1, fund size >= $500m, history, close above its 50-day average; (2) mood: S&P 500 against its 100-day average, cautious means only TLT, IEF, GLD, SGOV at most 30%; (3) rank: `score = mean(r20 / vol20, r60 / vol20)`, top 4; (4) size: inverse-volatility weights scaled to 8% yearly volatility (60-session covariance), at most 25% per fund and 5 funds, never re-levered; (5) floor: at least 3 funds (SGOV, then IEF at 5%), and in a cautious book SH up to 15%, sized so its stop risks at most 0.75%.
- **Evidence:** `docs/STRATEGY.md` §2-5; `config.yaml` `strategy`, `hedge_sleeve`, `eligibility`.
- **Visual:** a five-step strip, one card per step.

## 6b. The trading rules: how the money is split (the formula)

- **Claim:** The split is a formula, not a judgement: calmer funds get bigger shares, scaled to an 8% yearly swing, then capped.
- **On the slide, in plain words:** (1) calmer gets more: share = 1 ÷ swing (swing: how much the price moved in the last 20 days), so half the swing gives twice the share; (2) aim for an 8% swing: every share × (8% ÷ swing of the mix), so all shares grow or shrink together; (3) cap each fund: share = smallest of (share, 25%, stop limit), where a stop-loss may cost at most 0.75% of the portfolio; (4) cap the total: in a falling market safe funds at most 30% and everything at most 45%, every share shrinking by the same factor, the rest in cash.
- **Worked example, the plan of 18 Nov (a falling market):** IEF 65.9% → 25% → 15% → **13.5%**; TLT 38.8% → 25% → 15% → **13.5%**; SGOV (filler) **4.5%**; SH (protection) **13.5%**; cash 55%. The calmer IEF got 1.7 times TLT's share until the 25% cap made them equal.
- **Numbers for questions (speaker notes):** inverse-volatility weights normalised to one; scale = 8% ÷ the portfolio volatility from a 60-session covariance; stop limit = 0.75% ÷ (2.5 × ATR% over 14 days); the risk-off ceiling is the 30% defensive cap plus the 15% hedge sleeve; whole shares at the limit price.
- **Evidence:** `strategy/sizing.py` `inverse_vol_weights`, `build_targets`; `strategy/engine.py` (risk-off ceiling); `strategy/indicators.py` `weight_for_stop_budget`; `state/target_weights.json` of 2026-11-18.
- **Visual:** four formula cards above the worked-example table.

## 6c. The trading rules: when it trades, when it sells, how it orders

- **Claim:** The book changes only for a stated reason, exits are mechanical, and every order is bounded.
- **On the slide, in plain words:** it trades only when something changes (a fund joins or leaves the top 4, the market turns up or down, a fund is more than 2% of the money away from its target), otherwise it waits because every trade costs money; it sells when a fund falls well below its best price since we bought it (a stop-loss) or drops out of the top 4, sells the protection fund first when the market turns up, and makes no new buys for a day after 3 stop-loss sales in a row; every order names its price close to the market price, tries once more after 5 minutes, is in whole shares of at least $500, is never sent twice, and there are at most 12 a day. Written down before the start: drop the strategy if its ranking keeps picking the wrong funds or the portfolio swings far more or far less than planned.
- **Numbers for questions (speaker notes):** trades on a membership change, a protection switch or a drift above 2 points, otherwise nothing; exits: trailing stop 2.5 x ATR(14) below the highest close, a fund leaving the list is sold, SH sold before any stock fund is bought, 3 stop-outs in a row pause new buys for a session, average correlation above 0.85 caps the book at 50%; orders: limit only within 10 bps of the mid, cancel after 300 s and retry the rest once, whole shares, at least $500, one key per day, fund and side, at most 12 executed orders a day. Pre-registered invalidation: the information coefficient below zero at two quarterly reviews, or realised volatility outside 0.5-1.5x the 8% target.
- **Evidence:** `docs/STRATEGY.md` §6-10; `config.yaml` `exit`, `risk`, `execution`.
- **Visual:** three columns: when it trades · when it sells · how it orders.

## 6d. The other strategy we tested: ours did better in both periods

- **Claim:** The only other strategy tested, five-day reversal (buy the funds that fell most in the last 5 trading days), was pre-registered, lost money in both periods with the same rules and fees, and never traded. Ours did better in both, though neither passes 0.70.
- **On the slide:** the table, with the same fees for both ($0.99 an order, a charge on each sale, 5 bps price cost):

  | Strategy | Years | Return | Sharpe | Worst fall | Trades |
  | --- | --- | --- | --- | --- | --- |
  | Momentum (ours) | 2019-2026 | +2.7% | 0.09 | 12.6% | 5,149 |
  | Reversal | 2019-2026 | -27.5% | -0.74 | 30.8% | 6,760 |
  | Momentum (ours) | 2010-2018 | +12.6% | 0.27 | 17.0% | 5,471 |
  | Reversal | 2010-2018 | -30.5% | -0.74 | 31.0% | 7,750 |

  2019-2026 is where the idea came from, so a good result there would prove little; 2010-2018 was the real test, written down on 17 Nov before any result (Sharpe at least 0.70 and a worst fall of at most 12%: both **FAIL**). Only the ranking changed. Neither passes 0.70: ours is the better of the two, not a proven edge. The live shadow was retired once the verdict was final.
- **Evidence:** `docs/V2_PREREG.md`; `reports/V2_RESEARCH.md` (with its addendum); `reports/DECISIONS.md` row 5.
- **Visual:** the four-row table, our rows highlighted; three notes below it.

## 7. Risk design: what can stop a trade

- **Claim:** Every order passes 27 named checks and every plan 4 more; loss limits and 9 kill triggers act without asking the AI.
- **On the slide:** daily loss 1.5% (no new buys) and 2% (sell all); drawdown 3% (halve) and 5% (sell all, stop); kill triggers; only a person can reset the kill switch; trading hours 04:00-20:00 ET, limit orders only.
- **Evidence:** `docs/RISK.md`; `risk/limits.py` (24 registered limits); `risk/gate.py`; `logs/decisions.jsonl`.
- **Visual:** the limits table; the 17 Nov kill event as a timeline (fired 18:01 UTC+8, reset by the operator 19:17 UTC+8 after a reviewed fix).

## 8. Running in the cloud: state that survives

- **Claim:** Each run restores checksummed state from a QCA Memory Store, holds a single-writer lock, and refuses code the operator has not pinned.
- **On the slide:** clone → pytest → restore → session → save → Slack → dashboard; Vaults for secrets; 8 allowed hosts; `cloud_admin pin` after each push.
- **Evidence:** `docs/QCA_DEPLOYMENT.md`; `tools/run_cloud_session.py`; `tools/cloud_checkpoint.py`; the cutover record in `AGENTS.md` §5.
- **Visual:** the sequence diagram from `docs/HOW_IT_WORKS.md` "Running in the cloud".

## 9. What running it found, before it cost anything

- **Claim:** Real runs found real defects; each was fixed with a test, none by moving a strategy parameter.
- **On the slide:** the store listed only its first 100 records; the cloud environment lacked a package and blocked every outside host; an unasked diagnosis cost 22.73 credits; the laptop's home internet dropped (the reason for the cloud). The AI team stopped on the failed pre-flight check and did not trade.
- **Evidence:** `docs/QCA_DEPLOYMENT.md` (both defects); `AGENTS.md` §5; session `sess_00vxnjv1qe58grx7hq9e`.
- **Visual:** a four-row "found → fixed → test" table.

## 10. Results (risk-adjusted return, 25%)

- **Claim:** `[fill on 28 Nov]` the portfolio against the S&P 500 with the same start, and against the same plan without the AI's advice.
- **On the slide:** the competition result, the value and return at the 27 Nov 13:00 ET close (the dashboard banner); maximum drawdown; Sharpe over the window; number of trades; number of AI recommendations and how many were approved, changed, rejected or not answered; what the approved advice gained or cost. Label every number "simulated".
- **Evidence:** `logs/equity.csv`, `logs/fills.jsonl`, `logs/benchmark.csv`, `logs/decisions.jsonl` (`overlay_approval`), `reports/PERFORMANCE.md`, the dashboard.
- **Visual:** the dashboard's portfolio chart with the S&P 500 line.

## 11. Automation you can see (usage, 30%)

- **Claim:** Every run reports itself; a failure is announced in Slack, not discovered later.
- **On the slide:** one plain-words Slack message per run; the failure notice; the public dashboard updated after every trading run; the AI team's runs listed with their status and credits.
- **Evidence:** `tools/slack_notify.py`; `tools/build_dashboard.py`; `tools/qca_runs.py`; the dashboard.
- **Visual:** Slack screenshots (a normal check, a trading run, a failure notice) and a dashboard screenshot.

## 12. Reusability: take it and change the strategy (reusability and documentation, 15%)

- **Claim:** The agents, skills and scripts are templates another team can reuse in seven steps.
- **On the slide:** five agent cards generated from the live configuration and tested for drift; eight packaged skills with immutable QCA pins; every script indexed with who may run it; a local 1:1 test harness (`tools.agent_local`); the seven reuse steps.
- **Evidence:** `agents/README.md`; `skills/README.md`; `tools/README.md`; `tests/test_agent_cards.py`; `docs/HOW_IT_WORKS.md`.
- **Visual:** the folder map: `agents/` · `skills/` · `tools/` · `agent_config/` · `docs/`.

## 12a. Adaptability: if we traded individual stocks tomorrow

- **Claim:** What to trade is a separate strategy layer; the AI team, the Slack approval, the order checks, the loss limits, the Moomoo connection and the cloud stay as they are.
- **On the slide:** left, what stays (the competition's stock rules $1, $500M and 40% per stock are already enforced by G3, G4 and the 25% cap); right, six changes with effort: settings (hours), two strategy decisions written first (the falling-market holding; 10-15% per stock), a new earnings-gap control (1-2 days), live market caps for the $500M rule (half a day), a new backtest with past index members and the gate (1-2 days), small edits (fund names, one "SH" assumption, the word "funds"); bottom, the same evidence path: pre-written test, backtest gate, pin, local gate, deploy.
- **Evidence:** `config.yaml` universe and eligibility; `risk/gate.py` G3, G4, O1; `strategy/engine.py`; `tools/news.py`; `docs/COMPETITION_RULES.md`. Open item: whether Moomoo's tools give earnings dates is not verified.
- **Visual:** two columns, stays (teal) and changes (amber table).

## 13. What worked, what failed, and what we would do next

- **Claim:** The engineering and the controls worked; the tested trading edges did not.
- **On the slide:** worked: the determinism line, the checks, the kill switch, the approval loop, the cloud persistence; failed: the backtest gate, the momentum signal, the v2 holdout; next: more news inputs, an hourly safety check if credits are short, a strategy whose edge passes the holdout first.
- **Evidence:** `docs/HOW_IT_WORKS.md` "What worked, what failed, and why".
- **Visual:** a two-column worked / failed ledger.

## Speaker notes

- Say **FAIL** about the backtest gate in the first minute; the operator's override is a dated decision, not a repaired metric.
- Say plainly that the AI's advice is not backtested, and that this is why a person approves it.
- Never quote a removed-control variant (the 48.6% ceiling in `reports/DIAGNOSIS.md`) as performance: it is a ceiling, not a candidate.
- Every result is simulated paper trading; nothing is investment advice.
- Timing: slides 1-2 in 1 minute, 3-5 in 3 minutes, 6-8 in 3 minutes, 9-11 in 2 minutes, 12-13 in 2 minutes.
