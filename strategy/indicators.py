"""Price indicators. Pure functions, stdlib only, no global state.

Every function takes an explicit window and returns None when there is not enough
history, so a caller can never silently compute on a short series.
"""

from __future__ import annotations

import math
from typing import Mapping, Sequence

from broker.types import Bar

TRADING_DAYS = 252


def mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


def stdev(values: Sequence[float]) -> float:
    """Sample standard deviation (n-1). Requires at least two points."""
    n = len(values)
    if n < 2:
        raise ValueError("stdev needs at least two observations")
    mu = mean(values)
    return math.sqrt(sum((v - mu) ** 2 for v in values) / (n - 1))


def sma(values: Sequence[float], window: int) -> float | None:
    if window <= 0:
        raise ValueError("window must be positive")
    if len(values) < window:
        return None
    return mean(values[-window:])


def sma_series(values: Sequence[float], window: int) -> list[float | None]:
    out: list[float | None] = []
    for i in range(len(values)):
        out.append(mean(values[i + 1 - window:i + 1]) if i + 1 >= window else None)
    return out


def total_return(closes: Sequence[float], window: int) -> float | None:
    """Simple return over `window` sessions: P_t / P_{t-window} - 1."""
    if window <= 0:
        raise ValueError("window must be positive")
    if len(closes) < window + 1:
        return None
    prior = closes[-1 - window]
    if prior <= 0:
        return None
    return closes[-1] / prior - 1.0


def daily_returns(closes: Sequence[float], window: int | None = None) -> list[float]:
    """Simple close-to-close returns, most recent last."""
    if len(closes) < 2:
        return []
    rets = [closes[i] / closes[i - 1] - 1.0 for i in range(1, len(closes)) if closes[i - 1] > 0]
    if window is not None:
        return rets[-window:]
    return rets


def realised_volatility(
    closes: Sequence[float],
    window: int,
    bars_per_year: int = TRADING_DAYS,
) -> float | None:
    """Annualised realised volatility of daily returns over `window` sessions."""
    if len(closes) < window + 1:
        return None
    rets = daily_returns(closes[-(window + 1):])
    if len(rets) < 2:
        return None
    return stdev(rets) * math.sqrt(bars_per_year)


def true_ranges(bars: Sequence[Bar]) -> list[float]:
    out: list[float] = []
    for i in range(1, len(bars)):
        prev_close = bars[i - 1].close
        bar = bars[i]
        out.append(max(bar.high - bar.low, abs(bar.high - prev_close), abs(bar.low - prev_close)))
    return out


def atr(bars: Sequence[Bar], window: int = 14) -> float | None:
    """Wilder's Average True Range. Needs window+1 bars."""
    trs = true_ranges(bars)
    if len(trs) < window:
        return None
    value = mean(trs[:window])
    for tr in trs[window:]:
        value = (value * (window - 1) + tr) / window
    return value


def atr_pct(bars: Sequence[Bar], window: int = 14) -> float | None:
    value = atr(bars, window)
    if value is None or bars[-1].close <= 0:
        return None
    return value / bars[-1].close


def covariance_matrix(
    returns_by_symbol: Mapping[str, Sequence[float]],
    window: int,
) -> tuple[list[str], list[list[float]]]:
    """Daily-return covariance over the trailing `window` observations.

    Symbols with insufficient history are dropped from the matrix, and the caller
    is expected to notice the missing key.
    """
    symbols = sorted(s for s, r in returns_by_symbol.items() if len(r) >= window)
    trimmed = {s: list(returns_by_symbol[s])[-window:] for s in symbols}
    k = len(symbols)
    matrix = [[0.0] * k for _ in range(k)]
    if k == 0:
        return symbols, matrix
    means = {s: mean(trimmed[s]) for s in symbols}
    denom = window - 1 if window > 1 else 1
    for i, si in enumerate(symbols):
        ri = trimmed[si]
        for j in range(i, k):
            sj = symbols[j]
            rj = trimmed[sj]
            cov = sum((ri[t] - means[si]) * (rj[t] - means[sj]) for t in range(window)) / denom
            matrix[i][j] = cov
            matrix[j][i] = cov
    return symbols, matrix


def correlation(a: Sequence[float], b: Sequence[float]) -> float | None:
    n = min(len(a), len(b))
    if n < 3:
        return None
    x = list(a)[-n:]
    y = list(b)[-n:]
    sx, sy = stdev(x), stdev(y)
    if sx == 0 or sy == 0:
        return None
    mx, my = mean(x), mean(y)
    cov = sum((x[i] - mx) * (y[i] - my) for i in range(n)) / (n - 1)
    value = cov / (sx * sy)
    return max(-1.0, min(1.0, value))


def average_pairwise_correlation(
    returns_by_symbol: Mapping[str, Sequence[float]],
    window: int,
    min_observations: int = 10,
) -> float | None:
    """Mean of all distinct pairwise correlations over the trailing window."""
    symbols = sorted(returns_by_symbol)
    pairs: list[float] = []
    for i, a in enumerate(symbols):
        for b in symbols[i + 1:]:
            ra = list(returns_by_symbol[a])[-window:]
            rb = list(returns_by_symbol[b])[-window:]
            if len(ra) < min_observations or len(rb) < min_observations:
                continue
            rho = correlation(ra, rb)
            if rho is not None:
                pairs.append(rho)
    if not pairs:
        return None
    return mean(pairs)


def portfolio_volatility(
    weights: Mapping[str, float],
    cov_symbols: Sequence[str],
    cov: Sequence[Sequence[float]],
    bars_per_year: int = TRADING_DAYS,
) -> float:
    """Annualised portfolio volatility from a daily covariance matrix.

    Weights on symbols absent from the matrix are ignored (documented behaviour:
    a symbol with no covariance history cannot be sized, so it is not added).
    """
    index = {s: i for i, s in enumerate(cov_symbols)}
    var = 0.0
    for si, wi in weights.items():
        i = index.get(si)
        if i is None:
            continue
        for sj, wj in weights.items():
            j = index.get(sj)
            if j is None:
                continue
            var += wi * wj * cov[i][j]
    if var <= 0:
        return 0.0
    return math.sqrt(var * bars_per_year)


def trailing_stop_price(
    highest_close: float,
    atr_value: float,
    multiple: float,
) -> float:
    return highest_close - multiple * atr_value


def weight_for_stop_budget(
    atr_pct_value: float,
    atr_multiple: float,
    max_loss_pct_nav: float,
) -> float:
    """Largest position weight whose stop-out costs at most `max_loss_pct_nav`.

    stop loss (fraction of NAV) = weight * multiple * ATR%  <=  budget
    """
    if atr_pct_value <= 0 or atr_multiple <= 0:
        return 0.0
    return max_loss_pct_nav / (atr_multiple * atr_pct_value)
