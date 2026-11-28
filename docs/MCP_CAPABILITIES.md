# Moomoo MCP capabilities

What the broker can actually call, established by discovery on 2026-11-17 — not by
reading a spec. Everything below was read back from the live server with
`tools/list`, then exercised with a real `tools/call`.

## Endpoint and auth

| Item | Value |
| --- | --- |
| MCP endpoint | `https://mcp.moomoo.com/mcp` (JSON-RPC over HTTPS, SSE or JSON replies) |
| Protocol | `2025-06-18` |
| Server | `moomoo-mcp-server` 1.0.0, 104 tools |
| Auth | OAuth 2.1 authorization-code + PKCE (S256), dynamic client registration |
| Authorize | `https://webapi.moomoo.com/oauth2/authorize/confirm` |
| Token | `https://webapi.moomoo.com/oauth2/token` |
| Scopes offered | `quote:read`, `quote:write`, `trade:read`, `trade:write`, `accid:*` |
| Token file | `~/.qoder/moomoo-mcp/token.json`, mode `0600`, outside the repository |

The token is never written to `config.yaml`, logs, journal rows or prompts. The
transport refreshes it in place with the `refresh_token` grant when the server
answers 401.

Neither the endpoint nor the OAuth metadata is hard-coded: `config.yaml`'s `moomoo.oauth`
block carries `authorize_url`, `token_url`, `registration_url`, `request_scope` and
`scopes_supported`, and both `broker/moomoo_mcp_client.py` and `tools/moomoo_auth.py`
read it. The values were transcribed from
`https://mcp.moomoo.com/.well-known/oauth-protected-resource` and
`https://mcp.moomoo.com/.well-known/oauth-authorization-server`, both of which answer
without a token — so this table can be re-verified at any time rather than trusted.

**Is the broker connected?** `python -m tools.moomoo_auth --status` prints the endpoint,
the token endpoint, the grant, the token's expiry, and every paper account the grant can
see, marking the row `moomoo.acc_id` points at and diffing its label against
`account.competition_account_label`. It prints no token and asks for no consent:

```bash
.venv/bin/python -m tools.moomoo_auth --status
```

**Re-authorising for `trade:write`.** The grant on disk was read-only, so
`tools/moomoo_auth.py` repeats the same authorization-code + PKCE (S256) flow, asking for
`quote:read trade:read trade:write accid:*`. It reuses the `client_id`, `mcp_url` and
`redirect_uri` already in the token file (one registered client, not two), listens on
`127.0.0.1` for exactly one callback, verifies `state`, and rewrites that file at mode
`0600`. It prints the scope and never the token:

```bash
.venv/bin/python -m tools.moomoo_auth --open   # approve the consent in your browser
```

**A registered client caps what the consent can grant.** Discovered the hard way on
2026-11-17: the server advertises `trade:write` in `scopes_supported`, the authorisation
request asked for it, and the token still came back without it — silently narrowed, with
`accid:*` rewritten to the individual accounts the consent screen named. Asking the same
client again changes nothing. Registering a client that declares the wider scope does
(dynamic client registration at `https://webapi.moomoo.com/oauth2/register`, public
client, `token_endpoint_auth_method: none`, PKCE required), and the next consent returns
`quote:read trade:read trade:write accid:...`. `tools/moomoo_auth.py --client-id` exists
for exactly that second attempt. Do not read a narrowed grant as a policy refusal: check
what the client was registered with first.

The older `moomoo` CLI (`~/.moomoo/bin/moomoo`, v0.5.0) is a separate REST client
with its own login and is **not** used by the broker. It remains useful for
interactive checks.

## Verified capability map

`agent_config/mcp_tools.json` is the map the adapter reads. Each value is a tool
name returned by `tools/list`:

| Adapter capability | MCP tool | Paper/live |
| --- | --- | --- |
| `quotes` | `quote_market_snapshot` | market data |
| `daily_bars` | `quote_history_kline` | market data |
| `account` | `sim_trade_cash_info` | paper |
| `positions` | `sim_trade_position_list` | paper |
| `place_order` | `sim_trade_input_order` | paper |
| `cancel_order` | `sim_trade_cancel_order` | paper |
| `open_orders` | `sim_trade_history_order_list` | paper |
| `news` | `news_search` | market data; read-only, pre-market research only (`tools/news.py`), probed 2026-11-19 |
| `economic_calendar` | `quote_economic_calendar_hot` | market data; read-only, date as `yyyyMMdd`, probed 2026-11-19 |

Live-order tools exist (`trading_order_place`, `trading_order_cancel`,
`account_positions`, `account_funds`) and are deliberately **not** mapped.
`broker/moomoo_mcp_client.py` refuses to place or cancel anything unless
`moomoo.venue: sim`.

## Payload translation

The adapter's internal payloads predate discovery, so the transport converts both
directions inside `broker/moomoo_mcp_client.py`:

| Adapter sends | MCP receives |
| --- | --- |
| `{"symbols": ["SPY"]}` | `quote_market_snapshot {code_list: ["US.SPY"]}` |
| `{"symbol": "SPY", "limit": 400}` | `quote_history_kline {symbol, ktype: 2, num, end}`, paged backwards |
| `{}` for the account | `sim_trade_cash_info` + `sim_trade_position_list`, merged into one snapshot |
| `{"symbol", "side", "qty", "price", "remark"}` | `sim_trade_input_order {acc_id, market, order_type: 1, order_side: 1|2, qty, price, text, order_trade_time_type}` |
| `{"remark": "..."}` for cancel | `sim_trade_cancel_order {acc_id, market, order_id}`, from the order id recorded at placement |

Response shape notes, measured:

* `quote_history_kline` carries `open`/`high`/`low`/`close`/`volume`/`date` as
  `YYYYMMDD` integers; `quote_cur_kline` uses `*_price` names instead.
* The server caps K-line rows at **370 per call**, so a 400-session lookback costs
  two calls per symbol.
* Fills are never invented: the fill is read back from the paper order list, and an
  order that has not traded reports `dealt_qty: 0`. A limit resting at the mid does not
  fill in the same instant, so the read-back is repeated every `FILL_POLL_SECONDS` (5 s)
  for `execution.cancel_after_seconds` before the order is called unfilled — otherwise a
  just-placed order would be cancelled immediately while the journal claimed it had
  waited 300 s. The runner then cancels the balance, as handbook §8 requires.

## Rate limits

The server throttles per client and replies `ret_code: -11` with
`"retry after Ns"`. The transport spaces calls by `moomoo.min_interval_seconds`
(default 2.0) and honours the advertised wait, capped at 3 retries and 90 seconds
of total waiting per call.

## What still blocks going live

1. **No competition account.** The OAuth user's paper accounts are generic. A read-only
   `sim_trade_account_list` on 2026-11-17 returned exactly seven, and none of them is the
   challenge account:

   | `account_id` | `account_title` |
   | --- | --- |
   | 4866251 | SG Futures Paper Trading |
   | 4866255 | US Margin Account [Paper Trading] (what `moomoo.acc_id` points at, market 100) |
   | 4866256 | HK Stock Paper Trading |
   | 4866257 | US Futures Paper Trading |
   | 4866258 | SG Stock Paper Trading |
   | 4866259 | JP Stock Paper Trading |
   | 5806217 | KR Margin Account [Paper Trading] |

   The challenge account named in `account.competition_account_label` is not among them, so
   `K_not_competition` fires and the kill switch engages on the first session — correct
   behaviour, not a defect. **No config edit can fix this**: there is no `acc_id` to point
   at until the account exists. It is created in the app
   (Discover → Paper Trade → Competition → *Qoder AI Trading Agent Challenge Paper Trading
   Account*, `docs/COMPETITION_RULES.md` §1.1); after that the grant has to be refreshed so
   `sim_trade_account_list` returns it, then `moomoo.acc_id` is set to its id.

   **Addendum, 2026-11-17 12:52 (+08).** The list now returns **eight** accounts. An eighth
   row appeared — `5829882`, `market 100`, titled
   `Moomoo x Qoder AI Paper Trading Agent Challenge` — which is the account step 1 describes.
   Its title is **not** the string in `account.competition_account_label`, so pointing
   `moomoo.acc_id` at it without also aligning that label would replace one kill reason with
   another. `moomoo.acc_id` still points at `4866255`; the choice is the operator's
   (`docs/RUNBOOK.md` §0, blocker 2).
2. **The granted token was read-only, and is not any more.** The token file recorded
   `scope = quote:read trade:read accid:*`. Re-authorised on 2026-11-17 through a client
   registered for the wider scope, so it now reads
   `quote:read trade:read trade:write accid:283726801411910534 accid:283726805218442191
   accid:283726816514952409` — writes included, three accounts only.
3. **Backtest gate is still FAIL** (`reports/BACKTEST.md`). The broker being wired
   does not make the strategy eligible to trade.

## Gaps in the live path, found on review (2026-11-17)

These are properties of the transport as written, not of the endpoint. Each one is
recorded here so nobody discovers it at 09:46 on a trading day.

| # | Gap | Consequence | Handling |
| --- | --- | --- | --- |
| G1 | `Quote.ts` is the **time we called**, not the exchange time. No verified field carries the exchange clock, and guessing one is forbidden. | `O5` and `K_stale_quote` measure fetch age, not exchange staleness. The worst case is bounded by `moomoo.min_interval_seconds` plus the call itself. | Documented; a verified timestamp field would replace it. Never claim more than "fetched just now". |
| G2 | The session clock was **naive** while quotes were **aware**. | The first planned live order would have raised `TypeError` inside `O5`; the live dry run never reached it because the kill switch fired first. | Fixed: both sides are aware `America/New_York`; `--as-of` is mock-only, so a live session always runs at the current time. `tests/test_state_scope.py` and the runner suite cover the mixed-account and clock paths. |
| G3 | `cancel_order` resolves the broker `order_id` from an **in-process** map built at placement. | A restarted process cannot cancel its own unfilled order, and `_cancel_order` returns a success-shaped `{"skipped": ...}` payload. | Treat any skip as "the order is still live" and cancel from the broker UI. The runner also logs the residual, so the ledger stays correct. |
| G4 | `account_label()` calls `sim_trade_account_list`, a name **hardcoded** outside `agent_config/mcp_tools.json`. | The "only names that came back from `tools/list`" rule has exactly one exception. | Add it to the map the next time the map changes; it was verified live, so it is not a guess. |
| G5 | `trd_env` is **synthesised** as `paper` by the transport. | `A1` / `K_not_paper` are not broker-verified in the live path. | `A2` / `K_not_competition` compares the broker's own account label, and that is the check that carries the rule. |
| G6 | `--no-dry-run` is refused while `schedules.enabled` is false. | Correct by design, but it means the first real order needs both a GO LIVE and a config flip, in that order. | `docs/RUNBOOK.md` §0 and §6. |
| G7 | `account_label()` cached the **first** row of `sim_trade_account_list` when `acc_id` was not in the list, not just the matching one. | A mis-set `acc_id` would carry a neighbour's title. Once the competition account exists it may well be row 0, so a wrong `acc_id` could have *passed* `A2` while pointing somewhere else. | Fixed: no match returns `""`, which `A2` / `K_not_competition` vetoes. Both directions are covered in `tests/test_moomoo_mcp_client.py`. |

## Rehearsal: proving this path before the account exists

The live path can be exercised against one **declared** non-competition paper account
(`4866255`) with `--broker moomoo --rehearsal`. Mechanically it is a label swap, in memory:
`run_session` writes `account.rehearsal_account_label` over
`account.competition_account_label` for that process only, points `paths.log_dir` and
`paths.state_dir` at `logs/rehearsal` and `state/rehearsal`, and refuses if `moomoo.acc_id`
is not `account.rehearsal_account_id`. Nothing in `risk/` changes: `A2` and
`K_not_competition` run exactly as written, against the declared label, and the rehearsal
latch is a separate file from the competition one. See `docs/RUNBOOK.md` §0.1.

What this buys: real quotes, real account, real positions, the full plan and the full gate.
What is left to prove: the fill. The grant was read-only (`quote:read trade:read accid:*`);
on 2026-11-17 it was re-issued through a client registered for the wider scope and now
carries `trade:write`, and `account.rehearsal_orders_allowed` is true. **No order has been
sent yet** — the only write ever attempted was a cancel against a non-existent order id,
which reached the business layer, proving the scope is effective.

The payload is checked against the live schema, not remembered: `sim_trade_input_order`
required `acc_id`, `market`, `symbol`, `order_type`, `order_side`, `qty`, with
`order_type` `1=Limit 3=Market`, `order_side` `1=Buy 2=Sell`, `qty` and `price` as
**strings** (`price` mandatory for a limit), `text` up to 100 bytes, and
`order_trade_time_type` `0=not set 1=intraday only 2=includes pre-market and after-hours
(supported for U.S. stock margin accounts)`. `_place_order` sends that set exactly and
truncates the remark to 100 characters.

`order_trade_time_type` is derived from `internal.session_window_et` rather than set by
hand: a window wider than 09:30-16:00 sends `2`, a regular-hours window sends `1`. So the
broker can never be told a session wider than the gate enforces. There is **no overnight
value** — the widest this API offers is 04:00-20:00 ET, which is why "trade 24 hours" is
not a configuration question here.

## State is scoped to one account

`state/strategy_state.json` now records `account_id` (broker label + environment). A
run against a different account re-bases the track record instead of inheriting it:
peak NAV, day-start NAV, sleeve P&L and holdings reset to the current account, while
control latches (`halted`, `hedge_disabled`) and the kill switch survive. This was not
theoretical: a dry run against the USD 1,000,000 generic paper account after a
USD 100,000 mock session recorded a **+900% day** and left a `peak_nav` that would have
read the real competition account as a **-90% drawdown** and tripped `M4`. The re-base
is journalled as a `state_rebase` decision.
