# Competition Rules — Moomoo x Qoder AI Trading Agent Challenge

**Source:** Participant Handbook, https://moomoo-qoder-challenge-rgkelnyuzbm.qoder.website/
**Retrieved:** 17 Nov 2026 (page fetched successfully, 770 lines)
**Status:** Authoritative rule set for `risk/gate.py`. Transcribed from the handbook, not from the working prompt.

## 0. Precedence

This file is derived from the handbook. Where the handbook and the working prompt disagree, **the handbook wins**. Section 14 lists every divergence that was found and how it was resolved.

The handbook states its own precedence over the market: "Where there is any discrepancy between simulated market data or results and the actual market, the simulation system records and results will prevail." Consequences are recorded in §11.

Rules marked **[internal]** are stricter-than-handbook restrictions carried over from the working prompt. The gate enforces handbook limits as an outer bound and the internal limits inside them. A stricter internal rule never breaches the handbook; it only forgoes permitted latitude.

---

## 1. Account and eligibility

### 1.1 The account must be the competition paper account, not just any paper account

> All trades must be placed in the dedicated competition paper trading account. Trades made in any other paper trading account do not count toward your challenge ranking.

Path: moomoo app → Discover → Paper Trade → Competition → under Ongoing select **Qoder AI Trading Agent Challenge Paper Trading Account**.

Verification before trading: the Paper Trade screen shows the competition account name at the top, and Net Assets displays the competition balance. The handbook adds: "If you have more than one paper trading account, always double-check the account name before placing trades — your agent must trade in this account only."

> **Effect on the gate:** the existing "account is paper" assertion is insufficient. The gate must assert the account is paper **and** resolves to the named competition account. Account name mismatch = kill switch.

**Implementation note (verified 2026-11-17):** the app menu string above is not the string
the transport returns. `sim_trade_account_list` titles the joined account **Moomoo x Qoder
AI Paper Trading Agent Challenge** (`acc_id 5829882`, `market_id 100`, NAV 100,000, no
positions). `A2` and `K_not_competition` compare the transport title by exact equality, so
`account.competition_account_label` carries that string; the menu path above is how a human
finds the account, not what the assertion compares. Operator-confirmed in
`reports/DECISIONS.md` row 3.

### 1.2 Paper only

> All trading must take place in a moomoo paper-trading (SIMULATE) account using simulated funds. Live brokerage accounts, real capital, and real order execution are outside the scope of this challenge and are not permitted. Do not point any agent you build here at a live account.

### 1.3 Starting capital

> Each participant starts with USD 100,000 in virtual funds.

### 1.4 Access paths

- **Desktop:** Extensions → Connectors → `moomoo OpenAPI` (publisher: moomoo) → OAuth with Moomoo ID. Enabled per session via the MCP/tools selector.
- **Cloud Agents:** run in their own container with no browser session and no local OpenD; they cannot reuse the Desktop login. Access is via a Vault entry of credential type `MCP OAuth` pointing at `https://mcp.moomoo.com/mcp`. "Attach this vault to every agent or session that needs Moomoo tools; a session without the vault will simply have no Moomoo tools and will not warn you."
- **Skills:** Cloud sessions do not inherit Desktop skills. One zip per skill, at most one top-level folder named exactly as the `name` in `SKILL.md`, ≤ 50 MB, YAML frontmatter carrying `name` and `description`. Upload one zip at a time in the Cloud Agents console.
- **MCP OAuth consent:** permissions offered include Market Data and Watchlists (selected by default). Order placement and account permissions must be explicitly granted in the same consent screen if the trading path is to work.

---

## 2. Eligible products and trading hours

> - Only U.S.-listed stocks, ETFs, and options may be traded. All other instruments are excluded.
> - Trading is available during U.S. pre-market, regular, and after-hours sessions, from 4:00 AM to 8:00 PM ET.

The working prompt restricted trading to regular hours. That was an **[internal]** choice, never a competition rule, and on **2026-11-17 the operator reversed it**: the gate now admits the full permitted session, 04:00–20:00 ET (see §14, divergence D1). The order payload declares `order_trade_time_type = 2` so the broker is told extended sessions are intended, and that flag is derived from the window so the two cannot drift apart.

Options are eligible for the competition but **out of scope** for this system (§6).

---

## 3. Account, margin, short selling and financing

> - Margin trading and short selling are available.
> - Margin requirements:
>   - Long positions: 50% initial margin; 40% maintenance margin.
>   - Short positions: 60% initial margin; 50% maintenance margin.
> - Interest is charged daily after market close:
>   - Margin financing interest: 4.8% per annum
>   - Short-selling interest: 6.0% per annum

These figures match the working prompt exactly. The system uses **neither** margin nor short selling **[internal]**, so 4.8% / 6.0% are never payable. Per the prompt's rule 5, the cash balance is nonetheless logged at each close as proof that no financing accrued.

---

## 4. Trading and position limits

> To support fair and orderly competition, the following restrictions apply:
> - Stocks priced below USD 1 are not eligible for trading.
> - Stocks and options of companies with a market capitalisation below USD 500 million are not eligible for trading.
> - A maximum of 200 executed orders per day is permitted. Cancelled or amended orders are not included.
> - Participants may hold a maximum of 100 positions at any one time.
> - Exposure to any single stock may not exceed 40% of total account assets. This limit will not apply where it is exceeded solely due to price movements or option exercise.

Notes that change enforced behaviour:

1. **Order counting basis.** Only *executed* orders count. Cancelled and amended orders are free. The internal cap of 12 executed orders/day is unaffected but must be measured the same way (executions, not submissions).
2. **Position ceiling.** 100 concurrent positions is a new outer limit absent from the working prompt. It is never binding against an internal max of 5 positions, but the gate must carry it so the rule set is complete.
3. **Drift exemption on the 40% cap.** The single-asset limit does not apply where the breach arises *solely* from price movement or option exercise. A passive overweight must therefore trigger a rebalance, not a hard compliance failure. The internal 25% cap and the 2% drift rebalance trigger operate inside this.
4. **Scope of the thresholds.** Both the USD 1 floor and the USD 500 million floor are written against *stocks* (and options on *companies*). ETFs are not companies, so neither threshold is handbook-mandatory for an ETF. The prompt's "share price ≥ USD 1.00 and market capitalisation ≥ USD 500 million (AUM for ETFs)" test is therefore **[internal]** — retained, and stricter than the handbook requires (see divergence D2).

---

## 5. Risk controls: liquidity and forced liquidation

> - If remaining account liquidity falls below zero during trading hours, the system may initiate forced liquidation.
> - Participants are responsible for monitoring their positions, liquidity and margin requirements at all times.

The no-margin / never-negative-cash rule in the working prompt is **[internal]** and is the primary defence. The handbook's forced liquidation is the consequence of breaching it, and is treated as an additional kill-switch trigger rather than a capital-management tool.

---

## 6. Options (eligible for the competition, excluded from this system)

> - All in-the-money (ITM) options expiring on a given day will be automatically exercised after market close.
> - Where sufficient funds are available, the corresponding underlying securities will be bought or sold.
> - If funds are insufficient, the system will execute all possible transactions and may forcibly liquidate positions as necessary to meet margin requirements.
> - Out-of-the-money (OTM) options will expire worthless.
> - Index and stock options will be settled using the market closing price on the expiry date.

The system trades no options (`options_hedge.enabled: false`) **[internal]**. Because §6 confirms that auto-exercise can force underlying purchases and trigger liquidation, keeping options at zero is a hard precondition for the never-negative-cash rule, not a stylistic choice. Any future options extension must re-derive the cash gate for assignment.

---

## 7. Corporate actions

> Supported corporate actions are limited to:
> - Dividends
> - Stock splits
> - Reverse stock splits
> - Ticker-symbol changes
>
> If a company is delisted, trading in that security will no longer be available. On the second business day after delisting, the system will credit virtual funds equal to the security's last closing price to the participant's competition account.

Implications: backtests must use split- and dividend-adjusted series; the ledger reconciliation must tolerate symbol renames; a held ticker that stops quoting is a reconciliation event (see the kill-switch trigger for missing bars), not a silent zero-price mark.

---

## 8. Order matching and partial fills

> - The paper-trading system simulates actual market trade-by-trade volume.
> - An order will not be filled merely because its price condition is met; matching market volume must also be available.
> - Where actual market trade volume multiplied by 20 is less than the order quantity, the order may be partially filled. Any unfilled balance will remain pending until matched or cancelled.

Implications for execution:

1. A limit order touching the market does not guarantee a fill. Advisory fills must come from the broker, never inferred from quotes.
2. Fill quantity may be less than order quantity; the fill cap is 20× the real traded volume at that time. `logs/fills.jsonl` must record partial fills as separate executions, and the 200/day and 12/day caps count each execution.
3. Unfilled balance stays working indefinitely. The 5-minute cancel-and-retry-once policy must issue an explicit cancel; "expire" is not automatic.
4. The idempotency key (date+symbol+side) must not be defeated by a cancel/retry of a *partially* filled order — the retry must be for the residual quantity only.
5. Low-volume instruments (SGOV during extended hours, SH on quiet days) are the realistic partial-fill risk. Internal "regular hours only" reduces but does not remove it.

---

## 9. Virtual fees

> All fees are simulated only and do not represent actual charges.

**Stocks / ETFs:**

| Item | Amount |
| --- | --- |
| Commission | USD 0 |
| Platform fee | USD 0.99 per order |
| Transaction activity fee | USD 0.000166 per share **sold**, capped at USD 8.30 per trade |

**Options:** USD 0.65/contract (premium > USD 0.10), USD 0.15/contract (premium ≤ USD 0.10), minimum USD 1.99 per order; platform fee USD 0.30/contract; activity fee USD 0.00279/contract; regulatory fee USD 0.015/contract. Not applicable — no options traded.

**Effect on the backtest assumption.** The working prompt's backtest gate specifies 5 bps per side. That is a modelling assumption, not a handbook rule, and it is *not* the fee schedule actually charged. At the internal minimum trade size of USD 500, the platform fee alone is ≈ 20 bps of notional; at a USD 25,000 position it is ≈ 0.4 bps. The backtest report must therefore state both: the required 5 bps/side model, and a fee-aware variant computed from this schedule (USD 0.99/order plus sell-side activity fee), so the drag from the 12-order/day internal cap is visible. Turnover and net-of-fee figures in `reports/` must use the handbook schedule, since that is what the ranking is measured on.

---

## 10. Competition settlement and ranking basis

> - Final results will be calculated using regular-market closing prices on the final competition day.
> - The value of options exercised on the final day will be included in the final ranking.
> - Trades executed during after-hours trading on the final day will not be included in competition results.
> - Weekly return figures are based on prices as of 10:00 PM ET each Friday.

Implications:

1. The final mark is the regular-session close of the final competition day. Flattening to cash at 12:30 ET on 27 Nov (per the prompt) was compliant; on 26 Nov the operator dropped it. The book stays invested through the 13:00 ET close, and the dashboard shows the value at that close as the competition result. An organiser said in the participants' chat that a profit counts for sure only when it is booked before 28 Nov, and that positions open after 28 Nov depend on the participant's own reporting; the operator accepted this.
2. Any after-hours trade on the final day is invisible to the ranking. The runs after the 13:00 ET close on 27 Nov, and every run until the 10 Dec close, are a demo outside the competition; the dashboard labels them so. (The 15:50 ET internal cut-off that this line once named was removed when D1 was reversed on 2026-11-17.)
3. The dashboard's weekly return must use Friday 22:00 ET prices, not the Friday close and not NAV at the 16:30 ET close run.

---

## 11. Prohibitions, fair play and disqualification

> - The use of any Reset Card, revival feature, or equivalent mechanism to restore virtual funds is strictly prohibited during the competition.
> - Any participant found to have used, attempted to use, or circumvented this restriction will be automatically disqualified.
> - The organiser may revoke the participant's results, eligibility, rewards and any related benefits.

> Participants who obtain profits through cheating, manipulation, unauthorised activity, or exploitation of system vulnerabilities will be disqualified, and their results and eligibility may be revoked.

> The paper-trading system is provided by moomoo. Where there is any discrepancy between simulated market data or results and the actual market, the simulation system records and results will prevail.

Consequences the design must absorb:

1. **No Reset Card.** The kill switch's "manual reset" is a reset of *our own control state* (`state/risk_state.json`, KILL file), never a restoration of virtual funds. The reset procedure in `docs/RUNBOOK.md` must say so explicitly, and no agent may reference, request or automate a Reset Card.
2. **The simulation is the source of truth.** The data-integrity kill switch ("quote older than 2 minutes or a missing bar") must be evaluated against broker/sim data. It may not fire because a free external vendor disagrees with the sim, and the sim's price is what the ledger, the backtest comparison and the dashboard mark against. Any external source is for backtesting only and must be labelled as such.
3. **No vulnerability exploitation.** No synthetic/probe orders, no cancellation-spam probing, no attempts to game the volume-matching model.
4. **Simulated results are not predictive.** Dashboard, reports and slides must label every performance figure as simulated and must not present agent output as investment advice (Disclaimer items 4 and 5).

---

## 12. Timeline, judging, submission and credit budget

### 12.1 Timeline

| Milestone | Handbook |
| --- | --- |
| Kickoff workshop | 16 Nov 2026, 6:00–9:00 PM SGT |
| Development and Trading window | **17–28 Nov 2026** |
| Submission deadline | **30 Nov 2026, 11:59 PM SGT** |
| Top 10 finalists presentation | 8 Dec 2026 |

The window's last calendar day, 28 Nov 2026, is a Saturday, so the last trading day is Friday 27 Nov 2026 — a NYSE early close at 13:00 ET (day after Thanksgiving; 26 Nov is closed). The handbook states the window but not the session count or the 13:00 ET close; see divergence D6.

### 12.2 Judging criteria (matches the working prompt)

| Criterion | Weight |
| --- | --- |
| Risk-adjusted return | 25% |
| Qoder & Qoder Cloud Agent usage (multi-agent orchestration, automation, dashboards, reports, reusable skills) | 30% |
| Strategy & risk design (thesis, edge, invalidation conditions, position limits, drawdown response, kill switches) | 30% |
| Reusability & documentation (reference-ready templates, reusable skills and scripts, slides or report) | 15% |

Top 10 entries are shortlisted for final judging. The handbook marks the criteria as "subjected to change".

### 12.3 Submission contents

Due by 30 Nov 2026, 11:59 PM SGT through the Luma event page submission link:

- A **Qoder-generated presentation deck**.
- A **runnable trading-agent package**.
- Strategy explanation, risk limits, a log of trading decisions, trade fills and results, and a demo showing what worked, what failed and why.

### 12.4 Automation and dashboard requirements that carry score

- **Slack delivery counts.** "This is what counts towards the 'automation' half of the usage score." Channels belong to a Template (Forward Mode → Templates → Channels), one card per provider, up to five console-created bots each. Channel mode (Open vs Pairing) cannot be changed after creation. App/Bot tokens are generated at api.slack.com/apps; "Do not paste them into your repo, dashboard or a prompt."
- **Dashboard needs a Qoder PAT** from qoder.com/cloud/pat-keys to read Cloud Agents sessions and event logs; calls go to `https://api.qoder.com/api/v1/cloud` with `Authorization: Bearer <PAT>`, server-side only, token in a gitignored `.env`. A short screen capture of the dashboard in action is a bonus item for submission.
- **Schedule API.** `POST /api/v1/forward/schedules`; `trigger_policy` types `interval` (`PT5M`), `cron` (5 fields, minute-first, no seconds, minimum 1 minute, cron requires an explicit `timezone` when calling the API), `once` (absolute ISO-8601 with offset). `execution.session_mode: new_session` by default; `max_concurrent_runs` defaults to 1 and a clashing trigger is recorded as `concurrency_limit_reached`. A natural-language "delete" archives the task. Monitor results via `GET /api/v1/forward/schedule_runs/{run_id}` or `/schedules/{id}/run` to test.
- **Version pinning.** "Pin the skill version on the agent that actually trades so a later upload cannot silently change its behaviour mid-competition." Keep a local, timestamped copy of every agent config (system prompt, model, tool permissions, MCP connections, skill bindings, sub-agent versions) in `AGENTS.md` plus Git — Cloud updates replace the active configuration.

### 12.5 Credit budget

The handbook is internally inconsistent on the credit grant: "What every approved participant receives" says a one-month Pro Plan plus **1,500 credits**; the FAQ says Pro Plan "which includes **2,000 credits**" plus a one-time add-on of **1,500 credits**. Claim via https://claims.sg-cloudace.com/. Additional credits are sold at 50% off, up to three times during the hackathon and no more than once per day, first-come first-served, paid via PayNow QR or credit card (HitPay).

The prompt's pre-flight requirement to estimate credits for the full schedule through 27 Nov must be run against the **lower** figure (1,500) so the estimate is conservative.

---

## 13. Gate mapping

Every handbook rule becomes a check. `logs/decisions.jsonl` records the check result, per order.

| # | Check | Handbook limit | Internal limit | Notes |
| --- | --- | --- | --- | --- |
| G1 | Account is the competition paper account | Named competition paper account only | Same, plus explicit name assertion | Kill switch on mismatch (§1.1) |
| G2 | Instrument is US-listed stock/ETF/option | Yes | ETFs only, long-only | Options/shorts/leverage excluded **[internal]** |
| G3 | Share price ≥ USD 1.00 | Stocks only | Applied to all universe members | Internal extension for ETFs (D2) |
| G4 | Market cap ≥ USD 500 m (AUM for ETFs) | Stocks/options only | Applied to all universe members | Internal extension for ETFs (D2) |
| G5 | Single-asset exposure ≤ 40% of total account assets | 40%, drift-exempt | 25% NAV | Drift breaches trigger rebalance, not compliance failure |
| G6 | Distinct tickers when invested ≥ 3 | Brief slide 2: "at least 3 distinct tickers" (§16) | 3–5 positions | The floor binds an invested book; all-cash is still permitted (§15) |
| G7 | Concurrent positions ≤ 100 | 100 | 5 | Never binding internally |
| G8 | Executed orders per day ≤ 200 | 200 executed; cancelled/amended excluded | 12 | Count executions, not submissions |
| G9 | Order type | Not restricted | Limit only, within 10 bps of mid | **[internal]** |
| G10 | Session | 04:00–20:00 ET permitted | 04:00–20:00 ET, the permitted band | Aligned with the handbook on 2026-11-17 |
| G11 | No margin, no short | Permitted | Forbidden | Cash must never go negative |
| G12 | Financing cost | 4.8% long / 6.0% short p.a., daily after close | Not applicable, balance logged as proof | Never payable (G11) |
| G13 | Liquidity not negative | Forced liquidation may follow | Hard block before any order | Kill switch on negative cash |
| G14 | Partial fills handled | Volume-matched, 20× cap, residual pending | Explicit 5-min cancel, retry residual once | Separate execution each partial (§8) |
| G15 | Fees | 0.99/order + 0.000166/share sold (cap 8.30) | Same, reported net of fees | Backtest also reports 5 bps/side |
| G16 | Settlement basis | Final-day regular close | No flatten (operator, 26 Nov); the dashboard marks the 13:00 ET close of 27 Nov | After-hours trades on final day excluded |
| G17 | Weekly return basis | Friday 22:00 ET prices | Same | Dashboard requirement |
| G18 | No Reset Card | Prohibited, disqualification | Manual reset of control state only | Runbook must state this |
| G19 | Sim data prevails | Yes | Broker/sim is truth for gate and marks | External data for backtest only |
| G20 | No manipulation / vulnerability exploitation | Prohibited | No probe orders, no cancel-spam | Fair play |
| G21 | Corporate actions | Divs, splits, reverse splits, renames; delist → cash on T+2 | Adjusted series in backtest | Reconciliation handles renames |

---

## 14. Divergences from the working prompt

"Changed" means the prompt's wording had to be corrected or extended. "Retained" means the prompt is stricter than the handbook and the stricter rule stands, because the handbook grants latitude rather than imposing an obligation.

| # | Item | Working prompt | Handbook | Resolution |
| --- | --- | --- | --- | --- |
| D1 | Trading hours | "Regular hours only" | Pre-market, regular and after-hours, 04:00–20:00 ET | **Aligned, 2026-11-17.** Was retained as an internal restriction (09:45–15:50 ET) for auditability; the operator chose the handbook's rule instead. Gate `O4` now enforces 04:00–20:00 ET and every order declares `order_trade_time_type = 2`. The cost is real: off-hours ETF quotes are thin, so `O6` (10 bps of mid) and `O5` (fresh quote) do more work than before. |
| D2 | Eligibility scope | USD 1 floor and USD 500 m cap applied to ETFs, AUM as the ETF proxy | Both floors written against *stocks* / *companies*; ETFs not covered | **Retained as internal.** The ETF AUM test is our own, stricter than required. It must not be cited as a handbook rule; the prompt's "verify every universe member, including SH" step stands. |
| D3 | Order-count basis | "Maximum 200 executed orders per day" | Adds: cancelled or amended orders are not included | **Changed.** Gate counts executions only; the internal 12/day cap is measured identically. |
| D4 | Single-asset cap | 40% hard cap of NAV | 40% of total account assets, **not applicable** where exceeded solely by price movement or option exercise | **Changed.** Passive drift is a rebalance trigger, not a gate failure. Buys are blocked above the cap; an unchanged position is allowed to drift. |
| D5 | 3-ticker minimum | "At least 3 distinct tickers"; all-cash permitted unless the handbook applies the rule at all times | **Settled by the brief's slide 2 (§16): "at least 3 distinct tickers" is stated as a competition rule.** The handbook page does not repeat it, but the organisers do | **Changed, then corrected.** Treated as a competition rule applied to an *invested* book: `P2` requires three distinct tickers once anything is held, and a flat book stays legal. As of 2026-11-17 `P2` counts **every** held ticker including the hedge sleeve `SH`: excluding it was our own reading, and it let a risk-off book hold `SH` alone and pass while breaching the organisers' rule. Because the sleeve may legitimately be the only position, `strategy/engine.py` now pads such a book with `SGOV` then `IEF` at 5% NAV each, inside the risk-off gross cap. |
| D6 | Trading window | "8.5 US sessions ending with the 13:00 ET close on 27 Nov 2026" | "17–28 Nov 2026" development and trading window; no session count, no early-close detail | **Changed.** Window confirmed 17–28 Nov. 28 Nov is a Saturday, so the last trading day is Fri 27 Nov. Sessions in the window: 17, 18, 19, 20, 23, 24, 25, 27 = **8 sessions** (7 full + 27 Nov half day), not 8.5. The 13:00 ET close on 27 Nov is the NYSE early-close calendar, not a handbook statement. |
| D7 | Account assertion | "assert the Moomoo account is the simulated/paper environment" | Trades must be in the **dedicated competition** paper account; other paper accounts do not count | **Changed.** Assertion strengthened to paper **and** the named competition account, verified from the Paper Trade screen. |
| D8 | Data integrity | Kill switch on "quote older than 2 minutes or a missing bar" | "the simulation system records and results will prevail" over any discrepancy with the actual market | **Changed.** Freshness/validity is judged on broker/sim data only. Do not kill on disagreement with an external vendor; label external data backtest-only. |
| D9 | Position ceiling | 3–5 positions; no explicit ceiling | Max 100 concurrent positions | **Added.** Carried in the gate as an outer bound; never binding internally. |
| D10 | Fill assumptions | "cancel after 5 minutes and retry once", idempotency key date+symbol+side | Partial fills possible; fill quantity capped at 20× real traded volume; unfilled balance stays pending until matched or cancelled | **Changed.** Reconciliation must accept partials, log each as a separate execution, cancel explicitly, and retry only the residual so the idempotency key is not defeated. |
| D11 | Costs | Backtest at 5 bps per side | Fee schedule: USD 0.99/order platform, USD 0.000166/share sold (cap USD 8.30), USD 0 commission | **Added.** The 5 bps/side runs remain the required gate; reports and turnover analysis additionally use the handbook schedule, which dominates at the USD 500 minimum trade size. |
| D12 | Liquidity | "Cash must never go negative" | "If remaining account liquidity falls below zero during trading hours, the system may initiate forced liquidation" | **Added as a trigger.** Negative liquidity is now also a kill-switch condition, not only a pre-trade block. |
| D13 | Reset semantics | Manual reset only | Reset Cards / revival features prohibited; disqualification | **Changed.** "Reset" in `docs/RUNBOOK.md` must explicitly mean control state only. No agent may attempt to restore virtual funds. |
| D14 | Settlement / marks | Flatten at 12:30 ET on 27 Nov | Final ranking uses the final day's regular close; after-hours trades on the final day are excluded; weekly returns use Friday 22:00 ET prices | **Added.** Dashboard weekly-return logic uses 22:00 ET Friday; final report marks at the final regular close. |
| D15 | Automation surface | Schedules, dashboard, deck | Plus: Slack channel delivery "counts towards the 'automation' half of the usage score"; dashboard PAT from qoder.com/cloud/pat-keys; screen capture is a submission bonus | **Added.** Optional for the prompt's deliverable list, but it is directly score-bearing and cheap to add after GO LIVE. |
| D16 | Submission package | Deck + reports + dashboard inside the project folder | Qoder-generated deck **plus a runnable trading-agent package**, including a demo of what worked, failed and why | **Added (compatible).** The deliverable list already covers it; the deck must be Qoder-generated and the package must run. |
| D17 | Credit grant | "report the estimated Qoder credits for the full schedule" | Handbook contradicts itself: 1,500 vs 2,000 + 1,500 | **Changed.** Budget against 1,500. Top-ups are 50% off, max three times, max one per day. |

Unchanged and confirmed by the handbook: 4.8% long / 6.0% short financing; 50/40 long and 60/50 short margin; 200 executed orders/day; 40% single-asset outer cap; USD 100,000 start; paper only; judging weights 25/30/30/15; submission 30 Nov 2026 23:59 SGT.

---

## 15. Open assumptions

1. **ETF thresholds.** Applying the USD 1 and USD 500 m floors to ETFs is our choice; the handbook does not require it. If an ETF fails the AUM check (none in the universe is near it — SGOV and IEF are far above), it is dropped, and the drop is logged as an internal eligibility decision, not a compliance ruling.
2. **All-cash is legal.** No handbook text requires holding any number of tickers at any time, so the end-of-window flatten and kill-switch liquidation do not breach any rule (§14 D5). The brief's "at least 3 distinct tickers" (§16) is read as a condition on an invested book; a literal reading at all times would outlaw the all-cash state that the same brief's liquidation rules presuppose. Every held ticker counts, `SH` included, so a risk-off book is padded with `SGOV` and `IEF` rather than left holding the hedge alone.
3. **Extended-hours trading is now permitted** (D1 reversed on 2026-11-17). It is still true that the handbook's permission is not an obligation, and that off-hours fills are thinner and harder to audit. The strategy should therefore still *choose* the regular session for ordinary rebalancing; the wider window is a permission the gate grants, not a schedule the program follows.
4. **Partial fills** are the main unsimulated risk in the backtest (which assumes full fills at the bar). The daily order log and the 12-execution cap must be checked against actual partial counts during the first live sessions.
5. **Handbook volatility.** Judging criteria are explicitly "subjected to change". Re-fetch this page before the submission deadline and diff against this file.

---

## 16. The organisers' slides (received 2026-11-17)

Two slides from the briefing deck. They rank below the handbook page (§0) but above inference:
where a slide states a number, that number is now evidence.

**Slide 2 — "Competition rules & operational guardrails"** settles three things:

1. **"At least 3 distinct tickers" is a competition rule, not our own preference.** §14 D5 could
   previously only say the handbook page was silent. It is now recorded as a rule and enforced by
   `P2`, which counts every held ticker including `SH`; a risk-off book that would otherwise hold
   the hedge alone is padded with `SGOV` and `IEF` by the planner. A flat book is still allowed.
   The number now lives in
   `competition_rules.min_distinct_tickers`, and startup validation refuses an internal floor below
   it and a padding target below the floor, so neither the rule nor the planner can drift from the
   other.
2. **The 40% single-asset cap comes with advice: "targeting 35–38% to leave a buffer".** Advice,
   not a limit. Our internal 25% cap (`G5`) sits well inside it, so the buffer is structural rather
   than something to remember on the day.
3. **"Pre-market and after-hours: use limit orders to manage wider spreads and partial fills."**
   Two consequences. It confirms limit-only (`G9`, §8), and it is the exact reason this system does
   not send market orders now that the extended session is permitted (§2, D1). A wider spread is a
   reason to place a limit, never a reason to accept any price.

Confirmed and already recorded before the slides arrived, so unchanged: 4.8% / 6.0% financing
applied daily after the market close; 50/40 long and 60/50 short margin; 200 executed orders per
day; the USD 1.00 price and USD 500 m market-cap floors, which the slide restates for *stocks*
(§4, D2); and "intraday round-trips incur no overnight interest" — never triggered here, because
every position this system opens is held overnight and pays the financing line.

**Slide 1 — "Strategy Considerations for the 8.5-day window"** proposes four families: ETF macro /
trend and ORB and long-short sector pairs, stock catalyst and mean-reversion and short-selling,
leveraged and inverse ETFs, and four option structures. It is a menu, not a rulebook. What this
system takes from it and what it declines is recorded with reasons in `docs/STRATEGY.md` §12.

The slide's own "8.5-day window" label matches §14 D6: 17–28 Nov, eight sessions with the last one
short (27 Nov), not eight and a half. Short is the operative word — the window is roughly eight
opportunities to be right, which is why the system takes no trade it cannot exit inside it.
