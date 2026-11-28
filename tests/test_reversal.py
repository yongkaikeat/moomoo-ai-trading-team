"""Five-session reversal signal and strategy-dispatch tests."""

from __future__ import annotations

from datetime import date

import pytest

from broker.types import Bar
from strategy import indicators as ind
from strategy import reversal, signals
from tests import helpers


def _with_recent_return(bars: list[Bar], daily_return: float) -> list[Bar]:
    out = list(bars)
    price = out[-6].close
    for index in range(len(out) - 5, len(out)):
        price *= 1.0 + daily_return
        old = out[index]
        out[index] = Bar(
            day=old.day,
            open=price,
            high=price * 1.002,
            low=price * 0.998,
            close=price,
            volume=old.volume,
        )
    return out


def _rankable_universe(cfg):
    momentum_leaders = {"QQQ": 0.0032, "XLK": 0.0030, "XLF": 0.0028, "XLE": 0.0026}
    reversal_leaders = {"XLV": -0.0050, "XLI": -0.0045, "XLY": -0.0040, "XLP": -0.0035}
    bars = {}
    for index, symbol in enumerate(cfg.trading_symbols):
        drift = momentum_leaders.get(
            symbol,
            0.0025 if symbol in reversal_leaders else (0.002 if symbol == "SPY" else 0.0012),
        )
        series = helpers.trending_bars(
            date(2024, 1, 2),
            220,
            start_price=100.0 + index,
            daily_drift=drift,
            noise=0.0002,
            seed=index + 11,
        )
        if symbol in reversal_leaders:
            series = _with_recent_return(series, reversal_leaders[symbol])
        bars[symbol] = series
    return bars


def test_reversal_ranking_differs_from_momentum():
    cfg = helpers.cfg()
    bars = _rankable_universe(cfg)

    momentum = signals.select_momentum(bars, cfg)
    cfg.raw["strategy"]["name"] = "reversal"
    reversal_selection = signals.select(bars, cfg)

    assert momentum.selected != reversal_selection.selected
    assert set(reversal_selection.selected) == {"XLV", "XLI", "XLY", "XLP"}


def test_strategy_dispatch_selects_configured_signal_and_defaults_to_momentum():
    cfg = helpers.cfg()
    bars = _rankable_universe(cfg)
    expected_momentum = signals.select_momentum(bars, cfg)

    cfg.raw["strategy"].pop("name")
    assert signals.select(bars, cfg) == expected_momentum

    cfg.raw["strategy"]["name"] = "reversal"
    assert signals.select(bars, cfg) == reversal.select(bars, cfg)

    cfg.raw["strategy"]["name"] = "unknown"
    with pytest.raises(ValueError, match="unknown strategy.name"):
        signals.select(bars, cfg)


def test_reversal_score_is_negative_five_session_return():
    cfg = helpers.cfg()
    bars = helpers.trending_bars(
        date(2024, 1, 2),
        100,
        daily_drift=0.002,
        noise=0.0003,
        seed=41,
    )
    bars = _with_recent_return(bars, -0.01)
    closes = [bar.close for bar in bars]

    candidate = reversal.score_candidate("QQQ", bars, cfg)
    momentum_candidate = signals.score_candidate("QQQ", bars, cfg)

    assert candidate.score == pytest.approx(-ind.total_return(closes, 5))
    assert candidate.score != pytest.approx(momentum_candidate.score)
    assert candidate.ret20 is None
    assert candidate.ret60 is None
