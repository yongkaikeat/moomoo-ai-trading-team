"""The rehearsal scope: prove the live path on a declared non-competition account.

The competition account is still being whitelisted, so the agent has to be exercised
somewhere else first. What this file pins is that "somewhere else" is narrow:

  * the account is declared by id in config.yaml, and an undeclared id is a refusal;
  * the expected label is swapped in memory only, so a plain `--broker moomoo` run can
    never inherit the scope from disk;
  * rows land in logs/rehearsal and state/rehearsal, with their own kill latch, so the
    competition record and its latch are untouched;
  * the same account without the scope still trips K_not_competition — the guard was
    not relaxed, only aimed.
"""

from __future__ import annotations

import pytest

import settings
from broker.mock import MockBroker
from broker.runner import Session
from tests import helpers
from tools import run_session
from tools.run_session import apply_rehearsal_scope, main, placement_refusal

REHEARSAL_LABEL = "US Margin Account [Paper Trading]"


def _broker(cfg, cash: float = 1_000_000.0) -> MockBroker:
    broker = MockBroker(cfg=cfg, cash=cash, label=REHEARSAL_LABEL)
    bars = {
        symbol: helpers.bars_ending(helpers.SESSION_DAY, seed=i + 4)
        for i, symbol in enumerate(cfg.trading_symbols)
    }
    broker.set_bars(bars)
    broker.set_quotes({s: b[-1].close for s, b in bars.items()}, ts=helpers.NOW_ET)
    return broker


def _scoped_cfg(tmp_path):
    cfg = helpers.cfg()
    apply_rehearsal_scope(cfg, "moomoo")
    cfg.raw["paths"]["log_dir"] = str(tmp_path / "logs" / "rehearsal")
    cfg.raw["paths"]["state_dir"] = str(tmp_path / "state" / "rehearsal")
    return cfg


def test_the_scope_is_in_memory_only():
    cfg = helpers.cfg()
    apply_rehearsal_scope(cfg, "moomoo")

    assert cfg.get("account.competition_account_label") == REHEARSAL_LABEL
    assert cfg.get("paths.log_dir").endswith("rehearsal")
    assert cfg.get("paths.state_dir").endswith("rehearsal")

    # Re-read from disk: the file still names the competition account and the real dirs.
    fresh = helpers.cfg()
    assert fresh.get("account.competition_account_label") == helpers.COMPETITION_LABEL
    assert "rehearsal" not in str(fresh.get("paths.log_dir"))
    assert "rehearsal" not in str(fresh.get("paths.state_dir"))


def test_an_undeclared_account_id_is_refused():
    cfg = helpers.cfg()
    cfg.raw["moomoo"]["acc_id"] = "4866258"  # SG Stock paper account

    with pytest.raises(SystemExit) as err:
        apply_rehearsal_scope(cfg, "moomoo")

    assert "not the declared" in str(err.value)
    assert cfg.get("account.competition_account_label") == helpers.COMPETITION_LABEL


def test_an_empty_declaration_fails_closed():
    cfg = helpers.cfg()
    cfg.raw["account"]["rehearsal_account_id"] = ""

    with pytest.raises(SystemExit) as err:
        apply_rehearsal_scope(cfg, "moomoo")

    assert "rehearsal_account_id" in str(err.value)


def test_the_scope_needs_the_live_broker():
    with pytest.raises(SystemExit) as err:
        apply_rehearsal_scope(helpers.cfg(), "mock")

    assert "needs --broker moomoo" in str(err.value)


def test_the_cli_stops_before_a_broker_exists(capsys, monkeypatch):
    """The refusal is printed and exits 2 — plumbing only, so no config state and no network.

    The ids come from the environment, which is how an operator provides them: the
    committed config deliberately carries none.
    """
    monkeypatch.setenv("MOOMOO_ACC_ID", helpers.TEST_ACC_ID)
    monkeypatch.setenv("MOOMOO_REHEARSAL_ACC_ID", helpers.TEST_ACC_ID)
    monkeypatch.setattr(
        run_session, "placement_refusal", lambda *a, **k: "refused for the test"
    )
    try:
        assert main(["--broker", "moomoo", "--rehearsal", "--no-dry-run"]) == 2
    finally:
        settings.reset_cache()

    assert "refused for the test" in capsys.readouterr().err


def test_the_rehearsal_switch_is_the_only_way_to_a_fill():
    cfg = helpers.cfg()
    cfg.raw["account"]["rehearsal_orders_allowed"] = False
    ask = {"broker": "moomoo", "rehearsal": True, "no_dry_run": True}

    assert placement_refusal(cfg, **ask), "with the flag off it must refuse"
    cfg.raw["account"]["rehearsal_orders_allowed"] = True
    assert placement_refusal(cfg, **ask) is None
    # ...but it never arms the mock broker or the competition path. The competition path
    # has its own switch, `schedules.enabled`, which the operator's GO LIVE turned on
    # (DECISIONS.md row 4); force it off here so this test measures the rehearsal flag
    # rather than the date it happens to run on.
    cfg.raw["schedules"]["enabled"] = False
    assert placement_refusal(cfg, broker="mock", rehearsal=False, no_dry_run=True)
    assert placement_refusal(cfg, broker="moomoo", rehearsal=False, no_dry_run=True)
    assert placement_refusal(cfg, broker="moomoo", rehearsal=True, no_dry_run=False) is None


def test_the_competition_path_is_armed_only_by_go_live():
    """`rehearsal_orders_allowed` must not stand in for GO LIVE, in either direction."""
    cfg = helpers.cfg()
    cfg.raw["account"]["rehearsal_orders_allowed"] = False
    ask = {"broker": "moomoo", "rehearsal": False, "no_dry_run": True}

    cfg.raw["schedules"]["enabled"] = False
    assert placement_refusal(cfg, **ask), "no GO LIVE, no competition order"
    cfg.raw["schedules"]["enabled"] = True
    assert placement_refusal(cfg, **ask) is None, "GO LIVE arms the competition path alone"


def test_a_rehearsal_session_passes_the_account_check(tmp_path):
    cfg = _scoped_cfg(tmp_path)
    broker = _broker(cfg)
    session = Session(cfg, broker, now_et=helpers.NOW_ET, dry_run=True, sleep=lambda _s: None)

    result = session.run()

    assert result.kill_engaged is False
    assert "K_not_competition" not in result.monitor.fired()
    # The check A2 runs, evaluated on the account the broker actually reported.
    account = broker.account()
    assert account.account_label == REHEARSAL_LABEL
    assert account.is_competition_account(cfg.get("account.competition_account_label"))
    assert all(c.passed for r in result.gate_results for c in r.checks if c.id == "A2")


def test_a_rehearsal_session_stays_out_of_the_competition_record(tmp_path):
    cfg = _scoped_cfg(tmp_path)
    session = Session(cfg, _broker(cfg), now_et=helpers.NOW_ET, dry_run=True, sleep=lambda _s: None)
    session.run()

    rehearsal = tmp_path / "logs" / "rehearsal"
    assert (rehearsal / "equity.csv").exists()

    # Its own latch, under the rehearsal state dir, still clear.
    latch = tmp_path / "state" / "rehearsal" / "kill_state.json"
    assert not latch.exists() or not latch.read_text(encoding="utf-8").count('"engaged": true')
    assert session.kill.state_file == latch


def test_without_the_scope_the_same_account_still_trips_the_kill_switch(tmp_path):
    # This is the accident being prevented: rehearse on 4866255 without declaring it.
    cfg = helpers.cfg()
    cfg.raw["paths"]["log_dir"] = str(tmp_path / "logs")
    cfg.raw["paths"]["state_dir"] = str(tmp_path / "state")
    session = Session(cfg, _broker(cfg), now_et=helpers.NOW_ET, dry_run=True, sleep=lambda _s: None)

    result = session.run()

    assert result.kill_engaged is True
    assert "K_not_competition" in result.monitor.fired()


def test_a_qca_session_refuses_the_laptop_command(monkeypatch, capsys):
    # 24 Nov 14:00 ET: a coordinator ran tools.run_session in the cloud instead of its deployment's command.
    monkeypatch.setenv("MOOMOO_TOKEN_JSON", "{}")
    assert main(["--broker", "moomoo", "--no-dry-run"]) == 2
    assert main([]) == 2
    assert "tools.run_cloud_session --restore-only" in capsys.readouterr().err
