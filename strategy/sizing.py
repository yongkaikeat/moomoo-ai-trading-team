"""Position sizing: inverse-volatility weights scaled to a volatility target.

Order of operations, all of it deterministic:

1. inverse-volatility weights across the score-selected tickers
2. scale so 60-day-covariance portfolio volatility equals the target
3. clip each name at min(internal single-asset cap, stop-budget cap)
4. apply the risk-off defensive gross cap, then any external gross cap
   (correlation guard)
5. add padding positions at their fixed weight
6. whatever is left stays in cash — we never re-lever to hit the target after
   clipping, because that would silently undo a risk limit
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Mapping, Sequence

from broker.types import Bar
from settings import Config

from . import indicators as ind
from .signals import Selection

BarsBySymbol = Mapping[str, Sequence[Bar]]


@dataclass(frozen=True)
class TargetPortfolio:
    as_of: date
    weights: dict[str, float]
    gross: float
    estimated_vol: float
    cash_weight: float
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def tickers(self) -> tuple[str, ...]:
        return tuple(sorted(self.weights))

    def as_dict(self) -> dict:
        return {
            "as_of": self.as_of.isoformat(),
            "weights": {s: round(w, 6) for s, w in sorted(self.weights.items())},
            "gross": round(self.gross, 6),
            "estimated_vol": round(self.estimated_vol, 6),
            "cash_weight": round(self.cash_weight, 6),
            "notes": list(self.notes),
        }


def _returns(bars: Sequence[Bar], window: int) -> list[float]:
    closes = [b.close for b in bars]
    return ind.daily_returns(closes, window)


def inverse_vol_weights(
    tickers: Sequence[str],
    vols: Mapping[str, float],
) -> dict[str, float]:
    raw = {t: 1.0 / vols[t] for t in tickers if vols.get(t) and vols[t] > 0}
    total = sum(raw.values())
    if total <= 0:
        return {}
    return {t: w / total for t, w in raw.items()}


def build_targets(
    selection: Selection,
    bars_by_symbol: BarsBySymbol,
    cfg: Config,
    gross_cap: float | None = None,
) -> TargetPortfolio:
    internal = cfg.internal
    notes: list[str] = []
    cov_window = int(cfg.get("strategy.covariance_window"))
    target_vol = float(cfg.get("strategy.target_annual_volatility"))
    max_name = float(internal["max_single_asset_pct_nav"])
    stop_cfg = cfg.get("strategy.exit")
    stop_multiple = float(stop_cfg["trailing_stop_atr_multiple"])
    stop_budget = float(stop_cfg["max_stop_loss_pct_nav"])
    atr_window = int(stop_cfg["atr_window"])
    pads = list(selection.padded)
    pad_weight = float(cfg.get("strategy.padding.weight_pct_nav", 0.05))

    if not selection.selected and not pads:
        return TargetPortfolio(
            as_of=selection.as_of,
            weights={},
            gross=0.0,
            estimated_vol=0.0,
            cash_weight=1.0,
            notes=tuple(notes + ["empty selection: all cash"]),
        )

    # Restrict to names with enough history for both the vol estimate and the covariance.
    usable: list[str] = []
    vols: dict[str, float] = {}
    atr_pcts: dict[str, float] = {}
    for symbol in selection.selected:
        bars = bars_by_symbol.get(symbol) or []
        vols_s = ind.realised_volatility([b.close for b in bars], int(cfg.get("strategy.volatility_window")))
        atr_p = ind.atr_pct(bars, atr_window)
        if vols_s is None or atr_p is None or len(_returns(bars, cov_window)) < cov_window:
            notes.append(f"{symbol}: insufficient history for sizing, excluded")
            continue
        usable.append(symbol)
        vols[symbol] = vols_s
        atr_pcts[symbol] = atr_p

    weights: dict[str, float] = {}
    if usable:
        raw = inverse_vol_weights(usable, vols)
        rets = {s: _returns(bars_by_symbol[s], cov_window) for s in usable}
        cov_symbols, cov = ind.covariance_matrix(rets, cov_window)
        sigma = ind.portfolio_volatility(raw, cov_symbols, cov)

        if sigma <= 0:
            notes.append("portfolio volatility estimate is zero; no core allocation")
        else:
            scale = target_vol / sigma
            scaled = {s: w * scale for s, w in raw.items()}

            capped: dict[str, float] = {}
            for symbol, weight in scaled.items():
                stop_cap = ind.weight_for_stop_budget(atr_pcts[symbol], stop_multiple, stop_budget)
                limit = min(max_name, stop_cap)
                if weight > limit + 1e-12:
                    notes.append(
                        f"{symbol}: capped at {limit:.2%} (vol-target {weight:.2%}, "
                        f"stop-budget {stop_cap:.2%})"
                    )
                capped[symbol] = min(weight, limit)

            total = sum(capped.values())
            if selection.defensive_mode:
                cap = float(cfg.get("strategy.regime.risk_off_defensive_gross_cap"))
                if total > cap:
                    capped = {s: w * cap / total for s, w in capped.items()}
                    total = cap
                    notes.append(f"risk-off: defensive gross capped at {cap:.0%}")

            if total > 1.0:
                capped = {s: w / total for s, w in capped.items()}
                notes.append("gross capped at 100% NAV")

            weights = capped

    # Padding positions keep a fixed weight and are added after the core.
    for symbol in pads:
        room = 1.0 - sum(weights.values())
        weight = min(pad_weight, max(0.0, room))
        if weight <= 0:
            notes.append(f"{symbol}: no room for padding weight, skipped")
            continue
        weights[symbol] = weights.get(symbol, 0.0) + weight
        notes.append(f"padding {symbol} at {weight:.2%} NAV")

    gross = sum(weights.values())

    if gross_cap is not None and gross > gross_cap > 0:
        factor = gross_cap / gross
        weights = {s: w * factor for s, w in weights.items()}
        gross = gross_cap
        notes.append(f"gross capped at {gross_cap:.0%} by the correlation guard")

    if gross > 1.0 + 1e-12:
        raise ValueError(f"gross exposure {gross:.4f} exceeds 100% NAV")

    # Re-estimate portfolio volatility for the final weights.
    if weights:
        rets = {s: _returns(bars_by_symbol[s], cov_window) for s in weights if bars_by_symbol.get(s)}
        cov_symbols, cov = ind.covariance_matrix(rets, cov_window)
        estimated = ind.portfolio_volatility(weights, cov_symbols, cov)
    else:
        estimated = 0.0

    return TargetPortfolio(
        as_of=selection.as_of,
        weights=weights,
        gross=gross,
        estimated_vol=estimated,
        cash_weight=max(0.0, 1.0 - gross),
        notes=tuple(notes),
    )


def drift(current_weights: Mapping[str, float], target_weights: Mapping[str, float]) -> float:
    """Largest absolute single-name weight difference, as a fraction of NAV."""
    symbols = set(current_weights) | set(target_weights)
    if not symbols:
        return 0.0
    return max(abs(current_weights.get(s, 0.0) - target_weights.get(s, 0.0)) for s in symbols)


def membership_changed(current: Sequence[str], target: Sequence[str]) -> bool:
    return set(current) != set(target)


def shares_for_weight(weight: float, nav: float, price: float, whole_shares: bool = True) -> int:
    notional = weight * nav
    if price <= 0 or notional <= 0:
        return 0
    qty = notional / price
    return int(math.floor(qty)) if whole_shares else int(round(qty))
