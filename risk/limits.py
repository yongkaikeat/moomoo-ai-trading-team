"""Declarative limit registry.

Every limit the system enforces is listed here with its source, the config key it
reads, and whether the check runs per order or per plan. Tests iterate this
registry, so a new limit cannot be added without a test covering it.
"""

from __future__ import annotations

from dataclasses import dataclass

from settings import Config

H = "handbook"
I = "internal"


@dataclass(frozen=True)
class LimitSpec:
    id: str
    name: str
    source: str
    config_path: str
    scope: str = "order"  # order | plan | monitor

    def value(self, cfg: Config) -> float:
        return float(cfg.get(self.config_path))


LIMITS: tuple[LimitSpec, ...] = (
    LimitSpec("A1", "account is paper", H, "account.environment"),
    LimitSpec("A2", "account is the competition paper account", H, "account.competition_account_label"),
    LimitSpec("C1", "share price floor", H, "competition_rules.min_share_price_usd"),
    LimitSpec("C2", "market cap / AUM floor", H, "competition_rules.min_market_cap_usd"),
    LimitSpec("E1", "single asset cap (handbook)", H, "competition_rules.max_single_asset_pct_nav"),
    LimitSpec("E2", "single asset cap (internal)", I, "internal.max_single_asset_pct_nav"),
    LimitSpec("E3", "hedge sleeve cap", I, "hedge_sleeve.max_weight_pct_nav"),
    LimitSpec("E4", "open position ceiling (handbook)", H, "competition_rules.max_open_positions"),
    LimitSpec("E5", "open position ceiling (internal)", I, "internal.max_positions"),
    LimitSpec("E6", "gross exposure cap", I, "risk.position.max_gross_exposure"),
    LimitSpec("E7", "correlation guard gross cap", I, "risk.correlation_guard.gross_cap_when_breached"),
    LimitSpec("K1", "cash never negative", H, "internal.cash_must_stay_non_negative"),
    LimitSpec("N1", "executed orders per day (handbook)", H, "competition_rules.max_executed_orders_per_day"),
    LimitSpec("N2", "executed orders per day (internal)", I, "internal.min_executed_orders_per_day_cap"),
    LimitSpec("P1", "hedge never held with equity", I, "hedge_sleeve.never_hold_with_equity_etf", "plan"),
    LimitSpec("P2", "distinct ticker floor when invested", H, "internal.min_distinct_tickers_when_invested", "plan"),
    LimitSpec("M1", "daily loss blocks entries", I, "risk.daily_loss.block_new_entries_pct_nav", "monitor"),
    LimitSpec("M2", "daily loss flattens", I, "risk.daily_loss.flatten_all_pct_nav", "monitor"),
    LimitSpec("M3", "drawdown halves gross", I, "risk.drawdown_ladder.halve_gross_pct", "monitor"),
    LimitSpec("M4", "drawdown flattens and halts", I, "risk.drawdown_ladder.flatten_and_halt_pct", "monitor"),
    LimitSpec("M5", "consecutive stop-outs", I, "risk.consecutive_stop_outs.count", "monitor"),
    LimitSpec("M6", "average pairwise correlation", I, "risk.correlation_guard.max_avg_pairwise_correlation", "monitor"),
    LimitSpec("M7", "window underperformance vs benchmark", I, "risk.underperformance_halt.window_loss_pct_nav", "monitor"),
    LimitSpec("M8", "hedge sleeve cumulative loss disable", I, "hedge_sleeve.cumulative_loss_disable_pct_starting_nav", "monitor"),
)


def by_scope(scope: str) -> tuple[LimitSpec, ...]:
    return tuple(spec for spec in LIMITS if spec.scope == scope)


def find(limit_id: str) -> LimitSpec:
    for spec in LIMITS:
        if spec.id == limit_id:
            return spec
    raise KeyError(limit_id)
