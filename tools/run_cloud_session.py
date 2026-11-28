"""One restart-safe QCA session; dry-run by default, never a local/mock fallback.

Requires an explicitly imported manifest and a real QCA session ID. Production
activation remains gated by operator approval and verified reconciliation metadata.
Failures retain non-expiring ownership for human recovery, including dry-run failures.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
import traceback
import urllib.parse
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

import settings
from broker.adapter import ExecutionSafetyError
from broker.ledger import rebuild
from broker.moomoo_mcp import REMARK_PREFIX, MoomooMcpBroker
from broker.moomoo_mcp_client import MoomooMcpClient, MoomooMcpError, to_bare
from broker.runner import Session, account_identity
from tools.cloud_checkpoint import AlreadyCompleted, Busy, Checkpoint, capture, find_head, write_files
from tools.qca_state import MemoryStore, PersistenceError, QcaApi, digest, encode, identifier, reject_secrets
from tools.run_session import placement_refusal, record_overlay_outputs

ET = ZoneInfo("America/New_York")
# QCA moves a command that runs 300 s to the background, and an agent may then end the session while an
# order is still open (23 Nov). Startup takes about 2 minutes, so orders stop waiting 240 s after the start.
FILLS_END_AFTER_SECONDS = 240
ROOT = Path(__file__).resolve().parents[1]


def fingerprints(cfg) -> tuple[str, str, str]:
    account = str(cfg.get("moomoo.acc_id") or "")
    if not account or cfg.get("moomoo.venue") != "sim":
        raise PersistenceError("a configured paper account is required")
    identity = digest(encode({"id": account, "venue": "sim", "label": cfg.get("account.competition_account_label")}))
    rules = {k: cfg.raw[k] for k in ("account", "competition_rules", "internal", "universe",
                                    "strategy", "hedge_sleeve", "risk", "execution", "schedules")}
    rules = deepcopy(rules)
    for key in ("rehearsal_account_id", "rehearsal_log_dir", "rehearsal_state_dir"):
        rules["account"].pop(key, None)
    rules["risk"]["kill_switch"].pop("kill_file", None)
    content_hash = hashlib.sha256()
    paths = [ROOT / "settings.py", ROOT / "requirements.txt", ROOT / "agent_config/mcp_tools.json"]
    for module in ("broker", "risk", "strategy", "tools", "backtest"):
        paths.extend((ROOT / module).glob("*.py"))
    for path in sorted(paths):
        content_hash.update(str(path.relative_to(ROOT)).encode() + b"\0" + path.read_bytes() + b"\0")
    return identity, content_hash.hexdigest(), digest(encode(rules))


def slot_kind(cfg, now: datetime) -> str | None:
    from strategy.market import _us_equity_calendar
    now = now.astimezone(ET)
    end = cfg.get("strategy.end_of_window")
    end_day = datetime.fromisoformat(end["flatten_date"]).date()
    calendar = _us_equity_calendar(now.year)
    if now.date() > end_day or not calendar.is_session(now.date()):
        return None
    if now.date() == end_day and now >= calendar.session_close(now.date()):
        return None
    # Checks at 03:00 and 03:30 refresh the Moomoo token for the AI's 03:45 early recommendation, before
    # pre-market trading opens at 04:00 (gate check O4 blocks orders before then).
    if now.hour < 3 or now.hour > 19:
        return None
    slot = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
    if end["flatten_enabled"] and now.date() == end_day and slot.strftime("%H:%M") >= end["flatten_at_et"]:
        return "final-flatten"
    # 10:30 (rebalance deployment) and 16:00 (close-report deployment) are safety checks too.
    return {"03:45": "pre-market", "08:45": "pre-market", "10:00": "rebalance",
            "16:30": "close-report"}.get(slot.strftime("%H:%M"), "monitor")


def quantity(value) -> int:
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0 or number != number.to_integral_value():
            raise ValueError
        return int(number)
    except (InvalidOperation, ValueError):
        raise ExecutionSafetyError("invalid broker share quantity") from None


def verify_history(rows: list[dict], fills: list[dict], terminal_statuses: list, *, require_terminal=True):
    """Reconcile aggregate fills by deterministic remark without guessing raw enums.

    Native numeric terminal statuses must be verified and recorded by an operator
    before execution. Fully filled quantities alone are sufficient for read-only
    inspection, but live admission also demands a documented terminal status.
    """
    broker_qty, journal_qty = {}, {}
    for row in rows:
        required = ("order_id", "symbol", "side", "qty", "cum_qty", "avg_fill_price", "status", "text")
        if not all(key in row for key in required):
            raise ExecutionSafetyError("order history cannot support complete reconciliation")
        total, filled = quantity(row["qty"]), quantity(row["cum_qty"])
        if filled > total:
            raise ExecutionSafetyError("broker fill exceeds order quantity")
        if require_terminal and str(row["status"]) not in {str(s) for s in terminal_statuses}:
            raise ExecutionSafetyError("unverified or nonterminal broker order status")
        if filled:
            side = {"1": "buy", "2": "sell", "BUY": "buy", "SELL": "sell"}.get(str(row["side"]).upper())
            if side is None or not str(row["text"]).startswith(REMARK_PREFIX):
                raise ExecutionSafetyError("filled order has unknown side or was not placed by this system")
            key = (str(row["text"])[len(REMARK_PREFIX):], to_bare(row["symbol"]), side)
            broker_qty[key] = broker_qty.get(key, 0) + filled
    for fill in fills:
        key = (fill["order_key"], fill["symbol"], fill["side"])
        journal_qty[key] = journal_qty.get(key, 0) + quantity(fill["qty"])
    if broker_qty != journal_qty:
        raise ExecutionSafetyError("historical broker fills and durable journal do not reconcile")


class CloudHooks:
    def __init__(self, checkpoint: Checkpoint, root: Path, *, commit_state: bool,
                 api: QcaApi, vault_id: str, credential_id: str):
        self.checkpoint, self.root, self.commit_state = checkpoint, root, commit_state
        self.api, self.vault_id, self.credential_id = api, vault_id, credential_id

    def runner(self, event: str, payload: dict):
        self.checkpoint.assert_owned()
        if not self.commit_state:
            if event == "approved_intent":
                raise ExecutionSafetyError("validation must never submit orders")
            return
        pending = self.checkpoint.value["pending"]
        if event == "approved_intent":
            if pending is not None:
                raise ExecutionSafetyError("previous broker operation is unresolved")
            pending = {"event": event, "intent": payload}
        elif event == "fill_recorded":
            if not pending or pending.get("event") != "fill_observed":
                raise ExecutionSafetyError("fill was not durably observed by the broker transport")
            if payload["remaining"] == 0:
                pending = None
        elif event == "cancelled":
            if not pending or pending.get("event") != "cancel_confirmed":
                raise ExecutionSafetyError("broker cancellation was not confirmed")
            pending = None
        self.checkpoint.save(capture(self.root), pending=pending)

    def broker(self, event: str, payload: dict):
        if not self.commit_state:
            raise ExecutionSafetyError("validation broker is read-only")
        previous = self.checkpoint.value["pending"]
        if previous is None:
            raise ExecutionSafetyError("broker mutation without a durable approved intent")
        if event == "fill_observed":
            filled = quantity(payload.get("qty"))
            requested = quantity(previous["intent"]["qty"])
            try:
                price = Decimal(str(payload.get("price")))
            except InvalidOperation:
                raise ExecutionSafetyError("invalid observed fill price") from None
            if filled > requested or not price.is_finite() or (filled and price <= 0):
                raise ExecutionSafetyError("observed fill does not match approved intent")
        pending = {**previous, **payload, "event": event}
        from risk.journal import Journal
        Journal(str(self.root / "logs")).decision(
            session_date=datetime.now(ET).date(), actor="ExecutionTrader", action=event,
            reason="durable broker operation", inputs=payload, rule="cloud.execution", outcome="recorded",
        )
        self.checkpoint.save(capture(self.root), pending=pending)

    def token(self, grant: dict):
        self.checkpoint.assert_owned()
        self.api.update_grant(self.vault_id, self.credential_id, grant)
        timestamp = datetime.fromtimestamp(float(grant["token"]["_obtained_at"]), timezone.utc).isoformat()
        self.checkpoint.credential_refreshed(timestamp)

    def cancellation(self, row: dict) -> bool:
        pending = self.checkpoint.value["pending"] or {}
        status = str(row.get("status"))
        verified = self.checkpoint.value.get("reconciliation", {}).get("cancelled_statuses", [])
        if status not in {str(s) for s in verified} or str(row.get("order_id")) != pending.get("order_id"):
            return False
        # A fill racing with cancellation must be recovered, never discarded or retried.
        return quantity(row.get("cum_qty")) == quantity(pending.get("qty", 0))


def current_session(api: QcaApi, deployment_id: str) -> str:
    """This run's own session: a scheduled run's message is static, and its sandbox gets only Vault variables."""
    identifier(deployment_id, "dep_")
    page = api.request("GET", "/sessions?" + urllib.parse.urlencode({"deployment_id": deployment_id, "limit": 10}))
    now = datetime.now(timezone.utc)
    live = [s["id"] for s in page.get("data") or [] if s.get("status") == "running"
            and s.get("deployment_id") == deployment_id
            and 0 <= (now - datetime.fromisoformat(s["created_at"].replace("Z", "+00:00"))).total_seconds() < 900]
    if len(live) != 1:
        raise PersistenceError(f"expected one running session of {deployment_id} from the last 15 minutes, found {len(live)}")
    return live[0]


def restore_only(api: QcaApi, store_id: str, head_id: str, target: Path) -> dict:
    """Copy the latest committed state into target for reading. No broker, no ownership, nothing committed."""
    checkpoint = Checkpoint(MemoryStore(api, store_id), head_id)
    files, _ = checkpoint.read_snapshot()
    write_files(target, files)
    return {"status": "restored", "revision": checkpoint.value["revision"], "files": len(files),
            "kill": checkpoint.value["controls"]["kill"], "halt": checkpoint.value["controls"]["halt"],
            "orders_sent": 0}


def validate_grant_generation(checkpoint: Checkpoint, inline: str):
    try:
        grant = json.loads(inline)
        obtained = datetime.fromtimestamp(float(grant["token"].get("_obtained_at", 0)), timezone.utc)
        changed = checkpoint.value.get("credential_updated_at")
        # CloudHooks.token records a refresh with this same microsecond rounding, so the newest grant
        # equals the record. Comparing the raw float judged about 38% of fresh grants outdated
        # (2026-11-19, 10:00 ET): no run could refresh again, and the failed run kept the lock.
        if changed and obtained < datetime.fromisoformat(changed):
            raise PersistenceError("this QCA session has an outdated Vault grant; start a fresh session")
    except (ValueError, KeyError, TypeError):
        raise PersistenceError("a valid inline Vault grant is required") from None


def _where(exc: BaseException) -> str:
    """The type and the line that raised it; never the message, which may hold a broker payload."""
    frame = traceback.extract_tb(exc.__traceback__)[-1]
    return f"{type(exc).__name__} at {Path(frame.filename).name}:{frame.lineno}"


@contextmanager
def _frees_on_broker_read_error(checkpoint: Checkpoint):
    """A Moomoo error with nothing pending frees the store, so the next run tries again.

    23 Nov: a Moomoo error reply at 09:30 and 11:30 ET kept the lock, and every later run skipped
    until a person released it. Every order intent is saved before its broker call, and an error
    during an order is an ExecutionSafetyError, so a MoomooMcpError with nothing pending comes from
    a read (account, positions, history, quotes) and leaves nothing at the broker to reconcile.
    """
    try:
        yield
    except MoomooMcpError as exc:
        if checkpoint.value["pending"] is not None:
            raise
        checkpoint.release(completed=False)
        raise PersistenceError(f"Moomoo read failed ({_where(exc)}); nothing pending, store released, "
                               "the next run tries again") from None


def run(cfg, *, api: QcaApi, store_id: str, head_id: str, report_store_id: str,
        session_id: str, vault_id: str, credential_id: str, execute: bool = False,
        overlay: Path | None = None, mirror: Path | None = None, started: float | None = None) -> dict:
    identifier(session_id, "sess_")
    if store_id == report_store_id:
        raise PersistenceError("trading and report stores must be separate")
    now = datetime.now(ET)
    kind = slot_kind(cfg, now)
    if kind is None:
        return {"status": "outside_window", "orders_sent": 0}
    session_meta = api.request("GET", f"/sessions/{session_id}")
    created = datetime.fromisoformat(session_meta["created_at"].replace("Z", "+00:00"))
    if not created.tzinfo or session_meta.get("id") != session_id:
        raise PersistenceError("invalid cloud session identity")
    slot = created.astimezone(ET).replace(minute=(created.minute // 15) * 15, second=0, microsecond=0)
    if (now - created).total_seconds() < 0 or (now - created).total_seconds() >= 900:
        raise PersistenceError("cloud session is stale; do not replay missed schedule slots")
    refusal = placement_refusal(cfg, broker="moomoo", rehearsal=False, no_dry_run=execute)
    if refusal:
        raise PersistenceError(refusal)
    account_key, code_hash, config_hash = fingerprints(cfg)
    checkpoint = Checkpoint(MemoryStore(api, store_id), head_id)
    if checkpoint.value.get("final_flatten_complete"):
        return {"status": "competition_complete", "orders_sent": 0}
    if execute and not checkpoint.value.get("reconciliation", {}).get("terminal_statuses"):
        raise PersistenceError("live admission requires verified broker terminal-status evidence")
    if not os.environ.get("MOOMOO_TOKEN_JSON"):
        raise PersistenceError("cloud broker grant must be injected from Vault; no local token fallback")
    # Before the lock: a session with an outdated grant must not leave the store owned.
    validate_grant_generation(checkpoint, os.environ["MOOMOO_TOKEN_JSON"])
    checkpoint.acquire(account=account_key, code_hash=code_hash, config_hash=config_hash,
                       session_id=session_id, slot=slot.isoformat(), created_at=created.isoformat(), execute=execute)
    restored_revision = checkpoint.value["revision"]
    with _frees_on_broker_read_error(checkpoint), tempfile.TemporaryDirectory(prefix="qca-trading-") as directory:
        root = Path(directory)
        checkpoint.restore(root)
        raw = deepcopy(cfg.raw)
        raw["paths"]["state_dir"] = str(root / "state")
        raw["paths"]["log_dir"] = str(root / "logs")
        raw["risk"]["kill_switch"]["kill_file"] = str(root / "KILL")
        scoped = settings.Config(raw=raw, path=cfg.path)
        # The AI's advice reaches the rules only through a person's approval in Slack: each pre-market
        # --overlay (written by the research analyst at 03:45 and 08:45) is kept as a recommendation,
        # and the first run after an approval applies it; a decision stays until another replaces it.
        # A pre-market run first acts on a reply to the earlier advice, then posts the new one. Slack is
        # used only when the run executes: a dry run cannot save the recommendation.
        from tools import approval
        slack = None if execute else ""
        overlay_status = approval.decide(root, scoped, now, token=slack) or None
        if overlay is not None:
            asked = approval.request(overlay, root, scoped, now, token=slack)
            overlay_status = f"{overlay_status}; then {asked}" if overlay_status else asked
        from strategy.state import StrategyState
        state = StrategyState.from_dict(json.loads(checkpoint.files["state/strategy_state.json"]))
        if now.date() < state.window_start:
            raise PersistenceError("run precedes imported competition window")
        hooks = CloudHooks(checkpoint, root, commit_state=execute, api=api,
                           vault_id=vault_id, credential_id=credential_id)
        client = MoomooMcpClient.from_config(scoped)
        client.before_broker = checkpoint.assert_owned
        client.persist_token = hooks.token
        client.execution_event = hooks.broker
        client.confirm_cancellation = hooks.cancellation
        broker = MoomooMcpBroker.from_config(scoped, client)
        account = broker.account()
        if not account.is_paper or not account.is_competition_account(scoped.get("account.competition_account_label")):
            raise PersistenceError("cloud account is not the declared competition paper account")
        if state.account_id != account_identity(account):
            raise PersistenceError("cloud snapshot account identity differs from broker")
        ledger = rebuild(float(scoped.get("account.starting_nav_usd")), root / "logs")
        actual_qty = {s: p.qty for s, p in account.positions.items() if p.qty}
        if actual_qty != {s: q for s, q in ledger.qty.items() if q}:
            raise PersistenceError("cloud ledger and broker positions do not reconcile")
        begin = datetime.combine(state.window_start, datetime.min.time(), tzinfo=ET)
        history = client.history_orders(time_begin=int(begin.timestamp() * 1_000_000),
                                        time_end=int(datetime.now(timezone.utc).timestamp() * 1_000_000))
        from risk.journal import Journal
        verify_history(history, Journal(str(root / "logs")).read_fills(),
                       checkpoint.value.get("reconciliation", {}).get("terminal_statuses", []),
                       require_terminal=execute)
        session = Session(scoped, broker, now_et=now, dry_run=not execute,
                          checkpoint=hooks.runner)
        session.fill_deadline = None if started is None else started + FILLS_END_AFTER_SECONDS
        result = session.run()
        try:
            record_overlay_outputs(session, result)
        except Exception as exc:  # comparison evidence only: it must never keep the store locked
            print(f"overlay comparison not recorded: {type(exc).__name__}")
        if execute:
            checkpoint.save(capture(root))
            if kind == "final-flatten" and result.account_after and not any(
                position.qty for position in result.account_after.positions.values()
            ):
                proposed = deepcopy(checkpoint.value)
                proposed["final_flatten_complete"] = True
                checkpoint._commit(proposed)
        summary = {"status": "complete", "session_id": session_id, "kind": kind,
                   "broker": "moomoo", "dry_run": not execute,
                   "restored_revision": restored_revision, "saved_revision": checkpoint.value["revision"],
                   "code_hash": code_hash, "config_hash": config_hash,
                   "orders_planned": len(result.plan.orders), "fills_recorded": len(result.fills),
                   "vetoed": sum(1 for r in result.gate_results if not r.approved), "overlay": overlay_status,
                   "kill": checkpoint.value["controls"]["kill"], "halt": checkpoint.value["controls"]["halt"]}
        reject_secrets(encode(summary))
        MemoryStore(api, report_store_id).create(f"runs/{session_id}.json", encode(summary))
        checkpoint.release(completed=execute)
        if mirror is not None:
            # A readable copy for the agents that report on this run; the store stays authoritative.
            write_files(mirror, capture(root))
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    # Store, Vault and credential ids default to config.yaml qca.cloud_state; the head is found by path.
    for field in ("store-id", "head-id", "report-store-id", "session-id", "vault-id", "credential-id"):
        parser.add_argument(f"--{field}")
    parser.add_argument("--deployment-id", help="find this run's own session (scheduled runs)")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--overlay", type=Path, help="pre-market risk overlay to apply, if it loads")
    parser.add_argument("--mirror", type=Path, help="after the run, copy state/ and logs/ here for reading")
    parser.add_argument("--restore-only", type=Path, metavar="DIR",
                        help="copy the latest committed state/ and logs/ into DIR; no broker, no lock")
    parser.add_argument("--news", type=Path, metavar="FILE",
                        help="write Moomoo's economic calendar and news to FILE for the pre-market research; "
                             "read-only: no order, no lock, no state, and it never refreshes the token")
    args = parser.parse_args()
    if args.news is not None:
        print(encode(write_news(args.news)))
        return 0
    since = datetime.now(timezone.utc)
    payload, code = _outcome(args)
    print(encode(payload))
    if args.restore_only is None and payload.get("status") != "outside_window":
        root = args.mirror or ROOT
        # The page shows this run's own result in its row: the session is still running while it posts.
        notify(payload, code, since, root / "logs", publish_dashboard(root, f"{args.deployment_id}={payload.get('status')}"))
    return code


def write_news(out: Path) -> dict:
    """Moomoo news for the research analyst, who may not call Moomoo itself. Never fails the run."""
    from tools import news
    try:
        now = datetime.now(timezone.utc)
        text = news.moomoo_digest(now, settings.load("config.yaml"),
                                  hours=66.0 if now.astimezone(ET).weekday() == 0 else 18.0)
        reject_secrets(text)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
        skipped = next((line for line in text.splitlines() if "Moomoo skipped" in line), "")
        return {"status": "news written", "file": str(out), "moomoo": skipped.strip("- ()") or "used", "orders_sent": 0}
    except Exception as exc:
        return {"status": "news not written", "reason": type(exc).__name__, "orders_sent": 0}


def publish_dashboard(root: Path, this_run: str = "") -> str:
    """Rebuild the dashboard from root's logs/ and state/ and upload it to the public page.

    Returns the page's URL, or "" when nothing was published. Display only: never stops trading.
    """
    token = os.environ.get("DASHBOARD_PUSH_TOKEN", "")
    if not token:
        return ""
    try:
        cfg = settings.load("config.yaml")
        repo, url = cfg.get("dashboard.publish_repo", ""), cfg.get("dashboard.public_url", "")
        if not (repo and url):
            return ""
        from tools import build_dashboard
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "index.html"
            build_dashboard.main(["--log-dir", str(root / "logs"), "--state-dir", str(root / "state"),
                                  "--this-run", this_run, "--out", str(out)])
            build_dashboard.publish(out.read_text(encoding="utf-8"), repo, token)
        print(f"dashboard: published to {url}")
        return url
    except Exception as exc:
        print(f"dashboard: not published ({type(exc).__name__})")
        return ""


def _outcome(args) -> tuple[dict, int]:
    started = time.monotonic()  # the run's orders stop waiting FILLS_END_AFTER_SECONDS after this
    try:
        cfg = settings.load("config.yaml")
        ids = {k: getattr(args, k) or cfg.get(f"qca.cloud_state.{k}", None)
               for k in ("store_id", "report_store_id", "vault_id", "credential_id")}
        api = QcaApi()
        head_id = args.head_id or find_head(MemoryStore(api, ids["store_id"]))
        if args.restore_only is not None:
            return restore_only(api, ids["store_id"], head_id, args.restore_only), 0
        session_id = args.session_id or current_session(api, args.deployment_id or "")
        return run(cfg, api=api, head_id=head_id, session_id=session_id, execute=args.execute,
                   overlay=args.overlay, mirror=args.mirror, started=started, **ids), 0
    except (Busy, AlreadyCompleted) as exc:
        return {"status": "skipped", "reason": str(exc), "orders_sent": 0}, 0
    except (PersistenceError, ExecutionSafetyError) as exc:
        return {"status": "blocked", "reason": str(exc)}, 2
    except Exception as exc:
        # Broker payloads and credential contents must never enter an error transcript, so the message is
        # left out; the type and the line that raised it say where the run stopped (23 Nov 09:30 ET did not).
        return {"status": "blocked", "reason": f"unexpected cloud failure ({_where(exc)}); ownership retained"}, 2


def notify(payload: dict, code: int, since: datetime, log_dir: Path, dashboard_url: str = "") -> None:
    """One Slack message per cloud run, in the local scheduler's format. Never stops trading."""
    try:
        from tools import slack_notify
        label = f"cloud {payload.get('kind') or 'run'} at {datetime.now(ET):%H:%M} ET: {payload.get('status')}"
        if payload.get("status") == "skipped":
            label += f" ({payload.get('reason')})"
        summary = (f"orders planned {payload.get('orders_planned', '-')}  vetoed {payload.get('vetoed', '-')}  "
                   f"fills {payload.get('fills_recorded', '-')}  kill={payload.get('kill')}  halt={payload.get('halt')}  "
                   f"overlay={payload.get('overlay')}  dry_run={payload.get('dry_run')}")
        output = summary + "\n" + encode({k: payload[k] for k in ("status", "reason") if k in payload})
        print(slack_notify.post(slack_notify.build_message(label, since, code, output, log_dir, dashboard_url)))
    except Exception as exc:
        print(f"slack: not posted ({type(exc).__name__})")


if __name__ == "__main__":
    raise SystemExit(main())
