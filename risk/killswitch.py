"""Kill switch: engage automatically, reset manually, never touch virtual funds.

Handbook §10 prohibits Reset Cards and any revival mechanism that restores virtual
funds. `reset()` here clears *our* control state only — it cannot, and must never,
ask the broker to restore an account balance.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from .journal import Journal

SAFE_RESET_NOTE = (
    "Manual reset clears local control state only. It does not restore virtual funds, "
    "and no Reset Card or revival feature may be used (handbook §10)."
)


@dataclass
class KillState:
    engaged: bool = False
    reason: str = ""
    engaged_at: str = ""
    engaged_by: str = ""
    actions: list[str] = field(default_factory=list)
    resets: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "engaged": self.engaged,
            "reason": self.reason,
            "engaged_at": self.engaged_at,
            "engaged_by": self.engaged_by,
            "actions": self.actions,
            "resets": self.resets,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "KillState":
        return cls(
            engaged=bool(raw.get("engaged", False)),
            reason=raw.get("reason", ""),
            engaged_at=raw.get("engaged_at", ""),
            engaged_by=raw.get("engaged_by", ""),
            actions=list(raw.get("actions", [])),
            resets=list(raw.get("resets", [])),
        )


class KillSwitch:
    def __init__(
        self,
        kill_file: str = "KILL",
        state_file: str = "state/kill_state.json",
        journal: Journal | None = None,
    ) -> None:
        self.kill_file = Path(kill_file)
        self.state_file = Path(state_file)
        self.journal = journal or Journal()

    @property
    def state(self) -> KillState:
        if not self.state_file.exists():
            return KillState()
        with self.state_file.open("r", encoding="utf-8") as fh:
            return KillState.from_dict(json.load(fh))

    def _save(self, state: KillState) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        with self.state_file.open("w", encoding="utf-8") as fh:
            json.dump(state.to_dict(), fh, indent=2, sort_keys=True)
            fh.write("\n")

    def is_active(self) -> bool:
        return self.kill_file.exists() or self.state.engaged

    def reason(self) -> str:
        if self.kill_file.exists():
            return "KILL file present"
        return self.state.reason

    def engage(self, reason: str, session_date: date, actions: list[str], by: str = "monitor") -> KillState:
        state = self.state
        state.engaged = True
        state.reason = reason
        state.engaged_at = datetime.now().astimezone().isoformat(timespec="seconds")
        state.engaged_by = by
        state.actions = list(actions)
        self._save(state)
        self.journal.incident(session_date, reason, actions, {"by": by})
        return state

    def reset(self, operator: str, reason: str, session_date: date) -> KillState:
        if not operator or not reason:
            raise ValueError("an operator name and a reason are required to reset the kill switch")
        state = self.state
        state.resets.append(
            {
                "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "operator": operator,
                "reason": reason,
                "note": SAFE_RESET_NOTE,
            }
        )
        state.engaged = False
        state.reason = ""
        self._save(state)
        if self.kill_file.exists():
            self.kill_file.unlink()
        self.journal.decision(
            session_date=session_date,
            actor="operator",
            action="kill_switch_reset",
            reason=reason,
            rule="manual_reset_only",
            inputs={"operator": operator, "note": SAFE_RESET_NOTE},
            outcome="reset",
        )
        return state
