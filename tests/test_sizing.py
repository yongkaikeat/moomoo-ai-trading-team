from datetime import date

import pytest

from backtest.data import synthetic
from strategy import sizing
from strategy.signals import Regime, Selection


def _selection(tickers, padded=(), risk_on=True):
    regime = Regime(
        as_of=date(2026, 1, 5),
        instrument="SPY",
        close=1.0,
        sma=0.5,
        risk_on=risk_on,
        detail="test",
    )
    return Selection(
        as_of=regime.as_of,
        regime=regime,
        candidates=(),
        selected=tuple(tickers),
        padded=tuple(padded),
        defensive_mode=not risk_on,
    )


def _bars(symbols, vol=0.01, sessions=220):
    return {
        s: synthetic(s, date(2025, 1, 6), sessions, vol=vol, seed=i + 5)
        for i, s in enumerate(symbols)
    }


def test_inverse_vol_weights_are_normalised():
    weights = sizing.inverse_vol_weights(["A", "B"], {"A": 0.2, "B": 0.1})
    assert sum(weights.values()) == pytest.approx(1.0)
    assert weights["B"] > weights["A"]


def test_volatility_target_scales_the_portfolio_to_the_target():
    cfg = _cfg()
    symbols = ["SPY", "QQQ", "IWM", "DIA"]
    bars = _bars(symbols, vol=0.01)
    targets = sizing.build_targets(_selection(symbols), bars, cfg)
    assert targets.gross >= 0.9
    assert targets.estimated_vol == pytest.approx(cfg.get("strategy.target_annual_volatility"), abs=0.04)


def test_position_cap_is_never_breached():
    cfg = _cfg()
    symbols = ["SPY", "QQQ", "IWM", "DIA"]
    targets = sizing.build_targets(_selection(symbols), _bars(symbols, vol=0.004), cfg)
    cap = cfg.get("internal.max_single_asset_pct_nav")
    for weight in targets.weights.values():
        assert weight <= cap + 1e-9


def test_high_volatility_names_are_sized_down_not_levered_up():
    cfg = _cfg()
    symbols = ["SPY", "QQQ", "IWM", "DIA"]
    quiet = sizing.build_targets(_selection(symbols), _bars(symbols, vol=0.004), cfg)
    noisy = sizing.build_targets(_selection(symbols), _bars(symbols, vol=0.025), cfg)
    assert noisy.gross < quiet.gross
    assert noisy.estimated_vol <= cfg.get("strategy.target_annual_volatility") + 0.02


def test_risk_off_defensive_gross_is_capped_at_thirty_percent():
    cfg = _cfg()
    symbols = ["TLT", "IEF", "GLD"]
    targets = sizing.build_targets(_selection(symbols, risk_on=False), _bars(symbols, vol=0.004), cfg)
    assert targets.gross <= cfg.get("strategy.regime.risk_off_defensive_gross_cap") + 1e-9


def test_padding_positions_take_five_percent_each():
    cfg = _cfg()
    symbols = ["SPY", "QQQ"]
    targets = sizing.build_targets(_selection(symbols, padded=("SGOV",)), _bars(symbols + ["SGOV"]), cfg)
    assert targets.weights["SGOV"] == pytest.approx(cfg.get("strategy.padding.weight_pct_nav"))


def test_external_gross_cap_is_applied():
    cfg = _cfg()
    symbols = ["SPY", "QQQ", "IWM", "DIA"]
    targets = sizing.build_targets(_selection(symbols), _bars(symbols, vol=0.004), cfg, gross_cap=0.5)
    assert targets.gross == pytest.approx(0.5)


def test_empty_selection_is_all_cash():
    cfg = _cfg()
    targets = sizing.build_targets(_selection([]), _bars(["SPY"]), cfg)
    assert targets.weights == {}
    assert targets.cash_weight == pytest.approx(1.0)


def test_insufficient_history_is_excluded_rather_than_guessed():
    cfg = _cfg()
    bars = _bars(["SPY"], sessions=30)
    targets = sizing.build_targets(_selection(["SPY", "QQQ"]), bars, cfg)
    assert "QQQ" not in targets.weights
    assert any("QQQ" in note for note in targets.notes)


def test_drift_and_membership_helpers():
    assert sizing.drift({"A": 0.2, "B": 0.1}, {"A": 0.15, "B": 0.15}) == pytest.approx(0.05)
    assert sizing.membership_changed(["A", "B"], ["A", "C"]) is True
    assert sizing.membership_changed(["A", "B"], ["B", "A"]) is False


def _cfg():
    from tests.helpers import cfg as load_cfg

    return load_cfg()
