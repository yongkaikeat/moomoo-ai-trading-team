"""Kill switch: engages automatically, resets only by hand, never restores funds."""

from __future__ import annotations

import json

import pytest

from risk.journal import Journal
from risk.killswitch import SAFE_RESET_NOTE, KillSwitch
from tests import helpers


def _switch(tmp_path) -> KillSwitch:
    return KillSwitch(
        kill_file=str(tmp_path / "KILL"),
        state_file=str(tmp_path / "state" / "kill_state.json"),
        journal=Journal(str(tmp_path / "logs")),
    )


def test_kill_file_engages_and_records_an_incident(tmp_path):
    switch = _switch(tmp_path)
    assert not switch.is_active()
    (tmp_path / "KILL").write_text("stop", encoding="utf-8")
    assert switch.is_active()
    assert switch.reason() == "KILL file present"

    state = switch.engage("drawdown", helpers.SESSION_DAY, ["flatten"], by="monitor")
    assert state.engaged
    incidents = Journal(str(tmp_path / "logs")).read_incidents()
    assert incidents and incidents[0]["reason"] == "drawdown"


def test_state_file_keeps_the_switch_latched_without_the_kill_file(tmp_path):
    switch = _switch(tmp_path)
    switch.engage("manual", helpers.SESSION_DAY, ["flatten"])
    assert not (tmp_path / "KILL").exists()
    assert switch.is_active()
    assert _switch(tmp_path).is_active()


def test_reset_requires_an_operator_and_a_reason(tmp_path):
    switch = _switch(tmp_path)
    switch.engage("manual", helpers.SESSION_DAY, ["flatten"])
    with pytest.raises(ValueError):
        switch.reset("", "because", helpers.SESSION_DAY)
    with pytest.raises(ValueError):
        switch.reset("alice", "", helpers.SESSION_DAY)
    assert switch.is_active()


def test_reset_clears_control_state_and_never_restores_funds(tmp_path):
    switch = _switch(tmp_path)
    switch.engage("manual", helpers.SESSION_DAY, ["flatten"])
    state = switch.reset("alice", "root cause fixed", helpers.SESSION_DAY)

    assert state.engaged is False
    assert not switch.is_active()
    assert state.resets[-1]["note"] == SAFE_RESET_NOTE
    assert state.resets[-1]["operator"] == "alice"

    payload = json.loads((tmp_path / "state" / "kill_state.json").read_text(encoding="utf-8"))
    assert payload["resets"][-1]["note"] == SAFE_RESET_NOTE
    # Nothing in the reset path can ask a broker for money back.
    assert "restore" in SAFE_RESET_NOTE
    assert "does not restore" in SAFE_RESET_NOTE


def test_reset_also_removes_the_kill_file(tmp_path):
    switch = _switch(tmp_path)
    (tmp_path / "KILL").write_text("stop", encoding="utf-8")
    switch.engage("kill file", helpers.SESSION_DAY, ["flatten"])
    switch.reset("alice", "cleared", helpers.SESSION_DAY)
    assert not (tmp_path / "KILL").exists()
    assert not switch.is_active()


def test_reset_is_journalled_as_an_operator_decision(tmp_path):
    switch = _switch(tmp_path)
    switch.engage("manual", helpers.SESSION_DAY, ["flatten"])
    switch.reset("alice", "cleared", helpers.SESSION_DAY)
    actions = [d["action"] for d in Journal(str(tmp_path / "logs")).read_decisions()]
    assert "kill_switch_reset" in actions
