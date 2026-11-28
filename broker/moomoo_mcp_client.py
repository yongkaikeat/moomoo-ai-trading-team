"""Moomoo remote MCP transport.

`MoomooMcpBroker` expects a `call(tool_name, arguments)` callable. This module
provides one that speaks JSON-RPC to https://mcp.moomoo.com/mcp and translates
between the adapter's internal payloads and the *verified* schemas of the tools
listed in `agent_config/mcp_tools.json`.

Two rules this module keeps:

* It only ever uses tool names that were read back from `tools/list`; an unknown
  capability raises instead of guessing.
* It only ever calls the `sim_trade_*` (paper) tools. `moomoo.venue` must be
  `sim`; anything else is a hard error, not a fallback.

Credentials: the OAuth token lives outside the repository, at the path named by
`moomoo.token_file`. It is read, refreshed and rewritten there, and is never
logged, echoed, or written into state, journals or prompts.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Sequence
from zoneinfo import ZoneInfo

from broker.adapter import BrokerError, Capability, ExecutionSafetyError
from settings import Config

MCP_PROTOCOL_VERSION = "2025-06-18"
# Fallback only: `moomoo.oauth.token_url` in config.yaml is what the client actually uses.
# The constant keeps a fresh checkout and the offline suite working when that block is absent.
TOKEN_ENDPOINT = "https://webapi.moomoo.com/oauth2/token"
# Fill polling: how long one read-back waits, and the ceiling on read-backs per order.
FILL_POLL_SECONDS = 5.0
MAX_FILL_POLLS = 120
REFRESH_SKEW_SECONDS = 60
RATE_LIMIT_CODE = -11
MAX_RATE_LIMIT_RETRIES = 3
MAX_RETRY_WAIT_SECONDS = 90.0
# A request that never reached Moomoo (DNS, connect or TLS handshake failed) is safe to resend.
CONNECT_RETRY_DELAYS = (2.0, 4.0, 8.0)
NEW_YORK = ZoneInfo("America/New_York")


class MoomooMcpError(BrokerError):
    """Transport, auth or server-side failure. Counted by the order-error trigger."""


def to_code(symbol: str, market: str = "US") -> str:
    """`SPY` -> `US.SPY`; an already-prefixed code is left alone."""
    symbol = str(symbol).strip().upper()
    if not symbol:
        raise MoomooMcpError("empty symbol")
    return symbol if "." in symbol else f"{market}.{symbol}"


def to_bare(code: str) -> str:
    """`US.SPY` -> `SPY`."""
    code = str(code or "").strip().upper()
    return code.split(".", 1)[1] if "." in code else code


def _pick(payload: dict, keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        value = payload.get(key)
        if value is not None and value != "":
            return value
    return default


def _retry_after(payload: dict) -> float | None:
    """Seconds the server asked us to wait, or None when this is not a rate limit."""
    if payload.get("ret_code") not in (RATE_LIMIT_CODE, str(RATE_LIMIT_CODE)):
        return None
    detail = payload.get("error") or {}
    message = str(detail.get("message") or payload.get("ret_msg") or "")
    match = re.search(r"retry after (\d+)\s*s", message, flags=re.IGNORECASE)
    return float(match.group(1)) if match else 5.0


def _bar_day(row: dict) -> date:
    raw = _pick(row, ("date", "time_key"))
    if isinstance(raw, int) and raw > 10_000_000:
        return date(raw // 10000, (raw // 100) % 100, raw % 100)
    if isinstance(raw, int):  # milliseconds since epoch
        return datetime.fromtimestamp(raw / 1000).date()
    if isinstance(raw, str):
        return date.fromisoformat(raw[:10])
    raise MoomooMcpError(f"unparsable kline date {raw!r}")


def token_file_path(cfg: Config) -> str:
    """Where the Moomoo OAuth token lives: `MOOMOO_TOKEN_FILE` beats `moomoo.token_file`.

    The environment variable exists so a machine that is not the operator's laptop — a cloud
    agent, a CI box — can be handed the token at a mount point without editing config.yaml,
    and so the secret never has to be written into the repository or into a prompt.
    """
    return os.environ.get("MOOMOO_TOKEN_FILE") or cfg.get("moomoo.token_file")


@dataclass
class MoomooMcpClient:
    """`call(tool, arguments)` bound to the Moomoo remote MCP."""

    cfg: Config
    tool_map: dict[str, str]
    token_path: Path
    inline_token: str = ""
    mcp_url: str = "https://mcp.moomoo.com/mcp"
    token_url: str = TOKEN_ENDPOINT
    acc_id: str = ""
    market_id: int = 100
    symbol_market: str = "US"
    kline_max_bars: int = 370
    venue: str = "sim"
    timeout: int = 60
    min_interval_seconds: float = 2.0
    sleep: Callable[[float], None] = time.sleep
    _session_id: str | None = None
    _token: dict = field(default_factory=dict)
    _order_ids: dict[str, str] = field(default_factory=dict)
    _account_meta: dict = field(default_factory=dict)
    _last_call_at: float = 0.0
    _bar_cache: dict[str, list[dict]] = field(default_factory=dict)
    before_broker: Callable[[], None] | None = None
    execution_event: Callable[[str, dict], None] | None = None
    persist_token: Callable[[dict], None] | None = None
    confirm_cancellation: Callable[[dict], bool] | None = None

    # ------------------------------------------------------------------ build
    @classmethod
    def from_config(cls, cfg: Config, tool_map_path: str | Path | None = None) -> "MoomooMcpClient":
        map_path = Path(tool_map_path or cfg.get("moomoo.tool_map"))
        if not map_path.exists():
            raise MoomooMcpError(
                f"{map_path} not found: record the verified MCP tool names before wiring a broker"
            )
        with map_path.open("r", encoding="utf-8") as fh:
            tool_map = json.load(fh)
        missing = [c for c in Capability.REQUIRED if not tool_map.get(c)]
        if missing:
            raise MoomooMcpError(f"{map_path} is missing required capabilities: {', '.join(missing)}")
        token_path = Path(os.path.expanduser(token_file_path(cfg)))
        inline = os.environ.get("MOOMOO_TOKEN_JSON", "").strip()
        if not inline and not token_path.exists():
            raise MoomooMcpError(
                f"no Moomoo OAuth token at {token_path} (set MOOMOO_TOKEN_FILE to override "
                "moomoo.token_file, or MOOMOO_TOKEN_JSON to supply the token inline): "
                "authorise the MCP for this machine first"
            )
        return cls(
            cfg=cfg,
            tool_map=tool_map,
            token_path=token_path,
            inline_token=inline,
            mcp_url=cfg.get("moomoo.mcp_url"),
            token_url=cfg.get("moomoo.oauth.token_url", TOKEN_ENDPOINT),
            acc_id=str(cfg.get("moomoo.acc_id")),
            market_id=int(cfg.get("moomoo.market_id")),
            symbol_market=cfg.get("moomoo.symbol_market", "US"),
            kline_max_bars=int(cfg.get("moomoo.kline_max_bars", 370)),
            venue=cfg.get("moomoo.venue", "sim"),
            min_interval_seconds=float(cfg.get("moomoo.min_interval_seconds", 2.0)),
        )

    @property
    def capabilities(self) -> list[str]:
        return sorted(self.tool_map)

    def __call__(self, tool: str, arguments: dict) -> Any:
        return self.call(tool, arguments)

    # -------------------------------------------------------------- dispatch
    def call(self, tool: str, arguments: dict) -> Any:
        handler = self._handlers().get(tool)
        if handler is None:
            raise MoomooMcpError(f"{tool!r} was not discovered; refusing to guess a payload")
        return handler(arguments or {})

    def _handlers(self) -> dict[str, Callable[[dict], Any]]:
        table = {
            Capability.QUOTES: self._quotes,
            Capability.DAILY_BARS: self._daily_bars,
            Capability.ACCOUNT: self._account,
            Capability.POSITIONS: self._positions,
            Capability.PLACE_ORDER: self._place_order,
            Capability.CANCEL_ORDER: self._cancel_order,
            Capability.OPEN_ORDERS: self._open_orders,
        }
        return {self.tool_map[cap]: fn for cap, fn in table.items() if self.tool_map.get(cap)}

    # ----------------------------------------------------------------- market
    def _quotes(self, args: dict) -> dict:
        symbols = list(args.get("symbols") or [])
        payload = self._tool(
            Capability.QUOTES, {"code_list": [to_code(s, self.symbol_market) for s in symbols]}
        )
        rows = (payload.get("data") or {}).get("snapshot_list") or []
        out = []
        for row in rows:
            item = dict(row)
            item["symbol"] = to_bare(row.get("code"))
            out.append(item)
        return {"data": out}

    def _daily_bars(self, args: dict) -> dict:
        symbol = args.get("symbol")
        if not symbol:
            raise MoomooMcpError("daily_bars needs a symbol")
        limit = int(args.get("limit") or self.kline_max_bars)
        code = to_code(symbol, self.symbol_market)
        if args.get("intraday"):
            return self._latest_intraday(code)
        cache_key = f"{code}:{limit}"
        if cache_key in self._bar_cache:
            return {"data": self._bar_cache[cache_key]}
        collected: list[dict] = []
        end = datetime.now().date()
        while len(collected) < limit:
            want = min(self.kline_max_bars, limit - len(collected))
            payload = self._tool(
                Capability.DAILY_BARS,
                {"symbol": code, "ktype": 2, "num": want, "end": end.isoformat()},
            )
            batch = (payload.get("data") or {}).get("kline_list") or []
            if not batch:
                break
            batch.sort(key=_bar_day)
            collected = batch + collected
            earliest = _bar_day(batch[0])
            if len(batch) < want or earliest >= end:
                break
            end = earliest - timedelta(days=1)
        bars: dict[date, dict] = {}
        for row in collected:
            day = _bar_day(row)
            bars[day] = {
                "date": day.isoformat(),
                "open": _pick(row, ("open", "open_price")),
                "high": _pick(row, ("high", "high_price")),
                "low": _pick(row, ("low", "low_price")),
                "close": _pick(row, ("close", "close_price")),
                "volume": _pick(row, ("volume",), 0),
            }
        result = [bars[day] for day in sorted(bars)][-limit:]
        self._bar_cache[cache_key] = result
        return {"data": result}

    def _latest_intraday(self, code: str) -> dict:
        """The newest 15-minute bars, pre- and after-hours included. For display only.

        The S&P backfill of 19 Nov showed the format: Moomoo labels a bar by its end, in New York
        time, and the end date is exclusive, so asking up to tomorrow includes today.
        23 Nov: with the 4 newest bars, every symbol had no priced bar from 04:00 ET (Friday's came back
        before), so 100 bars cover a whole 04:00-20:00 day of 64 bars, unpriced ones included.
        """
        tomorrow = datetime.now(NEW_YORK).date() + timedelta(days=1)
        payload = self._tool(Capability.DAILY_BARS, {
            "symbol": code, "ktype": 7, "num": 100, "end": tomorrow.isoformat(), "extended_time": 1})
        out = []
        for row in (payload.get("data") or {}).get("kline_list") or []:
            raw, close = _pick(row, ("time_key", "time")), _pick(row, ("close", "close_price"))
            try:
                close = float(close)
            except (TypeError, ValueError):
                close = None  # not traded yet: kept, so the runner's diagnostic line can show it
            if raw is None:
                continue
            if isinstance(raw, (int, float)):  # milliseconds since epoch
                ended = datetime.fromtimestamp(raw / 1000, NEW_YORK)
            else:
                ended = datetime.fromisoformat(str(raw)[:19]).replace(tzinfo=NEW_YORK)
            out.append({"ended": ended.isoformat(), "close": close})
        return {"data": out}

    # ---------------------------------------------------------------- account
    def _account(self, args: dict) -> dict:
        payload = self._tool(Capability.ACCOUNT, {"acc_id": self.acc_id})
        data = payload.get("data") or {}
        positions = self._positions({}).get("data") or []
        return {
            "data": {
                "total_assets": _pick(data, ("total_asset", "total_assets", "net_assets")),
                "cash": _pick(data, ("balance", "cash", "available_cash")),
                "buying_power": _pick(data, ("max_power_long", "buying_power", "power")),
                "trd_env": "paper",
                "account_label": self.account_label(),
                "positions": positions,
            }
        }

    def _positions(self, args: dict) -> dict:
        payload = self._tool(
            Capability.POSITIONS, {"acc_id": self.acc_id, "market": self.market_id}
        )
        rows = (payload.get("data") or {}).get("positions") or []
        out = []
        for row in rows:
            symbol = _pick(row, ("symbol", "code"))
            qty = _pick(row, ("qty", "quantity"), 0)
            try:
                if float(qty) == 0:
                    continue
            except (TypeError, ValueError):
                continue
            out.append(
                {
                    "symbol": to_bare(symbol),
                    "qty": qty,
                    "cost_price": _pick(row, ("cost_price", "costPrice", "average_cost"), 0),
                }
            )
        return {"data": out}

    def accounts(self) -> list[dict]:
        """Every paper account the grant can see, exactly as the server lists them.

        Read-only. The list is what `moomoo.acc_id` must be found in: an id that is not
        here is refused, never quietly substituted by a neighbouring row.
        """
        payload = self._tool(Capability.ACCOUNT, {"acc_id": self.acc_id}, listing=True)
        return list((payload.get("data") or {}).get("accounts") or [])

    def account_label(self) -> str:
        """The broker's own title for `acc_id`, or "" when the list does not contain it.

        It never falls back to another row. A mis-set acc_id has to fail `A2` /
        `K_not_competition`; borrowing a neighbour's title is how a wrong account could
        pass for the competition one once that account exists.
        """
        if not self._account_meta:
            for row in self.accounts():
                if str(row.get("account_id")) == str(self.acc_id):
                    self._account_meta = row
                    break
        return str(_pick(self._account_meta, ("account_title", "account_label"), "") or "")

    def _durable_event(self, event: str, payload: dict) -> None:
        if self.execution_event is not None:
            try:
                self.execution_event(event, payload)
            except Exception:
                raise ExecutionSafetyError("broker event persistence failed; stop and reconcile") from None

    # ----------------------------------------------------------------- orders
    def _place_order(self, args: dict) -> dict:
        self._require_paper()
        side = str(args.get("side") or "").upper()
        if side not in ("BUY", "SELL"):
            raise MoomooMcpError(f"place_order side {side!r} is not BUY or SELL")
        qty = int(args.get("qty") or 0)
        if qty <= 0:
            raise MoomooMcpError("place_order qty must be positive")
        price = float(args.get("price") or 0.0)
        if price <= 0:
            raise MoomooMcpError("place_order needs a positive limit price")
        remark = str(args.get("remark") or "")[:100]
        payload = self._tool(
            Capability.PLACE_ORDER,
            {
                "acc_id": self.acc_id,
                "market": self.market_id,
                "symbol": to_code(args.get("symbol"), self.symbol_market),
                "order_type": 1,  # 1 = limit; the gate permits no other type
                "order_side": 1 if side == "BUY" else 2,
                "qty": str(qty),
                "price": f"{price:.2f}",
                "text": remark,
                "order_trade_time_type": self._trade_time_type(),
            },
        )
        order_id = _pick(payload, ("order_id",)) or _pick(payload.get("data") or {}, ("order_id",))
        if not order_id:
            raise MoomooMcpError(f"place_order returned no order_id: {payload.get('ret_msg')}")
        order_id = str(order_id)
        if remark:
            self._order_ids[remark] = order_id
        self._durable_event("order_accepted", {"order_id": order_id, "order_key": remark})
        # A limit order resting at the mid does not fill in the same instant, so one
        # read-back is not evidence of failure. Wait the window the runner will quote
        # when it cancels a balance (`execution.cancel_after_seconds`), then read again.
        filled, avg_price = self._filled(order_id)
        for _ in range(self._fill_polls(args.get("wait_seconds"))):
            if filled > 0:
                break
            self.sleep(FILL_POLL_SECONDS)
            filled, avg_price = self._filled(order_id)
        self._durable_event("fill_observed", {"order_id": order_id, "qty": filled, "price": avg_price})
        return {"code": 0, "dealt_qty": filled, "dealt_avg_price": avg_price, "order_id": order_id}

    def _trade_time_type(self) -> int:
        """1 = intraday only; 2 = pre-market and after-hours as well (US margin accounts).

        Derived from the execution window, not set by hand, so an order can never claim a
        wider session than the gate enforces — nor a narrower one, which would silently
        veto every extended-hours trade the window permits.
        """
        start, end = self.cfg.get("internal.session_window_et")
        return 2 if (start < "09:30" or end > "16:00") else 1

    def _fill_polls(self, wait_seconds: float | None = None) -> int:
        """Read-backs to spend waiting for a rest, bounded by count as well as by time.

        The count bound matters: a caller that injects a no-op `sleep` (tests do) would
        otherwise spin until the deadline never arrives.
        """
        wait = float(self.cfg.get("execution.cancel_after_seconds") or 0)
        if wait_seconds is not None:
            wait = min(wait, float(wait_seconds))
        return max(0, min(int(wait // FILL_POLL_SECONDS), MAX_FILL_POLLS))

    def _filled(self, order_id: str) -> tuple[int, float]:
        """Read back the fill from the paper order list. Unfilled reads as 0, never invented."""
        if self.execution_event is not None:
            rows = self.history_orders()
        else:
            payload = self._tool(
                Capability.OPEN_ORDERS,
                {"acc_id": self.acc_id, "market": self.market_id, "page_size": 50},
            )
            rows = self._order_rows(payload)
        for row in rows:
            if str(_pick(row, ("order_id", "orderId"), "")) != order_id:
                continue
            qty = _pick(row, ("cumQty", "cum_qty", "dealt_qty", "filled_qty"), 0)
            avg = _pick(row, ("avgFillPrice", "avg_fill_price", "dealt_avg_price"), 0)
            try:
                return int(float(qty)), float(avg or 0)
            except (TypeError, ValueError):
                return 0, 0.0
        return 0, 0.0

    def _cancel_order(self, args: dict) -> dict:
        self._require_paper()
        remark = str(args.get("remark") or "")
        order_id = self._order_ids.get(remark)
        if not order_id:
            if self.execution_event is not None:
                raise ExecutionSafetyError("missing durable broker order ID; cancellation refused")
            return {"code": 0, "skipped": "no order id recorded for this remark"}
        self._durable_event("cancel_intent", {"order_id": order_id})
        self._tool(
            Capability.CANCEL_ORDER,
            {"acc_id": self.acc_id, "market": self.market_id, "order_id": order_id},
        )
        if self.execution_event is not None:
            rows = [r for r in self.history_orders() if str(r.get("order_id")) == order_id]
            if (len(rows) != 1 or self.confirm_cancellation is None
                    or not self.confirm_cancellation(rows[0])):
                raise ExecutionSafetyError("cancellation is not reconciled to a verified terminal state")
            self._durable_event("cancel_confirmed", {"order_id": order_id})
        return {"code": 0, "order_id": order_id}

    def history_orders(self, *, time_begin: int | None = None, time_end: int | None = None) -> list[dict]:
        """Complete, strict paper order history using the discovered next_key schema.

        Preserve raw status/market enums. Their meanings must not be guessed from
        numeric values; recovery requires a verified terminal-status interpretation.
        """
        rows, seen_keys, seen_ids = [], set(), set()
        args = {"acc_id": self.acc_id, "market": self.market_id, "page_size": 50}
        if time_begin is not None:
            args["time_begin"] = time_begin
        if time_end is not None:
            args["time_end"] = time_end
        while True:
            payload = self._tool(Capability.OPEN_ORDERS, args)
            data = payload.get("data")
            page = payload.get("pagination")
            if (not isinstance(data, dict) or not isinstance(data.get("orders"), list)
                    or not isinstance(page, dict) or type(page.get("has_more")) is not bool):
                raise ExecutionSafetyError("order history lacks verified rows or pagination")
            for row in data["orders"]:
                if not isinstance(row, dict) or not row.get("order_id"):
                    raise ExecutionSafetyError("invalid historical order")
                order_id = str(row["order_id"])
                if order_id in seen_ids:
                    raise ExecutionSafetyError("duplicate order across history pages")
                seen_ids.add(order_id)
                rows.append(row)
            if not page["has_more"]:
                return rows
            cursor = page.get("next_key")
            if not isinstance(cursor, str) or not cursor or cursor in seen_keys:
                raise ExecutionSafetyError("invalid or repeated order-history cursor")
            seen_keys.add(cursor)
            args = {**args, "next_key": cursor}

    def _open_orders(self, args: dict) -> dict:
        payload = self._tool(Capability.OPEN_ORDERS, {"acc_id": self.acc_id, "market": self.market_id})
        return {"data": self._order_rows(payload)}

    @staticmethod
    def _order_rows(payload: dict) -> list[dict]:
        data = payload.get("data")
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("orders", "order_list", "items"):
                rows = data.get(key)
                if isinstance(rows, list):
                    return rows
        return []

    def _require_paper(self) -> None:
        if self.venue != "sim":
            raise MoomooMcpError(
                f"moomoo.venue is {self.venue!r}; this transport only places simulated (paper) orders"
            )

    # ------------------------------------------------------------------- rpc
    def _tool(self, capability: str, arguments: dict, listing: bool = False) -> dict:
        name = "sim_trade_account_list" if listing else self.tool_map.get(capability)
        if not name:
            raise MoomooMcpError(f"MCP tool for {capability!r} was not discovered; refusing to guess")
        waited = 0.0
        for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
            self._throttle()
            result = self._rpc("tools/call", {"name": name, "arguments": arguments})
            if result.get("isError"):
                raise MoomooMcpError(f"{name} failed: {self._text_of(result, 400)}")
            payload = self._payload_of(result)
            delay = _retry_after(payload)
            if delay is not None:
                if attempt == MAX_RATE_LIMIT_RETRIES or waited + delay > MAX_RETRY_WAIT_SECONDS:
                    raise MoomooMcpError(
                        f"{name} is rate limited and the wait budget is spent: "
                        f"{payload.get('ret_msg')}"
                    )
                self.sleep(delay)
                waited += delay
                continue
            code = payload.get("ret_code")
            if code not in (0, "0", None):
                raise MoomooMcpError(f"{name} rejected: {payload.get('ret_msg') or payload}")
            return payload
        raise MoomooMcpError(f"{name} kept returning rate limits")

    def _throttle(self) -> None:
        """Space tool calls out; the server enforces its own quota and tells us when."""
        if self.min_interval_seconds <= 0:
            self._last_call_at = time.time()
            return
        elapsed = time.time() - self._last_call_at
        if 0 < elapsed < self.min_interval_seconds:
            self.sleep(self.min_interval_seconds - elapsed)
        self._last_call_at = time.time()

    @staticmethod
    def _text_of(result: dict, limit: int | None = None) -> str:
        for block in result.get("content") or []:
            if block.get("type") == "text":
                text = str(block.get("text"))
                return text if limit is None else text[:limit]
        return ""

    def _payload_of(self, result: dict) -> dict:
        structured = result.get("structuredContent")
        if isinstance(structured, dict) and structured:
            return structured
        text = self._text_of(result)
        try:
            parsed = json.loads(text) if text else {}
        except json.JSONDecodeError:
            raise MoomooMcpError(f"non-JSON tool reply: {text[:200]}") from None
        return parsed if isinstance(parsed, dict) else {"data": parsed}

    def _rpc(self, method: str, params: dict) -> dict:
        if self.before_broker is not None:
            try:
                self.before_broker()
            except Exception as exc:
                # PersistenceError messages are fixed, secret-free strings; anything else shows its type only.
                from tools.qca_state import PersistenceError
                why = str(exc) if isinstance(exc, PersistenceError) else type(exc).__name__
                raise ExecutionSafetyError(f"broker access refused: cloud ownership is not verified ({why})") from None
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        for attempt in (1, 2):
            try:
                reply = self._post(body)
            except _Unauthorized:
                self._token = self._refresh()
                reply = self._post(body)
            if "error" not in reply:
                return reply.get("result") or {}
            error = reply["error"] if isinstance(reply["error"], dict) else {}
            # 23 Nov 09:30 and 11:30 ET: a JSON-RPC error reply stopped two runs, and the next run read
            # normally. A read is asked again once, on a new MCP session; an order or a cancel never is.
            # The tool and the code are printed, never the message, which may hold a broker payload.
            code = error.get("code") if isinstance(error.get("code"), (int, str)) else "?"
            again = attempt == 1 and not self._changes_broker(body)
            print(f"moomoo: {(params or {}).get('name', method)} returned JSON-RPC error {code}"
                  + ("; asking again on a new MCP session" if again else ""), flush=True)
            if not again:
                raise MoomooMcpError(f"{method}: {error.get('message') or reply['error']}")
            self._session_id = None
            self.sleep(2.0)
        raise AssertionError("unreachable")

    def _changes_broker(self, body: dict) -> bool:
        """Only an order or a cancel changes anything at the broker; every other call may be resent."""
        return body["method"] == "tools/call" and (body.get("params") or {}).get("name") in {
            self.tool_map.get(Capability.PLACE_ORDER), self.tool_map.get(Capability.CANCEL_ORDER)}

    def _post(self, body: dict) -> dict:
        headers = {
            "Authorization": f"Bearer {self._access_token()}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if body["method"] == "tools/call" and not self._session_id:
            self._initialize(headers)
            return self._post(body)
        request = urllib.request.Request(
            self.mcp_url, data=json.dumps(body).encode(), headers=headers, method="POST"
        )
        try:
            reply_headers, raw = self._fetch(request, resend_on_timeout=not self._changes_broker(body))
            ctype = reply_headers.get("Content-Type", "")
            self._session_id = reply_headers.get("Mcp-Session-Id") or self._session_id
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise _Unauthorized() from None
            raise MoomooMcpError(f"MCP HTTP {exc.code}: {exc.read().decode()[:300]}") from None
        except urllib.error.URLError as exc:
            raise MoomooMcpError(f"MCP unreachable: {exc.reason}") from None
        return self._decode(raw, ctype)

    def _fetch(self, request: urllib.request.Request, *, timeout: float | None = None,
               resend_on_timeout: bool = False) -> tuple[Any, str]:
        """Send one request and read the whole reply; returns (headers, body).

        Resent after CONNECT_RETRY_DELAYS when it never reached the server: urllib raises URLError
        only from the send step (DNS, connect, TLS handshake, write). A reply timeout is resent
        only when the caller says the call changes nothing at the broker, so an order or a cancel
        is never sent twice. HTTPError (a URLError subclass) is a real reply and is never resent.
        """
        for delay in (*CONNECT_RETRY_DELAYS, None):
            try:
                with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                    return getattr(response, "headers", {}), response.read().decode()
            except urllib.error.HTTPError:
                raise
            except urllib.error.URLError:
                if delay is None:
                    raise
            except TimeoutError:
                if delay is None or not resend_on_timeout:
                    raise
            self.sleep(delay)
        raise AssertionError("unreachable")

    def _initialize(self, headers: dict) -> None:
        body = {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "qoder-moomoo-broker", "version": "1.0.0"},
            },
        }
        request = urllib.request.Request(
            self.mcp_url, data=json.dumps(body).encode(), headers=headers, method="POST"
        )
        try:
            reply_headers, _ = self._fetch(request, resend_on_timeout=True)  # opens a session only
            self._session_id = reply_headers.get("Mcp-Session-Id") or self._session_id
        except urllib.error.HTTPError as exc:
            raise MoomooMcpError(f"MCP initialize failed: HTTP {exc.code}") from None
        self._post_jsonrpc_notification("notifications/initialized")

    def _post_jsonrpc_notification(self, method: str) -> None:
        headers = {
            "Authorization": f"Bearer {self._access_token()}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        body = {"jsonrpc": "2.0", "method": method, "params": {}}
        request = urllib.request.Request(
            self.mcp_url, data=json.dumps(body).encode(), headers=headers, method="POST"
        )
        try:
            self._fetch(request, resend_on_timeout=True)  # a notification has no effect at the broker
        except urllib.error.HTTPError:
            return

    @staticmethod
    def _decode(raw: str, ctype: str) -> dict:
        if "text/event-stream" in ctype:
            for line in raw.splitlines():
                if line.startswith("data:"):
                    raw = line[5:].strip()
        if not raw.strip():
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            raise MoomooMcpError(f"unparsable MCP reply: {raw[:200]}") from None

    # ----------------------------------------------------------------- token
    def _load_token(self) -> dict:
        """The token, from the file or from `MOOMOO_TOKEN_JSON` when a sandbox has no file.

        A cloud agent receives the grant as an environment variable bound at run time, so the
        secret never has to be written into the repository, into config.yaml or into a prompt.
        """
        if not self._token:
            try:
                self._token = json.loads(
                    self.inline_token or self.token_path.read_text(encoding="utf-8")
                )
            except (OSError, json.JSONDecodeError) as exc:
                raise MoomooMcpError(f"cannot read the Moomoo token: {exc}") from None
        return self._token

    def _access_token(self) -> str:
        token = self._load_token().get("token") or {}
        access = token.get("access_token")
        if not access:
            raise MoomooMcpError("the Moomoo token file holds no access token; re-authorise the MCP")
        obtained = float(token.get("_obtained_at") or 0)
        expires_in = float(token.get("expires_in") or 3600)
        if obtained and time.time() > obtained + expires_in - REFRESH_SKEW_SECONDS:
            self._token = self._refresh()
            access = (self._token.get("token") or {}).get("access_token")
        return access

    def _refresh(self) -> dict:
        if self.before_broker is not None:
            self.before_broker()
        stored = self._load_token()
        token = stored.get("token") or {}
        refresh_token = token.get("refresh_token")
        if not refresh_token:
            raise MoomooMcpError("the Moomoo token expired and carries no refresh token; re-authorise")
        body = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": stored.get("client_id"),
        }
        request = urllib.request.Request(
            self.token_url,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            fresh = json.loads(self._fetch(request, timeout=30)[1])  # never resent after a reply timeout
        except urllib.error.HTTPError as exc:
            raise MoomooMcpError(f"token refresh failed: HTTP {exc.code}") from None
        fresh["_obtained_at"] = time.time()
        if not fresh.get("refresh_token"):
            # RFC 6749 §6: a server that does not rotate the refresh token omits it; keep the old one.
            fresh["refresh_token"] = refresh_token
        stored["token"] = fresh
        if self.persist_token is not None:
            try:
                self.persist_token(stored)
            except Exception:
                raise ExecutionSafetyError("refreshed grant was not durably saved; stop and recover") from None
        self._token = stored
        if not self.inline_token:
            # An inline grant has no file to update; the refreshed access token lives in memory
            # for the life of this process, which is exactly one scheduled session.
            self.token_path.write_text(json.dumps(stored, indent=2), encoding="utf-8")
            os.chmod(self.token_path, 0o600)
        return stored


class _Unauthorized(Exception):
    """Internal signal: the bearer token was rejected once, refresh and retry."""
