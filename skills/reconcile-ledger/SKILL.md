---
name: reconcile-ledger
description: >-
  Rebuild the fill ledger from logs/fills.jsonl and prove it matches the broker's positions
  and cash. Use before the open, after any partial fill, or whenever the gate vetoes A5 or
  the monitor fires K_ledger_mismatch. Never edits or deletes a fill: an agent reports a
  mismatch, and the repair is the operator's.
version: 1.1.0
---

# Reconcile the ledger

The ledger is a pure function of `logs/fills.jsonl`: replay the fills in order and you
must arrive at the broker's positions and cash. When the two disagree, a fill was missed,
double-counted or invented — and the system stops until that is explained.

Commands use `python3`, the interpreter in a QCA sandbox. On the laptop, run them with `.venv/bin/python`.

## Steps

1. **Rebuild from the log.** No state files, no cached book:

   ```bash
   python3 - <<'PY'
   import settings
   from broker.ledger import rebuild

   cfg = settings.get()
   ledger = rebuild(float(cfg.get("account.starting_nav_usd")), cfg.get("paths.log_dir"))
   print(ledger.as_dict())
   PY
   ```

2. **Compare against the broker.** With a real account the comparison is the same one
   the gate runs as `A5`, and the monitor runs as `K_ledger_mismatch`:

   ```python
   from broker.ledger import summarize
   print(summarize(ledger, account))   # {"ok": ..., "mismatches": ..., "cash_drift": ...}
   ```

   In QCA, `tools.run_cloud_session` runs this comparison itself, against the broker, before
   any order, and blocks the run on a mismatch; an agent never calls the broker for it. To
   prove the check can fire, rehearse against the mock: an empty mock account *must*
   produce a mismatch:

   ```bash
   python3 - <<'PY'
   import settings
   from broker.ledger import rebuild, summarize
   from broker.mock import MockBroker

   cfg = settings.get()
   ledger = rebuild(float(cfg.get("account.starting_nav_usd")), cfg.get("paths.log_dir"))
   mock = MockBroker(cfg=cfg, cash=float(cfg.get("account.starting_nav_usd")))
   print(summarize(ledger, mock.account()))
   PY
   ```

3. **Read the mismatch, do not smooth it.**

   | Symptom | Usually means |
   | --- | --- |
   | broker qty > ledger qty | a fill happened that the log never saw (cancellation race, unlogged partial) |
   | ledger qty > broker qty | a logged fill that the broker does not have (rejected or never sent, then logged) |
   | quantities equal, cash drifts | fees, a dividend or interest line, or a price recorded differently |

4. **The repair is the operator's.** An agent reports the mismatch and stops; no agent
   writes `logs/` or `state/` (`AGENTS.md` §2). In the cloud the operator records a broker
   fill with `tools.cloud_admin recover`, which uses the runner's own bookkeeping
   (`AGENTS.md` §5, 23 Nov). Any repair replays the broker's execution history in time
   order with the original `order_key`. It never edits or deletes an existing line, and it
   never hand-writes a position into `state/`.

5. **Report it** with the mismatch, the likely cause from the table above and the
   evidence, in the four handoff lines (`AGENTS.md` §4). The operator's repair records the
   incident.

## Why this is not bookkeeping

`A5` is a per-order veto and `K_ledger_mismatch` is a kill trigger: the system refuses to
trade on a book it cannot explain. The 5 bps impact model and the handbook fees are
applied by the ledger, so a drift also corrupts every NAV, drawdown and ladder reading
downstream. A tolerated drift is a silent risk-limit bypass.

## Stop and ask when

| Signal | Why |
| --- | --- |
| a mismatch has no traceable cause | stop and report: trading on an unexplained book is forbidden, and only a person or the orchestrator engages the kill switch (`AGENTS.md` §2) |
| the repair needs a fill edited or deleted | the log is the audit trail; a rewrite needs the operator, not an agent |
| `order_key` appears twice with different quantities | idempotency is broken; re-running a session could double a position |
| cash drift exceeds the fees paid in the log | something other than trading moved cash (dividend, fee rebate, transfer) |
