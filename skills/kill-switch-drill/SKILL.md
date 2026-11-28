---
name: kill-switch-drill
description: >-
  Rehearse the kill switch end to end in a scratch directory: manual stop, latch, refused
  reset, operator reset with an audit trail. Use before GO LIVE, after touching risk/, and
  at each weekly review. Never drills against the real state files. A person or an agent
  with a shell runs it on the laptop, never in a QCA trading session.
version: 1.1.0
---

# Kill switch drill

A control nobody has pulled is a control nobody knows how to pull. This drill exercises
the switch against scratch files under `state/drill/`, so the real `KILL` file,
`state/kill_state.json` and `logs/incidents.jsonl` are untouched.

**Who runs it.** The operator, or an agent with a shell, in a local checkout; the commands
use the laptop's `.venv/bin/python`. Never run it in a QCA trading session: there the
Memory Store holds the real controls, and the sandbox copy proves nothing. The cloud risk
officer has no shell. It uses this skill only to explain the latch, from
`state/kill_state.json`, `logs/incidents.jsonl` and the properties table below.

## Steps

1. **Record the real state, so "untouched" is checkable.**

   ```bash
   ls KILL state/kill_state.json 2>/dev/null || echo "neither exists - that is the healthy pre-GO-LIVE state"
   ```

2. **Run the drill.** Verified verbatim on 2026-11-17:

   ```bash
   .venv/bin/python - <<'PY'
   import shutil
   from datetime import date
   from pathlib import Path

   from risk.journal import Journal
   from risk.killswitch import KillSwitch

   scratch = Path("state/drill")
   shutil.rmtree(scratch, ignore_errors=True)
   scratch.mkdir(parents=True)

   ks = KillSwitch(
       kill_file=str(scratch / "KILL"),
       state_file=str(scratch / "kill_state.json"),
       journal=Journal(str(scratch / "logs")),
   )
   print("before         ", ks.is_active())
   (scratch / "KILL").touch()
   print("manual KILL    ", ks.is_active(), "|", ks.reason())
   ks.engage("drill: drawdown ladder", date.today(), ["cancel_open_orders", "flatten", "pause_schedules"], by="drill")
   (scratch / "KILL").unlink()
   print("file gone      ", ks.is_active(), "| still latched by state:", ks.reason())
   try:
       ks.reset("", "", date.today())
   except ValueError as exc:
       print("reset refused  ", exc)
   ks.reset("operator: drill", "drill complete", date.today())
   print("after reset    ", ks.is_active(), "| resets logged", len(ks.state.resets))
   shutil.rmtree(scratch)
   PY
   ```

   Expected output:

   ```
   before          False
   manual KILL     True | KILL file present
   file gone       True | still latched by state: drill: drawdown ladder
   reset refused   an operator name and a reason are required to reset the kill switch
   after reset     False | resets logged 1
   ```

3. **Prove the switch is not a bypass.** The ladder reads drawdown against
   `state.peak_nav`, and a reset does not move NAV, so a reset inside the ladder band
   re-engages on the next session. The tables that establish this:

   ```bash
   .venv/bin/python -m pytest tests/test_killswitch.py tests/test_monitor.py -q
   ```

4. **Confirm the real files still look the same** as step 1, then check the scratch
   directory is gone:

   ```bash
   ls KILL state/kill_state.json 2>/dev/null; ls state/drill 2>/dev/null || echo "scratch cleaned"
   ```

5. **Report** the five printed stages, and the path a real stop takes: the latch engages
   (`docs/RUNBOOK.md` §4) → the next session flattens and pauses schedules → the operator
   resets it with `reset(operator, reason, session_date)` → `logs/incidents.jsonl` plus
   `logs/decisions.jsonl` carry both the stop and the reset.

## What the drill must demonstrate

| Property | Proof in the drill |
| --- | --- |
| the manual stop is immediate | a touched `KILL` file makes `is_active()` true with no code path involved |
| the switch latches | removing the file leaves `is_active()` true, because `state.engaged` holds it |
| a reset cannot be anonymous | `reset("", "")` raises `ValueError` before any file is written |
| a reset is audited | `resets` gains an entry and a `kill_switch_reset` decision is journalled |
| a reset restores no money | reset only clears control state; cash and positions live in the broker and the ledger |
| a reset is not a bypass | the drawdown trigger is recomputed from `peak_nav` every session |

## Stop and ask when

| Signal | Why |
| --- | --- |
| the drill wrote to `logs/` or `state/` outside `state/drill/` | the scratch paths were not honoured; stop and inspect before running anything else |
| `is_active()` goes false without a reset | the latch is broken; no session may run |
| `reset` accepts an empty operator or reason | the audit trail can be erased; a rules violation |
| a real `KILL` file appears during the drill | someone else stopped the system; do not clear it, ask |
