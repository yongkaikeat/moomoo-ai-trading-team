"""Persistent strategy state.

Cloud Agent sessions are isolated and wiped, so every run loads this file at the
start and writes it back at the end. Files are written atomically (temp + rename)
so an interrupted run cannot leave a half-written state behind.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

# 2: state carries the account it belongs to. NAV memory from one account must never
# be read as another account's peak, or the drawdown ladder fires on the switch.
STATE_VERSION = 2


def _d(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


@dataclass
class Holding:
    symbol: str
    qty: int
    entry_price: float
    entry_date: date
    highest_close: float
    sleeve: str = "core"

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "qty": self.qty,
            "entry_price": self.entry_price,
            "entry_date": self.entry_date.isoformat(),
            "highest_close": self.highest_close,
            "sleeve": self.sleeve,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Holding":
        return cls(
            symbol=raw["symbol"],
            qty=int(raw["qty"]),
            entry_price=float(raw["entry_price"]),
            entry_date=date.fromisoformat(raw["entry_date"]),
            highest_close=float(raw["highest_close"]),
            sleeve=raw.get("sleeve", "core"),
        )


@dataclass
class StrategyState:
    window_start: date
    starting_nav: float
    peak_nav: float
    last_session: date | None = None
    last_rebalance: date | None = None
    rebalance_multiplier: float = 1.0  # the approved cut the holdings were last traded to
    last_regime: str = ""
    target_weights: dict[str, float] = field(default_factory=dict)
    holdings: dict[str, Holding] = field(default_factory=dict)
    consecutive_stop_outs: int = 0
    no_entry_until: date | None = None
    hedge_disabled: bool = False
    hedge_disabled_reason: str = ""
    hedge_cum_pnl: float = 0.0
    halted: bool = False
    halt_reason: str = ""
    flatten_done: bool = False
    correlation_gross_cap: float | None = None
    day_date: date | None = None
    day_start_nav: float = 0.0
    day_realized_pnl: float = 0.0
    day_orders_executed: int = 0
    day_order_errors: int = 0
    sleeve_starting_nav: float = 0.0
    benchmark_start_price: float = 0.0
    account_id: str = ""
    version: int = STATE_VERSION

    # ---------------------------------------------------------------- lifecycle
    def roll_day(self, session_date: date, nav: float) -> None:
        """Reset per-session counters. Safe to call repeatedly for the same day."""
        if self.day_date == session_date:
            return
        self.day_date = session_date
        self.day_start_nav = nav
        self.day_realized_pnl = 0.0
        self.day_orders_executed = 0
        self.day_order_errors = 0

    def mark(self, nav: float) -> None:
        self.peak_nav = max(self.peak_nav, nav)

    def drawdown(self, nav: float) -> float:
        if self.peak_nav <= 0:
            return 0.0
        return nav / self.peak_nav - 1.0

    def window_return(self, nav: float) -> float:
        if self.starting_nav <= 0:
            return 0.0
        return nav / self.starting_nav - 1.0

    def day_pnl_pct(self, nav: float) -> float:
        if self.day_start_nav <= 0:
            return 0.0
        return nav / self.day_start_nav - 1.0

    def entries_blocked(self, session_date: date) -> bool:
        return bool(self.no_entry_until and session_date <= self.no_entry_until)

    def current_weights(self, nav: float, prices: dict[str, float]) -> dict[str, float]:
        if nav <= 0:
            return {}
        weights: dict[str, float] = {}
        for symbol, holding in self.holdings.items():
            price = prices.get(symbol, holding.entry_price)
            weights[symbol] = holding.qty * price / nav
        return weights

    def note_stop_out(self, session_date: date, block_sessions: int) -> None:
        self.consecutive_stop_outs += 1
        if self.consecutive_stop_outs >= 1 and block_sessions > 0:
            self.no_entry_until = _add_sessions(session_date, block_sessions)

    def reset_stop_outs(self) -> None:
        self.consecutive_stop_outs = 0

    def halt(self, reason: str) -> None:
        self.halted = True
        self.halt_reason = reason

    def rebase_for_account(self, account_id: str, session_date: date, nav: float) -> str | None:
        """Re-base the track record when the state file meets a different account.

        A NAV peak, a day-start NAV and a sleeve P&L belong to one account. Carrying
        them across accounts is not conservative, it is wrong in both directions: a
        richer account looks like a gain, a poorer one looks like a drawdown and
        trips `M4`. Returns the previous account id when a re-base happened, else
        None.

        Control latches survive on purpose: `halted` and `hedge_disabled` are risk
        decisions about this deployment, not performance memory. The kill switch
        lives in its own file and is never touched here.
        """
        if not account_id or account_id == self.account_id:
            return None
        previous = self.account_id or "unlabelled"
        self.account_id = account_id
        self.window_start = session_date
        self.starting_nav = nav
        self.sleeve_starting_nav = nav
        self.peak_nav = nav
        self.last_session = None
        self.last_rebalance = None
        self.rebalance_multiplier = 1.0
        self.last_regime = ""
        self.target_weights = {}
        self.holdings = {}
        self.consecutive_stop_outs = 0
        self.no_entry_until = None
        self.hedge_cum_pnl = 0.0
        self.flatten_done = False
        self.correlation_gross_cap = None
        self.day_date = None
        self.day_start_nav = 0.0
        self.day_realized_pnl = 0.0
        self.day_orders_executed = 0
        self.day_order_errors = 0
        self.benchmark_start_price = 0.0
        return previous

    # -------------------------------------------------------------------- io
    def to_dict(self) -> dict:
        return {
            "version": STATE_VERSION,
            "window_start": self.window_start.isoformat(),
            "starting_nav": self.starting_nav,
            "peak_nav": self.peak_nav,
            "last_session": self.last_session.isoformat() if self.last_session else None,
            "last_rebalance": self.last_rebalance.isoformat() if self.last_rebalance else None,
            "rebalance_multiplier": self.rebalance_multiplier,
            "last_regime": self.last_regime,
            "target_weights": self.target_weights,
            "holdings": {s: h.to_dict() for s, h in self.holdings.items()},
            "consecutive_stop_outs": self.consecutive_stop_outs,
            "no_entry_until": self.no_entry_until.isoformat() if self.no_entry_until else None,
            "hedge_disabled": self.hedge_disabled,
            "hedge_disabled_reason": self.hedge_disabled_reason,
            "hedge_cum_pnl": self.hedge_cum_pnl,
            "halted": self.halted,
            "halt_reason": self.halt_reason,
            "flatten_done": self.flatten_done,
            "correlation_gross_cap": self.correlation_gross_cap,
            "day_date": self.day_date.isoformat() if self.day_date else None,
            "day_start_nav": self.day_start_nav,
            "day_realized_pnl": self.day_realized_pnl,
            "day_orders_executed": self.day_orders_executed,
            "day_order_errors": self.day_order_errors,
            "sleeve_starting_nav": self.sleeve_starting_nav,
            "benchmark_start_price": self.benchmark_start_price,
            "account_id": self.account_id,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "StrategyState":
        return cls(
            window_start=date.fromisoformat(raw["window_start"]),
            starting_nav=float(raw["starting_nav"]),
            peak_nav=float(raw.get("peak_nav", raw["starting_nav"])),
            last_session=_d(raw.get("last_session")),
            last_rebalance=_d(raw.get("last_rebalance")),
            rebalance_multiplier=float(raw.get("rebalance_multiplier", 1.0)),
            last_regime=raw.get("last_regime", ""),
            target_weights={k: float(v) for k, v in (raw.get("target_weights") or {}).items()},
            holdings={s: Holding.from_dict(h) for s, h in (raw.get("holdings") or {}).items()},
            consecutive_stop_outs=int(raw.get("consecutive_stop_outs", 0)),
            no_entry_until=_d(raw.get("no_entry_until")),
            hedge_disabled=bool(raw.get("hedge_disabled", False)),
            hedge_disabled_reason=raw.get("hedge_disabled_reason", ""),
            hedge_cum_pnl=float(raw.get("hedge_cum_pnl", 0.0)),
            halted=bool(raw.get("halted", False)),
            halt_reason=raw.get("halt_reason", ""),
            flatten_done=bool(raw.get("flatten_done", False)),
            correlation_gross_cap=raw.get("correlation_gross_cap"),
            day_date=_d(raw.get("day_date")),
            day_start_nav=float(raw.get("day_start_nav", 0.0)),
            day_realized_pnl=float(raw.get("day_realized_pnl", 0.0)),
            day_orders_executed=int(raw.get("day_orders_executed", 0)),
            day_order_errors=int(raw.get("day_order_errors", 0)),
            sleeve_starting_nav=float(raw.get("sleeve_starting_nav", 0.0)),
            benchmark_start_price=float(raw.get("benchmark_start_price", 0.0)),
            account_id=raw.get("account_id", ""),
            version=int(raw.get("version", STATE_VERSION)),
        )

    @classmethod
    def bootstrap(cls, window_start: date, starting_nav: float) -> "StrategyState":
        return cls(
            window_start=window_start,
            starting_nav=starting_nav,
            peak_nav=starting_nav,
            sleeve_starting_nav=starting_nav,
        )


def _add_sessions(start: date, sessions: int) -> date:
    """Advance by whole weekdays. Holiday calibration is the caller's job."""
    from datetime import timedelta

    cursor = start
    added = 0
    while added < sessions:
        cursor += timedelta(days=1)
        if cursor.weekday() < 5:
            added += 1
    return cursor


def write_json(path: str | Path, payload: Any) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=target.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True, default=str)
            fh.write("\n")
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return target


def read_json(path: str | Path, default: Any = None) -> Any:
    target = Path(path)
    if not target.exists():
        return default
    with target.open("r", encoding="utf-8") as fh:
        return json.load(fh)


class StateStore:
    """Thin wrapper that pins the on-disk layout for one run."""

    def __init__(self, state_dir: str = "state") -> None:
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)

    @property
    def strategy_path(self) -> Path:
        return self.dir / "strategy_state.json"

    @property
    def weights_path(self) -> Path:
        return self.dir / "target_weights.json"

    @property
    def risk_path(self) -> Path:
        return self.dir / "risk_state.json"

    @property
    def positions_path(self) -> Path:
        return self.dir / "positions.json"

    def save_positions(self, payload: dict) -> None:
        write_json(self.positions_path, payload)

    def load(self, window_start: date, starting_nav: float) -> StrategyState:
        raw = read_json(self.strategy_path)
        if not raw:
            return StrategyState.bootstrap(window_start, starting_nav)
        return StrategyState.from_dict(raw)

    def save(self, state: StrategyState) -> None:
        write_json(self.strategy_path, state.to_dict())

    def save_target_weights(self, payload: dict) -> None:
        write_json(self.weights_path, payload)

    def load_risk(self) -> dict:
        return read_json(self.risk_path, default={}) or {}

    def save_risk(self, payload: dict) -> None:
        write_json(self.risk_path, payload)
