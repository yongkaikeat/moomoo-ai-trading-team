"""Position and cash ledger, rebuilt from fills.

The broker is the source of truth; this ledger exists so the system can detect a
divergence *before* it trades. `reconcile()` returns every symbol whose broker
quantity differs from the ledger — a kill-switch trigger.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Iterable, Mapping

from broker.types import Account, Fill, Side


@dataclass
class Ledger:
    cash: float
    qty: dict[str, int] = field(default_factory=dict)
    cost_basis: dict[str, float] = field(default_factory=dict)
    fees_paid: float = 0.0
    fills: int = 0

    @classmethod
    def empty(cls, cash: float) -> "Ledger":
        return cls(cash=cash)

    @classmethod
    def from_fills(cls, starting_cash: float, fills: Iterable[dict]) -> "Ledger":
        ledger = cls(cash=starting_cash)
        for raw in fills:
            ledger.apply(
                Fill(
                    order_key=raw.get("order_key", ""),
                    symbol=raw["symbol"],
                    side=Side(raw["side"]),
                    qty=int(raw["qty"]),
                    price=float(raw["price"]),
                    ts=__import__("datetime").datetime.fromisoformat(raw["ts"]),
                    fees=float(raw.get("fees", 0.0)),
                    sleeve=raw.get("sleeve", "core"),
                    reason=raw.get("reason", ""),
                )
            )
        return ledger

    def apply(self, fill: Fill) -> None:
        signed = fill.qty if fill.side is Side.BUY else -fill.qty
        previous = self.qty.get(fill.symbol, 0)
        new_qty = previous + signed
        if fill.side is Side.BUY and previous >= 0:
            total_cost = self.cost_basis.get(fill.symbol, 0.0) * previous + fill.notional
            self.cost_basis[fill.symbol] = total_cost / new_qty if new_qty > 0 else 0.0
        elif new_qty <= 0:
            self.cost_basis.pop(fill.symbol, None)
        self.qty[fill.symbol] = new_qty
        if new_qty == 0:
            self.qty.pop(fill.symbol, None)
        self.cash -= signed * fill.price
        self.cash -= fill.fees
        self.fees_paid += fill.fees
        self.fills += 1

    def reconcile(self, account: Account) -> dict[str, tuple[int, int]]:
        broker_qty = {s: p.qty for s, p in account.positions.items() if p.qty}
        ledger_qty = {s: q for s, q in self.qty.items() if q}
        mismatches: dict[str, tuple[int, int]] = {}
        for symbol in set(broker_qty) | set(ledger_qty):
            b = broker_qty.get(symbol, 0)
            l = ledger_qty.get(symbol, 0)
            if b != l:
                mismatches[symbol] = (b, l)
        return mismatches

    def cash_drift(self, account: Account) -> float:
        return account.cash - self.cash

    def as_dict(self) -> dict:
        return {
            "cash": round(self.cash, 2),
            "qty": dict(sorted(self.qty.items())),
            "cost_basis": {s: round(v, 4) for s, v in sorted(self.cost_basis.items())},
            "fees_paid": round(self.fees_paid, 2),
            "fills": self.fills,
        }


@dataclass
class OrderHistory:
    """Daily position-cycle identities reconstructed from append-only fills.

    A cycle advances only on a confirmed positive-to-zero position transition.
    Partial sells, price changes, failed attempts and restarts never advance it.
    Prior dates establish opening inventory but do not change today's cycle zero.
    Historical keys remain reserved, including aliases for legacy unsuffixed fills.
    """

    position_cycles: dict[str, int] = field(default_factory=dict)
    executed_keys: set[str] = field(default_factory=set)
    executed_count: int = 0

    @classmethod
    def from_fills(cls, fills: Iterable[dict], session_date: date) -> "OrderHistory":
        result = cls()
        quantities: dict[str, int] = {}
        previous_day: date | None = None
        for raw in fills:
            day = date.fromisoformat(raw["session"])
            if day > session_date or (previous_day is not None and day < previous_day):
                raise ValueError("fill sessions are future-dated or out of append order")
            previous_day = day
            symbol, side, qty = raw["symbol"], Side(raw["side"]), raw["qty"]
            if not isinstance(symbol, str) or not symbol or type(qty) is not int or qty <= 0:
                raise ValueError("invalid fill symbol or whole-share quantity")
            before = quantities.get(symbol, 0)
            after = before + (qty if side is Side.BUY else -qty)
            if after < 0:
                raise ValueError("fill history sells more shares than recorded holdings")
            if day == session_date:
                cycle = result.position_cycles.get(symbol, 0)
                base = f"{day.isoformat()}:{symbol}:{side.value}"
                canonical = f"{base}:cycle{cycle}" if cycle else base
                result.executed_keys.add(raw["order_key"])
                result.executed_keys.add(canonical)
                result.executed_count += 1
                if side is Side.SELL and before > 0 and after == 0:
                    result.position_cycles[symbol] = cycle + 1
            quantities[symbol] = after
        return result


def load_fills(log_dir: str | Path = "logs") -> list[dict]:
    path = Path(log_dir) / "fills.jsonl"
    if not path.exists():
        return []
    out: list[dict] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def rebuild(starting_cash: float, log_dir: str | Path = "logs") -> Ledger:
    return Ledger.from_fills(starting_cash, load_fills(log_dir))


def summarize(ledger: Ledger, account: Account) -> dict:
    mismatches = ledger.reconcile(account)
    return {
        "ok": not mismatches,
        "mismatches": {s: {"broker": b, "ledger": l} for s, (b, l) in mismatches.items()},
        "cash_drift": round(ledger.cash_drift(account), 2),
        "ledger": ledger.as_dict(),
        "session": date.today().isoformat(),
    }
