"""One trading session, start to finish.

Order of operations is fixed: read account -> build market view -> deterministic
risk monitor -> plan -> gate -> execute (or not, in dry-run) -> reconcile -> log ->
persist state. Nothing here is optional, and nothing here can be skipped by an LLM.
"""

from __future__ import annotations

import csv
import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Callable, Iterable

from broker.adapter import BrokerAdapter, ExecutionSafetyError, require_capabilities
from broker.ledger import Ledger, OrderHistory, load_fills
from broker.types import Account, Fill, Intent, Order, Side
from risk import gate as gate_mod
from risk import monitor as monitor_mod
from risk.journal import Journal
from risk.killswitch import KillSwitch
from settings import Config
from strategy import engine, indicators as ind
from strategy.market import MarketView
from strategy.state import Holding, StateStore, StrategyState

LOOKBACK_SESSIONS = 400


def account_identity(account: Account) -> str:
    """Stable key for the account a state file belongs to.

    The label is what the broker reports, and it is what `K_not_competition` compares
    against the handbook name, so it is the right thing to scope NAV memory by. The
    environment is included because a paper and a live account can share a label.
    """
    label = (account.account_label or "").strip() or "unlabelled"
    return f"{label}|{account.environment or 'unknown'}"


@dataclass
class SessionResult:
    session_date: date
    dry_run: bool
    mode: str
    plan: engine.Plan
    gate_results: list[gate_mod.GateResult] = field(default_factory=list)
    plan_checks: list[gate_mod.Check] = field(default_factory=list)
    monitor: monitor_mod.MonitorResult | None = None
    fills: list[Fill] = field(default_factory=list)
    account_before: Account | None = None
    account_after: Account | None = None
    notes: list[str] = field(default_factory=list)
    kill_engaged: bool = False
    market: MarketView | None = field(default=None, repr=False)

    @property
    def approved_orders(self) -> list[Order]:
        return [r.order for r in self.gate_results if r.approved]

    def as_dict(self) -> dict:
        return {
            "session": self.session_date.isoformat(),
            "dry_run": self.dry_run,
            "mode": self.mode,
            "kill_engaged": self.kill_engaged,
            "plan": self.plan.as_dict(),
            "gate": {
                "orders": len(self.gate_results),
                "approved": len(self.approved_orders),
                "vetoes": [
                    {"symbol": r.order.symbol, "checks": [c.id for c in r.vetoes]} for r in self.gate_results if not r.approved
                ],
                "plan_checks": [c.as_dict() for c in self.plan_checks],
            },
            "monitor": self.monitor.as_dict() if self.monitor else None,
            "fills": [
                {
                    "symbol": f.symbol,
                    "side": f.side.value,
                    "qty": f.qty,
                    "price": f.price,
                    "fees": round(f.fees, 4),
                    "order_key": f.order_key,
                }
                for f in self.fills
            ],
            "account_before": None
            if not self.account_before
            else {"nav": round(self.account_before.nav, 2), "cash": round(self.account_before.cash, 2)},
            "account_after": None
            if not self.account_after
            else {"nav": round(self.account_after.nav, 2), "cash": round(self.account_after.cash, 2)},
            "notes": self.notes,
        }


class Session:
    def __init__(
        self,
        cfg: Config,
        broker: BrokerAdapter,
        journal: Journal | None = None,
        store: StateStore | None = None,
        kill: KillSwitch | None = None,
        now_et: datetime | None = None,
        dry_run: bool = True,
        sleep: Callable[[float], None] = time.sleep,
        checkpoint: Callable[[str, dict], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self.broker = broker
        self.journal = journal or Journal(cfg.get("paths.log_dir"))
        self.store = store or StateStore(cfg.get("paths.state_dir"))
        self.kill = kill or KillSwitch(
            kill_file=self.cfg.get("risk.kill_switch.kill_file"),
            state_file=f"{cfg.get('paths.state_dir')}/kill_state.json",
            journal=self.journal,
        )
        self.now_et = now_et
        self.dry_run = dry_run
        self.sleep = sleep
        self.checkpoint = checkpoint
        self.fill_deadline: float | None = None  # time.monotonic() after which no order waits (set by the cloud runner)

    def _checkpoint(self, event: str, state: StrategyState, payload: dict | None = None) -> None:
        if self.checkpoint is None:
            return
        self.store.save(state)
        try:
            self.checkpoint(event, payload or {})
        except Exception:
            raise ExecutionSafetyError("durable checkpoint failed; human recovery required") from None

    # ------------------------------------------------------------------ helpers
    def _clock(self, account: Account) -> datetime:
        if self.now_et is not None:
            return self.now_et
        stamp = account.as_of or datetime.now()
        return stamp

    def _state(self, session_date: date, starting_nav: float) -> StrategyState:
        state = self.store.load(session_date, starting_nav)
        if not state.window_start:
            state.window_start = session_date
        return state

    def _market(self, account: Account, symbols: Iterable[str], now_et: datetime) -> MarketView:
        symbols = list(symbols)
        bars = self.broker.daily_bars(symbols, LOOKBACK_SESSIONS)
        quotes = self.broker.quotes(symbols)
        return MarketView(now_et=now_et, session_date=now_et.date(), bars=bars, quotes=quotes)

    def _book(self, account: Account, market: MarketView) -> gate_mod.Book:
        prices = market.prices()
        qty = {s: p.qty for s, p in account.positions.items() if p.qty}
        for symbol in qty:
            prices.setdefault(symbol, account.position(symbol).price)
        return gate_mod.Book(cash=account.cash, nav=account.nav, qty=qty, prices=prices)

    def _require_capabilities(self) -> None:
        """Validate the adapter before any account or market method is called."""
        require_capabilities(self.broker)

    # ---------------------------------------------------------------------- run
    def run(self) -> SessionResult:
        self._require_capabilities()
        account = self.broker.account()
        now_et = self._clock(account)
        session_date = now_et.date()

        # A state file that never existed has no previous owner, so binding it to this
        # account is not a re-base and must not be journalled as one.
        fresh_state = not self.store.strategy_path.exists()
        state = self._state(session_date, float(self.cfg.get("account.starting_nav_usd")))
        identity = account_identity(account)
        rebased_from = state.rebase_for_account(identity, session_date, account.nav)
        if fresh_state:
            rebased_from = None
        if rebased_from:
            self.journal.decision(
                session_date=session_date,
                actor="RiskOfficer",
                action="state_rebase",
                reason=f"state belonged to {rebased_from}; re-based onto {identity}",
                rule="state.account_scope",
                inputs={
                    "previous": rebased_from,
                    "current": identity,
                    "nav": round(account.nav, 2),
                },
                outcome="rebase",
            )
        state.roll_day(session_date, account.nav)
        if not state.benchmark_start_price:
            bench = self.cfg.universe["benchmark"]
            price = self.broker.quotes([bench]).get(bench)
            state.benchmark_start_price = price.last if price else 0.0

        market = self._market(account, self.cfg.trading_symbols, now_et)
        result = SessionResult(
            session_date=session_date,
            dry_run=self.dry_run,
            mode="init",
            plan=engine.Plan(session_date=session_date, mode="init"),
            account_before=account,
            market=market,
        )

        sync_notes = engine.sync_holdings(state, account, session_date)
        result.notes.extend(sync_notes)
        if rebased_from:
            result.notes.append(f"state re-based for a new account: {rebased_from} -> {identity}")

        fill_records = load_fills(self.journal.dir)
        ledger = Ledger.from_fills(float(self.cfg.get("account.starting_nav_usd")), fill_records)
        history = OrderHistory.from_fills(fill_records, session_date)
        monitor = monitor_mod.evaluate(
            state,
            market,
            account,
            self.cfg,
            ledger_qty={s: q for s, q in ledger.qty.items()},
            order_errors=state.day_order_errors,
            kill_file_present=self.kill.kill_file.exists(),
            config_flag=bool(self.cfg.get("risk.kill_switch.config_flag", False)),
        )
        result.monitor = monitor
        for trigger in monitor.triggers:
            if trigger.id == "K_missing_bar":
                self.journal.decision(
                    session_date=session_date,
                    actor="RiskOfficer",
                    action="daily_bar_freshness",
                    reason=trigger.detail,
                    rule=trigger.id,
                    inputs={"as_of": now_et.isoformat(), "calendar": "XNYS"},
                    checks=[trigger.as_dict()],
                    outcome="fail" if trigger.fired else "pass",
                )

        if monitor.kill:
            self.kill.engage(
                reason=", ".join(monitor.fired()) or "kill switch triggered",
                session_date=session_date,
                actions=["cancel_open_orders", "flatten", "pause_schedules", "incident_report"],
            )
            result.kill_engaged = True
            result.notes.append("kill switch engaged")
            self.journal.decision(
                session_date=session_date,
                actor="RiskOfficer",
                action="kill_switch_engage",
                reason=", ".join(monitor.fired()) or "kill switch",
                rule="risk.kill_switch",
                inputs=monitor.as_dict(),
                outcome="kill",
            )

        self._checkpoint("risk_evaluated", state)
        plan = engine.plan_session(state, market, account, self.cfg, monitor)
        plan.orders = [replace(order, position_cycle=history.position_cycles.get(order.symbol, 0))
                       for order in plan.orders]
        result.plan = plan
        result.mode = plan.mode

        ctx = gate_mod.GateContext(
            session_date=session_date,
            now_et=now_et,
            account=account,
            quotes=market.quotes,
            book=self._book(account, market),
            orders_executed_today=history.executed_count,
            existing_order_keys=frozenset(history.executed_keys),
            position_cycles=history.position_cycles,
            ledger_qty={s: q for s, q in ledger.qty.items()},
            kill_switch_active=self.kill.is_active(),
            entries_blocked=monitor.entries_blocked,
            halted=monitor.halt,
            order_error_count=state.day_order_errors,
            peak_nav=state.peak_nav,
            correlation_gross_cap=monitor.gross_cap,
        )
        gate_results, _ = gate_mod.run(plan.orders, ctx, self.cfg)
        plan_checks = gate_mod.check_plan(plan.orders, ctx, self.cfg)
        result.gate_results = gate_results
        result.plan_checks = plan_checks

        for res in gate_results:
            self.journal.decision(
                session_date=session_date,
                actor="RiskOfficer",
                action="gate_approve" if res.approved else "gate_veto",
                reason="all checks passed" if res.approved else ", ".join(c.id for c in res.vetoes),
                symbol=res.order.symbol,
                rule="risk.gate",
                inputs={
                    "side": res.order.side.value,
                    "qty": res.order.qty,
                    "limit": res.order.limit_price,
                    "sleeve": res.order.sleeve,
                    "position_cycle": res.order.position_cycle,
                    "order_key": res.order.idempotency_key(session_date),
                },
                outcome="approved" if res.approved else "vetoed",
                checks=[c.as_dict() for c in res.checks],
            )
        for check in plan_checks:
            self.journal.decision(
                session_date=session_date,
                actor="RiskOfficer",
                action="plan_check",
                reason=check.detail,
                rule=check.id,
                outcome="pass" if check.passed else "fail",
                checks=[check.as_dict()],
            )

        plan_ok = all(c.passed for c in plan_checks)
        if not self.dry_run and plan_ok:
            result.fills = self._execute(gate_results, session_date, state, ledger)
        elif not self.dry_run and not plan_ok:
            result.notes.append("plan-level checks failed; no orders were sent")
        else:
            result.notes.append("dry run: orders planned and gated, nothing sent")

        if plan.rebalanced:
            state.last_rebalance = session_date
            # An approved cut counts as traded only when every approved order filled in full; otherwise
            # the next run tries again (R3 refuses an order key that already filled, so nothing doubles).
            approved = sum(r.order.qty for r in gate_results if r.approved)
            if plan.overlay and not self.dry_run and plan_ok and sum(f.qty for f in result.fills) == approved:
                state.rebalance_multiplier = plan.overlay.risk_multiplier
        state.last_session = session_date
        state.last_regime = plan.selection.regime.label if plan.selection else state.last_regime
        state.mark(account.nav)
        self.store.save(state)
        if plan.targets is not None:
            self.store.save_target_weights(
                {
                    "session": session_date.isoformat(),
                    "desired": {s: round(w, 6) for s, w in sorted(plan.desired.items())},
                    "normal": {s: round(w, 6) for s, w in sorted(plan.normal.items())},
                    "targets": plan.targets.as_dict(),
                    "selection": plan.selection.as_dict() if plan.selection else None,
                    "hedge": plan.hedge.as_dict() if plan.hedge else None,
                    "rebalanced": plan.rebalanced,
                }
            )
        self.store.save_risk(
            {
                "session": session_date.isoformat(),
                "kill": monitor.kill,
                "halt": monitor.halt,
                "entries_blocked": monitor.entries_blocked,
                "gross_cap": monitor.gross_cap,
                "triggers": [t.as_dict() for t in monitor.triggers],
                "drawdown_pct": round(state.drawdown(account.nav), 6),
                "peak_nav": round(state.peak_nav, 2),
                "day_pnl_pct": round(state.day_pnl_pct(account.nav), 6),
                "consecutive_stop_outs": state.consecutive_stop_outs,
            }
        )

        after = self.broker.account()
        result.account_after = after
        self.journal.equity(
            {
                "session": session_date.isoformat(),
                "ts": now_et.isoformat(timespec="seconds"),
                "nav": round(after.nav, 2),
                "cash": round(after.cash, 2),
                "gross": round(after.gross_exposure, 2),
                "gross_pct": round(after.gross_exposure / after.nav, 6) if after.nav else 0,
                "drawdown_pct": round(state.drawdown(after.nav), 6),
                "day_pnl_pct": round(state.day_pnl_pct(after.nav), 6),
                "window_return_pct": round(state.window_return(after.nav), 6),
                "positions": len([p for p in after.positions.values() if p.qty]),
                "regime": state.last_regime,
                "hedge": "on" if after.qty(self.cfg.universe["hedge_instrument"]) > 0 else "off",
                "halted": state.halted,
                "kill": self.kill.is_active(),
            }
        )
        self.store.save(state)
        self._checkpoint("session_finished", state)
        prices = self._display_prices(after, market, now_et)
        self._save_positions(after, prices, now_et)
        self._save_benchmark(prices, now_et)
        return result

    def _display_prices(self, account: Account, market, now_et) -> dict[str, float | None]:
        """Prices for Slack and the dashboard. Display only: no order or check uses them.

        Moomoo's last price is the last regular-hours trade, so before 09:30 and after 16:00 New York
        time it stays still while the account's value moves with pre- and after-hours trading (19 Nov:
        SPY showed the 18 Nov close, 1.0-1.3% below its pre-market price). Outside those hours a price
        is the symbol's newest 15-minute bar, pre- and after-hours included, when that bar is current.
        """
        symbols = {s for s, p in account.positions.items() if p.qty} | {self.cfg.get("universe.benchmark")}
        prices = {s: market.price(s) for s in symbols}
        latest = getattr(self.broker, "latest_bars", None)
        if latest is None or 9 * 60 + 30 <= now_et.hour * 60 + now_et.minute < 16 * 60:
            return prices
        try:
            bars, kept = latest(sorted(symbols)), []
            for symbol in sorted(symbols):
                ended, close = bars.get(symbol, (None, 0))
                if ended and timedelta(hours=-1) <= ended - now_et <= timedelta(minutes=15) and close > 0:
                    prices[symbol] = close
                else:  # one diagnostic line: which bar Moomoo gave when it gave no current one
                    kept.append(f"{symbol} {ended:%m-%d %H:%M} {close or 'no price'}" if ended else f"{symbol} no bar")
            if kept:
                print(f"no current bar at {now_et:%H:%M} ET, last price kept (newest bar): {', '.join(kept)}")
        except Exception as exc:  # ponytail: display data only; a trading run never fails on it
            print(f"pre- and after-hours prices not read, last prices kept: {type(exc).__name__}: {str(exc)[:160]}")
        return prices

    def _save_benchmark(self, prices: dict, now_et) -> None:
        """The benchmark's (SPY's) price at this run, for the dashboard's comparison line. Display only."""
        try:
            symbol = self.cfg.get("universe.benchmark")
            price = prices.get(symbol)
            if not price:
                return
            path = self.journal.dir / "benchmark.csv"
            new = not path.exists()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh)
                if new:
                    writer.writerow(["ts", "symbol", "price"])
                writer.writerow([now_et.isoformat(timespec="seconds"), symbol, price])
        except Exception as exc:  # ponytail: display data only; a trading run never fails on it
            print(f"benchmark mark not saved: {type(exc).__name__}")

    def _save_positions(self, account: Account, prices: dict, now_et) -> None:
        """What each fund is worth at this run, for Slack and the dashboard. Display only.

        The broker's position rows carry the cost but no current price, so the price is
        this run's display price. A failure here is printed and never fails the run.
        """
        try:
            rows = []
            for symbol, position in sorted(account.positions.items()):
                if not position.qty:
                    continue
                price = prices.get(symbol)
                value = position.qty * price if price else None
                rows.append({
                    "symbol": symbol, "qty": position.qty, "avg_price": round(position.avg_price, 4), "price": price,
                    "value": None if value is None else round(value, 2),
                    "pnl": None if value is None else round(value - position.qty * position.avg_price, 2),
                })
            self.store.save_positions({"ts": now_et.isoformat(timespec="seconds"), "positions": rows})
        except Exception as exc:  # ponytail: display data only; a trading run never fails on it
            print(f"positions snapshot not saved: {type(exc).__name__}")

    # ------------------------------------------------------------------ flatten
    def flatten_positions(
        self, dry_run: bool | None = None
    ) -> tuple[list[gate_mod.GateResult], list[Fill]]:
        """Sell every long position back to cash, through the same gate as any order.

        The quantity sold is the broker's own holding and nothing else, so an account
        with no positions produces no orders at all, and `O2b` refuses any sell larger
        than the holding (no short). This is the only routine in the system that closes
        a position to zero without a strategy plan telling it to.
        """
        require_capabilities(self.broker)
        account = self.broker.account()
        now_et = self._clock(account)
        session_date = now_et.date()
        starting = float(self.cfg.get("account.starting_nav_usd"))
        state = self._state(session_date, starting)
        fill_records = load_fills(self.journal.dir)
        ledger = Ledger.from_fills(starting, fill_records)
        history = OrderHistory.from_fills(fill_records, session_date)

        symbols = sorted(s for s, p in account.positions.items() if p.qty)
        if not symbols:
            self.journal.decision(
                session_date=session_date,
                actor="ExecutionTrader",
                action="flatten",
                reason="no positions to sell: the account holds cash only",
                rule="execution.flatten",
                outcome="noop",
            )
            return [], []

        market = self._market(account, symbols, now_et)
        ctx = gate_mod.GateContext(
            session_date=session_date,
            now_et=now_et,
            account=account,
            quotes=market.quotes,
            book=self._book(account, market),
            orders_executed_today=history.executed_count,
            existing_order_keys=frozenset(history.executed_keys),
            position_cycles=history.position_cycles,
            ledger_qty={s: q for s, q in ledger.qty.items()},
        )
        orders = []
        for symbol in symbols:
            holding = account.positions[symbol]
            quote = market.quotes.get(symbol)
            price = quote.bid if quote is not None and quote.bid > 0 else holding.price
            orders.append(
                Order(
                    symbol=symbol,
                    side=Side.SELL,
                    qty=holding.qty,
                    limit_price=price,
                    intent=Intent.CLOSE,
                    reason="flatten",
                    sleeve=state.holdings[symbol].sleeve if symbol in state.holdings else "core",
                    position_cycle=history.position_cycles.get(symbol, 0),
                )
            )
        results, _ = gate_mod.run(orders, ctx, self.cfg)
        if dry_run if dry_run is not None else self.dry_run:
            return results, []
        fills = self._execute([r for r in results if r.approved], session_date, state, ledger)
        self.store.save(state)
        return results, fills

    # ---------------------------------------------------------------- execution
    def _execute(
        self,
        gate_results: list[gate_mod.GateResult],
        session_date: date,
        state: StrategyState,
        ledger: Ledger,
    ) -> list[Fill]:
        fills: list[Fill] = []
        cancel_after = float(self.cfg.get("execution.cancel_after_seconds"))
        retries = int(self.cfg.get("execution.retries"))
        for res in gate_results:
            if not res.approved:
                continue
            order = res.order
            attempt = 0
            remaining = order.qty
            while remaining > 0 and attempt <= retries:
                # A cloud run must end before QCA moves its command to the background (300 s): an agent may then
                # end the session mid-order (23 Nov). Once the run's time for fills is used, the order waits for
                # the next run; nothing filled, so its order key stays free.
                wait = cancel_after if self.fill_deadline is None else min(cancel_after, self.fill_deadline - time.monotonic())
                if wait <= 0:
                    self.journal.decision(
                        session_date=session_date,
                        actor="ExecutionTrader",
                        action="order_deferred",
                        reason="this run's time for fills is used up; the next run tries again",
                        symbol=order.symbol,
                        rule="execution.run_time_limit",
                        outcome="deferred",
                    )
                    return fills
                self.broker.fill_wait = wait  # the Moomoo client waits this long for a fill; other brokers ignore it
                attempt += 1
                working = replace(order, qty=remaining)
                self._checkpoint("approved_intent", state, {
                    "symbol": working.symbol, "side": working.side.value, "qty": working.qty,
                    "limit_price": working.limit_price, "intent": working.intent.value,
                    "session": session_date.isoformat(), "attempt": attempt,
                    "position_cycle": working.position_cycle,
                    "order_key": working.idempotency_key(session_date),
                })
                try:
                    fill = self.broker.place_order(working, session_date)
                except ExecutionSafetyError:
                    raise
                except Exception as exc:  # broker errors are counted, never swallowed silently
                    if self.checkpoint is not None:
                        raise ExecutionSafetyError("broker submission outcome uncertain; human recovery required") from None
                    state.day_order_errors += 1
                    self.journal.decision(
                        session_date=session_date,
                        actor="ExecutionTrader",
                        action="order_error",
                        reason=str(exc),
                        symbol=order.symbol,
                        rule="execution.order_error",
                        outcome="error",
                    )
                    break
                if fill is None:
                    # Handbook §8: an unfilled balance stays pending until cancelled.
                    self.broker.cancel_order(working, session_date)
                    self.journal.decision(
                        session_date=session_date,
                        actor="ExecutionTrader",
                        action="order_cancel",
                        reason=f"no fill within {wait:.0f}s",
                        symbol=order.symbol,
                        rule="execution.cancel_after",
                        outcome="cancelled",
                    )
                    self._checkpoint("cancelled", state)
                    self.sleep(0)
                    continue
                fills.append(fill)
                ledger.apply(fill)
                state.day_orders_executed += 1
                self.journal.fill(fill, session_date)
                self._apply_to_state(state, fill, session_date)
                remaining -= fill.qty
                self._checkpoint("fill_recorded", state, {"remaining": remaining})
                if remaining > 0:
                    self.journal.decision(
                        session_date=session_date,
                        actor="ExecutionTrader",
                        action="partial_fill",
                        reason=f"{fill.qty} of {order.qty} filled; residual {remaining} retried once",
                        symbol=order.symbol,
                        rule="competition_rules.matching",
                        outcome="partial",
                    )
                    self.broker.cancel_order(working, session_date)
                    self._checkpoint("cancelled", state)
        return fills

    def _apply_to_state(self, state: StrategyState, fill: Fill, session_date: date) -> None:
        holding = state.holdings.get(fill.symbol)
        if fill.side.value == "buy":
            if holding is None:
                state.holdings[fill.symbol] = Holding(
                    symbol=fill.symbol,
                    qty=fill.qty,
                    entry_price=fill.price,
                    entry_date=session_date,
                    highest_close=fill.price,
                    sleeve=fill.sleeve,
                )
            else:
                total = holding.entry_price * holding.qty + fill.notional
                holding.qty += fill.qty
                holding.entry_price = total / holding.qty if holding.qty else fill.price
                holding.highest_close = max(holding.highest_close, fill.price)
        elif holding is not None:
            holding.qty -= fill.qty
            if holding.qty <= 0:
                state.holdings.pop(fill.symbol, None)
            if fill.symbol == self.cfg.universe["hedge_instrument"]:
                state.hedge_cum_pnl += (fill.price - holding.entry_price) * fill.qty
