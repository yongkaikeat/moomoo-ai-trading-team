"""Performance metrics for the backtest. Stdlib with plain floats."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Sequence

TRADING_DAYS = 252


@dataclass(frozen=True)
class Metrics:
    start: date
    end: date
    sessions: int
    total_return: float
    cagr: float
    volatility: float
    sharpe: float
    sortino: float
    max_drawdown: float
    calmar: float
    turnover: float
    best_day: float
    worst_day: float
    hit_rate: float

    def as_dict(self) -> dict:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "sessions": self.sessions,
            "total_return": round(self.total_return, 6),
            "cagr": round(self.cagr, 6),
            "volatility": round(self.volatility, 6),
            "sharpe": round(self.sharpe, 4),
            "sortino": round(self.sortino, 4),
            "max_drawdown": round(self.max_drawdown, 6),
            "calmar": round(self.calmar, 4),
            "turnover": round(self.turnover, 4),
            "best_day": round(self.best_day, 6),
            "worst_day": round(self.worst_day, 6),
            "hit_rate": round(self.hit_rate, 4),
        }

    def row(self) -> str:
        return (
            f"| {self.total_return:.1%} | {self.cagr:.1%} | {self.volatility:.1%} | "
            f"{self.sharpe:.2f} | {self.sortino:.2f} | {self.max_drawdown:.1%} | "
            f"{self.calmar:.2f} | {self.turnover:.2f}x |"
        )


def drawdown_series(equity: Sequence[float]) -> list[float]:
    out: list[float] = []
    peak = equity[0] if equity else 0.0
    for value in equity:
        peak = max(peak, value)
        out.append(value / peak - 1.0 if peak > 0 else 0.0)
    return out


def max_drawdown(equity: Sequence[float]) -> float:
    return min(drawdown_series(equity)) if equity else 0.0


def compute(
    days: Sequence[date],
    equity: Sequence[float],
    traded_notional: float,
    cost_bps: float = 0.0,
) -> Metrics:
    if len(equity) < 2:
        raise ValueError("need at least two equity points")
    rets = [equity[i] / equity[i - 1] - 1.0 for i in range(1, len(equity)) if equity[i - 1] > 0]
    n = len(rets)
    mean_ret = sum(rets) / n if n else 0.0
    vol = math.sqrt(sum((r - mean_ret) ** 2 for r in rets) / (n - 1)) * math.sqrt(TRADING_DAYS) if n > 1 else 0.0
    sharpe = (mean_ret * TRADING_DAYS) / vol if vol > 0 else 0.0

    downside = [min(0.0, r) for r in rets]
    dd_dev = math.sqrt(sum(d * d for d in downside) / (n - 1)) * math.sqrt(TRADING_DAYS) if n > 1 else 0.0
    sortino = (mean_ret * TRADING_DAYS) / dd_dev if dd_dev > 0 else 0.0

    years = len(rets) / TRADING_DAYS
    total = equity[-1] / equity[0] - 1.0
    cagr = (equity[-1] / equity[0]) ** (1 / years) - 1.0 if years > 0 and equity[0] > 0 else 0.0
    mdd = max_drawdown(equity)
    calmar = cagr / abs(mdd) if mdd < 0 else 0.0
    avg_nav = sum(equity) / len(equity)
    turnover = (traded_notional / avg_nav / years) if avg_nav > 0 and years > 0 else 0.0
    wins = sum(1 for r in rets if r > 0)

    return Metrics(
        start=days[0],
        end=days[-1],
        sessions=len(days),
        total_return=total,
        cagr=cagr,
        volatility=vol,
        sharpe=sharpe,
        sortino=sortino,
        max_drawdown=mdd,
        calmar=calmar,
        turnover=turnover,
        best_day=max(rets) if rets else 0.0,
        worst_day=min(rets) if rets else 0.0,
        hit_rate=wins / n if n else 0.0,
    )
