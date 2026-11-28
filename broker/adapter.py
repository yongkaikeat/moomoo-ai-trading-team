"""Broker adapter interface.

The Moomoo MCP is discovered in Phase 0, never assumed. An adapter declares which
capabilities it actually has; anything the design needs but the MCP lacks is a
blocking question, not something to improvise around.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol, Sequence

from broker.types import Account, Bar, Fill, Order, Quote


class Capability:
    QUOTES = "quotes"
    DAILY_BARS = "daily_bars"
    ACCOUNT = "account"
    POSITIONS = "positions"
    PLACE_ORDER = "place_order"
    CANCEL_ORDER = "cancel_order"
    OPEN_ORDERS = "open_orders"
    STOP_ORDER = "stop_order"
    FILLS_HISTORY = "fills_history"
    NEWS = "news"  # read-only market news, for the pre-market research (tools/news.py)
    ECONOMIC_CALENDAR = "economic_calendar"

    REQUIRED = (QUOTES, DAILY_BARS, ACCOUNT, PLACE_ORDER, CANCEL_ORDER)
    NICE_TO_HAVE = (OPEN_ORDERS, STOP_ORDER, FILLS_HISTORY)


@dataclass(frozen=True)
class Capabilities:
    name: str
    supported: frozenset[str]
    tool_map: dict[str, str] = field(default_factory=dict)
    rate_limit_per_min: int | None = None
    paper_flag_field: str = ""
    account_label_field: str = ""
    notes: tuple[str, ...] = ()

    def has(self, capability: str) -> bool:
        return capability in self.supported

    def missing_required(self) -> list[str]:
        return [c for c in Capability.REQUIRED if c not in self.supported]

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "supported": sorted(self.supported),
            "missing_required": self.missing_required(),
            "missing_optional": [c for c in Capability.NICE_TO_HAVE if c not in self.supported],
            "tool_map": dict(self.tool_map),
            "rate_limit_per_min": self.rate_limit_per_min,
            "paper_flag_field": self.paper_flag_field,
            "account_label_field": self.account_label_field,
            "notes": list(self.notes),
        }


class BrokerError(RuntimeError):
    """Any broker-side failure. Counted by the order-error kill-switch trigger."""


class ExecutionSafetyError(BrokerError):
    """Durability or an uncertain broker outcome requires an immediate run stop."""


class BrokerAdapter(Protocol):
    @property
    def capabilities(self) -> Capabilities: ...

    def quotes(self, symbols: Sequence[str]) -> dict[str, Quote]: ...

    def daily_bars(self, symbols: Sequence[str], lookback_sessions: int) -> dict[str, list[Bar]]: ...

    def account(self) -> Account: ...

    def place_order(self, order: Order, session_date: date) -> Fill | None: ...

    def cancel_order(self, order: Order, session_date: date) -> bool: ...

    def open_orders(self) -> list[dict[str, Any]]: ...


def require_capabilities(adapter: BrokerAdapter) -> None:
    missing = adapter.capabilities.missing_required()
    if missing:
        raise BrokerError(
            "MCP is missing capabilities required by this design: "
            f"{', '.join(missing)}. Stop and ask before building around them."
        )
