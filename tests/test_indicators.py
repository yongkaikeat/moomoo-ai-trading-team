import math
from datetime import date

import pytest

from broker.types import Bar
from strategy import indicators as ind
from tests.helpers import flat_bars, trending_bars


def test_sma_and_total_return():
    assert ind.sma([1, 2, 3], 2) == 2.5
    assert ind.sma([1, 2], 3) is None
    assert ind.total_return([100, 110], 1) == pytest.approx(0.10)
    assert ind.total_return([100], 5) is None


def test_realised_volatility_is_zero_for_a_flat_series():
    assert ind.realised_volatility([100] * 30, 20) == pytest.approx(0.0)
    assert ind.realised_volatility([100] * 5, 20) is None


def test_atr_on_a_known_series():
    bars = [
        Bar(date(2026, 1, 5), 10, 11, 9, 10),
        Bar(date(2026, 1, 6), 10, 12, 10, 11),
        Bar(date(2026, 1, 7), 11, 13, 11, 12),
    ]
    # TR: |11-10|=1 (high-low 2), then max(13-11, 2, ...)=2 → mean of first 2 = 2.0
    assert ind.atr(bars, 2) == pytest.approx(2.0)
    assert ind.atr(bars[:1], 2) is None


def test_weight_for_stop_budget_matches_hand_calculation():
    # 0.75% NAV budget, 2.5 x ATR of 2% → 0.0075 / (2.5 * 0.02) = 15%
    assert ind.weight_for_stop_budget(0.02, 2.5, 0.0075) == pytest.approx(0.15)
    assert ind.weight_for_stop_budget(0.0, 2.5, 0.0075) == 0.0


def test_trailing_stop_price():
    assert ind.trailing_stop_price(100, 2, 2.5) == pytest.approx(95.0)


def test_portfolio_volatility_uses_the_covariance_matrix():
    cov_symbols = ["A", "B"]
    cov = [[0.0004, 0.0], [0.0, 0.0004]]
    vol = ind.portfolio_volatility({"A": 0.5, "B": 0.5}, cov_symbols, cov)
    # sqrt((0.25+0.25)*0.0004*252)
    assert vol == pytest.approx(math.sqrt(0.5 * 0.0004 * 252), rel=1e-9)


def test_covariance_matrix_requires_enough_history():
    symbols, cov = ind.covariance_matrix({"A": [0.01] * 5}, 20)
    assert symbols == []
    assert cov == []


def test_correlation_bounds_and_average_pairwise():
    a = [0.01, -0.02, 0.03, 0.0, 0.01, -0.01, 0.02, -0.03, 0.01, 0.0, 0.02]
    b = [x * -1 for x in a]
    assert ind.correlation(a, b) == pytest.approx(-1.0, abs=1e-6)
    avg = ind.average_pairwise_correlation({"A": a, "B": b, "C": a}, 11)
    assert -1.0 <= avg <= 1.0


def test_uptrend_has_positive_momentum_and_price_above_sma():
    bars = trending_bars(date(2026, 1, 5), 120, daily_drift=0.002)
    closes = [b.close for b in bars]
    assert ind.total_return(closes, 20) > 0
    assert closes[-1] > ind.sma(closes, 50)


def test_flat_series_has_no_trend():
    bars = flat_bars(date(2026, 1, 5), 80)
    closes = [b.close for b in bars]
    assert ind.total_return(closes, 20) == pytest.approx(0.0)
    assert closes[-1] == pytest.approx(ind.sma(closes, 50))
