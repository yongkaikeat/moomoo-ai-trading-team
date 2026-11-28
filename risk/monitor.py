"""Deterministic risk monitor: trailing stops, daily loss, drawdown ladder,
correlation guard and the kill switch.

Called every 30 minutes during the window. It returns actions, never orders, so
the execution layer stays the only thing that can talk to the broker.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from typing import Sequence

from broker.types import Account, Bar
from settings import Config
from strategy import indicators as ind
from strategy.market import MarketView
from strategy.state import Holding, StrategyState


@dataclass(frozen=True)
class Trigger:
    id: str
    name: str
    fired: bool
    detail: str
    action: str = ""
    source: str = "internal"

    def as_dict(self) -> dict:
        return {
            "trigger": self.id,
            "name": self.name,
            "fired": self.fired,
            "detail": self.detail,
            "action": self.action,
            "source": self.source,
        }


@dataclass(frozen=True)
class StopStatus:
    symbol: str
    stop_price: float | None
    highest_close: float | None
    atr: float | None
    triggered: bool
    reference_price: float | None
    reason: str = ""


@dataclass(frozen=True)
class StopExit:
    symbol: str
    stop_price: float
    reference_price: float
    reason: str


@dataclass
class MonitorResult:
    as_of: date
    triggers: list[Trigger] = field(default_factory=list)
    stops: list[StopStatus] = field(default_factory=list)
    stop_exits: list[StopExit] = field(default_factory=list)
    kill: bool = False
    halt: bool = False
    flatten: bool = False
    halve_gross: bool = False
    cancel_open_orders: bool = False
    pause_schedules: bool = False
    incident_required: bool = False
    entries_blocked: bool = False
    gross_cap: float | None = None
    disable_hedge: bool = False
    disable_hedge_reason: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def breached(self) -> bool:
        return any(t.fired for t in self.triggers) or bool(self.stop_exits)

    def fired(self) -> list[str]:
        return [t.id for t in self.triggers if t.fired]

    def as_dict(self) -> dict:
        return {
            "as_of": self.as_of.isoformat(),
            "kill": self.kill,
            "halt": self.halt,
            "flatten": self.flatten,
            "halve_gross": self.halve_gross,
            "entries_blocked": self.entries_blocked,
            "gross_cap": self.gross_cap,
            "disable_hedge": self.disable_hedge,
            "disable_hedge_reason": self.disable_hedge_reason,
            "triggers": [t.as_dict() for t in self.triggers],
            "stops": [
                {
                    "symbol": s.symbol,
                    "stop_price": s.stop_price,
                    "highest_close": s.highest_close,
                    "atr": s.atr,
                    "triggered": s.triggered,
                    "reference_price": s.reference_price,
                    "reason": s.reason,
                }
                for s in self.stops
            ],
            "stop_exits": [e.__dict__ for e in self.stop_exits],
            "notes": self.notes,
        }


# --------------------------------------------------------------------- stops
def compute_stop(
    holding: Holding,
    completed_bars: Sequence[Bar],
    cfg: Config,
) -> StopStatus:
    """Trailing stop from *completed* bars only (never the bar being traded)."""
    window = int(cfg.get("strategy.exit.atr_window"))
    multiple = float(cfg.get("strategy.exit.trailing_stop_atr_multiple"))
    atr_value = ind.atr(completed_bars, window)
    if atr_value is None:
        return StopStatus(holding.symbol, None, holding.highest_close, None, False, None, "ATR unavailable")
    highest = max([holding.highest_close] + [b.close for b in completed_bars[-1:]])
    stop = ind.trailing_stop_price(highest, atr_value, multiple)
    return StopStatus(holding.symbol, stop, highest, atr_value, False, None)


def stop_hit(stop_price: float | None, low: float | None, close: float | None) -> bool:
    if stop_price is None:
        return False
    if low is not None and low > 0 and low <= stop_price:
        return True
    return close is not None and close <= stop_price


def trailing_stops(
    state: StrategyState,
    market: MarketView,
    cfg: Config,
) -> list[StopStatus]:
    statuses: list[StopStatus] = []
    for symbol, holding in sorted(state.holdings.items()):
        bars = market.daily_bars(symbol)
        status = compute_stop(holding, bars, cfg)
        reference = market.price(symbol)
        triggered = stop_hit(status.stop_price, None, reference)
        statuses.append(
            StopStatus(
                symbol=symbol,
                stop_price=status.stop_price,
                highest_close=status.highest_close,
                atr=status.atr,
                triggered=triggered,
                reference_price=reference,
                reason="trailing stop touched" if triggered else "",
            )
        )
    return statuses


# ------------------------------------------------------------------- monitor
def evaluate(
    state: StrategyState,
    market: MarketView,
    account: Account,
    cfg: Config,
    ledger_qty: dict[str, int] | None = None,
    order_errors: int = 0,
    kill_file_present: bool = False,
    config_flag: bool = False,
    held_symbols_check: bool = True,
) -> MonitorResult:
    result = MonitorResult(as_of=market.session_date)
    nav = account.nav
    state.mark(nav)

    def trigger(cid: str, name: str, fired: bool, detail: str, action: str = "", source: str = "internal") -> None:
        result.triggers.append(Trigger(cid, name, fired, detail, action, source))
        if fired and action:
            if action == "kill":
                result.kill = True
            elif action == "flatten":
                result.flatten = True
            elif action == "halt":
                result.halt = True

    # --- kill switch conditions (handbook + internal) -----------------------
    trigger("K_kill_file", "KILL file present", kill_file_present, str(kill_file_present), "kill")
    trigger("K_config_flag", "kill switch config flag", config_flag, str(config_flag), "kill")
    trigger("K_not_paper", "account is not paper", not account.is_paper, account.environment, "kill", "handbook")
    competition_ok = account.is_competition_account(cfg.get("account.competition_account_label"))
    trigger(
        "K_not_competition", "account is not the competition paper account", not competition_ok,
        account.account_label, "kill", "handbook",
    )
    trigger("K_negative_cash", "cash is negative", account.cash < -1e-6, f"{account.cash:,.2f}", "kill")
    if ledger_qty is not None:
        broker_qty = {s: p.qty for s, p in account.positions.items() if p.qty}
        mismatch = {
            s: (broker_qty.get(s, 0), ledger_qty.get(s, 0))
            for s in set(broker_qty) | set(ledger_qty)
            if broker_qty.get(s, 0) != ledger_qty.get(s, 0)
        }
        trigger("K_ledger_mismatch", "broker positions differ from the ledger", bool(mismatch), str(mismatch), "kill")
    if held_symbols_check:
        symbols = sorted(set(state.holdings) | set(account.positions))
        stale = market.stale_symbols(symbols, float(cfg.get("account.max_quote_age_seconds")))
        trigger("K_stale_quote", "quote older than the limit", bool(stale), str(stale), "kill")
        freshness = market.bar_freshness(symbols)
        missing = [s for s, detail in freshness.items() if detail["status"] != "fresh"]
        trigger(
            "K_missing_bar", "missing daily bar", bool(missing),
            json.dumps({"bars": freshness, "missing": missing}, sort_keys=True), "kill",
        )
    max_errors = int(cfg.get("risk.kill_switch.max_order_errors_per_run"))
    trigger("K_order_errors", "order error burst", order_errors >= max_errors, f"{order_errors} errors", "kill")

    # --- drawdown ladder ----------------------------------------------------
    dd = state.drawdown(nav)
    halve_at = -abs(float(cfg.get("risk.drawdown_ladder.halve_gross_pct")))
    halt_at = -abs(float(cfg.get("risk.drawdown_ladder.flatten_and_halt_pct")))
    trigger("M3", "drawdown halves gross", dd <= halve_at, f"{dd:.2%} from peak", "halve")
    trigger("M4", "drawdown flattens and halts", dd <= halt_at, f"{dd:.2%} from peak", "kill")
    if dd <= halve_at:
        result.halve_gross = True
    if state.halted:
        result.halt = True
        result.flatten = result.flatten or bool(state.holdings)

    # --- daily loss ---------------------------------------------------------
    day_pnl = state.day_pnl_pct(nav)
    block_at = -abs(float(cfg.get("risk.daily_loss.block_new_entries_pct_nav")))
    flatten_at = -abs(float(cfg.get("risk.daily_loss.flatten_all_pct_nav")))
    trigger("M1", "daily loss blocks new entries", day_pnl <= block_at, f"{day_pnl:.2%} today", "block")
    trigger("M2", "daily loss flattens for the day", day_pnl <= flatten_at, f"{day_pnl:.2%} today", "flatten")
    if day_pnl <= block_at:
        result.entries_blocked = True
    if day_pnl <= flatten_at:
        result.flatten = True

    # --- consecutive stop-outs ---------------------------------------------
    limit = int(cfg.get("risk.consecutive_stop_outs.count"))
    trigger(
        "M5", f"{limit} consecutive stop-outs", state.consecutive_stop_outs >= limit,
        f"{state.consecutive_stop_outs} in a row", "block",
    )
    if state.consecutive_stop_outs >= limit:
        result.entries_blocked = True
    if state.entries_blocked(market.session_date):
        result.entries_blocked = True

    # --- correlation guard --------------------------------------------------
    core = [s for s in state.holdings if s != cfg.universe["hedge_instrument"]]
    if len(core) >= 2:
        window = int(cfg.get("risk.correlation_guard.window"))
        rets = {}
        for symbol in core:
            bars = market.daily_bars(symbol)
            rets[symbol] = ind.daily_returns([b.close for b in bars], window + 1)
        avg = ind.average_pairwise_correlation(rets, window)
        limit_corr = float(cfg.get("risk.correlation_guard.max_avg_pairwise_correlation"))
        fired = avg is not None and avg > limit_corr
        trigger(
            "M6", "average pairwise correlation", fired,
            f"avg {avg:.3f} vs {limit_corr:.2f}" if avg is not None else "insufficient data",
            "cap_gross",
        )
        if fired:
            result.gross_cap = float(cfg.get("risk.correlation_guard.gross_cap_when_breached"))

    # --- underperformance vs benchmark -------------------------------------
    window_ret = state.window_return(nav)
    benchmark = cfg.universe["benchmark"]
    bench_price = market.price(benchmark)
    start_price = state.benchmark_start_price
    if bench_price is not None and start_price > 0:
        bench_ret = bench_price / start_price - 1.0
    else:
        bench_ret = 0.0
        result.notes.append("benchmark start price unavailable for the underperformance check")
    threshold = -abs(float(cfg.get("risk.underperformance_halt.window_loss_pct_nav")))
    fired = window_ret <= threshold and bench_ret > 0
    trigger(
        "M7", "down more than the window limit while the benchmark is up", fired,
        f"portfolio {window_ret:.2%} vs {benchmark} {bench_ret:+.2%}", "halt",
    )

    # --- hedge sleeve cumulative loss --------------------------------------
    if state.sleeve_starting_nav > 0:
        sleeve_pct = state.hedge_cum_pnl / state.sleeve_starting_nav
        limit_pct = -abs(float(cfg.get("hedge_sleeve.cumulative_loss_disable_pct_starting_nav")))
        fired = sleeve_pct <= limit_pct
        trigger("M8", "hedge sleeve cumulative loss", fired, f"{sleeve_pct:.2%} of starting NAV", "disable_hedge")
        if fired:
            result.disable_hedge = True
            result.disable_hedge_reason = f"cumulative sleeve loss {sleeve_pct:.2%} of starting NAV"

    # --- stops --------------------------------------------------------------
    result.stops = trailing_stops(state, market, cfg)
    for status in result.stops:
        if status.triggered and status.stop_price is not None and status.reference_price is not None:
            result.stop_exits.append(
                StopExit(status.symbol, status.stop_price, status.reference_price, status.reason)
            )

    if result.kill:
        result.cancel_open_orders = True
        result.pause_schedules = True
        result.incident_required = True
        result.flatten = True
        result.halt = True
    if result.halt:
        result.entries_blocked = True
    return result


def mark_highs(state: StrategyState, market: MarketView) -> None:
    """Advance each holding's high-water close. Called once per completed session."""
    for symbol, holding in state.holdings.items():
        bars = market.daily_bars(symbol)
        if bars:
            holding.highest_close = max(holding.highest_close, bars[-1].close)
