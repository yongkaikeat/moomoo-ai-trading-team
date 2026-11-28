"""Hedge sleeve: a long SH position held only in risk-off.

SH is a 1x daily inverse S&P 500 ETF bought as an ordinary long. It is never
ranked by the momentum score, never held alongside an equity ETF, and the sleeve
disables itself permanently for the window once its cumulative loss reaches 1% of
starting NAV. See docs/STRATEGY.md for the daily-reset decay caveat.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from broker.types import Bar
from settings import Config

from . import indicators as ind
from .eligibility import check
from .signals import Regime


@dataclass(frozen=True)
class HedgeDecision:
    active: bool
    weight: float
    symbol: str
    disabled: bool
    disabled_reason: str
    atr_pct: float | None
    stop_budget_weight: float
    notes: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "active": self.active,
            "weight": round(self.weight, 6),
            "symbol": self.symbol,
            "disabled": self.disabled,
            "disabled_reason": self.disabled_reason,
            "atr_pct": None if self.atr_pct is None else round(self.atr_pct, 6),
            "stop_budget_weight": round(self.stop_budget_weight, 6),
            "notes": list(self.notes),
        }


def decide(
    regime: Regime,
    sh_bars: Sequence[Bar],
    cfg: Config,
    cumulative_pnl: float,
    starting_nav: float,
    disabled: bool = False,
    disabled_reason: str = "",
) -> HedgeDecision:
    symbol = cfg.get("hedge_sleeve.instrument", "SH")
    notes: list[str] = []

    if not cfg.get("hedge_sleeve.enabled"):
        return HedgeDecision(False, 0.0, symbol, True, "hedge_sleeve.enabled is false", None, 0.0, ())

    if disabled:
        return HedgeDecision(False, 0.0, symbol, True, disabled_reason or "sleeve disabled", None, 0.0, ())

    loss_limit = -abs(float(cfg.get("hedge_sleeve.cumulative_loss_disable_pct_starting_nav")))
    if starting_nav > 0 and cumulative_pnl / starting_nav <= loss_limit:
        reason = (
            f"cumulative sleeve loss {cumulative_pnl / starting_nav:.2%} of starting NAV reached "
            f"the {abs(loss_limit):.2%} disable threshold"
        )
        return HedgeDecision(False, 0.0, symbol, True, reason, None, 0.0, (reason,))

    if regime.risk_on:
        return HedgeDecision(False, 0.0, symbol, False, "", None, 0.0, ("risk-on: hedge sleeve inactive",))

    if not sh_bars:
        reason = f"{symbol}: no bars, hedge sleeve disabled"
        return HedgeDecision(False, 0.0, symbol, True, reason, None, 0.0, (reason,))

    price = sh_bars[-1].close
    elig = check(symbol, price, cfg)
    if not elig.eligible:
        reason = f"{symbol} failed eligibility ({elig.code}: {elig.detail}); sleeve disabled, no substitute used"
        return HedgeDecision(False, 0.0, symbol, True, reason, None, 0.0, (reason,))

    atr_window = int(cfg.get("strategy.exit.atr_window", 14))
    multiple = float(cfg.get("hedge_sleeve.atr_multiple"))
    budget = float(cfg.get("hedge_sleeve.max_stop_loss_pct_nav"))
    atr_p = ind.atr_pct(sh_bars, atr_window)
    if atr_p is None or atr_p <= 0:
        reason = f"{symbol}: ATR unavailable, sleeve disabled"
        return HedgeDecision(False, 0.0, symbol, True, reason, None, 0.0, (reason,))

    budget_weight = ind.weight_for_stop_budget(atr_p, multiple, budget)
    max_weight = float(cfg.get("hedge_sleeve.max_weight_pct_nav"))
    weight = min(max_weight, budget_weight)
    notes.append(
        f"risk-off: {symbol} sized to {weight:.2%} NAV "
        f"(cap {max_weight:.0%}, stop-budget {budget_weight:.2%} at {multiple}x ATR {atr_p:.2%})"
    )
    if weight <= 0:
        notes.append(f"{symbol}: stop budget produces no sizeable position")

    return HedgeDecision(True, weight, symbol, False, "", atr_p, budget_weight, tuple(notes))


def exit_triggered(regime: Regime, stop_hit: bool) -> str:
    """Return the exit reason for a held SH position, or '' to keep holding."""
    if regime.risk_on:
        return "SPY closed back above its 100-day SMA"
    if stop_hit:
        return "trailing stop hit"
    return ""


def gross_cap_risk_off(cfg: Config) -> float:
    """Defensive cap plus the hedge sleeve, i.e. the risk-off gross ceiling."""
    defensive = float(cfg.get("strategy.regime.risk_off_defensive_gross_cap"))
    hedge = float(cfg.get("hedge_sleeve.max_weight_pct_nav"))
    return min(1.0, defensive + hedge)
