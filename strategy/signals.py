"""Regime detection, cross-sectional momentum scoring and selection.

Deterministic: given the same bars and config, this module returns the same
selection. No LLM, no randomness, no wall-clock time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Mapping, Sequence

from broker.types import Bar
from settings import Config

from . import indicators as ind
from .eligibility import EligibilityResult, check

BarsBySymbol = Mapping[str, Sequence[Bar]]


@dataclass(frozen=True)
class Regime:
    as_of: date
    instrument: str
    close: float
    sma: float
    risk_on: bool
    detail: str

    @property
    def label(self) -> str:
        return "risk-on" if self.risk_on else "risk-off"


@dataclass(frozen=True)
class Candidate:
    symbol: str
    score: float | None
    vol20: float | None
    ret20: float | None
    ret60: float | None
    price: float | None
    sma50: float | None
    trend_ok: bool
    eligible: bool
    reject_reason: str = ""

    def as_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "score": None if self.score is None else round(self.score, 6),
            "vol20": None if self.vol20 is None else round(self.vol20, 6),
            "ret20": None if self.ret20 is None else round(self.ret20, 6),
            "ret60": None if self.ret60 is None else round(self.ret60, 6),
            "price": self.price,
            "sma50": None if self.sma50 is None else round(self.sma50, 4),
            "trend_ok": self.trend_ok,
            "eligible": self.eligible,
            "reject_reason": self.reject_reason,
        }


@dataclass(frozen=True)
class Selection:
    as_of: date
    regime: Regime
    candidates: tuple[Candidate, ...]
    selected: tuple[str, ...]
    padded: tuple[str, ...]
    defensive_mode: bool
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def tickers(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self.selected + self.padded))

    def as_dict(self) -> dict:
        return {
            "as_of": self.as_of.isoformat(),
            "regime": {
                "label": self.regime.label,
                "risk_on": self.regime.risk_on,
                "instrument": self.regime.instrument,
                "close": self.regime.close,
                "sma": round(self.regime.sma, 4),
                "detail": self.regime.detail,
            },
            "candidates": [c.as_dict() for c in self.candidates],
            "selected": list(self.selected),
            "padded": list(self.padded),
            "tickers": list(self.tickers),
            "defensive_mode": self.defensive_mode,
            "notes": list(self.notes),
        }


def last_day(bars_by_symbol: BarsBySymbol) -> date:
    days = [bars[-1].day for bars in bars_by_symbol.values() if bars]
    if not days:
        raise ValueError("no bars supplied")
    return max(days)


def compute_regime(bars_by_symbol: BarsBySymbol, cfg: Config) -> Regime:
    symbol = cfg.get("strategy.regime.instrument", cfg.universe["benchmark"])
    window = int(cfg.get("strategy.regime.sma_window"))
    bars = bars_by_symbol.get(symbol)
    if not bars:
        raise ValueError(f"regime instrument {symbol} has no bars")
    closes = [b.close for b in bars]
    sma = ind.sma(closes, window)
    if sma is None:
        raise ValueError(f"{symbol}: need at least {window} bars for the regime filter")
    close = closes[-1]
    risk_on = close > sma
    return Regime(
        as_of=bars[-1].day,
        instrument=symbol,
        close=close,
        sma=sma,
        risk_on=risk_on,
        detail=f"{symbol} close {close:.2f} {'above' if risk_on else 'at or below'} "
        f"{window}d SMA {sma:.2f}",
    )


def score_candidate(symbol: str, bars: Sequence[Bar], cfg: Config) -> Candidate:
    vol_window = int(cfg.get("strategy.volatility_window"))
    trend_window = int(cfg.get("strategy.trend_filter_sma"))
    windows = [int(w) for w in cfg.get("strategy.momentum_windows")]
    closes = [b.close for b in bars]
    price = closes[-1] if closes else None
    sma50 = ind.sma(closes, trend_window)
    vol = ind.realised_volatility(closes, vol_window)
    rets = {w: ind.total_return(closes, w) for w in windows}

    # Score = mean of (r_w / vol20). Written literally as two ratios, then averaged.
    score: float | None = None
    if vol is not None and vol > 0 and all(r is not None for r in rets.values()):
        score = sum(rets[w] / vol for w in windows) / len(windows)

    trend_ok = bool(sma50 is not None and price is not None and price > sma50)

    reason = ""
    if score is None:
        reason = "insufficient history for score"
    elif not trend_ok:
        reason = f"price {price:.2f} below {trend_window}d SMA {sma50:.2f}" if sma50 else "no trend filter"

    return Candidate(
        symbol=symbol,
        score=score,
        vol20=vol,
        ret20=rets.get(20),
        ret60=rets.get(60),
        price=price,
        sma50=sma50,
        trend_ok=trend_ok,
        eligible=False,  # filled in by select() once eligibility is checked
        reject_reason=reason,
    )


def select(bars_by_symbol: BarsBySymbol, cfg: Config, as_of: date | None = None) -> Selection:
    universe = cfg.universe
    regime = compute_regime(bars_by_symbol, cfg)
    defensive = list(universe["defensive_eligible"])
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
        cand = score_candidate(symbol, bars, cfg)
        elig = check(symbol, cand.price, cfg)
        in_scope = regime.risk_on or symbol in defensive
        eligible = elig.eligible and cand.trend_ok and cand.score is not None and in_scope
        reason = cand.reject_reason
        if elig.eligible is False:
            reason = f"{elig.code}: {elig.detail}"
        elif not in_scope:
            reason = "not defensive-eligible in risk-off"
        elif cand.trend_ok and cand.score is None:
            reason = "insufficient history for score"
        candidates.append(
            Candidate(
                symbol=symbol,
                score=cand.score,
                vol20=cand.vol20,
                ret20=cand.ret20,
                ret60=cand.ret60,
                price=cand.price,
                sma50=cand.sma50,
                trend_ok=cand.trend_ok,
                eligible=eligible,
                reject_reason="" if eligible else reason,
            )
        )

    pool = [c for c in candidates if c.eligible]
    pool.sort(key=lambda c: (-(c.score or float("-inf")), c.symbol))
    selected = tuple(c.symbol for c in pool[:top_n])

    # Padding: SGOV then IEF at 5% NAV each, until the 3-ticker floor is met.
    padded: list[str] = []
    if regime.risk_on or selected:
        for sym in pad_sequence:
            if len(selected) + len(padded) >= min_tickers:
                break
            if sym in selected or sym in padded:
                continue
            pad_bars = bars_by_symbol.get(sym)
            elig = check(sym, pad_bars[-1].close if pad_bars else None, cfg)
            if elig.eligible:
                padded.append(sym)
            else:
                notes.append(f"padding skipped {sym}: {elig.code}")

    if selected and len(selected) + len(padded) < min_tickers:
        notes.append(
            f"only {len(selected) + len(padded)} eligible ticker(s); standing down to cash "
            f"rather than investing below the {min_tickers}-ticker floor"
        )
        selected = ()
        padded = []

    if not selected:
        notes.append("no eligible momentum candidates; all cash")

    return Selection(
        as_of=as_of or regime.as_of,
        regime=regime,
        candidates=tuple(candidates),
        selected=selected,
        padded=tuple(padded),
        defensive_mode=not regime.risk_on,
        notes=tuple(notes),
    )


# Keep the existing momentum implementation intact and dispatch only at the public boundary.
select_momentum = select


def select(bars_by_symbol: BarsBySymbol, cfg: Config, as_of: date | None = None) -> Selection:
    """Select candidates using the configured strategy family."""
    strategy_name = str(cfg.get("strategy.name", "momentum")).strip().lower()
    if strategy_name == "momentum":
        return select_momentum(bars_by_symbol, cfg, as_of=as_of)
    if strategy_name == "reversal":
        from . import reversal

        return reversal.select(bars_by_symbol, cfg, as_of=as_of)
    raise ValueError(f"unknown strategy.name: {strategy_name}")
