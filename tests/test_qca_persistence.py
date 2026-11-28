"""Cloud persistence tests use only synthetic grants, broker state, and fake HTTP."""
from __future__ import annotations

import io
import json
import urllib.error
from copy import deepcopy
from pathlib import Path

import pytest

from tools.cloud_checkpoint import AlreadyCompleted, Busy, Checkpoint, capture
from tools.qca_state import Conflict, MemoryStore, PersistenceError, QcaApi, digest, encode, probe


class FakeQca:
    def __init__(self):
        self.memories = {}
        self.calls = []
        self.fail_after_write = False
        self.ignore_cas = False
        self.lag, self.before = 0, {}  # lag: GETs that still serve the version before the last write

    def __call__(self, request, timeout):
        self.calls.append(request)
        method = request.get_method()
        path = request.full_url.split("/cloud", 1)[1]
        body = json.loads(request.data) if request.data else {}
        if method == "GET" and "?" in path:
            response = {"data": [{k: v for k, v in m.items() if k != "content"}
                                 for m in self.memories.values()], "has_more": False, "next_page": None}
        elif method == "GET":
            mid = path.rsplit("/", 1)[1]
            response = self.memories[mid]
            if self.lag and mid in self.before:
                self.lag -= 1
                response = self.before[mid]
        elif method == "POST" and path.endswith("/memories"):
            mid = f"mem_{len(self.memories) + 1}"
            response = {"id": mid, "path": body["path"], "version": 1,
                        "content": body["content"], "content_sha256": digest(body["content"])}
            self.memories[mid] = response
        elif method == "POST":
            mid = path.rsplit("/", 1)[1]
            old = self.memories[mid]
            if body["content_sha256"] != old["content_sha256"] and not self.ignore_cas:
                raise urllib.error.HTTPError(request.full_url, 409, "conflict", {}, None)
            response = {**old, "content": body["content"], "content_sha256": digest(body["content"]),
                        "version": old["version"] + 1}
            self.memories[mid], self.before[mid] = response, old
        else:
            raise AssertionError(method)
        if self.fail_after_write and method == "POST":
            raise TimeoutError("synthetic timeout after server commit")
        return io.BytesIO(encode(response).encode())


@pytest.fixture
def backend():
    fake = FakeQca()
    return fake, MemoryStore(QcaApi("fake-pat", opener=fake), "memstore_test")


def sample_files():
    return {
        "state/strategy_state.json": encode({"halted": False, "account_id": "synthetic-paper", "peak_nav": 100000}),
        "state/risk_state.json": encode({"kill": False, "halt": False}),
        "state/kill_state.json": encode({"engaged": False, "resets": []}),
        "state/target_weights.json": encode({"desired": {}}),
        "logs/fills.jsonl": "",
        "logs/equity.csv": "session,nav\n2026-11-17,100000\n",
        "logs/decisions.jsonl": "",
    }


def initialized(store, files=None):
    return Checkpoint.initialize(store, files or sample_files(), account="synthetic-paper", code_hash="code",
                                 config_hash="config", purpose="validation", operator="test operator")


def acquire(checkpoint, **overrides):
    args = dict(account="synthetic-paper", code_hash="code", config_hash="config", session_id="sess_test",
                slot="2026-11-17T06:15:00-05:00", created_at="2026-11-17T11:15:00+00:00")
    checkpoint.acquire(**(args | overrides))


def test_real_protocol_probe_checks_compare_and_swap(backend):
    _, store = backend
    assert probe(store.api, store.id)["cas_conflict_verified"]


def test_probe_rejects_server_without_cas(backend):
    fake, store = backend
    fake.ignore_cas = True
    with pytest.raises(PersistenceError, match="stale conditional"):
        probe(store.api, store.id)


def test_two_independent_runs_restore_and_append_without_rewriting_history(backend, tmp_path):
    fake, store = backend
    checkpoint = initialized(store)
    acquire(checkpoint)
    root = tmp_path / "first"
    root.mkdir()
    checkpoint.restore(root)
    files = capture(root)
    files["logs/decisions.jsonl"] = (encode({"event": "x" * 20000}) + "\n") * 8
    checkpoint.save(files)
    tail = checkpoint.index["logs/decisions.jsonl"]["tail"]
    checkpoint.release(completed=True)
    second = Checkpoint(store, checkpoint.head_id)
    acquire(second, session_id="sess_next", slot="2026-11-17T06:30:00-05:00")
    second_root = tmp_path / "second"
    second_root.mkdir()
    second.restore(second_root)
    assert capture(second_root) == files
    files["logs/decisions.jsonl"] += encode({"event": "next"}) + "\n"
    second.save(files)
    last = second._read_object(second.index["logs/decisions.jsonl"]["tail"])
    assert last["previous"] == tail
    assert all(len(m["content"].encode()) < 90000 for m in fake.memories.values())


def test_non_expiring_owner_blocks_all_other_runs(backend):
    _, store = backend
    first = initialized(store)
    stale = Checkpoint(store, first.head_id)
    acquire(first)
    with pytest.raises(Conflict):
        acquire(stale)
    second = Checkpoint(store, first.head_id)
    with pytest.raises(Busy):
        acquire(second, session_id="sess_other", created_at="2030-01-01T00:00:00+00:00")


def test_slot_deduplication_and_no_implicit_order_enable(backend):
    _, store = backend
    first = initialized(store)
    with pytest.raises(PersistenceError, match="not operator-enabled"):
        acquire(first, execute=True)
    acquire(first)
    first.release(completed=True)
    with pytest.raises(AlreadyCompleted):
        acquire(Checkpoint(store, first.head_id))


@pytest.mark.parametrize("field", ["account", "code_hash", "config_hash"])
def test_wrong_account_or_code_or_config_fails_before_lock(backend, field):
    _, store = backend
    first = initialized(store)
    with pytest.raises(PersistenceError, match="does not match"):
        acquire(first, **{field: "wrong"})
    assert first.value["owner"] is None


def test_import_requires_empty_store_and_never_resets_controls(backend, tmp_path):
    _, store = backend
    files = sample_files()
    files["state/kill_state.json"] = encode({"engaged": True, "resets": [{"operator": "human"}]})
    files["KILL"] = "operator stop"
    checkpoint = initialized(store, files)
    assert checkpoint.value["controls"]["kill"] is True
    with pytest.raises(PersistenceError, match="empty store"):
        initialized(store)
    acquire(checkpoint)
    root = tmp_path / "restore"
    root.mkdir()
    checkpoint.restore(root)
    assert capture(root) == files
    files.pop("KILL")
    files["state/kill_state.json"] = encode({"engaged": False, "resets": [{"operator": "human"}]})
    with pytest.raises(PersistenceError, match="may not clear"):
        checkpoint.save(files)


def test_pending_submission_survives_failure_and_prevents_unlock(backend):
    _, store = backend
    checkpoint = initialized(store)
    acquire(checkpoint)
    checkpoint.event({"event": "submit", "order_key": "synthetic:SH:buy"})
    with pytest.raises(PersistenceError, match="unresolved"):
        checkpoint.release(completed=True)
    recovered = Checkpoint(store, checkpoint.head_id)
    assert recovered.value["pending"]["event"] == "submit"
    with pytest.raises(Busy):
        acquire(recovered)


def test_uncertain_commit_does_not_retry_or_release(backend):
    fake, store = backend
    checkpoint = initialized(store)
    fake.fail_after_write = True
    with pytest.raises(PersistenceError, match="uncertain"):
        acquire(checkpoint)
    assert json.loads(fake.memories[checkpoint.head_id]["content"])["owner"] is not None
    assert checkpoint.owner is None
    with pytest.raises(Busy):
        acquire(Checkpoint(store, checkpoint.head_id))


def test_checksum_corruption_and_unknown_schema_fail_closed(backend, tmp_path):
    fake, store = backend
    checkpoint = initialized(store)
    acquire(checkpoint)
    snapshot_id = checkpoint.value["snapshot"]["id"]
    fake.memories[snapshot_id]["content"] = "{}"
    root = tmp_path / "restore"
    root.mkdir()
    with pytest.raises(PersistenceError, match="checksum"):
        checkpoint.restore(root)
    raw = deepcopy(checkpoint.value)
    raw["schema"] = 999
    with pytest.raises(PersistenceError, match="unsupported"):
        Checkpoint._parse(encode(raw))


def test_external_head_change_stops_owner(backend):
    fake, store = backend
    checkpoint = initialized(store)
    acquire(checkpoint)
    raw = deepcopy(checkpoint.value)
    raw["controls"]["kill"] = True
    store.replace(checkpoint.head, encode(raw))
    with pytest.raises(PersistenceError, match="ownership"):
        checkpoint.assert_owned()


def test_snapshot_path_and_json_validation(backend):
    _, store = backend
    files = sample_files()
    files["../escaped"] = "x"
    with pytest.raises(PersistenceError, match="undeclared"):
        initialized(store, files)
    files = sample_files()
    files["logs/fills.jsonl"] = '{"incomplete":'
    with pytest.raises(PersistenceError, match="invalid JSON"):
        initialized(store, files)


def test_secrets_rejected_before_chunking(backend, monkeypatch):
    _, store = backend
    monkeypatch.setenv("MOOMOO_TOKEN_JSON", encode({"token": {"access_token": "synthetic-secret"}}))
    files = sample_files()
    files["logs/decisions.jsonl"] = encode({"message": "x" * 12000 + "synthetic-secret"}) + "\n"
    with pytest.raises(PersistenceError, match="secret"):
        initialized(store, files)


def test_http_error_does_not_leak_body_or_secret():
    def fail(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 403, "private-value", {}, io.BytesIO(b"private-value"))
    with pytest.raises(PersistenceError) as error:
        QcaApi("private-value", opener=fail).request("GET", "/memory_stores")
    assert "private-value" not in str(error.value)


def test_pagination_is_complete_and_loop_guarded():
    calls = []
    def pages(request, timeout):
        calls.append(request.full_url)
        more = "page=" not in request.full_url
        return io.BytesIO(encode({"data": [{"id": len(calls)}], "has_more": more,
                                  "next_page": "next" if more else None}).encode())
    assert list(QcaApi("fake", opener=pages).pages("/memory_stores")) == [{"id": 1}, {"id": 2}]
    assert "page=next" in calls[-1]


def test_pagination_follows_last_id_when_the_list_has_no_next_page():
    # The memories list returns first_id/last_id and no next_page: the import of 2026-11-19 made
    # 166 memories, and every restore stopped after the first 100.
    calls = []
    def pages(request, timeout):
        calls.append(request.full_url)
        first = "after_id=" not in request.full_url
        return io.BytesIO(encode({"data": [{"id": len(calls)}], "has_more": first,
                                  "first_id": "mem_a", "last_id": "mem_b" if first else "mem_c"}).encode())
    assert list(QcaApi("fake", opener=pages).pages("/memory_stores/x/memories")) == [{"id": 1}, {"id": 2}]
    assert "after_id=mem_b" in calls[-1]

    def stuck(request, timeout):
        return io.BytesIO(encode({"data": [], "has_more": True, "last_id": "mem_b"}).encode())
    with pytest.raises(PersistenceError, match="repeated"):
        list(QcaApi("fake", opener=stuck).pages("/memory_stores/x/memories"))


def test_content_limit_is_utf8_bytes(backend):
    _, store = backend
    with pytest.raises(PersistenceError, match="90 KB"):
        store.create("too-large", "é" * 45000)


def test_worker_cannot_rewrite_journals_or_human_reset_audit(backend, tmp_path):
    _, store = backend
    checkpoint = initialized(store)
    acquire(checkpoint)
    root = tmp_path / "restore"
    root.mkdir()
    checkpoint.restore(root)
    files = capture(root)
    files["logs/equity.csv"] = "session,nav\n"
    with pytest.raises(PersistenceError, match="truncate"):
        checkpoint.save(files)
    files = capture(root)
    files["state/kill_state.json"] = encode({"engaged": False, "resets": [{"operator": "not-human"}]})
    with pytest.raises(PersistenceError, match="audit trail"):
        checkpoint.save(files)


def test_restore_refuses_existing_files(backend, tmp_path):
    _, store = backend
    checkpoint = initialized(store)
    acquire(checkpoint)
    (tmp_path / "existing").write_text("preserve")
    with pytest.raises(PersistenceError, match="empty scratch"):
        checkpoint.restore(tmp_path)


def test_a_failed_read_is_retried_but_a_failed_write_is_not(monkeypatch):
    import tools.qca_state as qs
    monkeypatch.setattr(qs, "GET_RETRY_DELAYS", (0, 0))
    calls = []

    def flaky(request, timeout):
        calls.append(request.get_method())
        if len(calls) < 3:
            raise ConnectionResetError("synthetic reset")
        return io.BytesIO(b'{"ok": true}')

    assert QcaApi("fake-pat", opener=flaky).request("GET", "/x") == {"ok": True}
    assert calls == ["GET", "GET", "GET"]
    calls.clear()
    with pytest.raises(PersistenceError, match=r"ConnectionResetError.*uncertain"):
        QcaApi("fake-pat", opener=flaky).request("POST", "/x", {"a": 1})
    assert calls == ["POST"]  # a write whose outcome is uncertain is never sent twice


def test_a_read_that_lags_a_committed_write_is_read_again_but_the_write_is_not(backend, monkeypatch):
    # 25 Nov 03:30 ET: the release had committed, but the read just after it still served the older version.
    monkeypatch.setattr("tools.qca_state.READ_LAG_DELAYS", (0, 0, 0, 0))
    fake, store = backend
    first = store.create("x.json", encode({"a": 1}))
    fake.calls.clear()
    fake.lag = 2
    second = store.replace(first, encode({"a": 2}))
    assert second.version == 2 and fake.lag == 0
    assert [c.get_method() for c in fake.calls] == ["POST", "GET", "GET", "GET"]
    fake.lag = 99  # a read that never catches up still fails closed, and names only the versions
    with pytest.raises(PersistenceError, match=r"read-back mismatch \(wrote version 3, read 2\)"):
        store.replace(second, encode({"a": 3}))


def test_an_ownership_check_that_lags_this_runs_own_write_is_read_again(backend, monkeypatch):
    monkeypatch.setattr("tools.qca_state.READ_LAG_DELAYS", (0, 0, 0, 0))
    fake, store = backend
    checkpoint = initialized(store)
    acquire(checkpoint)
    fake.lag = 1  # the head before this run's own write is not a change of owner
    checkpoint.assert_owned()
    checkpoint.release(completed=True)
    assert json.loads(fake.memories[checkpoint.head_id]["content"])["owner"] is None
