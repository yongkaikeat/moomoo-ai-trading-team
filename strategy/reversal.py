"""Five-session cross-sectional reversal scoring and selection.

The signal buys recent losers while preserving the momentum strategy's universe,
eligibility, trend, regime, padding, and output contracts.
"""

from __future__ import annotations

from datetime import date
from typing import Sequence

from broker.types import Bar
from settings import Config

from . import indicators as ind
from .eligibility import check
from .signals import BarsBySymbol, Candidate, Selection, compute_regime

REVERSAL_WINDOW = 5


def score_candidate(symbol: str, bars: Sequence[Bar], cfg: Config) -> Candidate:
    """Score one candidate as the negative five-session return."""
    vol_window = int(cfg.get("strategy.volatility_window"))
    trend_window = int(cfg.get("strategy.trend_filter_sma"))
    closes = [bar.close for bar in bars]
    price = closes[-1] if closes else None
    sma50 = ind.sma(closes, trend_window)
    vol = ind.realised_volatility(closes, vol_window)
    ret5 = ind.total_return(closes, REVERSAL_WINDOW)
    score = -ret5 if ret5 is not None else None
    trend_ok = bool(sma50 is not None and price is not None and price > sma50)

    reason = ""
    if score is None:
        reason = "insufficient history for 5-session reversal score"
    elif not trend_ok:
        reason = (
            f"price {price:.2f} below {trend_window}d SMA {sma50:.2f}"
            if sma50
            else "no trend filter"
        )

    return Candidate(
        symbol=symbol,
        score=score,
        vol20=vol,
        ret20=None,
        ret60=None,
        price=price,
        sma50=sma50,
        trend_ok=trend_ok,
        eligible=False,
        reject_reason=reason,
    )


def select(bars_by_symbol: BarsBySymbol, cfg: Config, as_of: date | None = None) -> Selection:
    """Select the top negative five-session returns behind the shared filters."""
    universe = cfg.universe
    regime = compute_regime(bars_by_symbol, cfg)
    defensive = set(universe["defensive_eligible"])
    ranking = list(universe["ranking"])
    top_n = int(cfg.get("strategy.top_n", 4))
    min_tickers = int(cfg.get("strategy.padding.min_tickers", 3))
    pad_sequence = list(cfg.get("strategy.padding.sequence", []))

    candidates: list[Candidate] = []
    notes: list[str] = []

    for symbol in ranking:
        bars = bars_by_symbol.get(symbol)
        if not bars:
            notes.append(f"{symbol}: no data, excluded")
            continue
        candidate = score_candidate(symbol, bars, cfg)
        eligibility = check(symbol, candidate.price, cfg)
        in_scope = regime.risk_on or symbol in defensive
        eligible = (
            eligibility.eligible
            and candidate.trend_ok
            and candidate.score is not None
            and in_scope
        )
        reason = candidate.reject_reason
        if not eligibility.eligible:
            reason = f"{eligibility.code}: {eligibility.detail}"
        elif not in_scope:
            reason = "not defensive-eligible in risk-off"
        elif candidate.trend_ok and candidate.score is None:
            reason = "insufficient history for 5-session reversal score"
        candidates.append(
            Candidate(
                symbol=symbol,
                score=candidate.score,
                vol20=candidate.vol20,
                ret20=None,
                ret60=None,
                price=candidate.price,
                sma50=candidate.sma50,
                trend_ok=candidate.trend_ok,
                eligible=eligible,
                reject_reason="" if eligible else reason,
            )
        )

    pool = [candidate for candidate in candidates if candidate.eligible]
    pool.sort(
        key=lambda candidate: (
            -(candidate.score if candidate.score is not None else float("-inf")),
            candidate.symbol,
        )
    )
    selected = tuple(candidate.symbol for candidate in pool[:top_n])

    padded: list[str] = []
    if regime.risk_on or selected:
        for symbol in pad_sequence:
            if len(selected) + len(padded) >= min_tickers:
                break
            if symbol in selected or symbol in padded:
                continue
            pad_bars = bars_by_symbol.get(symbol)
            eligibility = check(symbol, pad_bars[-1].close if pad_bars else None, cfg)
            if eligibility.eligible:
                padded.append(symbol)
            else:
                notes.append(f"padding skipped {symbol}: {eligibility.code}")

    if selected and len(selected) + len(padded) < min_tickers:
        notes.append(
            f"only {len(selected) + len(padded)} eligible ticker(s); standing down to cash "
            f"rather than investing below the {min_tickers}-ticker floor"
        )
        selected = ()
        padded = []

    if not selected:
        notes.append("no eligible reversal candidates; all cash")

    return Selection(
        as_of=as_of or regime.as_of,
        regime=regime,
        candidates=tuple(candidates),
        selected=selected,
        padded=tuple(padded),
        defensive_mode=not regime.risk_on,
        notes=tuple(notes),
    )
