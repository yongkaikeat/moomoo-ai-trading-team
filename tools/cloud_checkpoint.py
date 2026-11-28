"""Versioned checkpoints and non-expiring single-writer ownership for QCA.

The head memory is the sole commit point. No lock stealing, implicit initialization,
control reset, or trading-enablement API is provided here. Initialization imports an
explicit operator-approved snapshot with cloud orders disabled.
"""
from __future__ import annotations

import json
import uuid
from copy import deepcopy
from pathlib import Path

from tools.qca_state import MemoryStore, PersistenceError, digest, encode

SCHEMA = 1
STATE_NAMES = {"strategy_state.json", "risk_state.json", "target_weights.json", "kill_state.json", "overlay.json",
               "positions.json", "overlay_pending.json", "overlay_closed.json"}
LOG_NAMES = {"decisions.jsonl", "fills.jsonl", "incidents.jsonl", "equity.csv", "shadow_no_overlay.jsonl",
             "benchmark.csv"}
REQUIRED = {"state/strategy_state.json", "state/risk_state.json", "state/target_weights.json",
            "state/kill_state.json", "logs/fills.jsonl", "logs/equity.csv", "logs/decisions.jsonl"}


class Busy(PersistenceError):
    pass


class AlreadyCompleted(PersistenceError):
    pass


def allowed_path(name: str) -> bool:
    parts = name.split("/")
    if name == "KILL":
        return True
    if len(parts) not in (2, 3) or (len(parts) == 3 and parts[1] != "shadow_v2"):
        return False
    return (parts[0] == "state" and parts[-1] in STATE_NAMES) or (
        parts[0] == "logs" and parts[-1] in LOG_NAMES
    )


def capture(root: Path) -> dict[str, str]:
    """Capture only declared operational files, never configs or credential files."""
    result = {}
    names = {"KILL"}
    for scope in ("", "shadow_v2/"):
        names.update(f"state/{scope}{name}" for name in STATE_NAMES)
        names.update(f"logs/{scope}{name}" for name in LOG_NAMES)
    for name in sorted(names):
        path = root / name
        if path.exists():
            if path.is_symlink() or root.resolve() not in path.resolve().parents:
                raise PersistenceError("snapshot path escapes its root")
            result[name] = path.read_text(encoding="utf-8")
    validate_files(result)
    return result


def write_files(root: Path, files: dict[str, str]) -> None:
    """Write declared operational files under root; validate_files has checked every path."""
    validate_files(files)
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def find_head(store: MemoryStore) -> str:
    """The one manifest an import created (Checkpoint.initialize writes it at control/head.json)."""
    heads = [m["id"] for m in store.list() if m.get("path") == "control/head.json"]
    if len(heads) != 1:
        raise PersistenceError(f"expected one control/head.json in the store, found {len(heads)}")
    return heads[0]


def controls(files: dict[str, str]) -> dict:
    try:
        kill = json.loads(files["state/kill_state.json"])
        strategy = json.loads(files["state/strategy_state.json"])
        if type(kill["engaged"]) is not bool or type(strategy["halted"]) is not bool:
            raise ValueError
        return {"kill": kill["engaged"] or "KILL" in files, "halt": strategy["halted"]}
    except (KeyError, TypeError, ValueError):
        raise PersistenceError("missing or invalid persistent controls") from None


def validate_files(files: dict[str, str]) -> None:
    if not REQUIRED.issubset(files) or any(not allowed_path(name) for name in files):
        raise PersistenceError("snapshot is incomplete or contains an undeclared path")
    for name, content in files.items():
        if not isinstance(content, str):
            raise PersistenceError("snapshot content must be UTF-8 text")
        # Inspect before chunking so a secret cannot be split across two chunks.
        from tools.qca_state import reject_secrets
        reject_secrets(content)
        try:
            if name.endswith(".json"):
                if not isinstance(json.loads(content), dict):
                    raise ValueError
            elif name.endswith(".jsonl"):
                for line in content.splitlines():
                    if line and not isinstance(json.loads(line), dict):
                        raise ValueError
        except (ValueError, TypeError):
            raise PersistenceError("invalid JSON in checkpoint; refusing partial journal recovery") from None
    controls(files)


class Checkpoint:
    def __init__(self, store: MemoryStore, head_id: str):
        self.store = store
        self.head_id = head_id
        self.head = store.get(head_id)
        self.value = self._parse(self.head.content)
        self.owner = None
        self.files: dict[str, str] = {}
        self.index: dict = {}

    @staticmethod
    def _parse(content: str) -> dict:
        try:
            value = json.loads(content)
            if (value["schema"] != SCHEMA or type(value["revision"]) is not int
                    or value["revision"] < 0 or value["purpose"] not in ("production", "validation")
                    or type(value["orders_enabled"]) is not bool
                    or not isinstance(value["controls"], dict)
                    or not all(isinstance(value[k], str) and value[k] for k in ("account", "code_hash", "config_hash"))):
                raise ValueError
            return value
        except (KeyError, ValueError, TypeError):
            raise PersistenceError("invalid or unsupported cloud manifest") from None

    def _object(self, path: str, value: dict) -> dict:
        memory = self.store.create(f"{path}/{uuid.uuid4().hex}.json", encode(value))
        return {"id": memory.id, "sha256": memory.sha256}

    def _read_object(self, reference: dict) -> dict:
        try:
            memory = self.store.get(reference["id"])
            if memory.sha256 != reference["sha256"]:
                raise PersistenceError("immutable checkpoint object was changed")
            result = json.loads(memory.content)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (KeyError, ValueError, TypeError):
            raise PersistenceError("invalid checkpoint reference or object") from None

    def _snapshot(self, files: dict[str, str]) -> dict:
        validate_files(files)
        index = {}
        for name, content in sorted(files.items()):
            old = self.index.get(name)
            if old and old["sha256"] == digest(content):
                index[name] = old
                continue
            previous = None
            remaining = content
            # Append-only journals use a linked chunk chain, not an ever-growing memory.
            if old and name.startswith("logs/") and content.startswith(self.files.get(name, "")):
                previous = old["tail"]
                remaining = content[len(self.files[name]):]
            for offset in range(0, len(remaining), 12_000):
                previous = self._object("chunks", {
                    "previous": previous, "text": remaining[offset:offset + 12_000],
                })
            index[name] = {"tail": previous, "sha256": digest(content), "bytes": len(content.encode())}
        reference = self._object("snapshots", {"files": index})
        self.index = index
        return reference

    @classmethod
    def initialize(cls, store: MemoryStore, files: dict[str, str], *, account: str,
                   code_hash: str, config_hash: str, purpose: str, operator: str) -> "Checkpoint":
        """Explicit import only, requiring an empty store; never called by a session."""
        if not operator.strip() or purpose not in ("production", "validation"):
            raise PersistenceError("operator and valid import purpose required")
        if any(True for _ in store.list()):
            raise PersistenceError("initialization requires an empty store")
        validate_files(files)
        instance = cls.__new__(cls)
        instance.store, instance.files, instance.index = store, {}, {}
        snapshot = instance._snapshot(files)
        value = {"schema": SCHEMA, "revision": 0, "purpose": purpose,
                 "account": account, "code_hash": code_hash, "config_hash": config_hash,
                 "owner": None, "pending": None, "snapshot": snapshot,
                 "controls": controls(files), "last_slot": None, "orders_enabled": False,
                 "credential_generation": 0, "credential_updated_at": None,
                 "import_operator": operator}
        head = store.create("control/head.json", encode(value))
        return cls(store, head.id)

    def acquire(self, *, account: str, code_hash: str, config_hash: str,
                session_id: str, slot: str, created_at: str, execute: bool = False) -> None:
        for field, wanted in (("account", account), ("code_hash", code_hash), ("config_hash", config_hash)):
            if self.value.get(field) != wanted:
                raise PersistenceError(f"cloud {field} does not match this run")
        if self.value.get("owner") is not None or self.value.get("pending") is not None:
            raise Busy("cloud owner or unresolved order exists; human recovery required")
        if not session_id or not slot or not created_at:
            raise PersistenceError("session identity, slot, and creation time required")
        if execute and (self.value["purpose"] != "production" or not self.value["orders_enabled"]):
            raise PersistenceError("cloud orders are not operator-enabled")
        if self.value.get("last_slot") and slot <= self.value["last_slot"]:
            raise AlreadyCompleted("schedule slot was already completed or is older")
        owner = {"session_id": session_id, "nonce": uuid.uuid4().hex,
                 "slot": slot, "created_at": created_at}
        proposed = deepcopy(self.value)
        proposed["owner"] = owner
        self._commit(proposed)
        self.owner = owner

    def assert_owned(self) -> None:
        current = self.store.get(self.head_id, self.head.version)
        if self.owner is None or current.sha256 != self.head.sha256 or self.value["owner"] != self.owner:
            raise PersistenceError("cloud ownership changed; stop before further broker operations")

    def _commit(self, proposed: dict) -> None:
        if self.owner is not None:
            self.assert_owned()
        proposed["revision"] = self.value["revision"] + 1
        updated = self.store.replace(self.head, encode(proposed))
        self.head, self.value = updated, proposed

    def restore(self, root: Path) -> None:
        self.assert_owned()
        if any(root.iterdir()):
            raise PersistenceError("restore requires an empty scratch directory")
        files, index = self.read_snapshot()
        write_files(root, files)
        self.files, self.index = files, index

    def read_snapshot(self) -> tuple[dict[str, str], dict]:
        """The committed files, verified. Read-only: snapshots are immutable, so no ownership is needed."""
        index = self._read_object(self.value["snapshot"])["files"]
        if not isinstance(index, dict) or len(index) > 40:
            raise PersistenceError("invalid checkpoint file index")
        files = {}
        for name, info in index.items():
            if not allowed_path(name):
                raise PersistenceError("unsafe checkpoint path")
            tail = info["tail"]
            chunks, seen = [], set()
            total = 0
            while tail is not None:
                if tail["id"] in seen:
                    raise PersistenceError("cyclic journal chunk chain")
                seen.add(tail["id"])
                part = self._read_object(tail)
                text = part["text"]
                total += len(text.encode())
                if total > info["bytes"]:
                    raise PersistenceError("checkpoint chunk sizes exceed declared file size")
                chunks.append(text)
                tail = part["previous"]
            content = "".join(reversed(chunks))
            if digest(content) != info["sha256"] or len(content.encode()) != info["bytes"]:
                raise PersistenceError("checkpoint file checksum or size mismatch")
            files[name] = content
        validate_files(files)
        if controls(files) != self.value["controls"]:
            raise PersistenceError("checkpoint controls disagree with the manifest")
        return files, index

    def save(self, files: dict[str, str], *, pending=...):
        self.assert_owned()
        validate_files(files)
        for name, previous in self.files.items():
            if name.startswith("logs/") and not files.get(name, "").startswith(previous):
                raise PersistenceError("a worker may not truncate or rewrite durable journals")
        old_resets = json.loads(self.files["state/kill_state.json"]).get("resets", [])
        new_resets = json.loads(files["state/kill_state.json"]).get("resets", [])
        if old_resets != new_resets:
            raise PersistenceError("a worker may not change the human reset audit trail")
        after = controls(files)
        if any(self.value["controls"].get(k) and not after[k] for k in ("kill", "halt")):
            raise PersistenceError("a worker may not clear persistent kill/halt controls")
        proposed = deepcopy(self.value)
        proposed["snapshot"] = self._snapshot(files)
        proposed["controls"] = after
        if pending is not ...:
            proposed["pending"] = pending
        self._commit(proposed)
        self.files = deepcopy(files)

    def event(self, payload: dict):
        self.assert_owned()
        proposed = deepcopy(self.value)
        proposed["pending"] = payload
        self._commit(proposed)

    def credential_refreshed(self, timestamp: str):
        proposed = deepcopy(self.value)
        proposed["credential_generation"] += 1
        proposed["credential_updated_at"] = timestamp
        self._commit(proposed)

    def release(self, *, completed: bool):
        self.assert_owned()
        if self.value["pending"] is not None:
            raise PersistenceError("cannot release ownership with an unresolved broker operation")
        proposed = deepcopy(self.value)
        if completed:
            proposed["last_slot"] = self.owner["slot"]
        proposed["owner"] = None
        self._commit(proposed)
        self.owner = None
