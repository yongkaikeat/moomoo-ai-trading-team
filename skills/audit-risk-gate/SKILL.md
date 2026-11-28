---
name: audit-risk-gate
description: >-
  Audit the risk gate against the competition rules: confirm every limit is registered,
  covered by a test, and enforced with the right threshold. Use after changing risk/ or
  config.yaml, before GO LIVE, or when preparing the submission's risk section.
version: 1.1.0
---

# Audit the risk gate

Proves that the gate enforces what the documentation claims. Read-only: this skill never
changes a threshold.

**Without a shell.** The cloud risk officer has Read, Glob and Grep only. It does steps 2, 3
and 4 by reading or searching the same files (`risk/gate.py`, `risk/monitor.py`,
`config.yaml`, `docs/COMPETITION_RULES.md`), does not run steps 1 and 5, and says in its
report that the tests were not run. An agent with a shell runs every step.

Commands use `python3`, the interpreter in a QCA sandbox. On the laptop, run them with `.venv/bin/python`.

## Steps

1. **Registry completeness.** Every limit in `risk/limits.py` must resolve against the
   real config, and every entry must be covered by a test or appear in `gate.py`.

   ```bash
   python3 -m pytest tests/test_limits_coverage.py -q
   ```

2. **Check inventory.** Print the ids the code can actually emit and diff them against
   `docs/RISK.md`:

   ```bash
   grep -o '"[A-Z][0-9][a-z]*"' risk/gate.py | sort -u | tr '\n' ' '
   grep -o '"K_[a-z_]*"\|"M[0-9]"' risk/monitor.py | sort -u | tr '\n' ' '
   ```

   Expected: `A1-A5, O1-O8 (+O2b), C1-C2, E1-E7, K1, N1-N2, R1-R3, P1-P4` and monitor
   `M1-M8` plus nine `K_*` triggers.

3. **Thresholds vs the handbook.** Read the two sources side by side and confirm the
   internal number is the *stricter* one:

   ```bash
   grep -n "max_single_asset_pct_nav\|max_open_positions\|max_executed_orders_per_day" config.yaml
   grep -n "G5\|G7\|G8" docs/COMPETITION_RULES.md
   ```

   Handbook: 40% single asset, 100 positions, 200 executed orders/day. Internal: 25%, 5,
   12. `settings.validate()` fails the boot if any internal limit is looser.

4. **Ladder ordering.** `-3%` must halve before `-5%` flattens; `-1.5%` must block before
   `-2%` flattens.

   ```bash
   python3 -c "from settings import get; c=get(); print(c.get('risk.drawdown_ladder'), c.get('risk.daily_loss'))"
   # without a shell: read risk.drawdown_ladder and risk.daily_loss in config.yaml
   ```

5. **Run the tables.**

   ```bash
   python3 -m pytest tests/test_gate.py tests/test_monitor.py -q
   ```

6. **Report** the count of checks per scope, any limit without coverage, and any threshold
   that is looser than the handbook. A looser threshold is a blocker, not a note.

## The two readings that must stay documented

- **`P2` counts every held ticker, the hedge sleeve included.** The organisers' rule is a
  plain count of distinct tickers (`docs/COMPETITION_RULES.md` D5). Until 2026-11-17 the
  gate excluded SH, which let a risk-off book hold SH alone and pass; the planner now pads
  such a book to the floor with SGOV, then IEF, so only an empty book fails. Documented in
  `docs/RISK.md` §1; a change is a design decision, not a patch.
- **`K1` is cash, not buying power.** Moomoo reports buying power on margin accounts, and
  margin is forbidden here. Any attempt to relax this to buying power is a rules
  violation, not an optimisation.

## Stop and ask when

| Signal | Why |
| --- | --- |
| a limit exists in `limits.py` with no test | coverage has rotted; the meta-test should have failed |
| an internal limit is looser than the handbook | a configuration error the boot check should have caught |
| a check in `gate.py` has no id | it cannot be cited in a veto, so it cannot be audited |
| the handbook and `config.yaml` disagree | quote both and ask; do not "reconcile" silently |
