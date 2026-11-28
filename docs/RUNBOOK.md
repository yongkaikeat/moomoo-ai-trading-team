# Runbook

What to do, in order, in the situations that will actually happen. Times are ET. Every
command here is real and was run before this file was written.

**Current state: GO LIVE authorised on 2026-11-17 under an operator override.** The
backtest gate remains **FAIL** (Sharpe 0.20 versus 0.70 required), without any parameter
change. Competition account `5829882` is bound to the transport title *Moomoo x Qoder AI
Paper Trading Agent Challenge*, the OAuth grant includes `trade:write`,
`schedules.enabled` is `true`, and the operator-reset kill latch is clear.

`logs/` now contains decision and equity records. There is one competition-window session
date with three equity journal writes, NAV 100,000, and no fill claimed yet; the latest
plan was outside the 04:00–20:00 ET execution window and was correctly vetoed on `O4`.
Discarded pre-live runs remain under `logs/archive/2026-11-17-prelive/` and are excluded.
The dashboard charts the live book every 15 minutes, with SPY at each run (Moomoo prices:
`data/spy_marks.csv` backfills the 15-minute bars of 17-18 Nov, then the runner logs SPY in
`logs/benchmark.csv`) and the no-overlay shadow at each close when each series exists; the data
sources are under "Technical details". The v2 shadow is retired and not shown (`reports/DECISIONS.md`
row 5). It labels missing series instead of inventing data, and uses plain words for a
reader who does not trade.

Sections 1–8 are operational instructions. The isolated rehearsal scope (§0.1) remains
available for non-competition testing, but it is no longer a prerequisite for the
competition account. GO LIVE authorisation and the gate override are recorded in
`reports/DECISIONS.md`; neither record weakens the gate or a risk threshold.

## 0. Readiness record

| Item | Current evidence | State |
| --- | --- | --- |
| Backtest gate | Sharpe 0.20 vs 0.70 required (`reports/BACKTEST.md`) | **FAIL, operator override recorded 2026-11-17.** No parameter moved; the failure remains visible everywhere. |
| Competition account | `sim_trade_account_list` returns `5829882`, *Moomoo x Qoder AI Paper Trading Agent Challenge*, market 100; dry run passed `A1`/`A2` | **bound** through the gitignored local override |
| Trade authorisation | grant includes `quote:read trade:read trade:write accid:...` | **granted**; never stored in the repository |
| Kill switch | `state/kill_state.json`: `engaged: false`, manual reset at 14:57 with account-confirmation reason | **clear**; future resets remain human-only |
| Schedules | `config.yaml`: `schedules.enabled: true`, with pre-market, rebalance, close and monitor times | **configured after GO LIVE** |
| Current journal | one competition-window session date; decision and equity records; zero fills claimed | **active, results pending** |

The dated failures below remain useful history. Do not rewrite them as if they are the
current state, and never clear a future blocker by relaxing a threshold.

### 0.0 The account id is not in the repository

`moomoo.acc_id` and `account.rehearsal_account_id` are operator data, so `config.yaml`
carries empty strings and a live run refuses before it reaches the broker if nothing fills
them in. Two ways, environment wins:

```bash
cp config.local.example.yaml config.local.yaml   # gitignored; fill in the ids
export MOOMOO_ACC_ID=...                          # or this, which beats the file
export MOOMOO_REHEARSAL_ACC_ID=...
python -m tools.moomoo_auth --status              # lists what the grant sees, and the label
```

`--status` is the read-only way to find the id: it prints every visible account with its
title and marks the one `moomoo.acc_id` points at. A run started with no id exits 2 with
`moomoo.acc_id is empty`, which is a refusal, not a crash.

`MOOMOO_CONFIG_LOCAL` names the overlay file (default `config.local.yaml`; relative names
resolve beside `config.yaml`) and an empty value switches it off. The test suite sets it
empty: the overlay carries this machine's account ids and label, and a suite that reads it
is not hermetic. It is the one switch in this file that exists for tests, not for you.

`account.competition_account_label` is compared with the account *title the transport
returns*, not with the string the app menu shows. Point `acc_id` at a fresh account and
check `--status`: it prints both strings and says whether `A2` agrees before you run
anything. A title the app displays differently is not a reason to widen the check — it is
a reason to look at which account the id points at.

### The completed account transition

The sequence was completed on 2026-11-17 and is retained as the recovery pattern:

1. The operator joined the competition account in the app.
2. The OAuth grant was refreshed and returned both account visibility and `trade:write`.
3. The gitignored local override bound `moomoo.acc_id` to `5829882`; market 100 and the
   transport title match the committed assertions.
4. The operator manually reset the historical `K_not_competition` latch (§4).
5. A competition dry run passed `A1`, `A2`, `A3`, `O6`, and all four plan checks. Its only
   remaining veto was `O4` because the run occurred before 04:00 ET.

If the account identity changes again, repeat the sequence and expect one `state_rebase`
record. Never widen `A2`, copy an id into committed configuration, or let an agent reset
the latch.


### 0.1 Rehearsing on another paper account

The separate rehearsal path remains available on `4866255` ("US Margin Account [Paper
Trading]"). It is **declared** in `config.yaml`
(`account.rehearsal_account_id` / `rehearsal_account_label`) and is only reachable
through `--rehearsal`:

```bash
.venv/bin/python -m tools.run_session --broker moomoo --rehearsal \
  --json logs/rehearsal/session_result.json
.venv/bin/python -m tools.report --log-dir logs/rehearsal --state-dir state/rehearsal \
  --out reports/REHEARSAL.md
.venv/bin/python -m tools.build_dashboard --log-dir logs/rehearsal \
  --state-dir state/rehearsal --out dashboard/rehearsal.html
```

| | competition run | rehearsal run |
| --- | --- | --- |
| expected label | `account.competition_account_label` | `account.rehearsal_account_label`, swapped **in memory** |
| account id | `moomoo.acc_id` | must equal `account.rehearsal_account_id`, else refused before a broker exists |
| logs | `logs/` | `logs/rehearsal/` |
| state and kill latch | `state/` | `state/rehearsal/` |
| orders | gated on `schedules.enabled` | refused unless `account.rehearsal_orders_allowed: true` |

- `A1` (paper) and every other check still apply. `A2` is not relaxed, it is aimed: an
  undeclared `acc_id` is a refusal, and a label that does not match still kills.
- Both latches are separate files. Engaging or clearing one never touches the other.
- The label swap never reaches disk, so a plain `--broker moomoo` run cannot inherit it.

**What it proves** (run 2026-11-16 22:38 ET, `reports/REHEARSAL.md`): a live account read,
`A2` passing, regime `risk-off`, a 4,466-share `SH` hedge planned at 33.58, and the gate
vetoing that order on `O4`/`O6` because 22:38 ET is outside the execution window (09:45-15:50
at the time; 04:00-20:00 since the 2026-11-17 change). That is the whole
path except the fill, and the veto is the gate doing its job rather than a defect.

**What is left to prove**: the first broker-confirmed fill. The earlier rehearsal grant
lacked `trade:write`, so `sim_trade_input_order` was rejected at the server. On 2026-11-17
the grant was re-issued with `trade:write` and `account.rehearsal_orders_allowed` was
turned on by the operator. No fill is claimed until it appears in broker-backed logs; the
first eligible attempt must occur inside the window below.

### Unlocking the fill, in order

1. ~~Re-authorise with the write scope.~~ Done 2026-11-17. To redo it:

   ```bash
   .venv/bin/python -m tools.moomoo_auth --open
   ```

   It prints `granted scope` and never a token. If that line does not contain
   `trade:write`, the client registration is the cap — register one that declares it and
   pass `--client-id` (see `docs/MCP_CAPABILITIES.md` §Auth).
2. ~~Flip `account.rehearsal_orders_allowed: true`.~~ Done by the operator, for a full-book
   rehearsal. The flag gates this scope only and never arms the competition path.
3. Run inside the window and read back what the broker returned, not what the plan meant:

   ```bash
   .venv/bin/python -m tools.run_session --broker moomoo --rehearsal --no-dry-run \
     --json logs/rehearsal/session_result.json
   ```

   `fills` in that JSON comes from `sim_trade_history_order_list`. A `place` that returns
   no id is a failed order, not a pending one.
4. Close it again, inside the same window:

   ```bash
   .venv/bin/python -m tools.flatten_rehearsal --rehearsal                 # what it would sell
   .venv/bin/python -m tools.flatten_rehearsal --rehearsal --no-dry-run    # sell it
   ```

   It sells exactly the holding the broker reports, as `CLOSE` orders through the same
   gate (`O2b` no-short, `O3` limit-only, `O4` window). An account holding only cash
   produces no orders and one `outcome: noop` journal line. It refuses to run without
   `--rehearsal`, so it cannot be aimed at the competition book. Note the consequence of
   `A5`: if the broker holds something the rehearsal ledger never recorded, the flatten is
   vetoed until the two are reconciled — reconcile, do not delete fills.

Outside those hours every rehearsal order will veto on `O4`, usually with `O6` beside it.
The gate now admits the whole permitted session, **04:00-20:00 ET** — 17:00 to 09:00 in
Singapore — so an out-of-hours veto only happens before 17:00 or after 09:00 your time.
Prefer the regular session (**22:45 to 04:50** Singapore) for a real rehearsal: prices
mean something there, while a 04:00 ET fill is thin enough that `O6` often vetoes it.

## 1. Daily, before the open (03:45 and 08:45)

```bash
cd "/Users/kaikeat/Desktop/moomoo agent"
.venv/bin/python -m pytest -q                       # must be all green
test -f KILL && echo "KILL PRESENT - STOP" || echo "kill clear"
.venv/bin/python -c "import json;print(json.load(open('state/kill_state.json'))['engaged'])"
.venv/bin/python -m tools.run_session               # mock: plan + gate, nothing sent
.venv/bin/python -m tools.run_session --broker moomoo --rehearsal   # live path, declared account
```

A plain `--broker moomoo` run now targets the bound competition account. `A1`, `A2`, and
`A3` should pass; any regression is an incident, not an expected precondition.

`--as-of` is a mock-only rehearsal flag; a live broker session always runs at the
current time, because a quote stamped now cannot be aged against a synthetic clock.

Read the session summary and check, in this order:

1. `kill=False`, `halt=False`.
2. Regime and hedge line: does it match what you see in the index?
3. Every planned order shows `approved 1` / `vetoed 0`, or a veto you can explain.
4. `plan checks 4/4 passed`.

If a veto appears and you cannot point at the rule that produced it, stop. Do not
"fix" it by editing `config.yaml` at 09:40.

### Approving the AI's advice (03:45-09:55 ET, 16:45-22:55 UTC+8)

The research analyst gives two recommendations each morning, and the Slack bot posts each one with
the cut, the reason and the news links it read:

- **03:45 ET (16:45 UTC+8)**, the early recommendation, before pre-market trading opens at 04:00.
- **08:45 ET (21:45 UTC+8)**, the update before the open. It says whether it confirms, amends or
  withdraws the early one, and it replaces an early recommendation that is still waiting; the bot then
  says in the early thread that replies there no longer count.

Both runs read the cut in force and your last three decisions (yesterday's included), and every cut is
measured from the normal plan, so the AI never cuts a plan that is already cut. With a cut in force, the message names one
of three choices: continue it (`approve 40`, `reject` or no reply keep a 40% cut), end it (`approve 0`)
or change it (`approve 25`, any amount from the normal plan).

Reply **in the newest thread** before 09:55 ET. The first run after your reply acts on it; checks run
every 30 minutes from 04:00 ET, when pre-market trading opens, so a reply at 16:50 UTC+8 acts at 17:00 UTC+8.

| Reply | Effect at the first run after it |
| --- | --- |
| `approve` | the AI's advice is used |
| `approve 30` | 30% less risk instead (0 to 100, in steps of 5; `approve 100` means all cash) |
| `approve 0` | back to the normal plan |
| `reject` | the recommendation is dropped; the cut in force stays |
| no reply, a late reply, or anything else | nothing changes; the cut in force stays |

A decision stays in force until a new approval replaces it, across days, so a cut can last for days;
the message says since when (`cut_since`), and the AI is told to recommend ending it once its reason has
passed. The first run after 09:55 closes a recommendation nobody answered: it records the missing
reply for the next morning's AI and changes nothing else. Only replies from `config.yaml`
`approval.approver_user_ids` count, and the last valid one before a run wins; once a run has acted on a
reply, later replies in that thread do not count. The next run answers such a reply in its thread (🔒 "Your
reply changed nothing", with the reason: already acted on, replaced by a newer recommendation, or after
09:55) and says what to do instead. A new or changed cut trades at the first run after the reply, even when it moves no fund by more than the 2% drift limit (since 23 Nov). Every cut is measured from the normal plan, so `approve 40` on two days in a row is one 40% cut. If yesterday's cut still holds, the message says so, and says that `reject` or no reply ends it and how much the normal plan buys back.
The decision is journaled as `overlay_approval` and shown in Slack and on the dashboard.

## 2. During the session (04:00-20:00 ET permitted; the strategy uses the 09:45-15:50 core)

The system may trade anywhere in the permitted window (`O4`). The strategy's own decisions
are taken on regular-session data, so ordinary rebalancing still belongs in the core hours;
pre-market and after-hours are for reacting to something, not for routine turnover. The monitor is designed to run every
30 minutes while positions are open (`risk.monitor.interval_minutes`).

```bash
.venv/bin/python -m tools.run_session               # idempotent: fills today are skipped by R3
.venv/bin/python -m tools.report --session $(date +%F)
```

An order that does not fill is cancelled after 5 minutes and the residual is retried
exactly once, with the same idempotency key. A second retry is a bug, not a policy.

### Same-day re-entry (2026-11-17)

R3 now scopes order identity to a ledger-derived position cycle. The first cycle keeps
`{date}:{symbol}:{side}` for compatibility. A confirmed positive-to-zero transition in
the fill ledger advances that symbol's cycle for the day; the next entry and its exit
use `:cycle1`, then `:cycle2`, and so on. Partial exits do not advance the cycle. Restarts,
price changes, unfilled attempts, and residual retries retain their existing cycle key.
The gate checks both the expected cycle and unused key; account/ledger agreement, kill,
halt, entry blocks, and daily limits remain mandatory. Historical fills and their keys
are never deleted. Each new day starts cycle zero while earlier fills establish inventory.

The local scheduler was stopped for this change at the operator's request and must stay
stopped until the operator approves restarting. No re-entry order was sent during testing.
This supersedes the local-running observation in the earlier QCA migration status below.

## 3. After the close (16:30)

```bash
.venv/bin/python -m tools.report
.venv/bin/python -m tools.build_dashboard
```

Then check the three numbers that would change a decision:

| Number | Where | Act when |
| --- | --- | --- |
| Drawdown from peak | `reports/PERFORMANCE.md` | -3% halves gross; -5% flattens and halts |
| Day P&L | same | -1.5% blocks entries; -2% flattens |
| Consecutive stop-outs | `state/risk_state.json` | 3 in a row blocks entries for a session |

## 4. Kill switch

**Engage:**

```bash
touch KILL
.venv/bin/python -m tools.run_session               # the next evaluation latches it
```

The latch cancels open orders, flattens, pauses schedules and writes
`logs/incidents.jsonl`. The block is permanent across restarts: the state file records
it and the gate refuses every order that is not a close (`A3`).

**Release — a deliberate human act.** There is no automatic reset and no expiry.

```bash
rm KILL
.venv/bin/python -c "from datetime import date; from risk.killswitch import KillSwitch; \
k = KillSwitch(); print(k.reset(operator='<your name>', reason='review complete', session_date=date.today()))"
.venv/bin/python -m pytest -q
```

`reset()` refuses an empty operator or reason: the audit trail is the point.

A reset clears **control state only**. It does not restore virtual funds, does not
re-open the hedge sleeve and does not reset the drawdown ladder — those need their own
explicit steps, and restoring funds with a Reset Card is a disqualifying act under the
handbook (`docs/COMPETITION_RULES.md` G18). No agent may attempt it.

## 5. Incident playbook

| Symptom | First check | Action |
| --- | --- | --- |
| `A1`/`A2` veto | account label and environment in `state/` | wrong account: stop, engage `KILL`, reconnect to the competition paper account |
| `K1` veto | `logs/decisions.jsonl` inputs for that order | expected: the planner refuses to overdraw; if it fired on a full-gross plan, that is a sizing bug — open a ticket, do not raise the cap |
| `A5` ledger mismatch | `broker.ledger.rebuild()`, compare to the broker snapshot | halt trading for the day; the ledger is rebuilt from `logs/fills.jsonl`, and any disagreement means a fill was missed |
| `O5` stale quote | MCP freshness field | wait; if it persists, `KILL`. Do not trade on a stale mark |
| `K_missing_bar` | session date vs last bar date | usually a holiday or a half day; do not "extend" the data |
| `R2` / `K_order_errors` | the broker error text in the decision log | 3 errors in a run latches the kill switch by design |
| A partial fill | `logs/decisions.jsonl` `partial_fill` | expected behaviour; the residual is cancelled and retried once, and each partial is a separate execution for the 200-order count |
| A dashboard comparison series is empty | the series note in the comparison panel | the source file has no usable competition-window marks yet; empty is honest and must not be backfilled by hand |

## 6. Weekly review (Friday 22:00 ET)

Handbook §10 marks weekly returns at Friday 22:00 ET, so the review happens after that,
not at the close.

1. `logs/equity.csv` last row vs the Friday mark.
2. `reports/PERFORMANCE.md` weekly table.
3. Rolling 60-session IC of the score (see `tools/diag_bt.py` for the calculation). Two
   consecutive negative quarterly reads is the pre-registered invalidation in
   `docs/STRATEGY.md` §10.
4. Order count per day: 12 internal, 200 handbook. Anything near 12 means the strategy is
   churning.

## 7. GO LIVE authorisation record

Each line is a gate, not a formality. Completed items are dated by the decision log:

- [x] The operator said **GO LIVE** in writing on 2026-11-17.
- [x] The backtest gate remains FAIL, and the operator explicitly accepted that failure in
      `reports/DECISIONS.md` and `config.yaml` without changing a threshold.
- [x] Moomoo MCP is connected to competition account `5829882`; `A1` and `A2` pass with
      the transport's real label.
- [x] `docs/MCP_CAPABILITIES.md` lists verified tool names; `agent_config/mcp_tools.json`
      exists and `require_capabilities()` passes.
- [x] A full dry run logged `4/4` plan checks and no unexplained veto; `O4` correctly
      blocked the pre-window attempt.
- [x] The kill switch reset path was exercised by the operator (§4); the latch is clear.
- [x] `schedules.enabled` is `true` after GO LIVE.
- [ ] A Slack channel receives one test message; the token must live in a gitignored `.env`,
      never in the repo, the dashboard or a prompt (handbook §12.4).

## 8. Schedule management

### QCA persistence migration — 2026-11-17T12:01:03Z

All six managed QCA schedules are paused; legacy remains paused. The local 15-minute
scheduler remains the execution owner. The native-state implementation is local and
unpublished. The first broker-free QCA acceptance Session was rejected with HTTP 402;
no sandbox was created. Resolve QCA billing/session access before resuming acceptance.
`docs/QCA_DEPLOYMENT.md` records resource IDs, safety gates, and the restart procedure.

Do not unpause the old hourly monitor or run local and cloud execution simultaneously.
The planned replacement is one `*/15 5-19 * * 1-5` coordinator with Python dispatch for
named slots, calendar guards, and final flatten. It is not enabled yet.

Cloud failure recovery differs from a local process restart: retain the non-expiring
owner and pending order record, confirm the old QCA Session is stopped, reconcile broker
orders/fills, and obtain human approval before changing ownership. When the owning session stopped with an order
pending, the operator runs `python -m tools.cloud_admin recover --operator NAME` (add `--cut-traded` when every
order of the approved cut has filled): it reads that order's result in the broker history (read-only), refuses
an order that is still open, appends the fill with the runner's bookkeeping, and frees the store. One case needs no
person: a Moomoo error with nothing pending comes from a read (every order intent is saved before its broker call),
so the run frees the store itself, without completing its slot, and reports "Moomoo read failed". Never clear the
kill switch as a side effect of recovery, infer a fill from a submission timeout, or
restore a pre-cutover local snapshot after cloud trading. Worker commands cannot
initialize missing production state or enable cloud orders automatically.

The tables below retain the original schedule specification; the migration status above
is authoritative until cutover is verified.

GO LIVE has been granted and the configured schedule is enabled. Managed/Forward schedule
resources must still preserve the timing and concurrency constraints below; configuration
is not evidence that every remote trigger has already fired.

| Field | Value |
| --- | --- |
| `trigger_policy` | `cron`, 5 fields, minute-first, explicit `timezone: America/New_York` |
| Pre-market run | `45 3,8 * * 1-5`: the early recommendation at 03:45 and the update at 08:45 |
| Rebalance run | `0,30 10 * * 1-5`: the 10:00 decision run, and at 10:30 a safety check (the runner decides from the time) |
| Close run | `0,30 16 * * 1-5`: a safety check at 16:00 and the close run at 16:30 (the runner decides from the time) |
| Monitor | `0,30 3-9,11-15,17-19 * * 1-5`; the 03:00 and 03:30 checks refresh the Moomoo token for the 03:45 research (no order before 04:00, gate O4); with the 10:30 and 16:00 runs above, a check every 30 minutes from 04:00 (pre-market trading opens) to 19:30; 03:00-19:45 enforced in code |
| `execution.session_mode` | `new_session` |
| `max_concurrent_runs` | `1` (a clash is recorded as `concurrency_limit_reached`) |

Pin the skill version on the agent that trades. A later upload must not silently change
behaviour mid-competition (`AGENTS.md`).

## 9. End of window

- 27 Nov, 13:00 ET: the competition cut-off. The result is the value at this regular-session
  close (handbook §10); after-hours trades that day do not count. There is no flatten
  (`strategy.end_of_window.flatten_enabled: false`, operator decision of 26 Nov): the book stays
  invested, and the dashboard shows the value at the close as the competition result.
- After the cut-off the runs go on as a demo outside the competition, and the dashboard labels
  them so. They stop at the close on `strategy.end_of_window.flatten_date` (10 Dec).
- After the last run: pause every deployment and revoke the tokens (`AGENTS.md` §6).

## 10. Credit discipline

Budget against **1,500** credits, the lower of the two figures the handbook quotes
(`docs/COMPETITION_RULES.md` §12.5). The monitor is configured to call a model only on a
breach (`risk.monitor.llm_only_on_breach`), so a quiet session costs nothing beyond the
scheduled commands.
