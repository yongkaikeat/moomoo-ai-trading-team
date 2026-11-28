"""Durable execution and credential tests are isolated from all real accounts."""
from __future__ import annotations

import io
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from broker.adapter import ExecutionSafetyError
from broker.moomoo_mcp_client import MoomooMcpClient
from tests import helpers
from tests.test_qca_persistence import FakeQca, acquire, initialized, sample_files
from tests.test_runner import _setup
from tools.cloud_checkpoint import Checkpoint
from tools.qca_state import MemoryStore, PersistenceError, QcaApi, encode
from tools.run_cloud_session import CloudHooks, slot_kind, validate_grant_generation, verify_history


@pytest.fixture
def hooks(tmp_path):
    fake = FakeQca()
    api = QcaApi("fake-pat", opener=fake)
    store = MemoryStore(api, "memstore_test")
    checkpoint = initialized(store)
    acquire(checkpoint)
    root = tmp_path / "scratch"
    root.mkdir()
    checkpoint.restore(root)
    return CloudHooks(checkpoint, root, commit_state=True, api=api,
                      vault_id="vault_test", credential_id="vcred_test")


def test_order_lifecycle_commits_intent_id_fill_then_state(hooks):
    hooks.runner("approved_intent", {"symbol": "SH", "side": "buy", "qty": 2})
    hooks.broker("order_accepted", {"order_id": "order-1", "order_key": "test:SH:buy"})
    assert hooks.checkpoint.value["pending"]["order_id"] == "order-1"
    hooks.broker("fill_observed", {"order_id": "order-1", "qty": 2, "price": 100})
    hooks.runner("fill_recorded", {"remaining": 0})
    assert hooks.checkpoint.value["pending"] is None
    assert "order-1" in hooks.checkpoint.files["logs/decisions.jsonl"]


def test_a_moomoo_read_error_frees_the_store_only_when_nothing_is_pending(hooks):
    # 23 Nov 09:30 and 11:30 ET: a Moomoo error reply kept the lock, and every later run skipped.
    from broker.moomoo_mcp_client import MoomooMcpError
    from tools.run_cloud_session import _frees_on_broker_read_error

    checkpoint = hooks.checkpoint
    with pytest.raises(PersistenceError, match="MoomooMcpError at test_cloud_execution.py:.*store released") as err:
        with _frees_on_broker_read_error(checkpoint):
            raise MoomooMcpError("tools/call: payload 5829882")
    assert "5829882" not in str(err.value)
    assert checkpoint.value["owner"] is None and checkpoint.value["last_slot"] is None  # the slot is not completed

    acquire(checkpoint)
    hooks.runner("approved_intent", {"symbol": "SH", "side": "buy", "qty": 2})
    with pytest.raises(MoomooMcpError):  # an order in flight: a person reconciles it with the broker
        with _frees_on_broker_read_error(checkpoint):
            raise MoomooMcpError("cancel failed")
    assert checkpoint.value["owner"] is not None and checkpoint.value["pending"] is not None


def test_partial_fill_and_cancellation_race_remain_blocked(hooks):
    hooks.runner("approved_intent", {"symbol": "SH", "side": "buy", "qty": 2})
    hooks.broker("order_accepted", {"order_id": "order-1"})
    hooks.broker("fill_observed", {"order_id": "order-1", "qty": 1, "price": 100})
    hooks.runner("fill_recorded", {"remaining": 1})
    hooks.broker("cancel_intent", {"order_id": "order-1"})
    with pytest.raises(ExecutionSafetyError, match="previous broker"):
        hooks.runner("approved_intent", {"qty": 1})
    hooks.checkpoint.value["reconciliation"] = {"cancelled_statuses": ["SYNTHETIC_CANCELLED"]}
    assert not hooks.cancellation({"order_id": "order-1", "cum_qty": "2", "status": "SYNTHETIC_CANCELLED"})
    assert hooks.cancellation({"order_id": "order-1", "cum_qty": "1", "status": "SYNTHETIC_CANCELLED"})
    assert not hooks.cancellation({"order_id": "order-1", "cum_qty": "1", "status": "unknown"})


def test_dry_run_hook_cannot_submit_or_commit_simulated_state(hooks):
    hooks.commit_state = False
    before = hooks.checkpoint.head.sha256
    hooks.runner("risk_evaluated", {})
    with pytest.raises(ExecutionSafetyError):
        hooks.runner("approved_intent", {"qty": 1})
    with pytest.raises(ExecutionSafetyError):
        hooks.broker("order_accepted", {"order_id": "x"})
    assert hooks.checkpoint.head.sha256 == before


def test_unexpected_broker_event_without_approved_intent_is_blocked(hooks):
    with pytest.raises(ExecutionSafetyError, match="without a durable"):
        hooks.broker("order_accepted", {"order_id": "x"})


def test_session_never_submits_after_failed_intent_checkpoint(tmp_path):
    _, broker, _, session = _setup(tmp_path, dry_run=False)
    events = []
    def fail(event, payload):
        events.append(event)
        if event == "approved_intent":
            raise RuntimeError("synthetic storage outage")
    session.checkpoint = fail
    with pytest.raises(ExecutionSafetyError, match="checkpoint"):
        session.run()
    assert broker.fills == []
    assert events[0] == "risk_evaluated"


def test_session_does_not_continue_or_retry_uncertain_submission(tmp_path):
    _, broker, _, session = _setup(tmp_path, dry_run=False)
    session.checkpoint = lambda *_: None
    calls = []
    def uncertain(*args):
        calls.append(args)
        raise TimeoutError("synthetic uncertain broker response")
    broker.place_order = uncertain
    with pytest.raises(ExecutionSafetyError, match="uncertain"):
        session.run()
    assert len(calls) == 1


def client(tmp_path):
    cfg = helpers.cfg()
    return MoomooMcpClient(cfg, {"open_orders": "sim_trade_history_order_list"}, tmp_path / "not-a-token",
                          inline_token=encode({"client_id": "test", "token": {
                              "access_token": "fake-old", "refresh_token": "fake-refresh"}}),
                          min_interval_seconds=0)


def test_history_paginates_and_keeps_raw_enums(tmp_path):
    c = client(tmp_path)
    calls = []
    def page(capability, args):
        calls.append(dict(args))
        second = "next_key" in args
        return {"data": {"orders": [{"order_id": "2" if second else "1", "status": 4}]},
                "pagination": {"has_more": not second, "next_key": "" if second else "opaque"}}
    c._tool = page
    rows = c.history_orders(time_begin=1, time_end=2)
    assert [r["order_id"] for r in rows] == ["1", "2"]
    assert calls[1]["next_key"] == "opaque"
    assert calls[0]["time_begin"] == 1
    assert rows[0]["status"] == 4


@pytest.mark.parametrize("payload", [
    {"data": {"orders": []}},
    {"data": {"orders": []}, "pagination": {"has_more": True, "next_key": ""}},
    {"data": {}, "pagination": {"has_more": False}},
])
def test_history_rejects_incomplete_response(tmp_path, payload):
    c = client(tmp_path)
    c._tool = lambda *_: payload
    with pytest.raises(ExecutionSafetyError):
        c.history_orders()


def test_history_duplicate_across_pages_fails(tmp_path):
    c = client(tmp_path)
    c._tool = lambda *_: {"data": {"orders": [{"order_id": "1"}]},
                          "pagination": {"has_more": True, "next_key": "same"}}
    with pytest.raises(ExecutionSafetyError, match="duplicate"):
        c.history_orders()


def test_unknown_terminal_status_never_assumed_filled():
    # The broker echoes the remark broker/moomoo_mcp.py sent: REMARK_PREFIX + the journal's order_key.
    row = {"order_id": "1", "symbol": "US.SH", "side": "1", "qty": "2", "cum_qty": "2",
           "avg_fill_price": "100", "status": "unknown", "text": "qoder:2026-11-17:SH:buy"}
    fills = [{"order_key": "2026-11-17:SH:buy", "symbol": "SH", "side": "buy", "qty": 2}]
    with pytest.raises(ExecutionSafetyError, match="unverified"):
        verify_history([row], fills, [])
    verify_history([row], fills, [], require_terminal=False)
    with pytest.raises(ExecutionSafetyError, match="do not reconcile"):
        verify_history([row], [], [], require_terminal=False)
    # A cancelled order with no fill (status 5 on 2026-11-17) adds nothing; a fill without our prefix is refused.
    cancelled = {**row, "order_id": "2", "cum_qty": "0", "status": "5"}
    verify_history([row, cancelled], fills, ["unknown", "5"])
    with pytest.raises(ExecutionSafetyError, match="not placed by this system"):
        verify_history([{**row, "text": "2026-11-17:SH:buy"}], fills, [], require_terminal=False)


def test_refresh_callback_runs_before_returning_new_token(tmp_path, monkeypatch):
    c = client(tmp_path)
    events = []
    c.before_broker = lambda: events.append("owned")
    c.persist_token = lambda grant: events.append("persisted")
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: io.BytesIO(
        encode({"access_token": "fake-new", "refresh_token": "fake-next", "expires_in": 3600}).encode()))
    assert c._refresh()["token"]["access_token"] == "fake-new"
    assert events == ["owned", "persisted"]
    assert not c.token_path.exists()


def test_refresh_persistence_failure_blocks_broker(tmp_path, monkeypatch):
    c = client(tmp_path)
    def failed(_grant):
        raise TimeoutError("fake-secret-must-not-appear")
    c.persist_token = failed
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: io.BytesIO(
        encode({"access_token": "fake-new", "refresh_token": "fake-next"}).encode()))
    with pytest.raises(ExecutionSafetyError) as error:
        c._refresh()
    assert "fake-secret" not in str(error.value)


def test_grant_generation_rejects_stale_session(hooks):
    hooks.checkpoint.credential_refreshed("2026-11-17T12:00:00+00:00")
    with pytest.raises(PersistenceError, match="outdated"):
        validate_grant_generation(hooks.checkpoint, encode({"token": {"_obtained_at": 1}}))
    validate_grant_generation(hooks.checkpoint, encode({"token": {
        "_obtained_at": datetime(2026, 11, 17, 12, tzinfo=timezone.utc).timestamp()}}))


@pytest.mark.parametrize("stamp,kind", [
    ("2026-11-17T02:45:00", None), ("2026-11-17T03:00:00", "monitor"), ("2026-11-17T03:45:00", "pre-market"),
    ("2026-11-17T05:15:00", "monitor"), ("2026-11-17T08:45:00", "pre-market"),
    ("2026-11-17T10:00:00", "rebalance"), ("2026-11-17T10:30:00", "monitor"),
    ("2026-11-17T16:00:00", "monitor"), ("2026-11-17T16:15:00", "monitor"),
    ("2026-11-17T16:30:00", "close-report"), ("2026-11-17T19:45:00", "monitor"),
    ("2026-11-17T20:00:00", None), ("2026-11-21T10:00:00", None),
    ("2026-11-26T10:00:00", None), ("2026-11-27T12:30:00", "monitor"),
    # No flatten (operator, 26 Nov): the runs go on after the 27 Nov cut-off and stop at the 10 Dec close.
    ("2026-11-27T13:00:00", "monitor"), ("2026-11-30T10:00:00", "rebalance"),
    ("2026-12-10T15:30:00", "monitor"), ("2026-12-10T16:00:00", None), ("2026-12-11T10:00:00", None),
])
def test_cloud_schedule_and_competition_end(stamp, kind):
    now = datetime.fromisoformat(stamp).replace(tzinfo=helpers.ET)
    assert slot_kind(helpers.cfg(), now) == kind


@pytest.mark.parametrize("comparison_fails", [False, True])
def test_cloud_dry_run_restores_snapshot_without_promoting_strategy_state(tmp_path, monkeypatch, comparison_fails):
    from broker.mock import MockBroker
    from broker.runner import account_identity
    from strategy.state import StrategyState
    from tools import run_cloud_session as runtime

    if comparison_fails:  # the no-overlay comparison is evidence only: its failure must not lock the store
        monkeypatch.setattr(runtime, "record_overlay_outputs", lambda session, result: 1 / 0)

    cfg = helpers.cfg()
    broker = MockBroker(cfg)
    bars = {s: helpers.bars_ending(helpers.SESSION_DAY, seed=i + 4)
            for i, s in enumerate(cfg.trading_symbols)}
    broker.set_bars(bars)
    broker.set_quotes({s: b[-1].close for s, b in bars.items()}, ts=helpers.NOW_ET)
    state = StrategyState.bootstrap(helpers.SESSION_DAY, 100000)
    state.account_id = account_identity(broker.account())
    files = sample_files()
    files["state/strategy_state.json"] = encode(state.to_dict())
    fake = FakeQca()

    def opener(request, timeout):
        if "/sessions/" in request.full_url:
            return io.BytesIO(encode({"id": "sess_cloud", "created_at": "2026-11-17T15:00:00Z"}).encode())
        return fake(request, timeout)

    api = QcaApi("fake-pat", opener=opener)
    identity, code, config = runtime.fingerprints(cfg)
    checkpoint = Checkpoint.initialize(MemoryStore(api, "memstore_test"), files,
                                      account=identity, code_hash=code, config_hash=config,
                                      purpose="validation", operator="test")
    original_snapshot = checkpoint.value["snapshot"]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return helpers.NOW_ET.astimezone(tz or timezone.utc)

    class FakeClient:
        def history_orders(self, **kwargs):
            return []

    monkeypatch.setattr(runtime, "datetime", Clock)
    monkeypatch.setattr(MoomooMcpClient, "from_config", lambda cfg: FakeClient())
    monkeypatch.setattr(runtime.MoomooMcpBroker, "from_config", lambda cfg, client: broker)
    monkeypatch.setenv("MOOMOO_TOKEN_JSON", encode({"token": {"access_token": "fake", "_obtained_at": 1}}))
    overlay = tmp_path / "overlay.json"
    overlay.write_text(json.dumps({"risk_multiplier": 0.5, "no_new_entry": [], "rationale": "test",
                                   "sources": ["https://example.com"], "confidence": 0.5,
                                   "expires": helpers.SESSION_DAY.isoformat()}))
    mirror = tmp_path / "mirror"
    result = runtime.run(cfg, api=api, store_id="memstore_test", head_id=checkpoint.head_id,
                         report_store_id="memstore_reports", session_id="sess_cloud",
                         vault_id="vault_test", credential_id="vcred_test", overlay=overlay, mirror=mirror)
    assert result["status"] == "complete" and result["dry_run"] is True
    assert result["fills_recorded"] == 0 and broker.fills == []
    # The AI's advice is only a recommendation until a person approves it in Slack: a dry run never
    # asks, so the rules get no advice and the recommendation waits in overlay_pending.json.
    assert result["overlay"].endswith("Slack bot not set up: it cannot be approved")
    assert not (mirror / "state/overlay.json").exists()
    assert json.loads((mirror / "state/overlay_pending.json").read_text())["recommended"]["risk_multiplier"] == 0.5
    assert (mirror / "logs/decisions.jsonl").exists() and "vetoed" in result
    after = Checkpoint(MemoryStore(api, "memstore_test"), checkpoint.head_id)
    assert after.value["snapshot"] == original_snapshot
    assert after.value["owner"] is None and after.value["last_slot"] is None


def test_acceptance_proof_runs_both_phases_without_broker_code():
    import inspect

    from tools import qca_acceptance
    from tools.cloud_checkpoint import Busy

    import re
    source = inspect.getsource(qca_acceptance)
    assert not re.search(r"^\s*(from|import)\s+(broker|base64|zipfile)\b", source, re.M)  # no broker code, no payload
    store = MemoryStore(QcaApi("fake-pat", opener=FakeQca()), "memstore_test")
    files = {**sample_files(), "state/kill_state.json": encode({"engaged": True, "resets": []})}
    head = Checkpoint.initialize(store, files, **qca_acceptance.SYNTHETIC, purpose="validation", operator="test").head_id
    first = qca_acceptance.proof(store.api, store_id=store.id, head_id=head, phase="first", session_id="sess_a")
    assert first["kill_preserved"] and "crash_lock_retained" not in first
    second = qca_acceptance.proof(store.api, store_id=store.id, head_id=head, phase="second", session_id="sess_b")
    assert second["crash_lock_retained"]
    after = Checkpoint(store, head)
    assert after.value["owner"]["session_id"] == "sess_b" and after.value["pending"]["broker_called"] is False
    with pytest.raises(Busy):  # the crash marker keeps the lock until a person recovers it
        qca_acceptance.proof(store.api, store_id=store.id, head_id=head, phase="second", session_id="sess_c")


def test_operator_changes_wait_for_an_idle_store():
    from tools.cloud_admin import _commit

    store = MemoryStore(QcaApi("fake-pat", opener=FakeQca()), "memstore_test")
    checkpoint = initialized(store)
    assert _commit(checkpoint, {"orders_enabled": True}, "op")["changed"] == ["orders_enabled"]
    assert checkpoint.value["operator_log"][0]["operator"] == "op"
    acquire(checkpoint)
    with pytest.raises(PersistenceError, match="owns the store"):
        _commit(Checkpoint(store, checkpoint.head_id), {"orders_enabled": False}, "op")


def test_each_cloud_run_posts_one_slack_message_and_a_slack_failure_never_raises(tmp_path, monkeypatch):
    from tools import run_cloud_session as runtime
    from tools import slack_notify

    since = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)
    (tmp_path / "decisions.jsonl").write_text(json.dumps(
        {"ts": "2026-11-18T10:00:05-05:00", "actor": "RiskOfficer", "action": "overlay", "outcome": "applied",
         "reason": "risk reduced"}) + "\n")
    posted = []
    monkeypatch.setattr(slack_notify, "post", lambda text: posted.append(text) or "slack: posted")
    runtime.notify({"status": "complete", "kind": "rebalance", "orders_planned": 2, "vetoed": 1, "fills_recorded": 1,
                    "kill": False, "halt": False, "overlay": "applied", "dry_run": False}, 0, since, tmp_path)
    runtime.notify({"status": "blocked", "reason": "cloud ownership changed"}, 2, since, tmp_path)
    assert posted[0].startswith("✅ *Daily trading run, ") and "Run by the AI team on Qoder Cloud." in posted[0]
    assert "the run failed" in posted[1] and "cloud ownership changed" in posted[1]

    def broken(text):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(slack_notify, "post", broken)
    runtime.notify({"status": "complete"}, 0, since, tmp_path)  # must not raise


def test_the_newest_grant_is_never_judged_outdated_by_rounding(hooks):
    """2026-11-19 10:00 ET: the raw-float comparison rejected the grant written 29 minutes earlier."""
    import random
    rng = random.Random(7)
    for _ in range(2000):
        obtained = 1795099888 + rng.random()
        hooks.checkpoint.credential_refreshed(datetime.fromtimestamp(obtained, timezone.utc).isoformat())
        validate_grant_generation(hooks.checkpoint, encode({"token": {"_obtained_at": obtained}}))
        with pytest.raises(PersistenceError, match="outdated"):  # a genuinely older grant still fails
            validate_grant_generation(hooks.checkpoint, encode({"token": {"_obtained_at": obtained - 60}}))


class _Sessions:
    def __init__(self, status):
        self.status = status

    def request(self, method, path, body=None):
        assert method == "GET" and path.startswith("/sessions/sess_")
        return {"status": self.status}


def test_a_person_can_release_an_owner_only_when_nothing_is_pending_and_its_session_stopped():
    from tools.cloud_admin import _release

    store = MemoryStore(QcaApi("fake-pat", opener=FakeQca()), "memstore_test")
    checkpoint = initialized(store)
    with pytest.raises(PersistenceError, match="nothing to release"):
        _release(checkpoint, _Sessions("idle"), "op")
    acquire(checkpoint)
    stuck = Checkpoint(store, checkpoint.head_id)
    with pytest.raises(PersistenceError, match="still running"):
        _release(stuck, _Sessions("running"), "op")
    result = _release(stuck, _Sessions("idle"), "op")
    after = Checkpoint(store, checkpoint.head_id)
    assert result["released"] == "sess_test" and after.value["owner"] is None
    assert after.value.get("last_slot") is None  # the stopped run's slot is not marked as completed
    assert after.value["operator_log"][-1]["change"] == ["owner released"]
    acquire(after)
    after.event({"order_id": "x"})
    with pytest.raises(PersistenceError, match="unresolved"):
        _release(Checkpoint(store, checkpoint.head_id), _Sessions("idle"), "op")


def test_a_person_records_the_broker_fill_of_a_stopped_run_and_frees_the_store():
    # 23 Nov: the 05:00 ET check's session ended while its IEF sell was resting; the order filled at the
    # broker (status 4, 23 at 91.41), no run recorded it, and the store stayed locked.
    from strategy.state import Holding, StrategyState
    from tools.cloud_admin import _recover

    day = datetime(2026, 11, 23).date()
    state = StrategyState.bootstrap(day, 100_000.0)
    state.account_id = "synthetic-paper"
    state.holdings = {"IEF": Holding("IEF", 149, 90.45, day, 91.65)}
    overlay = {"risk_multiplier": 0.85, "no_new_entry": [], "rationale": "approved cut", "sources": [],
               "confidence": 0.6, "expires": "2026-11-27"}
    files = sample_files() | {"state/strategy_state.json": encode(state.to_dict()), "state/overlay.json": encode(overlay)}
    store = MemoryStore(QcaApi("fake-pat", opener=FakeQca()), "memstore_test")
    checkpoint = initialized(store, files)
    checkpoint._commit({**checkpoint.value, "reconciliation": {"terminal_statuses": ["4", "5"], "cancelled_statuses": ["5"]}})
    acquire(checkpoint, slot="2026-11-23T05:00:00-05:00")
    checkpoint.event({"event": "order_accepted", "order_id": "3274531", "order_key": "qoder:2026-11-23:IEF:sell",
                      "intent": {"symbol": "IEF", "side": "sell", "qty": 23, "limit_price": 87.47, "attempt": 2,
                                 "session": "2026-11-23", "order_key": "2026-11-23:IEF:sell"}})
    row = {"order_id": "3274531", "symbol": "IEF", "side": 2, "qty": "23", "cum_qty": "23", "avg_fill_price": "91.41",
           "status": 4, "text": "qoder:2026-11-23:IEF:sell", "update_time": "1795428627000000"}
    with pytest.raises(PersistenceError, match="still running"):
        _recover(Checkpoint(store, checkpoint.head_id), _Sessions("running"), "op", helpers.cfg(), [row])
    with pytest.raises(PersistenceError, match="still open"):
        _recover(Checkpoint(store, checkpoint.head_id), _Sessions("idle"), "op", helpers.cfg(), [row | {"status": 2}])

    result = _recover(Checkpoint(store, checkpoint.head_id), _Sessions("idle"), "op", helpers.cfg(), [row], cut_traded=True)
    after = Checkpoint(store, checkpoint.head_id)
    files, _ = after.read_snapshot()
    fills = [json.loads(line) for line in files["logs/fills.jsonl"].splitlines()]
    kept = json.loads(files["state/strategy_state.json"])
    assert after.value["owner"] is None and after.value["pending"] is None and result["filled"] == 23
    assert [(f["order_key"], f["qty"], f["price"]) for f in fills] == [("2026-11-23:IEF:sell", 23, 91.41)]
    assert kept["holdings"]["IEF"]["qty"] == 126 and kept["rebalance_multiplier"] == 0.85
    assert "operator_recovery" in files["logs/decisions.jsonl"]
    assert after.value["operator_log"][-1]["change"] == ["order recorded", "owner released"]
    verify_history([row], fills, ["4", "5"])  # the next run's reconciliation now agrees with the broker


def test_the_cloud_entry_point_hands_the_run_its_start_time(monkeypatch):
    # 23 Nov 06:00 ET: `started` was defined in main() but used in _outcome(); the NameError blocked the run
    # as an "unexpected cloud failure". Only an entry-point test catches that kind of fault.
    import argparse
    import time

    from tools import run_cloud_session as cloud

    seen = {}
    monkeypatch.setattr(cloud, "QcaApi", lambda *a, **k: object())
    monkeypatch.setattr(cloud, "find_head", lambda store: "mem_head")
    monkeypatch.setattr(cloud, "MemoryStore", lambda api, store_id: object())
    monkeypatch.setattr(cloud, "current_session", lambda api, deployment: "sess_test")
    monkeypatch.setattr(cloud, "run", lambda cfg, **kw: seen.update(kw) or {"status": "complete"})
    args = argparse.Namespace(head_id=None, restore_only=None, session_id=None, deployment_id="dep_test",
                              execute=True, overlay=None, mirror=None, store_id="memstore_a",
                              report_store_id="memstore_b", vault_id="vault_x", credential_id="vcred_y")
    assert cloud._outcome(args) == ({"status": "complete"}, 0)
    assert abs(seen["started"] - time.monotonic()) < 5 and seen["session_id"] == "sess_test"

    # 23 Nov 09:30 ET: an unexpected failure said nothing about where it came from. The reason now names
    # the type and the line, but never the message, which may hold a broker payload.
    from broker.moomoo_mcp_client import MoomooMcpError

    def fails(cfg, **kw):
        raise MoomooMcpError("payload {'acc_id': 5829882}")

    monkeypatch.setattr(cloud, "run", fails)
    payload, code = cloud._outcome(args)
    assert code == 2 and payload["status"] == "blocked"
    assert "MoomooMcpError at test_cloud_execution.py:" in payload["reason"] and "5829882" not in payload["reason"]
