"""Value types shared by the strategy, risk and broker layers.

Deliberately dependency-free: the whole deterministic core is stdlib only, so a
Cloud Agent container needs nothing beyond Python and PyYAML for config.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Iterable


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"


class Intent(str, Enum):
    OPEN = "open"      # buy-to-open
    CLOSE = "close"    # sell-to-close
    HEDGE = "hedge"    # buy-to-open on the hedge sleeve (still a long)


PAPER_ENVIRONMENTS = frozenset({"paper", "simulate", "simulated", "papertrade", "virtual"})


@dataclass(frozen=True)
class Bar:
    day: date
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    def __post_init__(self) -> None:
        if self.high < self.low:
            raise ValueError(f"{self.day}: high < low")
        if not (self.low - 1e-9 <= self.close <= self.high + 1e-9):
            raise ValueError(f"{self.day}: close outside [low, high]")


@dataclass(frozen=True)
class Quote:
    symbol: str
    bid: float
    ask: float
    last: float
    ts: datetime

    @property
    def mid(self) -> float:
        if self.bid > 0 and self.ask > 0:
            return (self.bid + self.ask) / 2.0
        return self.last

    def age_seconds(self, now: datetime) -> float:
        return (now - self.ts).total_seconds()


@dataclass(frozen=True)
class Position:
    symbol: str
    qty: int
    avg_price: float
    last_price: float | None = None

    @property
    def price(self) -> float:
        return self.last_price if self.last_price is not None else self.avg_price

    @property
    def market_value(self) -> float:
        return self.qty * self.price

    @property
    def unrealized_pnl(self) -> float:
        return self.qty * (self.price - self.avg_price)

    def with_price(self, price: float) -> "Position":
        return Position(self.symbol, self.qty, self.avg_price, price)


@dataclass
class Account:
    """A broker snapshot. `nav` is total account assets; `cash` is settled cash."""

    nav: float
    cash: float
    buying_power: float
    environment: str
    account_label: str
    positions: dict[str, Position] = field(default_factory=dict)
    as_of: datetime | None = None

    @property
    def is_paper(self) -> bool:
        return self.environment.strip().lower() in PAPER_ENVIRONMENTS

    def is_competition_account(self, expected_label: str) -> bool:
        label = (self.account_label or "").strip().lower()
        expected = (expected_label or "").strip().lower()
        if not label or not expected:
            return False
        # The broker appends a suffix ("... VC", "... 01"); match on the core name.
        core = expected.split(" vc")[0].split(" account ")[0]
        return label.startswith(core) or core in label

    @property
    def gross_exposure(self) -> float:
        return sum(abs(p.market_value) for p in self.positions.values())

    def position(self, symbol: str) -> Position | None:
        return self.positions.get(symbol)

    def qty(self, symbol: str) -> int:
        pos = self.positions.get(symbol)
        return pos.qty if pos else 0


@dataclass(frozen=True)
class Order:
    """A single whole-share limit order. Never resized downstream."""

    symbol: str
    side: Side
    qty: int
    limit_price: float
    intent: Intent
    reason: str
    sleeve: str = "core"
    tag: str = ""
    position_cycle: int = 0

    def __post_init__(self) -> None:
        if type(self.position_cycle) is not int or self.position_cycle < 0:
            raise ValueError("position cycle must be a nonnegative integer")
        if self.qty <= 0:
            raise ValueError(f"{self.symbol}: order quantity must be positive")
        if self.limit_price <= 0:
            raise ValueError(f"{self.symbol}: limit price must be positive")

    @property
    def notional(self) -> float:
        return self.qty * self.limit_price

    @property
    def signed_notional(self) -> float:
        return self.notional if self.side is Side.BUY else -self.notional

    def idempotency_key(self, session_date: date) -> str:
        base = f"{session_date.isoformat()}:{self.symbol}:{self.side.value}"
        return f"{base}:cycle{self.position_cycle}" if self.position_cycle else base


@dataclass(frozen=True)
class Fill:
    order_key: str
    symbol: str
    side: Side
    qty: int
    price: float
    ts: datetime
    fees: float = 0.0
    sleeve: str = "core"
    reason: str = ""

    @property
    def notional(self) -> float:
        return self.qty * self.price


@dataclass(frozen=True)
class StopOrder:
    """Broker-side protective stop, placed after a fill when the MCP supports it."""

    symbol: str
    qty: int
    stop_price: float
    reference_order: str


def fees_for(fill_qty: int, side: Side, fees_cfg: dict) -> float:
    """Handbook §9 virtual fee schedule for stocks/ETFs."""
    commission = float(fees_cfg.get("commission_usd", 0.0))
    platform = float(fees_cfg.get("platform_fee_usd_per_order", 0.0))
    per_share = float(fees_cfg.get("activity_fee_usd_per_share_sold", 0.0))
    cap = float(fees_cfg.get("activity_fee_cap_usd_per_trade", 0.0))
    activity = min(fill_qty * per_share, cap) if side is Side.SELL else 0.0
    return commission + platform + activity


def bars_from_rows(rows: Iterable[tuple[date, float, float, float, float, float]]) -> list[Bar]:
    return [Bar(*row) for row in rows]


def closes(bars: Iterable[Bar]) -> list[float]:
    return [b.close for b in bars]
