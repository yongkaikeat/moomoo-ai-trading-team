"""Decision, fill and equity logs.

Everything is append-only JSONL (plus one CSV for the equity curve) so the
dashboard and the daily reports can be rebuilt from logs alone. Nothing here
touches the network, and no credential is ever written.
"""

from __future__ import annotations

import csv
import json
import os
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

from broker.types import Fill


def _stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Journal:
    def __init__(self, log_dir: str = "logs") -> None:
        self.dir = Path(log_dir)
        self.dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ paths
    @property
    def decisions_path(self) -> Path:
        return self.dir / "decisions.jsonl"

    @property
    def fills_path(self) -> Path:
        return self.dir / "fills.jsonl"

    @property
    def equity_path(self) -> Path:
        return self.dir / "equity.csv"

    @property
    def incidents_path(self) -> Path:
        return self.dir / "incidents.jsonl"

    # ------------------------------------------------------------------ write
    def _append(self, path: Path, payload: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, sort_keys=True, default=str) + "\n")

    def decision(
        self,
        session_date: date,
        actor: str,
        action: str,
        reason: str,
        symbol: str | None = None,
        rule: str = "",
        inputs: dict | None = None,
        outcome: str = "info",
        checks: Iterable[dict] | None = None,
    ) -> dict:
        payload = {
            "ts": _stamp(),
            "session": session_date.isoformat(),
            "actor": actor,
            "action": action,
            "symbol": symbol,
            "rule": rule,
            "reason": reason,
            "outcome": outcome,
            "inputs": inputs or {},
        }
        if checks is not None:
            payload["checks"] = list(checks)
        self._append(self.decisions_path, payload)
        return payload

    def fill(self, fill: Fill, session_date: date, note: str = "") -> dict:
        payload = {
            "ts": fill.ts.isoformat(timespec="seconds"),
            "session": session_date.isoformat(),
            "order_key": fill.order_key,
            "symbol": fill.symbol,
            "side": fill.side.value,
            "qty": fill.qty,
            "price": fill.price,
            "notional": round(fill.notional, 2),
            "fees": round(fill.fees, 4),
            "sleeve": fill.sleeve,
            "reason": fill.reason,
            "note": note,
        }
        self._append(self.fills_path, payload)
        return payload

    def equity(self, row: dict) -> None:
        file_exists = self.equity_path.exists()
        fieldnames = [
            "session",
            "ts",
            "nav",
            "cash",
            "gross",
            "gross_pct",
            "drawdown_pct",
            "day_pnl_pct",
            "window_return_pct",
            "positions",
            "regime",
            "hedge",
            "halted",
            "kill",
        ]
        with self.equity_path.open("a", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
            if not file_exists:
                writer.writeheader()
            writer.writerow(row)

    def incident(self, session_date: date, reason: str, actions: Iterable[str], detail: dict | None = None) -> dict:
        payload = {
            "ts": _stamp(),
            "session": session_date.isoformat(),
            "reason": reason,
            "actions": list(actions),
            "detail": detail or {},
        }
        self._append(self.incidents_path, payload)
        return payload

    # ------------------------------------------------------------------- read
    def read_decisions(self) -> list[dict]:
        return _read_jsonl(self.decisions_path)

    def read_fills(self) -> list[dict]:
        return _read_jsonl(self.fills_path)

    def read_incidents(self) -> list[dict]:
        return _read_jsonl(self.incidents_path)

    def read_equity(self) -> list[dict]:
        if not self.equity_path.exists():
            return []
        with self.equity_path.open("r", encoding="utf-8", newline="") as fh:
            return list(csv.DictReader(fh))

    def last_equity(self) -> dict | None:
        rows = self.read_equity()
        return rows[-1] if rows else None

    def executed_keys(self, session_date: date) -> set[str]:
        return {f["order_key"] for f in self.read_fills() if f["session"] == session_date.isoformat()}

    def executed_count(self, session_date: date) -> int:
        return sum(1 for f in self.read_fills() if f["session"] == session_date.isoformat())


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows: list[dict] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def write_report(path: str | Path, text: str) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8") as fh:
        fh.write(text)
    return target
