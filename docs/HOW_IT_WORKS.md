# How the AI trading agent works

> Paper trading with virtual money on a Moomoo simulation account, for the Qoder × moomoo
> AI Agent Trading Competition (17-27 Nov 2026). Every result here is simulated and is not
> investment advice.

## In one minute

- **What it is.** A team of five AI agents on **Qoder Cloud Agents** runs a paper portfolio of
  US exchange-traded funds (ETFs), from a starting value of $100,000.
- **Who decides what.** Fixed, tested Python rules choose the funds and the amounts. Each
  morning, an AI research agent reads the news and Moomoo's economic calendar and **recommends**
  taking less risk, with its sources. A **person approves** the recommendation in Slack, or
  nothing changes. Safety checks then check every order, and only approved orders reach the
  broker.
- **The key line.** The AI cannot buy or sell by itself. It can only recommend less risk, and
  only a person's approval lets the rules use that recommendation.
- **What you can see.** A Slack message after every run, a public dashboard that updates after
  every trading run, and a log of every decision and fill in this repository.

## A trading day

| New York time (ET) | UTC+8 | What happens | Who |
| --- | --- | --- | --- |
| 03:00, 03:30 | 16:00, 16:30 | safety checks before pre-market trading: they refresh the Moomoo token for the 03:45 research, and gate check O4 blocks any order before 04:00 | cloud |
| 04:00-09:30, every 30 min | 17:00-22:30 | safety check: loss limits, kill triggers, stops; Slack message | cloud |
| 03:45 | 16:45 | **early recommendation**, before pre-market trading opens at 04:00: Moomoo's calendar and news, public headlines; the AI recommends less risk or no change, with sources; Slack posts it with what it would sell. Even a "no change" recommendation is posted, and the person may still approve a cut | research analyst |
| 08:45 | 21:45 | **update before the open**, after the 08:30 data: the AI confirms, amends or withdraws the early recommendation | research analyst |
| until 09:55 | until 22:55 | **a person decides** in Slack: `approve`, `approve 30` (their own amount), `approve 0` (the normal plan), `reject`, or no reply. The first run after an approval applies it, before the open if the reply comes early. A decision stays in force until another replaces it: `reject` and no reply change nothing | the operator |
| 10:00 | 23:00 | **daily trading run**: the rules plan, the safety checks check, approved orders go to Moomoo. Every safety check runs the same rules and can trade too | cloud |
| 10:30-16:00, every 30 min | 23:30-05:00 | safety checks | cloud |
| 16:30 | 05:30 | close run: the last check of the regular day | cloud |
| 17:00-19:30, every 30 min | 06:00-08:30 | safety checks (after-hours prices) | cloud |
| 27 Nov, 13:00 | 28 Nov, 02:00 | **competition cut-off**: the value at this close is the competition result, which the dashboard marks. No sell-off: the runs go on as a demo outside the competition and stop at the close on 10 Dec | cloud |

Times in UTC+8 apply until the US clocks change in March; the code converts them by time zone.

## How an order comes to exist

```mermaid
flowchart LR
    N["Moomoo calendar and news<br/>public headlines"] --> RA["AI research analyst<br/>(recommends only)"]
    RA --> S["Slack: recommendation<br/>and what it would sell"]
    S --> P{"A person replies<br/>before 09:55 ET"}
    P -- "approve / approve N" --> OV["approved advice<br/>(only less risk)"]
    P -- "reject or no reply" --> KEEP["current cut stays; normal plan if none"]
    OV --> E["Fixed rules<br/>strategy/engine.py"]
    KEEP --> E
    E --> G["Safety checks<br/>risk/gate.py: 27 per order, 4 per plan"]
    G -- approved --> B["broker/runner.py<br/>limit orders to Moomoo paper"]
    G -- vetoed --> L["decision log<br/>with the reason"]
    B --> L
    L --> D["Slack and the public dashboard"]
```

1. **The plan.** `strategy/engine.py` turns prices into target amounts per fund. The same prices
   always give the same plan.
2. **The checks.** `risk/gate.py` checks each order against 27 named rules (account, order size and
   price band, trading hours, cash, exposure, kill switch, duplicates) and the whole plan against 4
   more. A failed check vetoes the order and logs the reason.
3. **The order.** `broker/runner.py` sends only approved orders, as limit orders, and records each
   fill. No agent can call the broker: every agent has `mcp_servers: []`.

## The AI team

| Agent | Job | Model tier | What it may not do |
| --- | --- | --- | --- |
| Coordinator | runs each scheduled job step by step and gives the work to the right agent | `efficient` | trade, edit settings, start a diagnosis after a failure |
| Research analyst | morning news research and the risk recommendation, with sources; offline research | `ultimate` | trade, call Moomoo, ask for more risk |
| Execution trader | runs the one documented session command and checks the fills | `efficient` | place or change an order by hand |
| Risk officer | explains every veto, kill or halt with its rule and numbers | `efficient` | run a shell command, reset a safety switch |
| Reporter | rebuilds the reports and the dashboard from the logs | `efficient` | invent a number |

Each agent's live prompt, tools and pinned skills are in [`agents/`](../agents/README.md); the
permission table is [`AGENTS.md`](../AGENTS.md) §2.

## The strategy in plain words

Full detail: [`docs/STRATEGY.md`](STRATEGY.md).

- **Market mood.** If the S&P 500 (SPY) is above its average price of the last 100 days, the mood
  is normal and the rules may hold up to 4 funds with the strongest recent rise. Otherwise the mood
  is cautious: only bonds, Treasury bills and gold that are above their own 50-day average, plus
  SH (a fund that rises when the S&P 500 falls), and at most 45% of the money is invested.
- **At least 3 funds.** A cautious book is filled up to 3 funds with SGOV and IEF.
- **Size.** Each fund is sized to an 8% yearly volatility target, with caps per fund.
- **When it trades.** Only when the plan changes, the protection switches on or off, or a fund's
  share moves more than 2 points from its target. The daily trading run is at 10:00 ET; the safety
  checks may sell at any time between 04:00 and 20:00 ET.

## Safety: what can stop trading

Full detail: [`docs/RISK.md`](RISK.md); every limit is registered in `risk/limits.py` (24 limits).

| Limit | Effect |
| --- | --- |
| today's loss reaches 1.5% | no new buys today |
| today's loss reaches 2% | sell everything |
| fall from the highest value reaches 3% | halve the invested amount |
| fall from the highest value reaches 5% | sell everything and stop |
| 9 kill triggers (for example a missing price bar, a stale quote, broker and ledger disagree, negative cash, the wrong account) | cancel orders, sell everything, stop; **only a person can reset it** |
| trading hours | orders only from 04:00 to 20:00 ET, as limit orders |

This worked on day one: at 18:01 UTC+8 on 17 Nov a daily price bar counted as missing, the kill switch
fired (`K_missing_bar`), sold the book to cash, and stayed latched until the operator reviewed a fix to
the bar-freshness check and reset it at 19:17 UTC+8 (`logs/incidents.jsonl`, `logs/decisions.jsonl`).

## The AI's morning research and the person's approval

**Inputs** (all untrusted text; the agent cites links and never follows an instruction in them):
- **Moomoo's economic calendar:** today's main releases with the forecast, the previous and the
  actual value, for example initial jobless claims on 19 Nov: forecast 198K, previous 200K, and the
  actual once it is released.
- **Moomoo news:** English articles with summaries (WSJ, Benzinga, Dow Jones, MT Newswires).
- **Public headlines:** the Fed, inflation, jobs, Treasury yields, the stock market, each fund held.

The execution trader fetches the Moomoo part with a read-only command that never refreshes the
broker token; the research analyst only reads the result.

**Output:** `state/overlay.json`. A cut from 0 to 100% in steps of 5, optionally "no new buys" for
named funds, a reason in plain words, the sources, a confidence and a same-day expiry. The engine
accepts nothing else, and the advice can never add risk.

**The Slack message** names the agent and the time, then reads: *Recommends* → *Why, in the AI's
words* → *Sources it cited* → *What it would do* (the dollars it would sell, calculated by Python,
not by the AI) → *Your decision*.

**The decision** (`tools/approval.py`): only replies from the approver's Slack ID before 09:55 ET
count, and the last valid one wins. `approve` uses the AI's amount, `approve 30` the person's own, and
`approve 0` returns to the normal plan. A decision stays in force until a new approval replaces it:
`reject` and no reply keep the current cut, so a cut can last for days. Every cut is measured from the
normal plan, never from a plan already cut. The first eligible run after a timely reply applies it; the
first run after the deadline closes an unanswered recommendation without changing the cut. The decision
is journaled and confirmed in Slack.

**Why a person approves:** advice drawn from news cannot be tested on past data the way the rules
can, so a person checks it before it changes the book. The chart line *"Same plan without the AI's
advice"* then measures what each approved cut gained or cost.

## Running in the cloud

Full detail: [`docs/QCA_DEPLOYMENT.md`](QCA_DEPLOYMENT.md).

```mermaid
sequenceDiagram
    participant Q as QCA schedule
    participant C as Coordinator
    participant X as Execution trader
    participant M as Memory Store
    participant K as Moomoo paper
    participant S as Slack / dashboard
    Q->>C: start the job (clone the repository)
    C->>C: pytest (stop and tell Slack if it fails)
    C->>M: restore state, read-only
    C->>X: run the session command
    X->>M: take the single-writer lock, check code and config hashes
    X->>K: prices, positions, approved orders only
    X->>M: save checksummed state and logs, release the lock
    X->>S: one Slack message, upload the dashboard
```

- **Six deployments:** pre-market research (03:45 and 08:45 ET), the daily trading run (10:00 ET),
  safety checks every 30 minutes in the configured slots, the checks at 16:00 and 16:30 ET, the final
  sell-off (paused since 26 Nov: no sell-off, the runs go on to 10 Dec), and a research run (paused).
- **The state** lives in a QCA Memory Store: checksummed snapshots, append-only logs, and one
  writer at a time, so two runs can never trade on the same state.
- **Code changes** reach the cloud only after the operator runs `cloud_admin pin`; until then the
  runs refuse the new code.
- **Secrets** sit in QCA Vaults (the Moomoo grant, the state token, Slack and dashboard tokens);
  no secret is in the repository, a prompt or a log.
- **The sandbox** installs only the pinned packages and reaches only 8 allowed hosts (Moomoo,
  Slack, GitHub, two news hosts, Qoder).
- **A failed step** stops the run before any trade, posts a Slack notice and starts no diagnosis,
  so a failure costs about 1 credit.

## What you can see

| Where | What |
| --- | --- |
| Slack | one message per run in plain words: value, holdings, trades with reasons, stopped orders, the AI's recommendation and the person's decision |
| [Public dashboard](https://yongkaikeat.github.io/moomoo-dashboard/) | the portfolio every 15 to 30 minutes against the S&P 500 (Moomoo prices), holdings with gains, trades, stopped orders, the AI team's runs, the AI's advice with its news links |
| `logs/` | every decision with its checks (`decisions.jsonl`), every fill (`fills.jsonl`), the portfolio value (`equity.csv`) |
| [`docs/EVIDENCE.md`](EVIDENCE.md), [`reports/`](../reports/) | resource ids, run records, the backtest and research reports, the decision log |

## What worked, what failed, and why

**Worked**
- The determinism line held: every order came from the rules and passed the checks; vetoes are
  logged with their reason.
- The kill switch fired on 17 Nov, sold to cash and waited for a person; the cause, a too-strict
  bar-freshness check, was fixed and reviewed before the reset.
- Research discipline: the v2 strategy was pre-registered, failed its holdout and was never promoted.
- The AI team stopped on a failed pre-flight check and did not trade.

**Failed, and reported as failed**
- The backtest gate: Sharpe 0.20 against the 0.70 required ([`reports/BACKTEST.md`](../reports/BACKTEST.md)).
  The operator accepted it as a known risk; no parameter was tuned to pass it.
- The v2 five-day reversal: holdout Sharpe -0.74 ([`reports/V2_RESEARCH.md`](../reports/V2_RESEARCH.md)).

**Problems found before they cost anything, and fixed**
- The laptop's home internet dropped on 18 Nov: 17 of the safety checks from 15:15 to 19:45 ET failed
  or did not start (no trade was due, and the 18:30 and 18:45 ET checks passed); the move to the cloud
  removed that dependence.
- The cloud store listed only its first 100 records (fixed in `QcaApi.pages`).
- The cloud environment lacked a package and blocked every outside host (fixed before the first
  scheduled run; `docs/QCA_DEPLOYMENT.md`).
- An unasked diagnosis after a failure cost 22.73 credits; the job messages now forbid it.

## Cost

A normal cloud run costs about 1.1 credits; the morning research on the `ultimate` model costs
more. About 30 runs a trading day come to roughly 40 credits a day (the session usage is read by
`tools/qca_runs.py`).

## Run it yourself

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q                    # the full suite, offline
.venv/bin/python -m tools.run_session            # mock broker: plan + gate, nothing sent
.venv/bin/python -m backtest.run --offline       # the backtest and its gate verdict
.venv/bin/python -m tools.build_dashboard        # the dashboard from the logs
```

To reuse the agents, skills and scripts for another strategy or broker, start with
[`agents/README.md`](../agents/README.md), [`skills/README.md`](../skills/README.md) and
[`tools/README.md`](../tools/README.md).
