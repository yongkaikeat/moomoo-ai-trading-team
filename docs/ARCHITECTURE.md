# Architecture

One process, one deterministic path, one place where an order can be created. The
design goal is not cleverness — it is that a reviewer can point at any number the
system acted on and follow it back to `config.yaml` and a logged input.

## 1. Module map

```
config.yaml ──► settings.py ──► (every module)
                    │ validates: required keys, handbook bounds, ladder ordering,
                    │ universe integrity, paper-only, cash-non-negative
                    ▼
   strategy/ ── indicators, eligibility, signals, sizing, hedge, market, state, engine
        │  engine.plan_session() is the ONLY function that constructs an Order
        ▼
   risk/ ── monitor (ladders, kill triggers), gate (per-order + plan), killswitch, journal, limits
        │  gate.run() returns GateResult per order; gate.check_plan() returns P1-P4
        ▼
   broker/ ── adapter (interface), mock, moomoo_mcp, ledger, runner (session), types
        │  runner places only orders the gate approved; ledger rebuilt from fills
        ▼
   logs/ state/ ── decisions.jsonl, fills.jsonl, equity.csv, incidents.jsonl, *.json
        │
        ├──► tools/report.py ────────► reports/PERFORMANCE.md, session-<date>.md
        └──► tools/build_dashboard.py ► dashboard/index.html
```

`backtest/` reuses `strategy/` and `broker/types.py` but has its own fill simulator, so
research can never place an order and the live path can never import a backtest
shortcut.

| Module | Owns | Must not |
| --- | --- | --- |
| `settings.py` | the config contract | supply a default for a missing key |
| `strategy/engine.py` | order creation, rebalance triggers, exits | read the account balance from anywhere but the passed `Account` |
| `strategy/sizing.py` | weights, vol targeting, caps | know about broker state |
| `strategy/hedge.py` | sleeve decision and size | order anything |
| `risk/gate.py` | approve/veto | mutate the plan |
| `risk/monitor.py` | kill, halt, entries-blocked, gross cap | place orders |
| `broker/runner.py` | session sequencing, execution, logging | decide a size or a signal |
| `broker/moomoo_mcp.py` | MCP tool mapping | guess a tool name |
| `backtest/` | research | touch `logs/` or a broker |

## 2. The determinism line

The brief is explicit: agents may not invent, resize or skip orders. That is enforced
structurally, not by prompt:

1. **One creator.** `strategy/engine.py` is the only module that constructs `Order`.
   `grep -rn "Order(" --include=*.py` outside tests returns `strategy/engine.py` and
   `broker/runner.py` (the latter only re-wraps an approved order for a partial retry).
2. **One approver.** `broker/runner.py` iterates `gate_results` and skips anything with
   `approved == False`. There is no `if dry_run: skip gate` branch.
3. **One executor.** `broker.place_order()` is called from exactly one place in the
   session path.
4. **Read-only agents.** The agent templates in `agents/` can read `state/target_weights.json`,
   `logs/decisions.jsonl` and the dashboard; their tool permissions exclude shell writes
   to `config.yaml` and `state/`.

An agent's legitimate jobs are: run the commands, summarise the logs, explain a veto,
draft the report, escalate when the monitor fires. All of those are reads plus a
documented command from `docs/RUNBOOK.md`.

## 3. Session sequence

`broker/runner.py::Session.run()` is fixed order, no optional steps:

1. `require_capabilities(broker)` — a missing tool is a startup error, not a retry.
2. `broker.account()` — environment, label, cash, positions, `as_of`.
3. `state.rebase_for_account()` — if the account identity changed, the track record
   re-bases (peak, day start, holdings) and a `state_rebase` decision is journalled;
   control latches and the kill switch survive.
4. `state.roll_day()` — new session resets the daily counters, keeps the peak.
5. `broker.daily_bars()` + `broker.quotes()` → `MarketView` (the same class the
   backtest builds, so signals cannot diverge between modes).
6. `engine.sync_holdings()` — the broker is truth; the ledger is corrected, and a
   mismatch is noted.
7. `risk.monitor.evaluate()` — kill triggers, ladders, entries-blocked, gross cap.
8. `engine.plan_session()` — exits first (stops, membership, hedge flip), then buys,
   budgeted against the limit price.
9. `risk.gate.run()` — 29 checks per order, threading a working book so order 3 sees
   the cash order 1 and 2 consumed.
10. `risk.gate.check_plan()` — P1-P4 across the whole plan.
11. Execution, only if `not dry_run and all(plan_checks)`: place → fill → ledger →
    journal. A partial fill is logged as its own execution, the residual is retried
    once with the same idempotency key, and an unfilled balance is cancelled explicitly.
12. Journal equity row, persist state, save the plan for the dashboard.

Every step writes to `logs/decisions.jsonl` with `actor`, `action`, `rule`, `outcome`
and the check results. Nothing is summarised away.

## 4. Broker abstraction

`broker/adapter.py` defines `BrokerAdapter` (a `Protocol`) and a `Capabilities` record:
quotes, daily bars, account, positions, place order, cancel, open orders. An adapter
declares what it supports; `require_capabilities()` refuses to start when a capability
the session needs is missing.

- `broker/mock.py` — deterministic rehearsal broker. Fills only if the limit is
  marketable against the supplied quote; `fill_ratio` is an argument, never a random
  draw.
- `broker/moomoo_mcp.py` — maps capabilities to MCP tool names read from
  `agent_config/mcp_tools.json`. If the map is absent it raises, naming the missing
  step. It does not guess. See `docs/MCP_CAPABILITIES.md`.
- `broker/moomoo_mcp_client.py` — the `call(tool, arguments)` transport behind that
  adapter: JSON-RPC + SSE, OAuth refresh, `SPY`↔`US.SPY`, 370-row K-line paging,
  rate-limit backoff. It refuses any tool name it did not read back from `tools/list`,
  and refuses to place or cancel unless `moomoo.venue: sim`.
- `broker/ledger.py` — positions and cash rebuilt from fills. `reconcile()` compares
  against the broker snapshot; any divergence is `A5` and a kill trigger.

Idempotency is `{date}:{symbol}:{side}` and the gate refuses a key it has already seen
(`R3`), so a retried run cannot double a position after a crash.

## 5. Configuration discipline

Every threshold lives in `config.yaml`. `settings.validate()` refuses to start when:

- a required section or rule is missing;
- an internal limit is *looser* than the handbook limit it sits inside;
- the hedge sleeve or `top_n` exceeds the internal position ceiling;
- a universe member is referenced but not tradable;
- the drawdown or daily-loss ladder is out of order;
- `account.environment` is not `paper`, or cash-non-negative is disabled.

A looser-than-handbook configuration is a startup error rather than a warning because a
warning gets ignored at 09:44.

## 6. Backtest versus live

| | Live | Backtest |
| --- | --- | --- |
| Bars/quotes | Moomoo MCP only (handbook §11: the simulation prevails) | Yahoo chart API, cached, research only |
| Fill model | limit order, partial fills possible, cancel after 5 min, retry residual once | whole order at the next open, optional handbook fees |
| Risk overlay | monitor runs every session and every 30 min | optional (variant D), excluded from the gate variant |
| Journal | `logs/` | `logs/backtest_*` |

The overlay is deliberately not in the gate variant. Variant D returns -2.6% at 1.8% vol, and
measurement on 2026-11-17 showed why, against the explanation this file used to give: the
daily ladder never fired. The drawdown ladder fired **once**, on 2019-10-02, and because
`risk.drawdown_ladder.reset` is `manual_only` the backtest models it as permanent, so 1,790
of 1,980 sessions (90.6%) hold zero gross and every session from 2020 onward is cash. So D
is not "a safer strategy"; it is ten months of the strategy plus a permanent halt. Reporting
D as "the strategy" would understate it, not flatter it, and either substitution is wrong —
so the gate is measured on B and D is reported separately with its trigger named
(`docs/RISK.md` §7).

## 7. Tests

tests/, run with `python -m pytest -q`; the count is stated once, in README.md's Layout section,
so it cannot disagree with itself. No external network, no wall clock.

- `tests/test_gate.py` — a `CASES` table of isolated failing cases keyed by check id;
  add a check without a case and the suite fails.
- `tests/test_monitor.py` — the same for `M1-M8` and every `K_*` trigger, plus ladder
  ordering, kill actions, correlation cap and trailing stops.
- `tests/test_limits_coverage.py` — meta-test: every entry in `risk/limits.py` must have
  a case in the two tables above or appear in `gate.py`, and every `config_path` must
  resolve against the real config.
- `tests/test_engine.py` — planner/gate integration: a 100%-gross plan must be approved
  and must leave cash non-negative; a hedge at its cap must pass `E3`.
- `tests/test_backtest.py` — cost applied once, gate verdict arithmetic, no look-ahead.
- `tests/test_state_scope.py` — state is scoped to one account: a first run binds without
  a re-base, a second account re-bases the peak instead of inheriting it, and control
  latches survive.
- `tests/test_rehearsal_scope.py` — the rehearsal scope stays narrow: an undeclared
  `acc_id` is refused, the label swap never reaches disk, rows land outside the
  competition record, and the same account without the flag still kills.
- `tests/test_moomoo_mcp_client.py` — payload translation, paging, token refresh,
  "never invent a fill", the paper-only guard, rate-limit handling and the account-label
  identity rule (an unknown `acc_id` gets `""`, never a neighbour's title), all offline.
- `tests/test_moomoo_auth.py` — the re-authorisation helper: S256 challenge arithmetic,
  the scope travels intact through the URL, a rejected consent and a mismatched `state`
  both exit, the token file keeps the broker's shape at mode `0600`, and the loopback
  accepts exactly one callback (bound to `127.0.0.1`, never the LAN).
- `tests/test_flatten.py` — closing the rehearsal book: an account holding only cash
  produces no order and a `noop` line, a holding is sold for exactly its own size as a
  `CLOSE` order with `O2b` in play, the execution window still vetoes, and a dry run
  sends nothing. `A5` (broker positions match the ledger) is why the fixtures seed the
  opening fills rather than pretending the position appeared.

The point of the registry meta-test is that coverage cannot silently rot: a new limit is
a failing suite until it is tested.

## 8. Extension points

| Task | Where |
| --- | --- |
| Add an ETF | `universe` + `eligibility.reference_market_cap_usd` in `config.yaml`; `settings.validate()` will check it is tradable |
| Add a gate check | `risk/gate.py` `add(...)`, an entry in `risk/limits.py`, a case in `tests/test_gate.py` |
| Swap the broker | implement `BrokerAdapter`, declare `Capabilities`, pass it to `Session` |
| Add a report | a function in `tools/report.py` writing markdown from `Journal` |
| Change the strategy | a new module under `strategy/`, a new `BacktestSettings` variant, and a re-run of the gate — not a parameter edit |

## 9. Review of the code committed with unconfirmed provenance

### Provenance and review scope

Commit `70cb7ac` explicitly records that the auth/config/test changes appeared from an
unidentified second writer and were committed with “provenance unconfirmed.” The repository
history identifies the committer but not that second writer, and the relevant commits are
unsigned. This is an unresolved authorship and change-control gap; it does **not** establish
malicious authorship. Commit `4b1f76e` subsequently recorded a static review and hardened the
token-path precedence and loopback-only callback binding.

For this review, every executable line of `tools/moomoo_auth.py` was inspected in order. The
record below maps the complete file rather than sampling only the consent path:

| Lines reviewed | Behaviour verified |
| --- | --- |
| 1-45 | Declares the operator-facing contract and fallback authorize/token endpoints, requested scope and token path. |
| 48-98 | Loads OAuth metadata, resolves the token path, rejects unsupported scopes and calculates token expiry. |
| 100-197 | Generates RFC 7636 PKCE S256 material, builds the authorization URL with random `state`, parses the callback, validates `state`, and exchanges the authorization code. |
| 200-227 | Rewrites the token in the broker-compatible shape and applies mode 0600. |
| 230-274 | Runs a one-callback HTTP listener and refuses non-loopback redirect hosts. |
| 276-334 | Implements `--status`: displays non-secret grant metadata and calls only `sim_trade_account_list` through the broker client. |
| 337-432 | Reuses the registered client id and redirect URI, requests configured scopes (normally including `trade:write`), optionally opens the browser, completes consent, stores the grant and reports whether `trade:write` was granted. |

### Security assessment

The implementation is a standard OAuth 2.0 authorization-code flow with PKCE S256 and a
random, constant-time-validated `state`. It reuses an existing registered public client,
requests configured scopes, accepts one loopback callback, exchanges the code, and rewrites
the token file in the shape consumed by the broker. Static inspection found no hidden
execution, subprocess, dynamic-code, or exfiltration mechanism; tokens are not printed. The
auth tool has no order-placement path: its only broker operation is account listing for
status. No malicious behaviour was found.

### Issues found

| Issue | Review finding | Severity/status |
| --- | --- | --- |
| Existing-file permission window | `os.open(..., O_CREAT | O_TRUNC, 0o600)` creates a new file as 0600, but the mode argument does not narrow an already-existing permissive file. That file is truncated and rewritten before the final `chmod(0600)`. | Low; creation was hardened in `4b1f76e`, but replacement is not atomic and the existing-file window remains. |
| Status token mismatch | `--status --token-file PATH` reads `PATH` for the displayed grant, then constructs `MoomooMcpClient` from configuration; the network account-list call can therefore use a different token file. | Low; unresolved. |
| Status may refresh credentials | Although status places no order, `accounts()` reaches `_access_token()`, which can refresh an expired grant and rewrite the configured token file. “Read-only” describes the broker operation, not necessarily local credential state. | Low; unresolved. |
| Label comparison inconsistency | Status requires exact label equality, while the A2/K_not_competition check uses permissive normalized prefix/substring matching in `Account.is_competition_account()`. Status can therefore report failure for a label the gate accepts. | Low; unresolved. |
| Endpoint trust | Authorization and token URLs from configuration or CLI, and the MCP resource URL from stored/configured data, are accepted without an origin allowlist or same-origin validation. | Low under the repository's trusted-config model; unresolved. |
| Token location trust | The configurable token path is not required to resolve outside the repository, even though status describes it that way. A bad override can place credential material inside the worktree. | Low; unresolved. |

### Conclusion

Treat the unidentified second-writer origin as an unresolved authorship/change-control
concern. The unsigned commits neither resolve provenance nor imply compromise. Static,
line-by-line inspection found no malicious behaviour and no order-placement capability in
the auth tool. The fixes in `4b1f76e` addressed token-path precedence and non-loopback
callback binding and improved new-file permissions; the remaining findings above are
low-severity hardening gaps.

## 10. Deliberate omissions

No web server, no database, no async, no queue, no ORM. The system must be auditable by
reading files, and it must run on a laptop and inside a Cloud Agent with the same
dependencies. PyYAML is the only runtime dependency; pytest is the only dev one.
