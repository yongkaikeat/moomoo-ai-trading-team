"""Meta-test: a limit cannot be added without a test that drives it.

`risk/limits.py` is the registry the docs and the dashboard read. This test keeps it
honest in both directions: every registered limit must have a failing case in the
suite, and every registered config path must exist in config.yaml.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from risk import limits
from tests import helpers
from tests import test_gate, test_monitor

ROOT = Path(__file__).resolve().parents[1]
PLAN_IDS = {"P1", "P2", "P3", "P4"}


def test_registry_is_not_empty():
    assert len(limits.LIMITS) >= 20


@pytest.mark.parametrize("spec", limits.LIMITS, ids=[s.id for s in limits.LIMITS])
def test_config_path_resolves(spec):
    cfg = helpers.cfg()
    value = cfg.get(spec.config_path, None)
    assert value is not None, f"{spec.id} points at a missing config key {spec.config_path}"


@pytest.mark.parametrize("spec", [s for s in limits.LIMITS if s.scope == "order"], ids=[s.id for s in limits.LIMITS if s.scope == "order"])
def test_order_limit_has_a_gate_case(spec):
    assert spec.id in test_gate.CASES, f"{spec.id} has no isolated gate case"


@pytest.mark.parametrize("spec", [s for s in limits.LIMITS if s.scope == "monitor"], ids=[s.id for s in limits.LIMITS if s.scope == "monitor"])
def test_monitor_limit_has_a_monitor_case(spec):
    assert spec.id in test_monitor.CASES, f"{spec.id} has no monitor case"


@pytest.mark.parametrize("spec", [s for s in limits.LIMITS if s.scope == "plan"], ids=[s.id for s in limits.LIMITS if s.scope == "plan"])
def test_plan_limit_is_enforced_in_the_gate(spec):
    source = (ROOT / "risk" / "gate.py").read_text(encoding="utf-8")
    assert f'"{spec.id}"' in source


def test_every_enforced_check_id_is_registered_or_documented():
    """Order checks that are not in the registry must still be named in the gate source."""
    source = (ROOT / "risk" / "gate.py").read_text(encoding="utf-8")
    registered = {spec.id for spec in limits.LIMITS}
    for check_id in ("O1", "O2", "O4", "O5", "O6", "O7", "O8", "R1", "R2", "R3", "P3", "P4"):
        assert f'"{check_id}"' in source, check_id
        assert check_id not in registered or check_id in PLAN_IDS
