import copy
from pathlib import Path

import pytest
import yaml

import settings
from tests import helpers


def test_config_loads_and_has_every_section():
    cfg = helpers.cfg()
    for section in settings.REQUIRED_SECTIONS:
        assert section in cfg.raw


def test_the_committed_config_carries_no_account_id():
    """Account ids are operator data: environment or config.local.yaml, never the repository.
    This guard exists so one cannot drift back into the commit.
    """
    raw = yaml.safe_load(Path("config.yaml").read_text(encoding="utf-8"))
    assert raw["moomoo"]["acc_id"] == ""
    assert raw["account"]["rehearsal_account_id"] == ""


def test_account_ids_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("MOOMOO_ACC_ID", "1234567")
    monkeypatch.setenv("MOOMOO_REHEARSAL_ACC_ID", "7654321")
    cfg = settings.load("config.yaml")
    assert cfg.get("moomoo.acc_id") == "1234567"
    assert cfg.get("account.rehearsal_account_id") == "7654321"


def test_a_gitignored_local_file_fills_the_ids_and_env_wins(tmp_path, monkeypatch):
    monkeypatch.delenv("MOOMOO_ACC_ID", raising=False)
    monkeypatch.delenv("MOOMOO_REHEARSAL_ACC_ID", raising=False)
    # The suite disables the overlay in conftest; this test is about the overlay.
    monkeypatch.setenv("MOOMOO_CONFIG_LOCAL", "config.local.yaml")
    target = tmp_path / "config.yaml"
    target.write_text(Path("config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "config.local.yaml").write_text(
        'moomoo:\n  acc_id: "9990001"\naccount:\n  rehearsal_account_id: "9990002"\n',
        encoding="utf-8",
    )

    cfg = settings.load(str(target))
    assert cfg.get("moomoo.acc_id") == "9990001"
    assert cfg.get("account.rehearsal_account_id") == "9990002"

    monkeypatch.setenv("MOOMOO_ACC_ID", "from-env")
    assert settings.load(str(target)).get("moomoo.acc_id") == "from-env", "env has priority"


def test_the_local_file_is_still_validated(tmp_path, monkeypatch):
    """A local override cannot smuggle a looser limit in: validate() runs on the merge."""
    monkeypatch.setenv("MOOMOO_CONFIG_LOCAL", "config.local.yaml")
    target = tmp_path / "config.yaml"
    target.write_text(Path("config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "config.local.yaml").write_text(
        "internal:\n  max_single_asset_pct_nav: 0.9\n", encoding="utf-8"
    )
    with pytest.raises(settings.ConfigError, match="single-asset"):
        settings.load(str(target))


def test_the_overlay_can_be_switched_off(tmp_path, monkeypatch):
    """Empty MOOMOO_CONFIG_LOCAL means no overlay: the suite and CI rely on it."""
    monkeypatch.setenv("MOOMOO_CONFIG_LOCAL", "")
    target = tmp_path / "config.yaml"
    target.write_text(Path("config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "config.local.yaml").write_text('moomoo:\n  acc_id: "9990001"\n', encoding="utf-8")

    assert settings.load(str(target)).get("moomoo.acc_id") == ""


def test_the_overlay_can_be_named(tmp_path, monkeypatch):
    monkeypatch.setenv("MOOMOO_CONFIG_LOCAL", "operator.yaml")
    target = tmp_path / "config.yaml"
    target.write_text(Path("config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "operator.yaml").write_text('moomoo:\n  acc_id: "9990003"\n', encoding="utf-8")

    assert settings.load(str(target)).get("moomoo.acc_id") == "9990003"


def test_the_gate_failure_is_overridden_by_a_recorded_decision():
    """The gate still fails; the override is provenance for a human decision, not a switch.
    Thresholds must sit unchanged beside it, or the override would be tuning by paperwork.
    """
    cfg = settings.load("config.yaml")
    assert cfg.get("backtest.gate.on_fail") == "operator_override"
    assert cfg.get("backtest.gate.override_date") == "2026-11-17"
    assert "no fills" in str(cfg.get("backtest.gate.override_reason"))
    assert cfg.get("backtest.gate.min_sharpe") == 0.7
    assert cfg.get("backtest.gate.max_drawdown") == 0.12


def test_competition_rules_are_stored_verbatim():
    cfg = helpers.cfg()
    verbatim = cfg.get("competition_rules_verbatim")
    assert any("200 executed orders per day" in line for line in verbatim)
    assert any("40%" in line for line in verbatim)
    assert any("4:00 AM to 8:00 PM ET" in line for line in verbatim)
    assert any("Reset Card" in line for line in verbatim)


def test_internal_single_asset_cap_may_not_exceed_the_handbook_cap():
    cfg = settings.load("config.yaml")
    cfg.raw["internal"]["max_single_asset_pct_nav"] = cfg.rules["max_single_asset_pct_nav"] + 0.01
    with pytest.raises(settings.ConfigError, match="single-asset"):
        settings.validate(cfg)


def test_the_distinct_ticker_floor_is_the_competition_floor():
    """Brief slide 2 states "at least 3 distinct tickers" as a rule, so the internal floor
    may be stricter than it but never looser."""
    cfg = settings.load("config.yaml")
    cfg.raw["internal"]["min_distinct_tickers_when_invested"] = cfg.rules["min_distinct_tickers"] - 1
    with pytest.raises(settings.ConfigError, match="distinct-ticker floor"):
        settings.validate(cfg)


def test_the_padding_target_must_reach_the_distinct_ticker_floor():
    """A planner that pads below the floor builds books the gate then vetoes in full."""
    cfg = settings.load("config.yaml")
    cfg.raw["strategy"]["padding"]["min_tickers"] = cfg.internal["min_distinct_tickers_when_invested"] - 1
    with pytest.raises(settings.ConfigError, match="padding target"):
        settings.validate(cfg)


def test_internal_position_ceiling_may_not_exceed_the_handbook_ceiling():
    cfg = settings.load("config.yaml")
    cfg.raw["internal"]["max_positions"] = cfg.rules["max_open_positions"] + 1
    with pytest.raises(settings.ConfigError, match="position ceiling"):
        settings.validate(cfg)


def test_missing_section_is_a_startup_error():
    cfg = settings.load("config.yaml")
    del cfg.raw["risk"]
    with pytest.raises(settings.ConfigError, match="missing required section"):
        settings.validate(cfg)


def test_universe_must_contain_every_symbol_the_strategy_trades():
    cfg = settings.load("config.yaml")
    cfg.raw["universe"]["trading_symbols"].remove("SH")
    with pytest.raises(settings.ConfigError, match="SH"):
        settings.validate(cfg)


def test_drawdown_ladder_must_be_ordered():
    cfg = settings.load("config.yaml")
    cfg.raw["risk"]["drawdown_ladder"]["halve_gross_pct"] = 0.06
    with pytest.raises(settings.ConfigError, match="drawdown ladder"):
        settings.validate(cfg)


def test_live_trading_state_matches_the_recorded_go_live():
    """The switch and the decision log must agree.

    Before 2026-11-17 this asserted `enabled is False`, so a commit could not quietly arm
    live placement. The operator said GO LIVE that day (DECISIONS.md row 4) and flipped it;
    the assertion now pins the armed state for the same reason: a silent revert to dry-run
    would stop the book trading without anyone saying so. Either direction is a decision,
    not a drive-by edit.
    """
    cfg = helpers.cfg()
    assert cfg.get("schedules.enabled") is True
    assert cfg.get("account.environment") == "paper"
