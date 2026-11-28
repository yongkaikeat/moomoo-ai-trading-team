---
name: run-session
description: >-
  Run one trading session end to end (monitor, plan, gate, journal) and report what
  happened. In QCA, run the persistent cloud command that the deployment message names;
  never the laptop command tools.run_session, which refuses in a QCA session. The gate
  decides; you only report.
version: 1.2.0
---

# Run one session

A session runs account -> market view -> risk monitor -> deterministic plan -> gate ->
journal. Python creates and places every order. You never place, resize, skip or retry one.

## In QCA (scheduled deployments)

The sandbox is new for each run. The authoritative state is in the QCA Memory Store, not
in the repository, so use only `tools.run_cloud_session`.

1. **Setup.** The deployment message tells you to run these commands. Stop if one fails.

   ```bash
   python3 -m pytest -q
   python3 -m tools.run_cloud_session --restore-only .   # must print "status":"restored"
   ```

   The restore copies the committed `state/` and `logs/` into the sandbox. It makes no
   broker call and takes no lock.

2. **Run the session.** Copy the command from the deployment message exactly, including its
   `--deployment-id`. Do not add or remove a flag. Add `--execute` only if the message has it.

   ```bash
   python3 -m tools.run_cloud_session --deployment-id dep_... --mirror . --execute
   ```

   The command finds its own QCA session, takes the store lock, reconciles the broker with
   the journal, runs the session, saves the result, and copies `state/` and `logs/` back
   into the sandbox (`--mirror .`).

3. **Read the JSON line** that it prints:

   | `status` | Meaning | What to do |
   | --- | --- | --- |
   | `complete` | the session ran | report `kind`, `orders_planned`, `vetoed`, `fills_recorded`, `kill`, `halt`, `overlay` |
   | `skipped` | another run owns or completed this slot | report the `reason`; this is not an error |
   | `outside_window` | no schedule slot now: a closed day, before 03:00 or after 19:59 ET, or after the close of the last day of runs (`strategy.end_of_window.flatten_date`) | report it; nothing ran |
   | `competition_complete` | a final flatten has emptied the book (`final_flatten_complete` in the store; none is planned since 26 Nov) | report it; nothing ran |
   | `blocked` | a safety check stopped the run; the lock may be held | stop and escalate with the `reason` |

4. **Report the `vetoed` count.** Explain a veto from `logs/decisions.jsonl` (`gate_veto`
   rows: the check id, the rule in `docs/RISK.md` §1 and the logged numbers) only when the
   deployment message asks for it. Otherwise the risk officer explains it.

5. **Report** with the four handoff lines (`AGENTS.md` §4).

## On the laptop (before the cloud cutover only)

```bash
.venv/bin/python -m tools.run_session --broker moomoo               # dry run
.venv/bin/python -m tools.run_session --broker moomoo --no-dry-run  # live
```

The local scheduler (`tools/local_schedule.sh`) ran these commands until the cutover of
19 Nov. Since then the store is authoritative: never run a local live session again.
`tools.run_session` refuses whenever `MOOMOO_TOKEN_JSON` is set, which is true in every QCA
session.

## What the session does

- If a plan check fails, no order is sent, even in a live run.
- A partial fill is logged as its own execution. The residual is cancelled, and one retry
  reuses the same idempotency key (`{date}:{symbol}:{side}`). The gate refuses a key that
  already filled (`R3`), so a second run cannot double a position.
- Each broker order carries the remark `qoder:` plus that key. The cloud runner uses it to
  reconcile the broker history with `logs/fills.jsonl`.
- The equity row is written even when nothing traded.

## Stop and ask when

| Signal | Why |
| --- | --- |
| `"status":"blocked"` | a persistence or broker safety check failed; a person must recover it |
| `A1` or `A2` veto | not the competition paper account |
| `A5` veto, or "do not reconcile" in a reason | broker positions and the journal disagree |
| `kill=true` or `halt=true` | a control latched; release is a human action (`docs/RUNBOOK.md` §4) |
| a veto you cannot map to a check id | the gate or the planner has a bug |

## Never

- Place, amend, cancel or retry an order by any other means.
- Run `tools.cloud_admin`. It is for the operator, in a terminal, only.
- Read, print or pass on an environment variable or a credential.
- Edit `config.yaml`, `state/` or `logs/` to make a veto go away.
- Treat a dry-run or mock result as a fill.
