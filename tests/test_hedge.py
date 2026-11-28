"""Hedge sleeve rules: risk-off only, capped, and self-disabling."""

from __future__ import annotations

from datetime import timedelta

import pytest

from broker.types import Bar
from strategy import hedge
from strategy.signals import Regime
from tests import helpers


def _regime(risk_on: bool) -> Regime:
    return Regime(
        as_of=helpers.SESSION_DAY,
        instrument="SPY",
        close=100.0,
        sma=90.0,
        risk_on=risk_on,
        detail="test",
    )


def _sh_bars(sessions: int = 60, price: float = 20.0, spread: float | None = None) -> list[Bar]:
    if spread is None:
        return helpers.bars_ending(helpers.SESSION_DAY, sessions=sessions, start_price=price, seed=7)
    bars: list[Bar] = []
    day = helpers.SESSION_DAY - timedelta(days=sessions * 2)
    for _ in range(sessions):
        high = price * (1 + spread)
        low = price * (1 - spread)
        bars.append(Bar(day, price, high, low, price, 1_000_000))
        day += timedelta(days=1)
    bars[-1] = Bar(helpers.SESSION_DAY, bars[-1].open, bars[-1].high, bars[-1].low, bars[-1].close)
    return bars


def _decide(risk_on: bool, bars=None, **kwargs):
    cfg = helpers.cfg()
    defaults = dict(cumulative_pnl=0.0, starting_nav=100_000.0)
    defaults.update(kwargs)
    return cfg, hedge.decide(_regime(risk_on), _sh_bars() if bars is None else bars, cfg, **defaults)


def test_sleeve_is_inactive_in_risk_on():
    _, decision = _decide(risk_on=True)
    assert decision.active is False
    assert decision.weight == 0.0
    assert "risk-on" in decision.notes[0]


def test_sleeve_is_active_in_risk_off_within_its_cap():
    cfg, decision = _decide(risk_on=False)
    cap = float(cfg.get("hedge_sleeve.max_weight_pct_nav"))
    assert decision.active is True
    assert 0 < decision.weight <= cap + 1e-12
    assert decision.symbol == "SH"


def test_sleeve_weight_is_limited_by_the_stop_budget():
    cfg = helpers.cfg()
    wide = _sh_bars(sessions=40, price=20.0, spread=0.05)  # ATR ~ 5% of price
    decision = hedge.decide(_regime(False), wide, cfg, cumulative_pnl=0.0, starting_nav=100_000.0)
    budget = float(cfg.get("hedge_sleeve.max_stop_loss_pct_nav")) / (
        float(cfg.get("hedge_sleeve.atr_multiple")) * (decision.atr_pct or 1)
    )
    assert decision.active
    assert decision.weight == pytest.approx(min(float(cfg.get("hedge_sleeve.max_weight_pct_nav")), budget))
    assert decision.weight < float(cfg.get("hedge_sleeve.max_weight_pct_nav"))


def test_cumulative_loss_disables_the_sleeve_for_the_window():
    _, decision = _decide(risk_on=False, cumulative_pnl=-1_100.0)
    assert decision.disabled
    assert decision.active is False
    assert "disable threshold" in decision.disabled_reason


def test_loss_just_inside_the_threshold_keeps_the_sleeve_alive():
    _, decision = _decide(risk_on=False, cumulative_pnl=-900.0)
    assert decision.disabled is False
    assert decision.active is True


def test_already_disabled_sleeve_stays_disabled_without_a_substitute():
    _, decision = _decide(risk_on=False, disabled=True, disabled_reason="manual")
    assert decision.disabled and not decision.active
    assert decision.weight == 0.0


def test_ineligible_hedge_instrument_disables_rather_than_substituting():
    cfg = helpers.cfg()
    cfg.raw["eligibility"]["reference_market_cap_usd"]["SH"] = 1
    decision = hedge.decide(_regime(False), _sh_bars(), cfg, cumulative_pnl=0.0, starting_nav=100_000.0)
    assert decision.disabled
    assert decision.symbol == "SH"
    assert "no substitute" in decision.disabled_reason


def test_missing_bars_disable_the_sleeve():
    _, decision = _decide(risk_on=False, bars=[])
    assert decision.disabled
    assert "no bars" in decision.disabled_reason


def test_exit_reasons():
    assert hedge.exit_triggered(_regime(True), stop_hit=False) == "SPY closed back above its 100-day SMA"
    assert hedge.exit_triggered(_regime(False), stop_hit=True) == "trailing stop hit"
    assert hedge.exit_triggered(_regime(False), stop_hit=False) == ""


def test_risk_off_ceiling_is_defensive_plus_hedge():
    cfg = helpers.cfg()
    expected = cfg.get("strategy.regime.risk_off_defensive_gross_cap") + cfg.get("hedge_sleeve.max_weight_pct_nav")
    assert hedge.gross_cap_risk_off(cfg) == pytest.approx(min(1.0, expected))
