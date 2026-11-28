# Risk

Three layers, each able to stop the system without the others:

1. **Gate** (`risk/gate.py`) — every order, before it exists. 29 order checks, of which each
   order runs the 21–28 that apply, plus 4 plan checks. No order bypasses it, including closes.
2. **Monitor** (`risk/monitor.py`) — once per session before planning, plus every 30
   minutes while a position is open. Sets kill, halt, entries-blocked, gross cap.
3. **Kill switch** (`risk/killswitch.py`) — latched, manual reset, survives restarts.

Nothing above can be overridden by an agent, a prompt or a schedule. The only inputs
are `config.yaml`, broker state and the clock.

## 1. Per-order checks

`A` account, `O` order integrity, `C` eligibility, `E` exposure, `K` cash, `N` counts,
`R` behavioural. Source is `handbook` (a competition rule) or `internal` (stricter than
the handbook, our choice).

| # | Check | Fails when | Source |
| --- | --- | --- | --- |
| A1 | account is paper | `environment != paper` | handbook §1.2 |
| A2 | account is the competition paper account | label does not match `account.competition_account_label` | handbook §1.1 |
| A3 | kill switch clear | kill active and the order is not a close | internal |
| A4 | not halted | halted and the order is not a close | internal |
| A5 | broker matches ledger | any symbol quantity differs from the ledger rebuilt from fills | internal |
| O1 | instrument in universe | symbol not in `universe.trading_symbols` | handbook §2 |
| O2 | buy-to-open / sell-to-close | a sell tagged as an open, or a short intent | internal |
| O2b | sell does not exceed the long position | `qty > held` — no shorting, ever | internal |
| O3 | limit order only | `limit_price <= 0` | internal |
| O4 | inside the execution window | not 04:00-20:00 ET | handbook §2, 04:00-20:00 permitted |
| O5 | quote is fresh | age > 120s, or no quote | internal |
| O6 | limit inside the price band | more than 10 bps from mid, against the side | internal |
| O7 | whole shares | non-integer quantity | internal |
| O8 | minimum notional | below USD 500 | internal |
| C1 | share price floor | price < USD 1.00 | handbook §2 |
| C2 | market cap / AUM floor | reference AUM < USD 500m, or unverified | handbook §2 |
| E1 | single asset <= 40% NAV | post-trade weight above the handbook cap | handbook §4 |
| E2 | single asset <= 25% NAV | post-trade weight above our cap | internal |
| E3 | hedge sleeve <= 15% NAV | hedge order above its own cap | internal |
| E4 | open positions <= 100 | a new position takes the count over 100 | handbook §4 |
| E5 | open positions <= 5 | a new position takes the count over 5 | internal |
| E6 | gross <= 100% NAV | post-trade gross above NAV | internal |
| E7 | gross respects the correlation cap | correlation guard is active and gross above 50% | internal |
| K1 | cash never negative | post-trade **cash** < 0 — cash, not buying power | handbook §5 |
| N1 | executed orders <= 200 | executions today +1 > 200 | handbook §4 |
| N2 | executed orders <= 12 | executions today +1 > 12 | internal |
| R1 | new entries permitted | entries blocked (daily loss or consecutive stop-outs) and this is a buy | internal |
| R2 | order error burst below limit | 3 order errors already recorded today | internal |
| R3 | idempotency key unused | `{date}:{symbol}:{side}` already filled today | internal |

`K1` is the one that matters most. Moomoo reports buying power on margin accounts, so
the system reads `Account.cash` and asserts it non-negative; `E6` bounds gross so the
two constraints cannot fight each other.

### Plan checks

| # | Check | Fails when |
| --- | --- | --- |
| P1 | hedge and equity ETFs never held together | SH positive *and* any non-defensive equity positive |
| P2 | at least 3 distinct tickers when invested | 1-2 distinct tickers are held and the book is not fully in cash |
| P3 | plan gross <= 100% NAV | the plan as a whole exceeds NAV |
| P4 | plan leaves cash >= 0 | the plan as a whole overdraws |

**P2 counts every held ticker, the hedge sleeve included.** Until 2026-11-17 it excluded
SH, on the reasoning that a risk control which may be the only position would otherwise be
impossible to hold at all. That was our reading, not the organisers': their rule is "at
least 3 distinct tickers", full stop, and under our version a risk-off book could hold SH
alone and pass. The fix is on the planner side rather than by keeping the exemption:
`strategy/engine.py` now pads any invested book to the floor with `SGOV` then `IEF` at 5%
NAV each, *inside* the risk-off gross cap, so SH is never the only holding and P2 can count
it honestly. An all-cash book is still legal and is never padded
(`docs/COMPETITION_RULES.md` D5, `tests/test_engine.py`, `tests/test_gate.py`).

## 2. Monitor triggers

Evaluated at the start of every session and every 30 minutes while positions are open.

| # | Trigger | Threshold | Action |
| --- | --- | --- | --- |
| M1 | daily loss | -1.5% of day-start NAV | block new entries |
| M2 | daily loss | -2.0% | flatten everything |
| M3 | drawdown from peak | -3.0% | halve gross |
| M4 | drawdown from peak | -5.0% | flatten and halt |
| M5 | consecutive stop-outs | 3 in a row | block new entries for 1 session |
| M6 | average pairwise correlation | > 0.85 over 20 sessions | gross cap 50% |
| M7 | underperformance | window return <= -3% **and** benchmark window return > 0 | halt |
| M8 | hedge sleeve cumulative loss | >= 1% of starting NAV | disable the sleeve |

Kill triggers, all of which latch:

`K_kill_file` (a `KILL` file exists) · `K_config_flag` · `K_not_paper` ·
`K_not_competition` · `K_negative_cash` · `K_ledger_mismatch` · `K_stale_quote` ·
`K_missing_bar` · `K_order_errors` (3 in a run).

## 3. Kill switch semantics

Engaging it: cancel open orders, flatten, pause schedules, write an incident. Every
part is recorded in `logs/incidents.jsonl` and `logs/decisions.jsonl`.

What it does **not** do:

- It does not reset itself. Clearing requires a human to delete `KILL` or call
  `KillSwitch.reset()` deliberately.
- It does not restore virtual funds. A reset restores *control state* only. The handbook
  prohibits Reset Cards and revival features outright (`docs/COMPETITION_RULES.md` G18),
  and no agent may attempt one.
- It does not re-enable the hedged sleeve or the drawdown ladder. Those need their own
  explicit reset.

While the kill switch is active the gate still permits **sell-to-close** (`A3`), because
a latched switch must never trap the book in a position.

## 4. The ladders, and why they are ordered

```
daily:     -1.5%  block entries        -2.0%  flatten
drawdown:  -3.0%  halve gross          -5.0%  flatten + halt
```

`settings.validate()` refuses to start if the block threshold is not above the flatten
threshold, or if the halve threshold is not above the flatten-and-halt threshold. An
inverted ladder would flatten before it warned, which is a worse failure than the
drawdown itself.

Drawdown is measured from peak NAV since the window started (`state.peak_nav`), not
from the day's open, so intraday noise does not halve the book on a normal reversal.

## 5. Costs are a risk control too

At 64x annual turnover, 5 bps a side is about 3.2% a year — larger than the strategy's
entire return. That is why:

- the handbook fee schedule is modelled as its own backtest variant (C), not folded into
  the gate cost;
- a rebalance needs a 2% NAV drift, a membership change, a hedge flip or a new approved cut before it fires;
- the 5-minute cancel policy exists: an unfilled limit is cancelled rather than chased,
  because chasing converts a cost into a worse cost.

## 6. Three defects found during verification

All three were found by running the code, all are fixed, all have regression tests. They
are listed because a risk document that only describes intent is not trustworthy.

| Defect | Effect | Fix | Test |
| --- | --- | --- | --- |
| Cost charged twice in the backtest: fill price shifted 5 bps *and* 5 bps deducted from cash | Variant B read -16.1% (Sharpe -0.37) instead of +8.0% (0.20) | split into `_fill_price()` (impact, once) and `_cost()` (handbook cash fees only) | `tests/test_backtest.py` |
| Sizing measured at the mid while the gate charges the limit | a 100%-gross plan would have been vetoed on `K1`; the hedge was vetoed on `E3` at 15.015% | size against `_tick(price, BUY, band)`, floor | `test_full_gross_plan_is_approved_and_leaves_cash_non_negative`, `test_hedge_sized_at_its_cap_still_passes_the_hedge_limit` |
| Limits priced off the last trade while `O6` measures against the mid | on a live 1-cent spread the last print is the ask (buys) or the bid (sells), the limit lands 0.4 bps outside a band that is spent in full, and **every buy is vetoed** — the dry run on 2026-11-17 vetoed SH and SGOV on `O6` for exactly this | price off `MarketView.band_reference()` = `Quote.mid`, the same reference `O6` uses, and let the band stay at 10 bps | `test_buys_clear_the_band_when_the_last_print_is_at_the_ask`, `test_sells_clear_the_band_when_the_last_print_is_at_the_bid` |

None of the three changes a strategy parameter. The first corrected a measurement; the
second corrected two size calculations that would have made the live path reject its own
plans — the dry run on 2026-11-16 vetoed its only order before the fix, and passes all
four plan checks after it. The third is the same class of defect one layer down: a
pricing reference that disagreed with the check enforcing it. It cannot appear offline
because every fixture quotes `bid == ask == last`, which is precisely why it survived to
the first live dry run; `test_every_limit_sits_inside_the_price_band` had been asserting
the invariant against a book where the two references coincide.

## 7. What the backtest does not enforce

Variant D applies the live-only overlay (daily-loss halt, drawdown ladder,
underperformance halt) and returns -2.6% at 1.8% vol. The gate is evaluated on variant B,
which excludes those overlays; merging them into the reported number would flatter the
strategy by quietly reducing its exposure. See `docs/ARCHITECTURE.md` §6.

### Which trigger keeps variant D in cash (measured 2026-11-17)

The earlier explanation — "a -1.5%/-2% daily ladder fires constantly on a 5.6%-vol book" —
is wrong. Running variant D's overlay with event instrumentation over 2019-01-01..2026-11-17
(1,980 sessions) gives:

| Overlay event | Times fired |
| --- | --- |
| `halt` (drawdown ladder, -5% from peak) | **1**, on 2019-10-02 |
| `day_flatten` (daily loss, -2%) | **0** |
| entries blocked (3 stop-outs in a row) | 25 |
| correlation cap | 8 |
| sleeve disabled | 1 |

So variant D trades for 9.5 months and then holds cash for the remaining **1,790 of 1,980
sessions (90.6%)**: every session in 2020-2026 has zero gross exposure. The trigger is the
M4 drawdown-overlay halt, not the daily ladder: it fires once on **2019-10-02** when peak
drawdown crosses -5%. In the backtest this overlay is only an approximation and `halted`
is a one-way latch; unlike the live operating process, the simulator models no recovery or
operator-reset transition that can clear it. Variant D therefore stays in cash for about
1,790 sessions and reports -2.6% total return; after the halt there is no market exposure,
so later sessions add no strategy return and the residual loss reflects the pre-halt trading
friction and fees. This is an analysis finding only: **no threshold is changed**.

Two consequences worth stating plainly:

- **M7 is absent from the backtest entirely.** Only the daily-loss and drawdown triggers are
  modelled in `backtest/engine.py`; the underperformance halt exists in the live monitor
  and is covered by tests, but no backtest number includes it.
- **The -5% ladder can end our competition early.** A 5.6%-vol book reached -11.4% peak
  drawdown in the backtest, so a -5% peak drawdown inside the 8.5-day window is plausible.
  When it fires, the strategy flattens and latches, and it stays flat until the operator
  resets it. That is a deliberate safety property, not a bug, and the threshold is not
  changed here — but it means the realistic worst case of the competition is a flat book,
  not a large loss.

## 8. The risk budget was tested for scaling, and declined

On 2026-11-17, ahead of an event-heavy competition week (NVIDIA earnings 17 Nov after the
close, FOMC minutes 18 Nov, PCE 25 Nov, a closed 26 Nov and a half day on 27 Nov), the
question was whether to take on more risk. Three budgets were measured on identical bars
(`reports/DIAGNOSIS.md`, "What raising the risk budget does"):

| Budget | Vol | Sharpe | MaxDD | Expectancy/trip | P(>+3% in 8 sessions) |
| --- | --- | --- | --- | --- | --- |
| **kept: 8% target, 0.75% stop, top4 / 25%** | 5.6% | **0.20** | **-11.4%** | +$2.26 | 0.3% |
| declined: 12%, 1.10%, top4 / 30% | 7.3% | 0.17 | -15.3% | +$2.17 | 1.0% |
| declined: 14%, 1.40%, top3 / 33% | 8.1% | 0.11 | -21.4% | +$1.59 | 1.9% |

**Decision (operator, 2026-11-17): keep the current budget.** Raising it lowers realised return,
lowers Sharpe and nearly doubles drawdown, because the edge per trade does not scale with size
while the stop-outs and the friction do. It buys only a wider right tail.

Two supporting facts, both recorded so the decision is auditable rather than a preference:

- Realised volatility is 5.6% against an 8% target: the 25% name cap and the 0.75%-of-NAV stop
  budget bind before the vol target does. Even closing that gap lowers Sharpe (0.20 to 0.17).
- A single-stock catalyst reaches this book as an overnight gap in an index ETF, and a trailing
  stop evaluated on daily bars cannot cap a gap. Position size is the only defence, so adding
  risk increases precisely the loss the stop budget cannot bound.

## 9. Evidence trail

| File | Contents |
| --- | --- |
| `logs/decisions.jsonl` | every gate verdict with the 21–28 order check results that apply to the order (a sell runs 21 or 22, a buy 26 to 28), the 4 plan checks, every veto reason |
| `logs/fills.jsonl` | every fill, its idempotency key, fees, sleeve |
| `logs/equity.csv` | one row per session: NAV, cash, gross, drawdown, day P&L, regime, halted, kill |
| `logs/incidents.jsonl` | kill engagements and the actions taken |
| `state/risk_state.json` | the latest monitor verdict and all trigger details |
| `state/target_weights.json` | the last plan: desired weights, hedge decision, every candidate scored |

All append-only. The dashboard and the reports are rebuilt from these files, so a
reviewer can check any claim in this document against the log line that produced it.
