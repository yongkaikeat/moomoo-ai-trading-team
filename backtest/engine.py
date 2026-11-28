"""Walk-forward daily backtest.

Event order inside one session, mirroring the live flow:

1. protective stops are checked at the open and intraday,
2. orders planned at the previous close are executed at the open,
3. the close is marked,
4. signals for the next session are computed from closes only.

Signals never see a bar that has not completed, and an order never fills at the
close of the bar that produced it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Iterable, Mapping, Sequence

from broker.types import Bar
from settings import Config
from strategy import hedge as hedge_mod
from strategy import indicators as ind
from strategy import signals, sizing

from . import metrics as metrics_mod

FEE_PLATFORM = 0.99
FEE_PER_SHARE_SOLD = 0.000166
FEE_CAP_SOLD = 8.30


@dataclass(frozen=True)
class BacktestSettings:
    """Cost model, in two separate pieces.

    `cost_bps` is price impact: it is applied to the fill price and nowhere else.
    `fee_model` is the cash fee: "bps" charges nothing (the impact is already in the
    price), "handbook" charges the competition's actual schedule. Charging both a
    shifted price and a bps cash fee would count the same cost twice.
    """

    start: date
    end: date
    cost_bps: float = 5.0
    with_sleeve: bool = True
    fee_model: str = "bps"  # bps | handbook
    risk_overlay: bool = False
    no_stops: bool = False  # sensitivity only; never used for a reported gate number


@dataclass
class Trade:
    day: date
    symbol: str
    side: str
    qty: int
    price: float
    notional: float
    cost: float
    reason: str
    sleeve: str = "core"


@dataclass
class BacktestResult:
    settings: BacktestSettings
    days: list[date]
    equity: list[float]
    cash: list[float]
    gross: list[float]
    drawdown: list[float]
    trades: list[Trade] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    metrics: metrics_mod.Metrics | None = None
    benchmark: metrics_mod.Metrics | None = None
    benchmark_equity: list[float] = field(default_factory=list)
    traded_notional: float = 0.0
    sleeve_realized: float = 0.0
    halts: int = 0
    stop_outs: int = 0

    def as_dict(self) -> dict:
        return {
            "settings": {
                "start": self.settings.start.isoformat(),
                "end": self.settings.end.isoformat(),
                "cost_bps": self.settings.cost_bps,
                "with_sleeve": self.settings.with_sleeve,
                "fee_model": self.settings.fee_model,
                "risk_overlay": self.settings.risk_overlay,
                "no_stops": self.settings.no_stops,
            },
            "metrics": self.metrics.as_dict() if self.metrics else None,
            "benchmark": self.benchmark.as_dict() if self.benchmark else None,
            "trades": len(self.trades),
            "traded_notional": round(self.traded_notional, 2),
            "sleeve_realized": round(self.sleeve_realized, 2),
            "stop_outs": self.stop_outs,
            "halts": self.halts,
            "notes": self.notes,
        }


def _cost(notional: float, side: str, qty: int, fee_model: str) -> float:
    """Cash fee only. Price impact belongs in `fill_price`, never here."""
    if fee_model == "handbook":
        return FEE_PLATFORM + (min(qty * FEE_PER_SHARE_SOLD, FEE_CAP_SOLD) if side == "sell" else 0.0)
    return 0.0


def _fill_price(open_price: float, side: str, cost_bps: float) -> float:
    """Apply price impact exactly once, against the trader."""
    offset = cost_bps / 10_000.0
    return open_price * (1 + offset) if side == "buy" else open_price * (1 - offset)


def _slice(bars: Mapping[str, list[Bar]], counts: Mapping[str, int]) -> dict[str, list[Bar]]:
    return {s: bars[s][: counts[s]] for s in bars}


def run(
    cfg: Config,
    bars: Mapping[str, Sequence[Bar]],
    settings: BacktestSettings,
) -> BacktestResult:
    symbols = list(bars)
    data = {s: list(b) for s, b in bars.items() if b}
    if not data:
        raise ValueError("no bars supplied")
    benchmark_symbol = cfg.universe["benchmark"]
    calendar = [b.day for b in data.get(benchmark_symbol) or []]
    if not calendar:
        raise ValueError(f"{benchmark_symbol} bars are required to build the calendar")
    days = [d for d in calendar if settings.start <= d <= settings.end]
    if len(days) < 30:
        raise ValueError("not enough sessions in the requested window")

    # per-symbol pointer into its own bar list
    counts = {s: 0 for s in data}
    day_index = {s: {b.day: i + 1 for i, b in enumerate(data[s])} for s in data}

    hedge_symbol = cfg.universe["hedge_instrument"]
    starting_cash = float(cfg.get("account.starting_nav_usd"))
    cash = starting_cash
    positions: dict[str, dict] = {}
    pending: dict[str, int] = {}
    last_target: dict[str, float] = {}
    highest: dict[str, float] = {}
    stop_out_streak = 0
    no_entry_until_index = -1
    sleeve_disabled = False
    sleeve_realized = 0.0
    sleeve_cum = 0.0
    peak = starting_cash
    day_start_nav = starting_cash
    halted = False
    halts = 0
    stop_out_count = 0

    result = BacktestResult(
        settings=settings,
        days=[],
        equity=[],
        cash=[],
        gross=[],
        drawdown=[],
    )
    if not settings.with_sleeve:
        result.notes.append("hedge sleeve disabled for this run")
    if not settings.risk_overlay:
        result.notes.append(
            "live-only overlays (daily-loss halt, drawdown ladder, underperformance halt) are "
            "excluded from this return series; see docs/RISK.md §4 for why"
        )

    def price_on(symbol: str, day: date, field_name: str = "close") -> float | None:
        idx = day_index.get(symbol, {}).get(day)
        if not idx:
            return None
        bar = data[symbol][idx - 1]
        return getattr(bar, field_name)

    def advance(day: date) -> None:
        for symbol in data:
            idx = day_index[symbol].get(day)
            if idx:
                counts[symbol] = idx

    def mark(day: date) -> float:
        total = cash
        for symbol, pos in positions.items():
            total += pos["qty"] * (price_on(symbol, day) or pos["last"])
        return total

    for i, day in enumerate(days):
        advance(day)
        lookback = _slice(data, counts)

        # ---------------------------------------------------------- 1. stops
        for symbol in sorted(positions):
            bar = data[symbol][counts[symbol] - 1] if counts.get(symbol) else None
            if settings.no_stops or bar is None or bar.day != day:
                continue
            history = data[symbol][: counts[symbol] - 1]
            atr_value = ind.atr(history, int(cfg.get("strategy.exit.atr_window")))
            if atr_value is None:
                continue
            stop = highest.get(symbol, positions[symbol]["entry_price"]) - float(
                cfg.get("strategy.exit.trailing_stop_atr_multiple")
            ) * atr_value
            triggered = bar.low <= stop
            if not triggered:
                continue
            fill_price = min(bar.open, stop)
            qty = positions[symbol]["qty"]
            notional = qty * fill_price
            cost = _cost(notional, "sell", qty, settings.fee_model)
            cash += notional - cost
            pnl = (fill_price - positions[symbol]["entry_price"]) * qty
            if symbol == hedge_symbol:
                sleeve_realized += pnl
            del positions[symbol]
            pending.pop(symbol, None)
            result.traded_notional += notional
            result.trades.append(Trade(day, symbol, "sell", qty, fill_price, notional, cost, "trailing stop"))
            stop_out_streak += 1
            stop_out_count += 1
            if stop_out_streak >= int(cfg.get("risk.consecutive_stop_outs.count")):
                no_entry_until_index = i
                result.events.append({"day": day.isoformat(), "event": "entries_blocked", "reason": "3 stop-outs"})
                stop_out_streak = 0

        # ------------------------------------------------ 2. pending orders
        for symbol in sorted(pending, key=lambda s: (s != hedge_symbol, s)):
            target_qty = pending.get(symbol, 0)
            current = positions.get(symbol, {}).get("qty", 0)
            delta = target_qty - current
            if delta == 0:
                continue
            open_price = price_on(symbol, day, "open")
            if open_price is None or open_price <= 0:
                continue
            side = "buy" if delta > 0 else "sell"
            qty = abs(delta)
            fill_price = _fill_price(open_price, side, settings.cost_bps)
            notional = qty * fill_price
            cost = _cost(notional, side, qty, settings.fee_model)
            if side == "buy":
                if notional + cost > cash:
                    affordable = int((cash - cost) // fill_price)
                    if affordable <= 0:
                        continue
                    qty = affordable
                    notional = qty * fill_price
                    cost = _cost(notional, side, qty, settings.fee_model)
                cash -= notional + cost
                pos = positions.get(symbol)
                if pos is None:
                    positions[symbol] = {
                        "qty": qty,
                        "entry_price": fill_price,
                        "entry_day": day,
                        "last": fill_price,
                        "sleeve": "hedge" if symbol == hedge_symbol else "core",
                    }
                else:
                    total_cost = pos["entry_price"] * pos["qty"] + notional
                    pos["qty"] += qty
                    pos["entry_price"] = total_cost / pos["qty"]
                highest[symbol] = max(highest.get(symbol, 0.0), fill_price)
            else:
                pos = positions.get(symbol)
                if pos is None:
                    continue
                qty = min(qty, pos["qty"])
                notional = qty * fill_price
                cost = _cost(notional, side, qty, settings.fee_model)
                cash += notional - cost
                pnl = (fill_price - pos["entry_price"]) * qty
                if symbol == hedge_symbol:
                    sleeve_realized += pnl
                pos["qty"] -= qty
                if pos["qty"] <= 0:
                    positions.pop(symbol, None)
            result.traded_notional += notional
            result.trades.append(
                Trade(day, symbol, side, qty, fill_price, notional, cost, "rebalance", 
                      "hedge" if symbol == hedge_symbol else "core")
            )
        pending = {}

        # -------------------------------------------------------- 3. mark close
        for symbol, pos in positions.items():
            price = price_on(symbol, day)
            if price:
                pos["last"] = price
                highest[symbol] = max(highest.get(symbol, price), data[symbol][counts[symbol] - 1].close
                                      if counts.get(symbol) else price)
        nav = mark(day)
        peak = max(peak, nav)
        result.days.append(day)
        result.equity.append(nav)
        result.cash.append(cash)
        result.gross.append(sum(p["qty"] * p["last"] for p in positions.values()))
        result.drawdown.append(nav / peak - 1.0 if peak > 0 else 0.0)
        sleeve_cum = sleeve_realized

        if i == len(days) - 1:
            break

        # ------------------------------------------- 4. live-only risk overlay
        if settings.risk_overlay:
            dd = nav / peak - 1.0
            day_pnl = nav / day_start_nav - 1.0
            if dd <= -abs(float(cfg.get("risk.drawdown_ladder.flatten_and_halt_pct"))):
                halted = True
                halts += 1
                result.events.append({"day": day.isoformat(), "event": "halt", "reason": "drawdown ladder"})
            if day_pnl <= -abs(float(cfg.get("risk.daily_loss.flatten_all_pct_nav"))):
                result.events.append({"day": day.isoformat(), "event": "day_flatten", "reason": "daily loss"})
                pending = {s: 0 for s in positions}
                continue
        day_start_nav = nav

        if halted:
            pending = {s: 0 for s in positions}
            continue

        # ------------------------------------------------------- 5. next session
        try:
            selection = signals.select(lookback, cfg, as_of=day)
        except ValueError:
            continue

        gross_cap = None
        core_held = [s for s in positions if s != hedge_symbol]
        if len(core_held) >= 2:
            window = int(cfg.get("risk.correlation_guard.window"))
            rets = {s: ind.daily_returns([b.close for b in lookback.get(s, [])], window + 1) for s in core_held}
            avg_corr = ind.average_pairwise_correlation(rets, window)
            if avg_corr is not None and avg_corr > float(
                cfg.get("risk.correlation_guard.max_avg_pairwise_correlation")
            ):
                gross_cap = float(cfg.get("risk.correlation_guard.gross_cap_when_breached"))
                result.events.append(
                    {"day": day.isoformat(), "event": "correlation_cap", "avg_corr": round(avg_corr, 4)}
                )

        targets = sizing.build_targets(selection, lookback, cfg, gross_cap=gross_cap)
        desired = dict(targets.weights)
        desired.pop(hedge_symbol, None)

        if settings.with_sleeve:
            regime = selection.regime
            sh_bars = lookback.get(hedge_symbol, [])
            decision = hedge_mod.decide(
                regime,
                sh_bars,
                cfg,
                cumulative_pnl=sleeve_cum,
                starting_nav=starting_cash,
                disabled=sleeve_disabled,
            )
            if decision.disabled and not sleeve_disabled:
                sleeve_disabled = True
                result.events.append(
                    {"day": day.isoformat(), "event": "sleeve_disabled", "reason": decision.disabled_reason}
                )
            if decision.active and decision.weight > 0 and not sleeve_disabled:
                desired[hedge_symbol] = decision.weight

        current_weights = {
            s: pos["qty"] * pos["last"] / nav for s, pos in positions.items() if pos["qty"] and nav > 0
        }
        current_core = {s: w for s, w in current_weights.items() if s != hedge_symbol}
        target_core = {s: w for s, w in desired.items() if s != hedge_symbol}
        drift = sizing.drift(current_core, target_core)
        membership = sizing.membership_changed(list(current_core), list(target_core))
        hedge_change = (hedge_symbol in positions) != (hedge_symbol in desired)
        rebalance = (
            settings.risk_overlay
            or membership
            or hedge_change
            or drift > float(cfg.get("strategy.rebalance.min_weight_drift_pct_nav"))
            or not last_target
        )
        blocked = no_entry_until_index >= 0 and i == no_entry_until_index
        if not rebalance:
            continue

        new_pending: dict[str, int] = {}
        for symbol, weight in desired.items():
            price = price_on(symbol, day)
            if not price:
                continue
            qty = sizing.shares_for_weight(weight, nav, price)
            if qty <= 0:
                continue
            current = positions.get(symbol, {}).get("qty", 0)
            if qty < current and (qty * price) < float(cfg.get("internal.min_order_notional_usd")):
                qty = current
            if blocked and qty > current:
                continue
            new_pending[symbol] = qty
        for symbol, pos in positions.items():
            if symbol in desired:
                continue
            if symbol == hedge_symbol and hedge_symbol in desired:
                continue
            new_pending.setdefault(symbol, 0)
        pending = new_pending
        last_target = dict(desired)

    # ------------------------------------------------------------- metrics
    result.settings = settings
    result.stop_outs = stop_out_count
    result.halts = halts
    result.sleeve_realized = sleeve_realized
    if len(result.equity) >= 2:
        result.metrics = metrics_mod.compute(result.days, result.equity, result.traded_notional, settings.cost_bps)
    bench_bars = [b for b in data[benchmark_symbol] if settings.start <= b.day <= settings.end]
    if len(bench_bars) >= 2:
        first = bench_bars[0].close
        result.benchmark_equity = [starting_cash * b.close / first for b in bench_bars]
        bench_days = [b.day for b in bench_bars]
        result.benchmark = metrics_mod.compute(bench_days, result.benchmark_equity, 0.0)
    return result
