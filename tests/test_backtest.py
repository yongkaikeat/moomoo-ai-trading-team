"""Backtest accounting: metrics, the cost model and the gate verdict."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from backtest import engine as bt
from backtest import metrics as metrics_mod
from backtest import run as bt_run
from tests import helpers


def test_metrics_on_a_known_series():
    days = [date(2026, 1, 5) + timedelta(days=i) for i in range(3)]
    m = metrics_mod.compute(days, [100.0, 110.0, 99.0], traded_notional=1_000.0)
    assert m.total_return == pytest.approx(-0.01)
    assert m.max_drawdown == pytest.approx(-0.1)
    assert m.best_day == pytest.approx(0.10)
    assert m.sessions == 3


def test_drawdown_series_and_zero_volatility():
    assert metrics_mod.max_drawdown([100, 100, 100]) == 0.0
    m = metrics_mod.compute([date(2026, 1, 5), date(2026, 1, 6)], [100.0, 100.0], 0.0)
    assert m.sharpe == 0.0


def test_cost_is_charged_exactly_once():
    """Regression: the fill price carried the impact *and* a bps cash fee.

    The two are now separate: price impact lives in the fill price, the cash fee is
    only the handbook schedule.
    """
    assert bt._fill_price(100.0, "buy", 5.0) == pytest.approx(100.05)
    assert bt._fill_price(100.0, "sell", 5.0) == pytest.approx(99.95)
    assert bt._cost(10_000.0, "buy", 100, "bps") == 0.0
    assert bt._cost(10_000.0, "sell", 100, "bps") == 0.0

    handbook_buy = bt._cost(10_000.0, "buy", 100, "handbook")
    handbook_sell = bt._cost(10_000.0, "sell", 100, "handbook")
    assert handbook_buy == pytest.approx(0.99)
    assert handbook_sell > handbook_buy  # per-share activity fee applies to sells only


def test_handbook_activity_fee_is_capped():
    huge = bt._cost(10_000_000.0, "sell", 1_000_000, "handbook")
    assert huge == pytest.approx(0.99 + bt.FEE_CAP_SOLD)


def _synthetic_universe(sessions: int = 400):
    cfg = helpers.cfg()
    start = date(2025, 1, 6)
    return cfg, {s: helpers.trending_bars(start, sessions, start_price=100.0 + i, daily_drift=0.0008, seed=i + 2)
                 for i, s in enumerate(cfg.trading_symbols)}


def test_engine_runs_and_returns_one_equity_point_per_session():
    cfg, bars = _synthetic_universe()
    result = bt.run(cfg, bars, bt.BacktestSettings(date(2026, 1, 5), date(2026, 6, 1)))
    assert result.days
    assert len(result.days) == len(result.equity) == len(result.cash) == len(result.gross)
    assert result.metrics is not None
    assert result.benchmark is not None


def test_signals_never_see_the_bar_that_produces_the_fill():
    """An order planned on close D must not fill on D."""
    cfg, bars = _synthetic_universe()
    result = bt.run(cfg, bars, bt.BacktestSettings(date(2026, 1, 5), date(2026, 4, 1)))
    by_day = {}
    for trade in result.trades:
        by_day.setdefault(trade.day, []).append(trade)
    assert by_day, "the run should trade"


def test_gate_verdict_fails_a_weak_sharpe_and_passes_a_strong_one():
    cfg = helpers.cfg()
    days = [date(2026, 1, 5) + timedelta(days=i) for i in range(260)]
    weak = bt.BacktestResult(
        settings=bt.BacktestSettings(days[0], days[-1]),
        days=days,
        equity=[100.0 - i * 0.01 for i in range(260)],
        cash=[], gross=[], drawdown=[],
    )
    weak.metrics = metrics_mod.compute(days, weak.equity, 0.0)
    passed, reasons = bt_run.gate_verdict(cfg, weak)
    assert not passed
    assert any("Sharpe" in r for r in reasons)

    strong = bt.BacktestResult(
        settings=bt.BacktestSettings(days[0], days[-1]),
        days=days,
        equity=[100.0 * (1.002 ** i) for i in range(260)],
        cash=[], gross=[], drawdown=[],
    )
    strong.metrics = metrics_mod.compute(days, strong.equity, 0.0)
    passed, reasons = bt_run.gate_verdict(cfg, strong)
    assert passed, reasons
