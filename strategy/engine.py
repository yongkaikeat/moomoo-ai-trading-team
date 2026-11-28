"""Deterministic order planning.

This module is the only place an order is created. Agents may read the plan and
explain it; they may not add, resize or drop an order. Every number comes from
config.yaml plus market data.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date, time
from pathlib import Path

from broker.types import Account, Intent, Order, Side
from settings import Config

from . import hedge as hedge_mod
from . import signals, sizing
from .market import MarketView
from .signals import Selection
from .sizing import TargetPortfolio
from .state import Holding, StrategyState


@dataclass(frozen=True)
class RiskOverlay:
    risk_multiplier: float
    no_new_entry: tuple[str, ...]
    rationale: str
    sources: tuple[str, ...]
    confidence: float
    expires: str | None
    default_fallback: bool = False
    fallback_reason: str = ""

    def as_dict(self) -> dict:
        return {
            "risk_multiplier": self.risk_multiplier,
            "no_new_entry": list(self.no_new_entry),
            "rationale": self.rationale,
            "sources": list(self.sources),
            "confidence": self.confidence,
            "expires": self.expires,
            "default_fallback": self.default_fallback,
            "fallback_reason": self.fallback_reason,
        }


@dataclass
class Plan:
    session_date: date
    mode: str
    orders: list[Order] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    selection: Selection | None = None
    targets: TargetPortfolio | None = None
    hedge: hedge_mod.HedgeDecision | None = None
    rebalanced: bool = False
    desired: dict[str, float] = field(default_factory=dict)
    normal: dict[str, float] = field(default_factory=dict)  # before any approved cut: what every cut is measured from
    overlay: RiskOverlay | None = None
    shadow_no_overlay: "Plan | None" = field(default=None, repr=False)

    def as_dict(self) -> dict:
        return {
            "session": self.session_date.isoformat(),
            "mode": self.mode,
            "rebalanced": self.rebalanced,
            "desired_weights": {s: round(w, 6) for s, w in sorted(self.desired.items())},
            "overlay": self.overlay.as_dict() if self.overlay else None,
            "orders": [
                {
                    "symbol": o.symbol,
                    "side": o.side.value,
                    "qty": o.qty,
                    "limit_price": o.limit_price,
                    "notional": round(o.notional, 2),
                    "intent": o.intent.value,
                    "sleeve": o.sleeve,
                    "reason": o.reason,
                    "idempotency_key": o.idempotency_key(self.session_date),
                    "position_cycle": o.position_cycle,
                }
                for o in self.orders
            ],
            "notes": self.notes,
            "selection": self.selection.as_dict() if self.selection else None,
            "targets": self.targets.as_dict() if self.targets else None,
            "hedge": self.hedge.as_dict() if self.hedge else None,
        }


def _tick(price: float, side: Side, band_bps: float) -> float:
    """Limit price inside the internal band, rounded to the cent in the safe direction.

    A buy limit must not exceed mid*(1+band), so it rounds down; a sell limit must
    not fall below mid*(1-band), so it rounds up. Rounding the other way would push
    the order outside the band the gate enforces.
    """
    offset = band_bps / 10_000.0
    raw = price * (1 + offset) if side is Side.BUY else price * (1 - offset)
    if side is Side.BUY:
        return math.floor(raw * 100 + 1e-9) / 100
    return math.ceil(raw * 100 - 1e-9) / 100


def _limit(market: MarketView, symbol: str, side: Side, band_bps: float, fallback: float) -> float:
    """A limit inside the band, measured from the reference the gate actually uses.

    `_tick` spends the whole band, so the reference price decides whether O6 passes.
    risk/gate.py compares the limit with `Quote.mid`; building it from `price()` (the
    last trade) leaves nothing over whenever that print sits at the ask for a buy or
    the bid for a sell, and the order is vetoed by a fraction of a cent. Live 1-cent
    spreads hit this on every buy. `fallback` covers a symbol with no quote at all.
    """
    reference = market.band_reference(symbol)
    return _tick(reference if reference is not None else fallback, side, band_bps)


def _parse_hhmm(value: str) -> time:
    hh, mm = value.split(":")
    return time(int(hh), int(mm))


def _default_overlay(reason: str) -> RiskOverlay:
    return RiskOverlay(
        risk_multiplier=1.0,
        no_new_entry=(),
        rationale="",
        sources=(),
        confidence=0.0,
        expires=None,
        default_fallback=True,
        fallback_reason=reason,
    )


def load_risk_overlay(path: str | Path, session_date: date) -> RiskOverlay:
    """Load a fail-safe, risk-reducing overlay for one session."""
    target = Path(path)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _default_overlay(f"overlay file missing: {target}")
    except (OSError, json.JSONDecodeError) as exc:
        return _default_overlay(f"overlay unreadable or invalid JSON: {exc}")

    required = {
        "risk_multiplier",
        "no_new_entry",
        "rationale",
        "sources",
        "confidence",
        "expires",
    }
    if not isinstance(raw, dict):
        return _default_overlay("overlay must be a JSON object")
    missing = sorted(required - set(raw))
    if missing:
        return _default_overlay(f"overlay missing required fields: {', '.join(missing)}")

    multiplier = raw["risk_multiplier"]
    if isinstance(multiplier, bool) or not isinstance(multiplier, (int, float)):
        return _default_overlay("risk_multiplier must be numeric")
    # 0.0 (no risk: all cash for the day) to 1.0 (the normal plan) in steps of 0.05. The advice
    # applies only after a person approves it in Slack (tools/approval.py), so the range is wide.
    multiplier = min(float(multiplier), 1.0)
    if multiplier < 0.0 or abs(multiplier * 20 - round(multiplier * 20)) > 1e-9:
        return _default_overlay("risk_multiplier must be from 0.0 to 1.0 in steps of 0.05")
    multiplier = round(multiplier * 20) / 20

    blocked = raw["no_new_entry"]
    if not isinstance(blocked, list) or any(not isinstance(symbol, str) or not symbol.strip() for symbol in blocked):
        return _default_overlay("no_new_entry must be a list of non-empty symbols")
    sources = raw["sources"]
    if not isinstance(sources, list) or any(not isinstance(source, str) for source in sources):
        return _default_overlay("sources must be a list of URLs")
    if not isinstance(raw["rationale"], str):
        return _default_overlay("rationale must be a string")
    confidence = raw["confidence"]
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0.0 <= float(confidence) <= 1.0:
        return _default_overlay("confidence must be between 0.0 and 1.0")
    if not isinstance(raw["expires"], str):
        return _default_overlay("expires must be an ISO date string")
    try:
        expires = date.fromisoformat(raw["expires"])
    except ValueError:
        return _default_overlay("expires must be an ISO date string")
    if expires < session_date:
        return _default_overlay(f"overlay expired on {expires.isoformat()}")

    return RiskOverlay(
        risk_multiplier=multiplier,
        no_new_entry=tuple(dict.fromkeys(symbol.strip().upper() for symbol in blocked)),
        rationale=raw["rationale"],
        sources=tuple(sources),
        confidence=float(confidence),
        expires=expires.isoformat(),
    )


def apply_risk_overlay(desired: dict[str, float], overlay: RiskOverlay) -> dict[str, float]:
    """Scale existing targets only; an overlay can never create or enlarge exposure."""
    before = dict(desired)
    multiplier = min(max(overlay.risk_multiplier, 0.0), 1.0)
    after = {symbol: weight * multiplier for symbol, weight in before.items()}
    assert set(after).issubset(before), "risk overlay introduced a symbol"
    assert all(after[symbol] <= before[symbol] + 1e-12 for symbol in after), "risk overlay increased a weight"
    return after


def sync_holdings(state: StrategyState, account: Account, session_date: date) -> list[str]:
    """Reconcile state holdings to broker positions. Broker is truth."""
    notes: list[str] = []
    broker = {s: p for s, p in account.positions.items() if p.qty != 0}
    for symbol, position in broker.items():
        holding = state.holdings.get(symbol)
        if holding is None:
            state.holdings[symbol] = Holding(
                symbol=symbol,
                qty=position.qty,
                entry_price=position.avg_price,
                entry_date=session_date,
                highest_close=max(position.avg_price, position.price),
                sleeve="hedge" if symbol == "SH" else "core",
            )
            notes.append(f"{symbol}: adopted {position.qty} shares from the broker into state")
        elif holding.qty != position.qty:
            holding.qty = position.qty
            notes.append(f"{symbol}: state qty corrected to broker qty {position.qty}")
    for symbol in list(state.holdings):
        if symbol not in broker:
            notes.append(f"{symbol}: closed at the broker, removed from state")
            state.holdings.pop(symbol)
    return notes


def _current_weights(state: StrategyState, account: Account) -> dict[str, float]:
    if account.nav <= 0:
        return {}
    return {s: p.market_value / account.nav for s, p in account.positions.items() if p.qty}


def _close_orders(
    state: StrategyState,
    market: MarketView,
    cfg: Config,
    reason: str,
) -> list[Order]:
    band = float(cfg.get("internal.price_band_bps_from_mid"))
    hedge_symbol = cfg.universe["hedge_instrument"]
    orders: list[Order] = []
    symbols = sorted(state.holdings, key=lambda s: (s != hedge_symbol, s))
    for symbol in symbols:
        holding = state.holdings[symbol]
        price = market.price(symbol)
        if price is None or holding.qty <= 0:
            continue
        orders.append(
            Order(
                symbol=symbol,
                side=Side.SELL,
                qty=holding.qty,
                limit_price=_limit(market, symbol, Side.SELL, band, price),
                intent=Intent.CLOSE,
                reason=reason,
                sleeve="hedge" if symbol == hedge_symbol else "core",
            )
        )
    return orders


def plan_session(
    state: StrategyState,
    market: MarketView,
    account: Account,
    cfg: Config,
    monitor=None,
    *,
    overlay_path: str | Path | None = None,
    apply_overlay: bool = True,
) -> Plan:
    session_date = market.session_date
    plan = Plan(session_date=session_date, mode="noop")
    hedge_symbol = cfg.universe["hedge_instrument"]
    min_notional = float(cfg.get("internal.min_order_notional_usd"))
    band = float(cfg.get("internal.price_band_bps_from_mid"))

    plan.notes.extend(sync_holdings(state, account, session_date))

    # 1. Hard overrides: kill switch, halt, end-of-window flatten.
    flatten = bool(getattr(monitor, "flatten", False))
    flatten_cfg = cfg.get("strategy.end_of_window")
    if flatten_cfg.get("flatten_enabled"):
        flatten_date = date.fromisoformat(str(flatten_cfg["flatten_date"]))
        if session_date == flatten_date and market.now_et.time() >= _parse_hhmm(flatten_cfg["flatten_at_et"]):
            flatten = True
            plan.notes.append("end-of-window flatten")
    if flatten:
        plan.mode = "flatten"
        plan.orders = _close_orders(state, market, cfg, "flatten: risk override or end of window")
        return plan

    if state.halted or getattr(monitor, "halt", False):
        plan.mode = "halted"
        plan.notes.append(f"halted: {state.halt_reason or 'risk halt'}")
        return plan

    # 2. Signals, sizing, hedge.
    selection = signals.select(market.bars, cfg, as_of=session_date)
    targets = sizing.build_targets(selection, market.bars, cfg, gross_cap=getattr(monitor, "gross_cap", None))
    hedge = hedge_mod.decide(
        selection.regime,
        market.daily_bars(hedge_symbol),
        cfg,
        cumulative_pnl=state.hedge_cum_pnl,
        starting_nav=state.sleeve_starting_nav or state.starting_nav,
        disabled=state.hedge_disabled or bool(getattr(monitor, "disable_hedge", False)),
        disabled_reason=state.hedge_disabled_reason or getattr(monitor, "disable_hedge_reason", ""),
    )
    if getattr(monitor, "disable_hedge", False) and not state.hedge_disabled:
        state.hedge_disabled = True
        state.hedge_disabled_reason = monitor.disable_hedge_reason
        plan.notes.append(f"hedge sleeve disabled: {monitor.disable_hedge_reason}")

    plan.selection = selection
    plan.targets = targets
    plan.hedge = hedge
    plan.notes.extend(selection.notes)
    plan.notes.extend(targets.notes)
    plan.notes.extend(hedge.notes)

    desired = dict(targets.weights)
    desired.pop(hedge_symbol, None)
    if hedge.active and hedge.weight > 0:
        desired[hedge_symbol] = hedge.weight

    # Ticker floor (COMPETITION_RULES D5, gate check P2): any invested book must hold
    # at least three distinct tickers, and the hedge sleeve counts as one of them. A
    # risk-off book whose momentum sleeve is entirely in cash would otherwise hold SH
    # alone. Pad with SGOV then IEF at the fixed padding weight. This runs *before* the
    # risk-off ceiling below, so pads are scaled inside that cap rather than stacked on
    # top of it. An all-cash plan stays all cash: an empty `desired` is never padded.
    padded_symbols = set(selection.padded)
    if desired:
        pad_sequence = list(cfg.get("strategy.padding.sequence", []))
        pad_weight = float(cfg.get("strategy.padding.weight_pct_nav", 0.05))
        floor = int(cfg.get("strategy.padding.min_tickers", 3))
        for symbol in pad_sequence:
            if len(desired) >= floor:
                break
            if symbol in desired:
                continue
            if market.price(symbol) is None:
                plan.notes.append(f"ticker floor: no price for {symbol}, not padded")
                continue
            desired[symbol] = pad_weight
            padded_symbols.add(symbol)
            plan.notes.append(f"ticker floor: padding {symbol} at {pad_weight:.2%} NAV")
        if len(desired) < floor:
            plan.notes.append(
                f"ticker floor: only {len(desired)} ticker(s) available; P2 will veto this book"
            )

    # Risk-off ceiling: defensive gross plus the hedge sleeve.
    total = sum(desired.values())
    ceiling = hedge_mod.gross_cap_risk_off(cfg) if not selection.regime.risk_on else 1.0
    if total > ceiling > 0:
        desired = {s: w * ceiling / total for s, w in desired.items()}
        plan.notes.append(f"gross scaled to the {ceiling:.0%} risk-off ceiling")

    plan.normal = dict(desired)
    if apply_overlay:
        overlay_file = Path(overlay_path) if overlay_path is not None else Path(cfg.get("paths.state_dir")) / "overlay.json"
        overlay = load_risk_overlay(overlay_file, session_date)
        pre_overlay = dict(desired)
        desired = apply_risk_overlay(pre_overlay, overlay)
        assert set(desired).issubset(pre_overlay), "overlay changed plan membership"
        assert all(desired[symbol] <= pre_overlay[symbol] + 1e-12 for symbol in desired)
        plan.overlay = overlay
        if overlay.default_fallback:
            plan.notes.append(f"overlay defaulted to no effect: {overlay.fallback_reason}")
        else:
            plan.notes.append(
                f"risk overlay applied: gross x{overlay.risk_multiplier:g}; "
                f"no-new-entry={list(overlay.no_new_entry)}"
            )
    plan.desired = desired

    # 3. Stops first: these are exits, not rebalances.
    stop_orders: list[Order] = []
    for exit_ in getattr(monitor, "stop_exits", []) or []:
        holding = state.holdings.get(exit_.symbol)
        price = market.price(exit_.symbol)
        if not holding or price is None:
            continue
        stop_orders.append(
            Order(
                symbol=exit_.symbol,
                side=Side.SELL,
                qty=holding.qty,
                limit_price=_limit(
                    market,
                    exit_.symbol,
                    Side.SELL,
                    band,
                    min(price, exit_.stop_price) if exit_.stop_price else price,
                ),
                intent=Intent.CLOSE,
                reason=f"trailing stop hit ({exit_.reason})",
                sleeve="hedge" if exit_.symbol == hedge_symbol else "core",
            )
        )

    # 4. Hedge exit on a flip to risk-on always precedes equity buys.
    if state.holdings.get(hedge_symbol) and hedge_symbol not in desired:
        if not any(o.symbol == hedge_symbol for o in stop_orders):
            price = market.price(hedge_symbol)
            if price is not None:
                stop_orders.insert(
                    0,
                    Order(
                        symbol=hedge_symbol,
                        side=Side.SELL,
                        qty=state.holdings[hedge_symbol].qty,
                        limit_price=_limit(market, hedge_symbol, Side.SELL, band, price),
                        intent=Intent.CLOSE,
                        reason="hedge exit before any equity purchase",
                        sleeve="hedge",
                    ),
                )

    # 5. Rebalance decision.
    current = _current_weights(state, account)
    current_core = {s: w for s, w in current.items() if s != hedge_symbol}
    target_core = {s: w for s, w in desired.items() if s != hedge_symbol}
    drift = sizing.drift(current_core, target_core)
    membership = sizing.membership_changed(list(current_core), list(target_core))
    drift_limit = float(cfg.get("strategy.rebalance.min_weight_drift_pct_nav"))
    first_run = state.last_rebalance is None
    realised = {symbol for symbol, position in account.positions.items() if position.qty}
    unrealised_gap = set(desired) - realised
    hedge_state_change = bool(state.holdings.get(hedge_symbol)) != (hedge_symbol in desired)
    # An approved cut is a person's decision, not price noise: a new or changed one trades at the next
    # run even when it moves no fund by more than the drift limit (23 Nov: a 15% cut moved each bond
    # fund by 2.0%, the pre-market prices left it under 2.00%, and nothing was sold).
    cut_changed = bool(plan.overlay) and abs(plan.overlay.risk_multiplier - state.rebalance_multiplier) > 1e-9

    rebalance = bool(
        first_run
        or membership
        or hedge_state_change
        or cut_changed
        or drift > drift_limit
        or (cfg.get("strategy.rebalance.trigger_on_membership_change") and unrealised_gap)
    )
    plan.rebalanced = rebalance
    plan.mode = "rebalance" if rebalance else "noop"
    plan.notes.append(
        f"rebalance={'yes' if rebalance else 'no'} drift={drift:.2%} "
        f"(limit {drift_limit:.2%}) membership_changed={membership} hedge_flip={hedge_state_change} "
        f"cut_changed={cut_changed}"
    )

    sells: list[Order] = list(stop_orders)
    buys: list[Order] = []

    if not rebalance:
        plan.orders = sells
        if apply_overlay:
            plan.shadow_no_overlay = plan_session(
                state,
                market,
                account,
                cfg,
                monitor,
                overlay_path=overlay_path,
                apply_overlay=False,
            )
        return plan

    # 6. Sells: everything not desired, plus trims of overweight names.
    for symbol, holding in sorted(state.holdings.items()):
        price = market.price(symbol)
        if price is None or holding.qty <= 0:
            continue
        if symbol in {o.symbol for o in sells}:
            continue
        target_weight = desired.get(symbol, 0.0)
        target_qty = sizing.shares_for_weight(target_weight, account.nav, price) if target_weight > 0 else 0
        delta = target_qty - holding.qty
        if delta < 0:
            qty = -delta
            notional = qty * price
            if notional < min_notional:
                plan.notes.append(f"{symbol}: trim {qty} shares below the minimum notional, skipped")
                continue
            sells.append(
                Order(
                    symbol=symbol,
                    side=Side.SELL,
                    qty=qty,
                    limit_price=_limit(market, symbol, Side.SELL, band, price),
                    intent=Intent.CLOSE,
                    reason=(
                        "exit: no longer selected"
                        if target_weight <= 0
                        else f"trim to target weight {target_weight:.2%}"
                    ),
                    sleeve="hedge" if symbol == hedge_symbol else ("padding" if symbol in padded_symbols else "core"),
                )
            )

    # 7. Buys (subject to the entry block and the cash budget).
    entries_blocked = bool(getattr(monitor, "entries_blocked", False)) or state.entries_blocked(session_date)
    sell_proceeds = sum(o.notional for o in sells)
    available = account.cash + sell_proceeds

    if entries_blocked and desired:
        plan.notes.append("new entries blocked by risk state; only exits are planned")

    for symbol, weight in sorted(desired.items(), key=lambda kv: (kv[0] != hedge_symbol, kv[0])):
        if entries_blocked:
            continue
        price = market.price(symbol)
        if price is None or weight <= 0:
            continue
        if symbol in {o.symbol for o in sells}:
            continue
        holding = state.holdings.get(symbol)
        held_qty = holding.qty if holding else 0
        if plan.overlay and symbol in plan.overlay.no_new_entry and held_qty == 0:
            plan.notes.append(f"{symbol}: new buy blocked by risk overlay")
            continue
        # Size against the price the gate will actually charge (the limit), not the
        # mid. A 10 bps markup on a target that already sits at a cap (the 15% hedge
        # sleeve, or 100% gross) is enough to fail E3 or overdraw cash.
        limit = _limit(market, symbol, Side.BUY, band, price)
        target_qty = sizing.shares_for_weight(weight, account.nav, limit)
        delta = target_qty - held_qty
        if delta <= 0:
            continue
        notional = delta * limit
        if notional < min_notional:
            plan.notes.append(f"{symbol}: buy {delta} shares below the minimum notional, skipped")
            continue
        # Never spend cash we do not have; shrink (deterministically) rather than borrow.
        if notional > available:
            affordable = int(math.floor((available - 1.0) / limit))
            if affordable <= 0 or affordable * limit < min_notional:
                plan.notes.append(f"{symbol}: insufficient cash for the target size, skipped")
                continue
            plan.notes.append(
                f"{symbol}: resized from {delta} to {affordable} shares to stay inside available cash"
            )
            delta = affordable
            notional = delta * limit
        available -= notional
        buys.append(
            Order(
                symbol=symbol,
                side=Side.BUY,
                qty=delta,
                limit_price=limit,
                intent=Intent.HEDGE if symbol == hedge_symbol else Intent.OPEN,
                reason=(
                    f"hedge sleeve target {weight:.2%} NAV"
                    if symbol == hedge_symbol
                    else (
                        f"padding target {weight:.2%} NAV"
                        if symbol in padded_symbols
                        else f"momentum target {weight:.2%} NAV"
                    )
                ),
                sleeve="hedge" if symbol == hedge_symbol else ("padding" if symbol in padded_symbols else "core"),
            )
        )

    plan.orders = sells + buys
    if apply_overlay:
        plan.shadow_no_overlay = plan_session(
            state,
            market,
            account,
            cfg,
            monitor,
            overlay_path=overlay_path,
            apply_overlay=False,
        )
    return plan
