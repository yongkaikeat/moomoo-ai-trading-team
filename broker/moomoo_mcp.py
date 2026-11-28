"""Moomoo MCP adapter.

Phase 0 rule: do not guess APIs. This adapter is driven by a *discovered* tool map
(`agent_config/mcp_tools.json`) and a caller-supplied `call(tool_name, arguments)`
function, which the Qoder Cloud Agent session provides. If the map is missing, the
adapter refuses to trade rather than inventing tool names or payload shapes.

Nothing here stores credentials: the MCP OAuth credential lives in a Vault and is
attached to the session by the platform.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Sequence

from broker.adapter import BrokerError, Capabilities, Capability
from broker.types import Account, Bar, Fill, Order, Position, Quote, Side, fees_for
from settings import Config

TOOL_MAP_PATH = Path("agent_config/mcp_tools.json")
# Every order remark is this prefix plus the order's idempotency key; reconciliation strips it.
REMARK_PREFIX = "qoder:"

# Logical capability -> the request/response field names we were able to verify.
DEFAULT_FIELDS = {
    "paper_flag": ("trd_env", "trade_env", "environment", "env_type"),
    "account_label": ("account_label", "acc_name", "account_name", "name"),
    "nav": ("total_assets", "net_assets", "nav", "total_asset"),
    "cash": ("cash", "available_cash", "cash_withdrawable"),
    "qty": ("qty", "quantity", "position_qty"),
    "cost_price": ("cost_price", "average_cost", "avg_price"),
    "bid": ("bid_price", "bid"),
    "ask": ("ask_price", "ask"),
    "last": ("last_price", "last", "price"),
    "open": ("open", "open_price"),
    "high": ("high", "high_price"),
    "low": ("low", "low_price"),
    "close": ("close", "close_price", "last_price"),
    "volume": ("volume", "vol"),
    "time": ("time", "timestamp", "update_time"),
}


def _pick(payload: dict, keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return default


@dataclass
class MoomooMcpBroker:
    """Thin, defensive wrapper over the discovered Moomoo MCP tools."""

    cfg: Config
    call: Callable[[str, dict], Any]
    tool_map: dict[str, str]
    trade_password_field: str = ""

    # ------------------------------------------------------------ capabilities
    @property
    def capabilities(self) -> Capabilities:
        supported = set()
        for capability, tool in self.tool_map.items():
            if tool:
                supported.add(capability)
        if Capability.POSITIONS not in supported and Capability.ACCOUNT in supported:
            supported.add(Capability.POSITIONS)
        return Capabilities(
            name="moomoo-mcp",
            supported=frozenset(supported),
            tool_map=dict(self.tool_map),
            rate_limit_per_min=self.tool_map.get("rate_limit_per_min"),
            paper_flag_field=",".join(DEFAULT_FIELDS["paper_flag"]),
            account_label_field=",".join(DEFAULT_FIELDS["account_label"]),
            notes=("tool names and payload fields come from agent_config/mcp_tools.json",),
        )

    def _tool(self, capability: str) -> str:
        tool = self.tool_map.get(capability)
        if not tool:
            raise BrokerError(f"MCP tool for '{capability}' was not discovered; refusing to guess")
        return tool

    # ------------------------------------------------------------------ market
    def quotes(self, symbols: Sequence[str]) -> dict[str, Quote]:
        payload = self.call(self._tool(Capability.QUOTES), {"symbols": list(symbols)})
        rows = payload.get("data", payload) if isinstance(payload, dict) else payload
        if isinstance(rows, dict):
            rows = [rows]
        quotes: dict[str, Quote] = {}
        now = datetime.now().astimezone()
        for row in rows or []:
            symbol = _pick(row, ("symbol", "code", "ticker"))
            if not symbol:
                continue
            quotes[symbol] = Quote(
                symbol=symbol,
                bid=float(_pick(row, DEFAULT_FIELDS["bid"], 0.0) or 0.0),
                ask=float(_pick(row, DEFAULT_FIELDS["ask"], 0.0) or 0.0),
                last=float(_pick(row, DEFAULT_FIELDS["last"], 0.0) or 0.0),
                ts=now,
            )
        missing = [s for s in symbols if s not in quotes]
        if missing:
            raise BrokerError(f"no quote returned for {missing}")
        return quotes

    def daily_bars(self, symbols: Sequence[str], lookback_sessions: int) -> dict[str, list[Bar]]:
        tool = self._tool(Capability.DAILY_BARS)
        out: dict[str, list[Bar]] = {}
        for symbol in symbols:
            payload = self.call(tool, {"symbol": symbol, "limit": lookback_sessions})
            rows = payload.get("data", payload) if isinstance(payload, dict) else payload
            bars: list[Bar] = []
            for row in rows or []:
                day = _pick(row, ("date", "time_key", "time", "day"))
                if isinstance(day, str):
                    day = date.fromisoformat(day[:10])
                if not isinstance(day, date):
                    raise BrokerError(f"{symbol}: unparsable bar date {day!r}")
                o, h, l, c = (float(_pick(row, DEFAULT_FIELDS[k])) for k in ("open", "high", "low", "close"))
                if (max(h, o, c), min(l, o, c)) != (h, l):
                    # 24 Nov 16:00 ET: Moomoo's daily bar had a close outside its own high and low, Bar refused it
                    # and the run stopped holding the store lock. A traded price is real, so the range takes it in.
                    print(f"moomoo: {symbol} {day} bar O {o} H {h} L {l} C {c} lies outside its range; range widened",
                          flush=True)
                    h, l = max(h, o, c), min(l, o, c)
                bars.append(Bar(day=day, open=o, high=h, low=l, close=c,
                                volume=float(_pick(row, DEFAULT_FIELDS["volume"], 0.0) or 0.0)))
            bars.sort(key=lambda b: b.day)
            out[symbol] = bars[-lookback_sessions:]
        return out

    def latest_bars(self, symbols: Sequence[str]) -> dict[str, tuple[datetime, float]]:
        """Each symbol's newest 15-minute bar, (end, close), pre- and after-hours included. Display only."""
        tool = self._tool(Capability.DAILY_BARS)
        out: dict[str, tuple[datetime, float]] = {}
        for symbol in symbols:
            rows = (self.call(tool, {"symbol": symbol, "intraday": True}) or {}).get("data") or []
            if rows:  # the newest priced bar; with none, the newest bar and price 0, which is never used
                newest = max([r for r in rows if r["close"]] or rows, key=lambda r: r["ended"])
                out[symbol] = (datetime.fromisoformat(newest["ended"]), float(newest["close"] or 0))
        return out

    # ----------------------------------------------------------------- account
    def account(self) -> Account:
        payload = self.call(self._tool(Capability.ACCOUNT), {})
        rows = payload.get("data", payload) if isinstance(payload, dict) else payload
        if isinstance(rows, list):
            if not rows:
                raise BrokerError("account tool returned no accounts")
            rows = rows[0]
        environment = str(_pick(rows, DEFAULT_FIELDS["paper_flag"], "")).strip().lower()
        label = str(_pick(rows, DEFAULT_FIELDS["account_label"], "")).strip()
        positions: dict[str, Position] = {}
        for row in rows.get("positions", []) or []:
            symbol = _pick(row, ("symbol", "code", "ticker"))
            if not symbol:
                continue
            positions[symbol] = Position(
                symbol=symbol,
                qty=int(float(_pick(row, DEFAULT_FIELDS["qty"], 0))),
                avg_price=float(_pick(row, DEFAULT_FIELDS["cost_price"], 0.0) or 0.0),
            )
        return Account(
            nav=float(_pick(rows, DEFAULT_FIELDS["nav"], 0.0) or 0.0),
            cash=float(_pick(rows, DEFAULT_FIELDS["cash"], 0.0) or 0.0),
            buying_power=float(_pick(rows, ("buying_power", "power"), 0.0) or 0.0),
            environment=environment,
            account_label=label,
            positions=positions,
            as_of=datetime.now().astimezone(),
        )

    # ------------------------------------------------------------------ orders
    def place_order(self, order: Order, session_date: date) -> Fill | None:
        tool = self._tool(Capability.PLACE_ORDER)
        payload = {
            "symbol": order.symbol,
            "side": order.side.value.upper(),
            "qty": order.qty,
            "price": order.limit_price,
            "order_type": "LIMIT",
            "trd_env": "SIMULATE",
            "remark": REMARK_PREFIX + order.idempotency_key(session_date),
            "wait_seconds": getattr(self, "fill_wait", None),  # the runner's time left for this fill
        }
        response = self.call(tool, payload)
        if not isinstance(response, dict):
            raise BrokerError(f"place_order returned {type(response).__name__}")
        if response.get("error") or response.get("code") not in (0, None, "0"):
            raise BrokerError(f"place_order rejected: {response.get('message') or response}")
        filled_qty = int(float(_pick(response, ("dealt_qty", "filled_qty", "qty"), 0) or 0))
        if filled_qty <= 0:
            return None
        price = float(_pick(response, ("dealt_avg_price", "avg_price", "price"), order.limit_price) or order.limit_price)
        return Fill(
            order_key=order.idempotency_key(session_date),
            symbol=order.symbol,
            side=order.side,
            qty=filled_qty,
            price=price,
            ts=datetime.now().astimezone(),
            fees=fees_for(filled_qty, order.side, self.cfg.fees),
            sleeve=order.sleeve,
            reason=order.reason,
        )

    def cancel_order(self, order: Order, session_date: date) -> bool:
        tool = self._tool(Capability.CANCEL_ORDER)
        response = self.call(tool, {"remark": REMARK_PREFIX + order.idempotency_key(session_date)})
        return isinstance(response, dict) and not response.get("error")

    def open_orders(self) -> list[dict[str, Any]]:
        tool = self.tool_map.get(Capability.OPEN_ORDERS)
        if not tool:
            return []
        payload = self.call(tool, {})
        rows = payload.get("data", payload) if isinstance(payload, dict) else payload
        return list(rows or [])

    # ------------------------------------------------------------------- setup
    @classmethod
    def from_config(
        cls,
        cfg: Config,
        call: Callable[[str, dict], Any],
        tool_map_path: str | Path = TOOL_MAP_PATH,
    ) -> "MoomooMcpBroker":
        path = Path(tool_map_path)
        if not path.exists():
            raise BrokerError(
                f"{path} not found: run Phase 0 MCP discovery and record the verified tool names "
                "before any Cloud Agent config is written"
            )
        with path.open("r", encoding="utf-8") as fh:
            tool_map = json.load(fh)
        if not isinstance(tool_map, dict) or not tool_map.get(Capability.QUOTES):
            raise BrokerError(f"{path} does not contain a usable tool map")
        return cls(cfg=cfg, call=call, tool_map=tool_map)
