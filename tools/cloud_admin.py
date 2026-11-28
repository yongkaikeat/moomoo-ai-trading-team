"""Operator-only changes to the cloud trading store. Never run by an agent or a scheduled session.

    python -m tools.cloud_admin import --operator NAME   # copy local state/ and logs/ into the empty store
    python -m tools.cloud_admin pin --operator NAME      # accept this checkout's code and config hashes
    python -m tools.cloud_admin enable --operator NAME --terminal 4,5 --cancelled 5 --evidence TEXT
    python -m tools.cloud_admin release --operator NAME  # free the lock of a stopped run that sent no order
    python -m tools.cloud_admin recover --operator NAME [--cut-traded]  # record a stopped run's order, then free it

Each command needs a terminal (an agent has none), the operator PAT from .env, and no state API
token in the environment (a cloud sandbox has one). Stop the local scheduler before `import`:
after it, the store is authoritative and local trading must not resume from local files.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from copy import deepcopy
from datetime import date, datetime, time, timezone
from pathlib import Path
from types import SimpleNamespace

import settings
from tools.cloud_checkpoint import Checkpoint, capture, find_head, write_files
from tools.qca_state import MemoryStore, PersistenceError, QcaApi, encode, identifier
from tools.run_cloud_session import ET, ROOT, fingerprints, quantity


def _refuse_unless_operator() -> None:
    if not sys.stdin.isatty():
        raise PersistenceError("operator command: run it in a terminal, never from an agent or a pipe")
    if os.environ.get("QCA_STATE_API_TOKEN"):
        raise PersistenceError("operator command: refused where the cloud state token is present")


def _commit(checkpoint: Checkpoint, change: dict, operator: str) -> dict:
    if checkpoint.value.get("owner") is not None or checkpoint.value.get("pending") is not None:
        raise PersistenceError("a cloud run owns the store or an order is unresolved; resolve that first")
    proposed = {**deepcopy(checkpoint.value), **change}
    proposed.setdefault("operator_log", []).append(
        {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "operator": operator, "change": sorted(change)})
    checkpoint._commit(proposed)
    return {"head_id": checkpoint.head_id, "revision": checkpoint.value["revision"], "changed": sorted(change)}


def _release(checkpoint: Checkpoint, api: QcaApi, operator: str) -> dict:
    """Clear an owner left by a run that stopped before any broker operation. A person decides."""
    owner = checkpoint.value.get("owner")
    if owner is None:
        raise PersistenceError("no run owns the store; nothing to release")
    if checkpoint.value.get("pending") is not None:
        raise PersistenceError("an order is unresolved; reconcile it with the broker before any release")
    status = api.request("GET", f"/sessions/{identifier(owner['session_id'], 'sess_')}").get("status")
    if status == "running":
        raise PersistenceError("the owning session is still running; wait for it to stop")
    proposed = {**deepcopy(checkpoint.value), "owner": None}
    proposed.setdefault("operator_log", []).append(
        {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "operator": operator,
         "change": ["owner released"], "session_id": owner["session_id"], "slot": owner.get("slot")})
    checkpoint._commit(proposed)
    return {"head_id": checkpoint.head_id, "revision": checkpoint.value["revision"],
            "released": owner["session_id"], "slot_completed": False}


def _recover(checkpoint: Checkpoint, api, operator: str, cfg, rows: list[dict], *, cut_traded: bool = False) -> dict:
    """Record the broker's result of an order left pending by a run whose session stopped, then free the store.

    23 Nov: the 05:00 ET check's session ended while its command still ran. The IEF sell it had just
    placed filled at the broker, but no run recorded it, so the store stayed locked. A person runs this
    after reading the broker: it appends the fill with the runner's own bookkeeping and never rewrites
    a journal. `cut_traded` says every order of the approved cut has now filled.
    """
    from broker.runner import Session
    from broker.types import Fill, Side, fees_for
    from risk.journal import Journal
    from strategy.engine import load_risk_overlay
    from strategy.state import StrategyState, write_json

    owner, pending = checkpoint.value.get("owner"), checkpoint.value.get("pending")
    if owner is None or pending is None:
        raise PersistenceError("no stopped run with an unresolved order; nothing to recover")
    if api.request("GET", f"/sessions/{identifier(owner['session_id'], 'sess_')}").get("status") == "running":
        raise PersistenceError("the owning session is still running; wait for it to stop")
    intent = pending.get("intent") or {}
    row = next((r for r in rows if str(r.get("order_id")) == str(pending.get("order_id") or "-")), None)
    if row is None or not intent:
        raise PersistenceError("the pending order is not in the broker history; reconcile it by hand")
    terminal = {str(s) for s in checkpoint.value.get("reconciliation", {}).get("terminal_statuses", [])}
    if str(row["status"]) not in terminal:
        raise PersistenceError(f"the broker order is still open (status {row['status']}); wait for it to end")
    if str(row.get("text")) != pending.get("order_key"):
        raise PersistenceError("the broker order's remark is not the pending order's key")
    filled, day, side = quantity(row["cum_qty"]), date.fromisoformat(intent["session"]), Side(intent["side"])
    checkpoint.owner = owner  # the person takes over the stopped run's lock, so journals change only by append
    checkpoint.files, _ = checkpoint.read_snapshot()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        write_files(root, checkpoint.files)
        journal, path = Journal(str(root / "logs")), root / "state" / "strategy_state.json"
        state = StrategyState.from_dict(json.loads(path.read_text(encoding="utf-8")))
        if filled:
            holding = state.holdings.get(intent["symbol"])
            fill = Fill(order_key=intent["order_key"], symbol=intent["symbol"], side=side, qty=filled,
                        price=float(row["avg_fill_price"]), ts=datetime.fromtimestamp(int(row["update_time"]) / 1e6, timezone.utc),
                        fees=fees_for(filled, side, cfg.fees), sleeve=holding.sleeve if holding else "core",
                        reason="recorded by the operator: the run that placed it had stopped")
            journal.fill(fill, day)
            Session._apply_to_state(SimpleNamespace(cfg=cfg), state, fill, day)  # the runner's own bookkeeping
            state.day_orders_executed += 1
        if cut_traded:
            state.rebalance_multiplier = load_risk_overlay(root / "state" / "overlay.json", day).risk_multiplier
        write_json(path, state.to_dict())
        done = {"order_id": str(row["order_id"]), "status": str(row["status"]), "filled": filled,
                "price": row.get("avg_fill_price"), "session_id": owner["session_id"],
                "rebalance_multiplier": state.rebalance_multiplier}
        journal.decision(session_date=day, actor="Operator", action="operator_recovery", symbol=intent["symbol"],
                         reason="the run that placed this order had stopped; its broker result is recorded",
                         rule="cloud_admin.recover", outcome="recorded", inputs=done)
        checkpoint.save(capture(root), pending=None)
    proposed = {**deepcopy(checkpoint.value), "owner": None}
    proposed.setdefault("operator_log", []).append(
        {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "operator": operator,
         "change": ["order recorded", "owner released"], **done})
    checkpoint._commit(proposed)
    checkpoint.owner = None
    return {"head_id": checkpoint.head_id, "revision": checkpoint.value["revision"], **done}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("import", "pin", "enable", "release", "recover"))
    parser.add_argument("--cut-traded", action="store_true", help="recover: every order of the approved cut has filled")
    parser.add_argument("--operator", required=True)
    parser.add_argument("--terminal", help="comma-separated broker statuses verified as terminal")
    parser.add_argument("--cancelled", help="comma-separated broker statuses verified as cancelled")
    parser.add_argument("--evidence", help="where the status evidence is recorded")
    args = parser.parse_args(argv)
    try:
        _refuse_unless_operator()
        from tools.qca_export import _token
        api = QcaApi(_token())
        cfg = settings.load(str(ROOT / "config.yaml"))
        store = MemoryStore(api, cfg.get("qca.cloud_state.store_id"))
        account, code_hash, config_hash = fingerprints(cfg)
        if args.action == "import":
            if subprocess.run(["pgrep", "-fx", "bash ./tools/local_schedule.sh"], capture_output=True).returncode == 0:
                raise PersistenceError("the local scheduler is running; stop it before the import")
            checkpoint = Checkpoint.initialize(store, capture(ROOT), account=account, code_hash=code_hash,
                                               config_hash=config_hash, purpose="production", operator=args.operator)
            result = {"head_id": checkpoint.head_id, "revision": 0, "orders_enabled": False}
        else:
            checkpoint = Checkpoint(store, find_head(store))
            if args.action == "release":
                result = _release(checkpoint, api, args.operator)
            elif args.action == "recover":  # one read-only broker call: the order history of the pending day
                from broker.moomoo_mcp_client import MoomooMcpClient
                intent = (checkpoint.value.get("pending") or {}).get("intent") or {}
                if not intent.get("session"):
                    raise PersistenceError("no unresolved order to recover; use release for a lock alone")
                day = date.fromisoformat(intent["session"])
                rows = MoomooMcpClient.from_config(cfg).history_orders(
                    time_begin=int(datetime.combine(day, time(0), tzinfo=ET).timestamp() * 1_000_000),
                    time_end=int(datetime.now(timezone.utc).timestamp() * 1_000_000))
                result = _recover(checkpoint, api, args.operator, cfg, rows, cut_traded=args.cut_traded)
            elif args.action == "pin":
                result = _commit(checkpoint, {"code_hash": code_hash, "config_hash": config_hash}, args.operator)
            else:
                if not (args.terminal and args.cancelled and args.evidence):
                    raise PersistenceError("enable needs --terminal, --cancelled and --evidence")
                terminal = [s.strip() for s in args.terminal.split(",") if s.strip()]
                cancelled = [s.strip() for s in args.cancelled.split(",") if s.strip()]
                if not set(cancelled) <= set(terminal):
                    raise PersistenceError("every cancelled status must also be terminal")
                result = _commit(checkpoint, {"orders_enabled": True, "reconciliation": {
                    "terminal_statuses": terminal, "cancelled_statuses": cancelled, "evidence": args.evidence}},
                    args.operator)
        print(encode(result))
        return 0
    except PersistenceError as exc:
        print(f"BLOCKED: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
