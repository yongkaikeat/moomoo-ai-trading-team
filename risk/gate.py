"""Pre-trade gate. No gate approval = no order.

Every competition rule from the handbook and every stricter internal limit is a
named check. The gate is a pure function of an order, a book and a context, so a
test can drive each rule in isolation, and `logs/decisions.jsonl` can record the
full check list for every order.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Iterable

from broker.types import Account, Intent, Order, Quote, Side
from settings import Config


@dataclass
class Book:
    """Working copy of cash, quantities and prices used to test a candidate order."""

    cash: float
    nav: float
    qty: dict[str, int] = field(default_factory=dict)
    prices: dict[str, float] = field(default_factory=dict)

    def copy(self) -> "Book":
        return Book(self.cash, self.nav, dict(self.qty), dict(self.prices))

    def price(self, symbol: str) -> float:
        return self.prices.get(symbol, 0.0)

    def value(self, symbol: str) -> float:
        return self.qty.get(symbol, 0) * self.price(symbol)

    def weight(self, symbol: str) -> float:
        return self.value(symbol) / self.nav if self.nav > 0 else 0.0

    @property
    def gross(self) -> float:
        return sum(abs(self.value(s)) for s in self.qty)

    @property
    def open_positions(self) -> int:
        return sum(1 for s, q in self.qty.items() if q != 0)

    def apply(self, order: Order, fill_price: float | None = None) -> "Book":
        book = self.copy()
        price = fill_price if fill_price is not None else order.limit_price
        signed = order.qty if order.side is Side.BUY else -order.qty
        book.qty[order.symbol] = book.qty.get(order.symbol, 0) + signed
        book.cash -= signed * price
        book.prices[order.symbol] = price
        if book.qty[order.symbol] == 0:
            book.qty.pop(order.symbol, None)
        return book


@dataclass(frozen=True)
class Check:
    id: str
    name: str
    passed: bool
    detail: str
    source: str  # "handbook" | "internal"

    def as_dict(self) -> dict:
        return {
            "check": self.id,
            "name": self.name,
            "passed": self.passed,
            "detail": self.detail,
            "source": self.source,
        }


@dataclass(frozen=True)
class GateContext:
    session_date: date
    now_et: datetime
    account: Account
    quotes: dict[str, Quote]
    book: Book
    orders_executed_today: int = 0
    orders_planned_today: int = 0
    existing_order_keys: frozenset[str] = frozenset()
    ledger_qty: dict[str, int] | None = None
    kill_switch_active: bool = False
    entries_blocked: bool = False
    halted: bool = False
    order_error_count: int = 0
    peak_nav: float | None = None
    correlation_gross_cap: float | None = None
    position_cycles: dict[str, int] = field(default_factory=dict)

    def quote_age(self, symbol: str) -> float | None:
        quote = self.quotes.get(symbol)
        if quote is None:
            return None
        return quote.age_seconds(self.now_et)


@dataclass(frozen=True)
class GateResult:
    order: Order
    checks: tuple[Check, ...]
    book_after: Book

    @property
    def approved(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def vetoes(self) -> tuple[Check, ...]:
        return tuple(c for c in self.checks if not c.passed)

    def as_dict(self) -> dict:
        return {
            "approved": self.approved,
            "vetoes": [c.id for c in self.vetoes],
            "checks": [c.as_dict() for c in self.checks],
        }


def _parse_hhmm(value: str) -> time:
    hh, mm = value.split(":")
    return time(int(hh), int(mm))


def within_session(now_et: datetime, cfg: Config) -> bool:
    start = _parse_hhmm(cfg.get("internal.session_window_et")[0])
    end = _parse_hhmm(cfg.get("internal.session_window_et")[1])
    return start <= now_et.time().replace(tzinfo=None) <= end


def check_order(order: Order, ctx: GateContext, cfg: Config) -> GateResult:
    checks: list[Check] = []

    def add(cid: str, name: str, passed: bool, detail: str, source: str) -> None:
        checks.append(Check(cid, name, passed, detail, source))

    rules = cfg.rules
    internal = cfg.internal
    book = ctx.book
    post = book.apply(order)

    # ---------------------------------------------------------- account safety
    add(
        "A1", "account is paper", ctx.account.is_paper,
        f"environment={ctx.account.environment!r}", "handbook",
    )
    competition_ok = (not cfg.get("account.require_competition_account")) or ctx.account.is_competition_account(
        cfg.get("account.competition_account_label")
    )
    add(
        "A2", "account is the competition paper account", competition_ok,
        f"label={ctx.account.account_label!r}", "handbook",
    )
    kill_ok = (not ctx.kill_switch_active) or order.intent is Intent.CLOSE
    add(
        "A3", "kill switch clear (closes still allowed)", kill_ok,
        "kill switch active: only sell-to-close is permitted" if ctx.kill_switch_active else "clear",
        "internal",
    )
    halt_ok = (not ctx.halted) or order.intent is Intent.CLOSE
    add("A4", "not halted", halt_ok, "halted: flatten only" if ctx.halted else "clear", "internal")

    if ctx.ledger_qty is not None:
        # Session-level precondition: the broker snapshot must match the ledger rebuilt
        # from fills. Deliberately compared against the account, not the working book,
        # because the working book already contains this plan's earlier orders.
        broker_qty = {s: p.qty for s, p in ctx.account.positions.items() if p.qty}
        mismatch = {
            s: (broker_qty.get(s, 0), ctx.ledger_qty.get(s, 0))
            for s in set(broker_qty) | set(ctx.ledger_qty)
            if broker_qty.get(s, 0) != ctx.ledger_qty.get(s, 0)
        }
        add(
            "A5", "broker positions match the ledger", not mismatch,
            f"mismatch {mismatch}" if mismatch else "in sync", "internal",
        )

    # ------------------------------------------------------------- instrument
    tradable = order.symbol in set(cfg.trading_symbols)
    add("O1", "instrument is in the eligible ETF universe", tradable, order.symbol, "handbook")
    add(
        "O2", "buy-to-open / sell-to-close only", order.side is Side.BUY or order.intent is not Intent.OPEN,
        f"{order.side.value}/{order.intent.value}", "internal",
    )
    if order.side is Side.SELL:
        closes_only = order.qty <= max(0, book.qty.get(order.symbol, 0))
        add(
            "O2b", "sell does not exceed the long position (no short)", closes_only,
            f"sell {order.qty} vs held {max(0, book.qty.get(order.symbol, 0))}", "internal",
        )
    add(
        "O3", "limit order only", order.limit_price > 0,
        f"limit={order.limit_price:.2f}", "internal",
    )
    add(
        "O4", "inside the execution window", within_session(ctx.now_et, cfg),
        f"{ctx.now_et.strftime('%H:%M')} ET vs "
        f"{internal['session_window_et'][0]}-{internal['session_window_et'][1]}", "internal",
    )

    # ---------------------------------------------------------------- pricing
    age = ctx.quote_age(order.symbol)
    max_age = float(cfg.get("account.max_quote_age_seconds"))
    add(
        "O5", "quote is fresh", age is not None and age <= max_age,
        "no quote" if age is None else f"age {age:.0f}s (max {max_age:.0f}s)", "internal",
    )
    quote = ctx.quotes.get(order.symbol)
    band = float(internal["price_band_bps_from_mid"]) / 10_000
    if quote is not None and quote.mid > 0:
        deviation = (order.limit_price - quote.mid) / quote.mid
        allowed = (order.side is Side.BUY and deviation <= band) or (
            order.side is Side.SELL and deviation >= -band
        )
        detail = f"limit {order.limit_price:.4f} vs mid {quote.mid:.4f} ({deviation * 10_000:+.1f} bps)"
    else:
        allowed = False
        detail = "no mid price"
    add("O6", "limit within the price band of mid", allowed, detail, "internal")

    add(
        "O7", "whole shares", isinstance(order.qty, int),
        f"qty={order.qty}", "internal",
    )
    min_notional = float(internal["min_order_notional_usd"])
    add(
        "O8", "minimum order notional", order.notional >= min_notional,
        f"notional {order.notional:,.0f} vs {min_notional:,.0f}", "internal",
    )

    # ------------------------------------------------------------ eligibility
    if order.side is Side.BUY:
        price = quote.last if quote else None
        min_price = float(rules["min_share_price_usd"])
        add(
            "C1", "share price floor", price is not None and price >= min_price,
            "no price" if price is None else f"{price:.2f} >= {min_price:.2f}", "handbook",
        )
        caps = cfg.get("eligibility.reference_market_cap_usd")
        cap = caps.get(order.symbol)
        min_cap = float(rules["min_market_cap_usd"])
        add(
            "C2", "market cap / AUM floor", cap is not None and cap >= min_cap,
            "unverified" if cap is None else f"{cap:,.0f} >= {min_cap:,.0f}", "handbook",
        )

    # ------------------------------------------------------- exposure ceilings
    if order.side is Side.BUY:
        weight_after = post.weight(order.symbol)
        handbook_cap = float(rules["max_single_asset_pct_nav"])
        add(
            "E1", f"single asset <= {handbook_cap:.0%} NAV",
            weight_after <= handbook_cap + 1e-9,
            f"{order.symbol} would be {weight_after:.2%}", "handbook",
        )
        internal_cap = float(internal["max_single_asset_pct_nav"])
        add(
            "E2", f"single asset <= {internal_cap:.0%} NAV (internal)",
            weight_after <= internal_cap + 1e-9,
            f"{order.symbol} would be {weight_after:.2%}", "internal",
        )
        if order.sleeve == "hedge":
            hedge_cap = float(cfg.get("hedge_sleeve.max_weight_pct_nav"))
            add(
                "E3", f"hedge sleeve <= {hedge_cap:.0%} NAV", weight_after <= hedge_cap + 1e-9,
                f"{order.symbol} would be {weight_after:.2%}", "internal",
            )
        max_positions = int(rules["max_open_positions"])
        new_position = post.qty.get(order.symbol, 0) > 0 and book.qty.get(order.symbol, 0) == 0
        add(
            "E4", f"open positions <= {max_positions}", not new_position or post.open_positions <= max_positions,
            f"{post.open_positions} positions", "handbook",
        )
        max_internal = int(internal["max_positions"])
        add(
            "E5", f"open positions <= {max_internal} (internal)",
            not new_position or post.open_positions <= max_internal,
            f"{post.open_positions} positions", "internal",
        )

    add(
        "E6", "gross exposure <= 100% NAV",
        (post.gross / post.nav if post.nav > 0 else 1.0) <= 1.0 + 1e-9,
        f"{post.gross / post.nav:.2%}" if post.nav > 0 else "no NAV", "internal",
    )
    if ctx.correlation_gross_cap is not None:
        add(
            "E7", "gross respects the correlation guard cap",
            (post.gross / post.nav if post.nav > 0 else 1.0) <= ctx.correlation_gross_cap + 1e-9,
            f"cap {ctx.correlation_gross_cap:.0%}", "internal",
        )

    # ------------------------------------------------------------------- cash
    cash_ok = post.cash >= -1e-9
    add(
        "K1", "cash never negative (no margin)", cash_ok,
        f"cash {post.cash:,.2f} after order (not buying power)", "handbook",
    )

    # ---------------------------------------------------------------- counting
    handbook_orders = int(rules["max_executed_orders_per_day"])
    add(
        "N1", f"executed orders this day <= {handbook_orders}",
        ctx.orders_executed_today + 1 <= handbook_orders,
        f"{ctx.orders_executed_today + 1} of {handbook_orders}", "handbook",
    )
    internal_orders = int(internal["min_executed_orders_per_day_cap"])
    add(
        "N2", f"executed orders this day <= {internal_orders} (internal)",
        ctx.orders_executed_today + 1 <= internal_orders,
        f"{ctx.orders_executed_today + 1} of {internal_orders}", "internal",
    )

    # ------------------------------------------------------------- behavioural
    entries_blocked = ctx.entries_blocked and order.side is Side.BUY
    add(
        "R1", "new entries permitted", not entries_blocked,
        "entries blocked (consecutive stop-outs or daily loss)" if entries_blocked else "permitted",
        "internal",
    )
    max_errors = int(cfg.get("risk.kill_switch.max_order_errors_per_run"))
    add(
        "R2", "order error burst below limit", ctx.order_error_count < max_errors,
        f"{ctx.order_error_count} errors (max {max_errors - 1})", "internal",
    )
    key = order.idempotency_key(ctx.session_date)
    expected_cycle = ctx.position_cycles.get(order.symbol, 0)
    cycle_verified = order.position_cycle == expected_cycle and (
        order.position_cycle == 0 or ctx.ledger_qty is not None
    )
    add(
        "R3", "idempotency key unused for verified position cycle",
        cycle_verified and key not in ctx.existing_order_keys,
        f"{key}; cycle={order.position_cycle}, ledger_cycle={expected_cycle}", "internal",
    )

    return GateResult(order=order, checks=tuple(checks), book_after=post)


def check_plan(orders: Iterable[Order], ctx: GateContext, cfg: Config) -> list[Check]:
    """Plan-level checks that cannot be expressed as a single order."""
    orders = list(orders)
    book = ctx.book
    for order in orders:
        book = book.apply(order)
    checks: list[Check] = []

    hedge_symbol = cfg.universe["hedge_instrument"]
    defensive = set(cfg.universe["defensive_eligible"])
    # SH may sit alongside defensive bonds/gold/cash proxies, never alongside an
    # equity ETF (handbook: hedge sleeve rule, docs/STRATEGY.md).
    equity_held = {
        s for s, q in book.qty.items() if q > 0 and s != hedge_symbol and s not in defensive
    }
    hedge_held = book.qty.get(hedge_symbol, 0) > 0
    checks.append(
        Check(
            "P1",
            "hedge and equity ETFs are never held together",
            not (hedge_held and equity_held),
            f"hedge={hedge_held} equity={sorted(equity_held)}",
            "internal",
        )
    )

    # The organisers' rule is a plain count of distinct tickers held, so the hedge
    # sleeve counts like any other position (COMPETITION_RULES D5). Excluding SH was
    # our own reading, and it let a risk-off book hold SH alone and still pass. The
    # planner now pads such a book to the floor with SGOV then IEF, so counting SH
    # cannot make the hedge sleeve impossible to hold: only an empty book fails.
    allocation = {s: q for s, q in book.qty.items() if q > 0}
    invested = bool(allocation)
    min_tickers = int(cfg.get("internal.min_distinct_tickers_when_invested"))
    distinct = len(allocation)
    checks.append(
        Check(
            "P2",
            f"at least {min_tickers} distinct tickers when invested",
            (not invested) or distinct >= min_tickers,
            f"{distinct} distinct ticker(s) held={invested} {sorted(allocation)}",
            "handbook",
        )
    )

    gross_ok = book.nav <= 0 or book.gross / book.nav <= 1.0 + 1e-9
    checks.append(
        Check("P3", "plan gross <= 100% NAV", gross_ok,
              f"{book.gross / book.nav:.2%}" if book.nav > 0 else "no NAV", "internal")
    )
    checks.append(
        Check("P4", "plan leaves cash >= 0", book.cash >= -1e-9, f"{book.cash:,.2f}", "handbook")
    )
    return checks


def run(orders: Iterable[Order], ctx: GateContext, cfg: Config) -> tuple[list[GateResult], Book]:
    """Gate a plan in sequence, threading the working book through each order."""
    results: list[GateResult] = []
    book = ctx.book.copy()
    executed = ctx.orders_executed_today
    keys = set(ctx.existing_order_keys)
    for order in orders:
        local_ctx = GateContext(
            session_date=ctx.session_date,
            now_et=ctx.now_et,
            account=ctx.account,
            quotes=ctx.quotes,
            book=book,
            orders_executed_today=executed,
            orders_planned_today=ctx.orders_planned_today,
            existing_order_keys=frozenset(keys),
            ledger_qty=ctx.ledger_qty,
            kill_switch_active=ctx.kill_switch_active,
            entries_blocked=ctx.entries_blocked,
            halted=ctx.halted,
            order_error_count=ctx.order_error_count,
            peak_nav=ctx.peak_nav,
            correlation_gross_cap=ctx.correlation_gross_cap,
            position_cycles=ctx.position_cycles,
        )
        result = check_order(order, local_ctx, cfg)
        results.append(result)
        if result.approved:
            book = result.book_after
            executed += 1
            keys.add(order.idempotency_key(ctx.session_date))
    return results, book


def summarize(results: Iterable[GateResult], plan_checks: Iterable[Check]) -> dict:
    results = list(results)
    plan_checks = list(plan_checks)
    return {
        "orders": len(results),
        "approved": sum(1 for r in results if r.approved),
        "vetoed": sum(1 for r in results if not r.approved),
        "plan_checks": [c.as_dict() for c in plan_checks],
        "plan_approved": all(c.passed for c in plan_checks),
    }
