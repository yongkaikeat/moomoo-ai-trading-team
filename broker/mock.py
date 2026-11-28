"""In-memory broker for dry runs and tests.

Deterministic by construction: fills happen only when the limit is marketable
against the supplied quote, and the fill ratio is an explicit argument rather than
a random draw.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Sequence

from broker.adapter import Capabilities, Capability
from broker.types import Account, Bar, Fill, Order, Position, Quote, Side, fees_for
from settings import Config

DEFAULT_FEE_CFG = {
    "commission_usd": 0.0,
    "platform_fee_usd_per_order": 0.99,
    "activity_fee_usd_per_share_sold": 0.000166,
    "activity_fee_cap_usd_per_trade": 8.30,
}


@dataclass
class MockBroker:
    """A scripted paper broker. Never touches the network."""

    cfg: Config
    bars: dict[str, list[Bar]] = field(default_factory=dict)
    quotes_by_symbol: dict[str, Quote] = field(default_factory=dict)
    cash: float = 100_000.0
    qty: dict[str, int] = field(default_factory=dict)
    avg_price: dict[str, float] = field(default_factory=dict)
    environment: str = "paper"
    label: str = "Moomoo x Qoder AI Paper Trading Agent Challenge"
    fill_ratio: float = 1.0
    reject_symbols: frozenset[str] = frozenset()
    fills: list[Fill] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)

    # ------------------------------------------------------------ capabilities
    @property
    def capabilities(self) -> Capabilities:
        return Capabilities(
            name="mock",
            supported=frozenset(
                {
                    Capability.QUOTES,
                    Capability.DAILY_BARS,
                    Capability.ACCOUNT,
                    Capability.POSITIONS,
                    Capability.PLACE_ORDER,
                    Capability.CANCEL_ORDER,
                    Capability.OPEN_ORDERS,
                }
            ),
            tool_map={},
            notes=("in-memory broker used for dry runs and tests",),
        )

    # ------------------------------------------------------------------ market
    def set_bars(self, bars: dict[str, list[Bar]]) -> None:
        self.bars = {s: list(b) for s, b in bars.items()}
        self.set_quotes({s: b[-1].close for s, b in bars.items() if b})

    def set_quotes(self, prices: dict[str, float], spread_bps: float = 2.0, ts: datetime | None = None) -> None:
        stamp = ts or datetime.combine(date.today(), datetime.min.time()).replace(hour=10)
        for symbol, price in prices.items():
            half = price * spread_bps / 20_000.0
            self.quotes_by_symbol[symbol] = Quote(
                symbol=symbol,
                bid=round(price - half, 4),
                ask=round(price + half, 4),
                last=price,
                ts=stamp,
            )

    def quotes(self, symbols: Sequence[str]) -> dict[str, Quote]:
        return {s: self.quotes_by_symbol[s] for s in symbols if s in self.quotes_by_symbol}

    def daily_bars(self, symbols: Sequence[str], lookback_sessions: int) -> dict[str, list[Bar]]:
        return {s: self.bars.get(s, [])[-lookback_sessions:] for s in symbols if s in self.bars}

    # ----------------------------------------------------------------- account
    def _price(self, symbol: str) -> float:
        quote = self.quotes_by_symbol.get(symbol)
        if quote:
            return quote.last
        bars = self.bars.get(symbol)
        return bars[-1].close if bars else self.avg_price.get(symbol, 0.0)

    def account(self) -> Account:
        positions = {
            s: Position(s, q, self.avg_price.get(s, self._price(s)), self._price(s))
            for s, q in self.qty.items()
            if q
        }
        nav = self.cash + sum(p.market_value for p in positions.values())
        return Account(
            nav=nav,
            cash=self.cash,
            buying_power=self.cash,
            environment=self.environment,
            account_label=self.label,
            positions=positions,
            as_of=datetime.now(),
        )

    # ------------------------------------------------------------------ orders
    def place_order(self, order: Order, session_date: date) -> Fill | None:
        if order.symbol in self.reject_symbols:
            raise RuntimeError(f"broker rejected {order.symbol}")
        quote = self.quotes_by_symbol.get(order.symbol)
        if quote is None:
            raise RuntimeError(f"no quote for {order.symbol}")
        marketable = (
            order.side is Side.BUY and order.limit_price >= quote.ask
        ) or (order.side is Side.SELL and order.limit_price <= quote.bid)
        if not marketable:
            return None
        qty = order.qty if self.fill_ratio >= 1 else max(1, int(order.qty * self.fill_ratio))
        qty = min(qty, order.qty)
        price = quote.ask if order.side is Side.BUY else quote.bid
        fee_cfg = self.cfg.fees if self.cfg else DEFAULT_FEE_CFG
        fill = Fill(
            order_key=order.idempotency_key(session_date),
            symbol=order.symbol,
            side=order.side,
            qty=qty,
            price=price,
            ts=datetime.combine(session_date, datetime.min.time()).replace(hour=10),
            fees=fees_for(qty, order.side, fee_cfg),
            sleeve=order.sleeve,
            reason=order.reason,
        )
        previous = self.qty.get(order.symbol, 0)
        signed = qty if order.side is Side.BUY else -qty
        new_qty = previous + signed
        if order.side is Side.BUY and previous >= 0:
            total = self.avg_price.get(order.symbol, 0.0) * previous + price * qty
            self.avg_price[order.symbol] = total / new_qty if new_qty else 0.0
        elif new_qty <= 0:
            self.avg_price.pop(order.symbol, None)
        self.qty[order.symbol] = new_qty
        if new_qty == 0:
            self.qty.pop(order.symbol, None)
        self.cash -= signed * price
        self.cash -= fill.fees
        self.fills.append(fill)
        return fill

    def cancel_order(self, order: Order, session_date: date) -> bool:
        self.cancelled.append(order.idempotency_key(session_date))
        return True

    def open_orders(self) -> list[dict[str, Any]]:
        return []

    # ------------------------------------------------------------------ helper
    def mark_to(self, prices: dict[str, float]) -> None:
        self.set_quotes(prices)
