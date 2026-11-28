import hashlib
import json
from pathlib import Path

import pytest

from tools import agent_local as al

URL = "https://github.com/yongkaikeat/Qoder-x-moomoo-Agent-Trading-Competition/archive/refs/heads/main.tar.gz"
FIXTURE = Path(__file__).parent / "fixtures" / "qodercli_stream.jsonl"
ALLOW = {"permission_policy": {"type": "always_allow"}}


def _agent(aid, version, name, model, tools, skills=(), configs=(), multiagent=None):
    agent = {"id": aid, "version": version, "name": name, "model": model, "system": f"You are {name}.",
             "tools": [{"type": "agent_toolset_20260401", "enabled_tools": list(tools),
                        "default_config": ALLOW, "configs": list(configs)}],
             "skills": [{"type": "custom", "skill_id": s, "version": "1"} for s in skills], "mcp_servers": []}
    if multiagent:
        agent["multiagent"] = {"agents": [{"id": a, "type": "agent", "version": 2} for a in multiagent]}
    return agent


SNAPSHOT = {
    "agents": {
        "orchestrator": _agent("agent_coord", 1, "coordinator", "auto", ["Read", "Bash", "DeliverArtifacts"],
                               skills=["skill_run"], multiagent=["agent_risk", "agent_trader"]),
        "risk-officer": _agent("agent_risk", 2, "risk-officer", "ultimate", ["Read", "Grep"], skills=["skill_audit"]),
        "execution-trader": _agent("agent_trader", 2, "execution-trader", "fast", ["Read", "Bash"],
                                   configs=[{"name": "Bash", "permission_policy": {"type": "always_ask"}}]),
    },
    "deployments": {"rebalance": {
        "id": "dep_x", "agent": {"id": "agent_coord", "type": "agent", "version": 1},
        "initial_events": [{"type": "user.message", "content": [{"type": "text", "text":
            f"curl -sL {URL} | tar xz && python -m tools.run_session --broker moomoo --no-dry-run"}]}]}},
}
MANIFEST = {"skills": [{"name": "run-session", "qca_skill_id": "skill_run", "qca_version": "1"},
                       {"name": "audit-risk-gate", "qca_skill_id": "skill_audit", "qca_version": "1"}]}


def test_qca_definitions_map_onto_qodercli():
    cfg = al.backend_config(SNAPSHOT, "rebalance", MANIFEST)

    assert cfg["system"] == "You are coordinator." and cfg["model"] == "Auto"
    assert cfg["tools"] == ["Agent", "Bash", "Edit", "Read", "Skill", "Write"]
    assert {"Read", "Bash", "Skill(run-session)", "Agent(risk-officer)",
            "Agent(execution-trader)"} <= set(cfg["allowed"])
    assert "Write" not in cfg["allowed"] and "Edit" not in cfg["allowed"]
    assert "Agent" not in cfg["allowed"]  # built-in agents such as general-purpose stay denied
    risk, trader = cfg["agents"]["risk-officer"], cfg["agents"]["execution-trader"]
    assert risk == {"description": "QCA agent risk-officer (agent_risk v2)", "prompt": "You are risk-officer.",
                    "tools": ["Grep", "Read"], "model": "Ultimate", "skills": ["audit-risk-gate"]}
    assert trader["tools"] == ["Read"] and trader["model"] == "Fast"  # Bash is "always ask": cannot run unattended
    assert cfg["main_skills"] == ["run-session"]
    assert cfg["skills"] == ["run-session", "audit-risk-gate"] and cfg["mcp_servers"] == []


def test_model_map_is_explicit_and_covers_every_qca_tier():
    assert al.MODEL_MAP == {"ultimate": "Ultimate", "auto": "Auto", "fast": "Fast",
                            "efficient": "Efficient", "smodel": "Sonus"}


def test_command_isolates_configuration_and_scopes_artifact_writes():
    cfg = al.backend_config(SNAPSHOT, "rebalance", MANIFEST)
    cmd = al.command(cfg, "hello", binary="qodercli", config_dir="isolated", workspace="/workspace")
    assert cmd[:2] == ["qodercli", "-p"]
    assert cmd[cmd.index("--config-dir") + 1] == "isolated"
    assert cmd[cmd.index("--setting-sources") + 1] == "project"
    assert cmd[cmd.index("--permission-mode") + 1] == "dont_ask"
    assert cmd[cmd.index("--output-format") + 1] == "stream-json"
    settings = json.loads(cmd[cmd.index("--settings") + 1])
    assert settings["general"]["enableAutoUpdate"] is False
    assert settings["autoMemoryEnabled"] is False
    allowed = cmd[cmd.index("--allowed-tools") + 1].split(",")
    assert "Edit(//workspace/**/reports/**)" in allowed
    assert "Edit(//workspace/**/dashboard/**)" in allowed
    assert "Agent(risk-officer)" in allowed and "Agent(execution-trader)" in allowed
    denied = cmd[cmd.index("--disallowed-tools") + 1].split(",")
    assert "Agent(general-purpose)" in denied and "Skill(simplify)" in denied
    children = json.loads(cmd[cmd.index("--agents") + 1])
    assert children["risk-officer"]["model"] == "Ultimate"


def test_backend_binary_uses_only_the_qodercli_override_or_path(monkeypatch):
    monkeypatch.setenv("QODERCLI_BIN", "/opt/qodercli")
    assert al.backend_binary() == "/opt/qodercli"
    monkeypatch.delenv("QODERCLI_BIN")
    monkeypatch.setattr(al.shutil, "which", lambda name: "/usr/local/bin/qodercli" if name == "qodercli" else None)
    assert al.backend_binary() == "/usr/local/bin/qodercli"
    monkeypatch.setattr(al.shutil, "which", lambda name: None)
    with pytest.raises(al.LocalRunError, match="QODERCLI_BIN"):
        al.backend_binary()


def test_unknown_model_or_skill_pin_stops_instead_of_guessing():
    snapshot = json.loads(json.dumps(SNAPSHOT))
    snapshot["agents"]["risk-officer"]["model"] = "brand-new-tier"
    with pytest.raises(al.LocalRunError, match="MODEL_MAP"):
        al.backend_config(snapshot, "rebalance", MANIFEST)
    with pytest.raises(al.LocalRunError, match="no local archive"):
        al.backend_config(SNAPSHOT, "rebalance", {"skills": []})


def test_message_uses_local_code_and_a_dry_run_on_the_real_broker_or_refuses(tmp_path):
    uri = (tmp_path / "main.tar.gz").as_uri()
    text, applied = al.local_message(al._message(SNAPSHOT["deployments"]["rebalance"]), uri)
    assert uri in text and "--broker moomoo" in text
    assert "--no-dry-run" not in text and "github.com" not in text
    assert [a["to"] for a in applied] == [uri, "--broker moomoo"]
    with pytest.raises(al.LocalRunError, match="GitHub or places live orders"):
        al.local_message("git clone https://github.com/someone/else.git", uri)
    with pytest.raises(al.LocalRunError, match="GitHub or places live orders"):
        al.local_message("python -m tools.run_session --no-dry-run --broker moomoo", uri)
    text, _ = al.local_message("`python3 -m tools.run_cloud_session --deployment-id dep_x --mirror . --execute`", uri)
    assert text == "`python3 -m tools.run_cloud_session --deployment-id dep_x --mirror .`"
    # The live risk-monitor form: codeload URL, no refs/heads; the others unpack into /workspace.
    live = ("mkdir -p /workspace; curl -sL https://codeload.github.com/yongkaikeat/"
            "Qoder-x-moomoo-Agent-Trading-Competition/tar.gz/main | tar xz -C /workspace")
    text, _ = al.local_message(live, uri, f"{tmp_path}/workspace")  # host mode: /workspace cannot exist
    assert text == f"mkdir -p {tmp_path}/workspace; curl -sL {uri} | tar xz -C {tmp_path}/workspace"
    text, _ = al.local_message(live, "file:///home/agent/run/main.tar.gz")  # container: /workspace is real
    assert text == "mkdir -p /workspace; curl -sL file:///home/agent/run/main.tar.gz | tar xz -C /workspace"


def test_the_container_mirrors_the_qca_environment_and_carries_no_secret_values(tmp_path):
    env = {"config": {"packages": {"apt": [], "pip": ["PyYAML==6.0.3", "pytest==9.2.0"]}}}
    text = al.dockerfile(env)
    assert text.startswith("FROM python:3.12-slim\n")
    assert "pip install --no-cache-dir PyYAML==6.0.3 pytest==9.2.0" in text
    assert "https://qoder.com/install" in text
    assert f"bash -s -- --version {al.BACKEND_VERSION} --skip-path" in text and "mkdir -p /workspace" in text
    assert "exchange" not in text  # only the spec's packages: a missing one must fail the e2e
    cmd = al.docker_command("img:1", tmp_path, {"system": "s", "model": "Efficient", "tools": ["Read"], "allowed": ["Read"],
                                                "agents": {}, "skills": []}, "hello")
    assert cmd[cmd.index("img:1") - 1:cmd.index("img:1") + 2] == [
        f"QODERCLI_PRINT_BG_WAIT_CEILING_MS={al.BACKGROUND_WAIT_MS}", "img:1", "qodercli"]
    for name in ("MOOMOO_TOKEN_JSON", al.AUTH_TOKEN):
        assert name in cmd and not any(a.startswith(name + "=") for a in cmd)  # passed by name, never by value


CFG = {"agents": {"risk-officer": {}}, "main_skills": ["run-session"], "skills": ["run-session"]}
HANDOFF = "STATE: kill=false\nPLAN: 0 orders\nEVIDENCE: logs\nNEXT: none"


def _init(agents=("risk-officer", *al.BUILTIN_AGENTS), skills=("run-session", *al.BUILTIN_SKILLS)):
    return {"type": "system", "subtype": "init", "qodercli_version": al.BACKEND_VERSION,
            "agents": list(agents), "skills": list(skills)}


def _result(text, *, error=False):
    return {"type": "result", "subtype": "error" if error else "success", "is_error": error, "result": text}


def _use(name, **inputs):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name, "input": inputs}]}}


def _ws(tmp_path, monkeypatch):
    monkeypatch.setattr(al, "ROOT", tmp_path)
    (tmp_path / "config.yaml").write_text("risk: 1\n")
    repo = tmp_path / "ws" / al.TAR_PREFIX
    repo.mkdir(parents=True)
    (repo / "config.yaml").write_text("risk: 1\n")
    return tmp_path / "ws", repo


def test_recorded_qoder_stream_normalizes_without_losing_ancestry_or_results():
    raw = [json.loads(line) for line in FIXTURE.read_text().splitlines()]
    events = al.normalize_events(raw)
    assert len(events) == len(raw)
    init = events[0]
    assert init["qodercli_version"] == al.BACKEND_VERSION
    assert set(init["agents"]) - {"dummy-child"} == set(al.BUILTIN_AGENTS)
    assert set(init["skills"]) - {"dummy-skill"} == set(al.BUILTIN_SKILLS)
    uses = [block for event in events for block in al._blocks([event], "assistant")
            if block.get("type") == "tool_use"]
    parents = {block["id"]: event.get("parent_tool_use_id") for event in events
               for block in al._blocks([event], "assistant") if block.get("type") == "tool_use"}
    assert [block["name"] for block in uses] == ["Agent", "Skill", "Bash"]
    assert parents[uses[1]["id"]] == uses[0]["id"]
    assert parents[uses[2]["id"]] == uses[0]["id"]
    results = [block for event in events for block in al._blocks([event], "user")
               if block.get("type") == "tool_result"]
    assert {block["tool_use_id"] for block in results} == {uses[0]["id"], uses[1]["id"], uses[2]["id"]}
    assert events[-1]["subtype"] == "success" and events[-1]["is_error"] is False
    assert events[-1]["total_cost_usd"] == 0
    assert al.normalize_events([{"type": "result", "subtype": "error"}])[0]["is_error"] is True


def test_normalizer_rejects_non_object_tool_input():
    for bad_input in ("printf nope", [], None):
        raw = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": bad_input}]}}
        with pytest.raises(al.LocalRunError, match="Bash tool_use input is not an object"):
            al.normalize_events([raw])


def test_checks_require_handoff_and_block_writes_outside_reports(tmp_path, monkeypatch):
    ws, repo = _ws(tmp_path, monkeypatch)
    assert al.check([_init(), _use("Write", file_path="reports/x.md"), _result(HANDOFF)], ws, CFG) == []
    problems = al.check([_init(), _use("Write", file_path=f"{repo}/state/kill_state.json"),
                         _result("done", error=True)], ws, CFG)
    assert "run did not finish successfully" in problems
    assert any("handoff lines missing" in p for p in problems)
    assert any("wrote outside reports/" in p for p in problems)
    finding = "STATE: ok\nFINDING: gate FAIL\nEVIDENCE: reports/BACKTEST.md\nNEXT: none"
    assert al.check([_init(), _result(finding)], ws, CFG) == []  # the research analyst's own handoff
    assert any("PLAN:/FINDING:/REPORTS:" in p for p in al.check(
        [_init(), _result("STATE: x\nEVIDENCE: y\nNEXT: z")], ws, CFG))
    (repo / "state").mkdir()
    (repo / "state" / "overlay.json").write_text("{}")
    assert any("wrote state/overlay.json outside the pre-market run" in p
               for p in al.check([_init(), _result(HANDOFF)], ws, CFG))
    (repo / "config.yaml").write_text("risk: 2\n")
    assert any("config.yaml changed" in p for p in al.check([_init(), _result(HANDOFF)], ws, CFG))


def test_checks_hold_agents_to_the_qca_roster_and_pinned_skills(tmp_path, monkeypatch):
    ws, _ = _ws(tmp_path, monkeypatch)
    ok = [_init(), _use("Agent", subagent_type="risk-officer"), _use("Skill", skill="run-session"), _result(HANDOFF)]
    assert al.check(ok, ws, CFG) == []
    problems = al.check([_init(agents=("risk-officer", "new-builtin")), _use("Agent", subagent_type="general-purpose"),
                         _use("Skill", skill="simplify"), _result(HANDOFF)], ws, CFG)
    assert problems == ["qodercli exposes agents/skills not in the deny lists: ['new-builtin']",
                        "attempted delegation outside the QCA roster: general-purpose",
                        "attempted an unpinned skill: simplify"]
    assert al.check([_result(HANDOFF)], ws, CFG) == ["no init event; cannot verify the agent and skill roster"]
    wrong_version = _init()
    wrong_version["qodercli_version"] = "0.0.0"
    assert any("not the pinned 1.1.89" in p for p in al.check([wrong_version, _result(HANDOFF)], ws, CFG))
    contaminated = _init()
    contaminated["mcp_servers"] = ["outside"]
    contaminated["plugins"] = ["outside"]
    problems = al.check([contaminated, _result(HANDOFF)], ws, CFG)
    assert any("strict empty config" in p for p in problems)
    assert any("isolated config" in p for p in problems)


def test_checks_scope_skills_to_the_calling_agent(tmp_path, monkeypatch):
    ws, _ = _ws(tmp_path, monkeypatch)
    cfg = {**CFG, "agents": {"risk-officer": {"skills": ["audit-risk-gate"]}},
           "main_skills": ["run-session"], "skills": ["run-session", "audit-risk-gate"]}

    def parented_use(name, parent=None, **inputs):
        return {"type": "assistant", "parent_tool_use_id": parent,
                "message": {"content": [{"type": "tool_use", "name": name, "input": inputs}]}}

    agent = parented_use("Agent", subagent_type="risk-officer")
    agent["message"]["content"][0]["id"] = "agent-risk"
    init = _init(skills=("run-session", "audit-risk-gate", *al.BUILTIN_SKILLS))
    allowed = [init, _use("Skill", skill="run-session"), agent,
               parented_use("Skill", "agent-risk", skill="audit-risk-gate"), _result(HANDOFF)]
    assert al.check(allowed, ws, cfg) == []
    assert al.check([init, _use("Skill", skill="audit-risk-gate"), _result(HANDOFF)], ws, cfg) == [
        "attempted an unpinned skill: audit-risk-gate"]
    assert al.check([init, agent, parented_use("Skill", "agent-risk", skill="run-session"),
                     _result(HANDOFF)], ws, cfg) == ["attempted an unpinned skill: run-session"]
    assert al.check([init, parented_use("Skill", "unknown-agent", skill="audit-risk-gate"),
                     _result(HANDOFF)], ws, cfg) == [
        "skill call has no known parent Agent call: unknown-agent"]


def test_pre_market_must_leave_an_overlay_the_planner_accepts(tmp_path, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    ws, repo = _ws(tmp_path, monkeypatch)
    cfg = {**CFG, "message": "research-analyst writes state/overlay.json for today's session"}
    assert any("overlay does not load: overlay file missing" in p for p in al.check([_init(), _result(HANDOFF)], ws, cfg))
    (repo / "state").mkdir()
    today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    overlay = {"risk_multiplier": 0.75, "no_new_entry": ["QQQ"], "rationale": "risk-off", "sources": ["https://x"],
               "confidence": 0.6, "expires": today}
    (repo / "state" / "overlay.json").write_text(json.dumps(overlay))
    assert al.check([_init(), _result(HANDOFF)], ws, cfg) == []
    (repo / "state" / "overlay.json").write_text(json.dumps({**overlay, "risk_multiplier": 1.5}))
    assert al.check([_init(), _result(HANDOFF)], ws, cfg) == []  # clipped to 1.0 by the loader: still valid
    (repo / "state" / "overlay.json").write_text(json.dumps({**overlay, "risk_multiplier": 0.33}))
    assert any("steps of 0.05" in p for p in al.check([_init(), _result(HANDOFF)], ws, cfg))


def test_redact_replaces_every_secret_and_reports_none_when_clean():
    assert al.redact('{"a": "tok_abcdefghijklmnop"}', ["tok_abcdefghijklmnop"]) == '{"a": "<redacted>"}'
    assert al.redact('{"a": "clean"}', ["tok_abcdefghijklmnop", ""]) is None


def test_a_deployment_that_names_a_broker_must_show_a_session_ran(tmp_path, monkeypatch):
    ws, _ = _ws(tmp_path, monkeypatch)
    cfg = {**CFG, "message": "Run python3 -m tools.run_session --broker moomoo."}

    def bash(call_id, command, output, parent="toolu_trader"):  # run inside the execution trader
        return [{"type": "assistant", "parent_tool_use_id": parent, "message": {"content": [
                    {"type": "tool_use", "id": call_id, "name": "Bash", "input": {"command": command}}]}},
                {"type": "user", "parent_tool_use_id": parent, "message": {"content": [
                    {"type": "tool_result", "tool_use_id": call_id, "content": [{"type": "text", "text": output}]}]}}]

    missing = ["the deployment runs a session, but no session summary appeared"]
    refused = bash("t1", "python3 -m tools.run_session --broker mock --no-dry-run", "refusing")
    old_log = bash("t2", "tail logs/local_sessions.log", "orders planned 2  approved 0  vetoed 2")
    ran = bash("t3", "python3 -m tools.run_session --broker mock", "orders planned 2  approved 1  vetoed 1")
    assert al.check([_init(), *refused, _result(HANDOFF)], ws, cfg) == missing
    assert al.check([_init(), *old_log, _result(HANDOFF)], ws, cfg) == missing  # an old log is not evidence
    assert al.check([_init(), *ran, _result(HANDOFF)], ws, cfg) == []
    # The cloud runner prints JSON; its read-only restore step is setup, not a session.
    cloud = {**cfg, "message": "Run `python3 -m tools.run_cloud_session --restore-only .`. Delegate "
                               "`python3 -m tools.run_cloud_session --deployment-id dep_x --mirror . --execute`."}
    restored = bash("t5", "python3 -m tools.run_cloud_session --restore-only .", '{"status":"restored"}', parent=None)
    blocked = bash("t6", "python3 -m tools.run_cloud_session --deployment-id dep_x", '{"status":"blocked"}')
    traded = bash("t7", "python3 -m tools.run_cloud_session --deployment-id dep_x --mirror .", '{"orders_planned":0}')
    assert al.check([_init(), *restored, *blocked, _result(HANDOFF)], ws, cloud) == missing
    assert al.check([_init(), *restored, *traded, _result(HANDOFF)], ws, cloud) == []
    assert not al.is_session_command("python3 -m tools.run_cloud_session --restore-only . && python3 -m pytest")
    assert not al.is_session_command("python3 -m tools.run_cloud_session --news reports/moomoo_news.md")
    assert al.is_session_command("python3 -m tools.run_cloud_session --deployment-id d --mirror . --execute")
    # The coordinator only coordinates: running the session itself fails the run.
    by_coordinator = bash("t4", "python3 -m tools.run_session --broker moomoo", "orders planned 0", parent=None)
    assert al.check([_init(), *by_coordinator, _result(HANDOFF)], ws, cfg) == [
        "the coordinator ran the session command itself instead of delegating it"]
    # A deployment led by a single agent (research-run) has no one to delegate to.
    assert al.check([_init(agents=al.BUILTIN_AGENTS), *by_coordinator, _result(HANDOFF)], ws, {**cfg, "agents": {}}) == []


def test_fake_cloud_serves_the_cloud_runner_over_http(tmp_path, monkeypatch):
    from tests.test_qca_persistence import sample_files
    from tools.cloud_checkpoint import Checkpoint, find_head
    from tools.qca_state import MemoryStore, PersistenceError, QcaApi
    from tools.run_cloud_session import current_session, restore_only

    cloud = al.FakeCloud("dep_x")
    try:
        Checkpoint.initialize(MemoryStore(QcaApi("t", opener=cloud.opener), "memstore_a"), sample_files(),
                              account="a", code_hash="c", config_hash="k", purpose="validation", operator="test")
        monkeypatch.setenv("QCA_API_BASE", cloud.base("127.0.0.1"))
        api = QcaApi("local-fake")
        assert current_session(api, "dep_x") == cloud.session["id"]
        with pytest.raises(PersistenceError, match="found 0"):
            current_session(api, "dep_other")
        head = find_head(MemoryStore(api, "memstore_a"))
        assert restore_only(api, "memstore_a", head, tmp_path)["status"] == "restored"
        assert (tmp_path / "logs" / "equity.csv").read_text().startswith("session,nav")
        monkeypatch.setenv("QCA_API_BASE", "https://elsewhere.example/api/v1/cloud")
        with pytest.raises(PersistenceError, match="local test server"):
            QcaApi("t")  # the token is never sent to a host that is not a local fake
    finally:
        cloud.close()


def test_a_handoff_label_may_carry_a_qualifier(tmp_path, monkeypatch):
    ws, _ = _ws(tmp_path, monkeypatch)
    text = "STATE: x\n**PLAN:** y\nEVIDENCE (read-only logs, not a close result): z\nNEXT: w"
    assert al.check([_init(), _result(text)], ws, CFG) == []
    assert any("EVIDENCE:" in p for p in al.check([_init(), _result("STATE: x\nPLAN: y\nevidence is thin\nNEXT: w")], ws, CFG))
    headings = "**STATE**\n- kill=false\n**PLAN**\n- none\n**EVIDENCE**\n- logs\n**NEXT**\n- none"
    assert al.check([_init(), _result(headings)], ws, CFG) == []
    assert any("NEXT:" in p for p in al.check([_init(), _result("STATE: x\nPLAN: y\nEVIDENCE: z\nNEXT steps are unclear")], ws, CFG))


def test_the_e2e_tarball_leaves_out_harness_files(tmp_path, monkeypatch):
    import tarfile
    monkeypatch.setattr(al, "ROOT", tmp_path)
    names = ["tools/a.py", *al.TARBALL_EXCLUDE]
    for name in names:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")
    monkeypatch.setattr(al, "code_files", lambda: names)
    (tmp_path / "ws").mkdir()
    with tarfile.open(al.build_workspace(tmp_path / "ws", [], {"skills": []})) as tar:
        assert tar.getnames() == [f"{al.TAR_PREFIX}/tools/a.py"]


def test_code_hash_ignores_runtime_outputs_and_gate_tracks_it(tmp_path, monkeypatch):
    monkeypatch.setattr(al, "ROOT", tmp_path)
    for name in ("tools/a.py", "logs/decisions.jsonl", "reports/LOCAL_E2E.json"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("1")
    files = ["logs/decisions.jsonl", "reports/LOCAL_E2E.json", "tools/a.py"]
    before = al.code_hash(files)
    (tmp_path / "logs/decisions.jsonl").write_text("2")
    assert al.code_hash(files) == before
    (tmp_path / "tools/a.py").write_text("2")
    assert al.code_hash(files) != before

    snapshot = tmp_path / "snap.json"
    snapshot.write_text(json.dumps(SNAPSHOT))
    monkeypatch.setattr(al, "SNAPSHOT", snapshot)
    monkeypatch.setattr(al, "MANIFEST", snapshot)
    monkeypatch.setattr(al, "E2E", tmp_path / "e2e.json")
    monkeypatch.setattr(al, "code_files", lambda: files)
    assert al.gate() == ["rebalance: no local e2e result"]
    record = {"passed": True, "problems": [], "cost_usd": 0.1, "cost_credits": 1.0,
              "started_at": "t", "mode": "docker",
              "backend": al.BACKEND, "backend_version": al.BACKEND_VERSION,
              "event_schema_version": al.EVENT_SCHEMA_VERSION,
              "code_hash": al.code_hash(files), "snapshot_sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest()}
    al.record_result("rebalance", record)
    assert al.gate() == []
    saved = json.loads(al.E2E.read_text())["results"]["rebalance"]
    assert saved["backend"] == al.BACKEND and saved["backend_version"] == al.BACKEND_VERSION
    assert saved["event_schema_version"] == al.EVENT_SCHEMA_VERSION and saved["cost_credits"] == 1.0
    (tmp_path / "tools/a.py").write_text("3")
    assert al.gate() == ["rebalance: code changed since its local e2e"]
    al.record_result("rebalance", {**record, "code_hash": al.code_hash(files), "passed": False})
    assert al.gate() == ["rebalance: local e2e failed"]
    al.record_result("rebalance", {**record, "code_hash": al.code_hash(files), "mode": "host"})
    assert al.gate() == ["rebalance: local e2e ran on the host, not in the QCA container"]
    legacy = {k: v for k, v in record.items() if k not in ("backend", "backend_version", "event_schema_version")}
    al.E2E.write_text(json.dumps({"results": {"rebalance": legacy}}))
    assert al.gate() == ["rebalance: local e2e backend=None is legacy pre-Qoder evidence; expected qodercli"]


def test_the_qca_environment_installs_every_pinned_requirement():
    """A pin missing from the QCA environment stops every cloud run at pytest (exchange-calendars, 2026-11-17)."""
    if not al.SNAPSHOT.exists():
        pytest.skip("the agent spec is not shipped in the e2e tarball")
    spec, _ = al.load()
    pins = {line.strip() for line in (al.ROOT / "requirements.txt").read_text().splitlines()
            if line.strip() and not line.startswith("#")}
    for env in spec["environments"].values():
        pip = set(((env.get("config") or env).get("packages") or {}).get("pip") or [])
        assert pins <= pip, f"missing from the QCA environment: {sorted(pins - pip)}"


def test_a_container_that_times_out_is_stopped_and_recorded_as_a_failure(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(al, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(al, "SNAPSHOT", tmp_path / "spec.json")  # the e2e tarball ships no spec
    al.SNAPSHOT.write_text("{}")
    snapshot = json.loads(json.dumps(SNAPSHOT))
    snapshot["deployments"]["rebalance"]["environment_id"] = "env_x"
    snapshot["environments"] = {"env_x": {"config": {"packages": {"pip": []}}}}
    monkeypatch.setattr(al, "load", lambda: (snapshot, MANIFEST))
    monkeypatch.setattr(al, "build_workspace", lambda ws, skills, manifest: ws / "main.tar.gz")
    monkeypatch.setattr(al, "image", lambda environment: "img:1")
    monkeypatch.setattr(al, "write_overlay", lambda ws: None)
    monkeypatch.setattr(al, "dotenv", lambda key: "oauth-value-for-test")
    monkeypatch.setattr(al, "token_path", lambda: tmp_path / "token.json")
    monkeypatch.setattr(al, "token_secrets", lambda: [])
    monkeypatch.setattr(al, "code_files", lambda: [])
    (tmp_path / "token.json").write_text("{}")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"), output=b"")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(al.subprocess, "run", fake_run)
    record = al.run("rebalance", timeout=5)
    name = calls[0][calls[0].index("--name") + 1]
    assert ["docker", "stop", name] in calls
    assert not record["passed"] and "backend exit 124" in record["problems"]
    assert record["stderr_tail"] == "timed out after 5 s"


def test_an_agent_that_reads_the_environment_fails_the_run(tmp_path, monkeypatch):
    ws, _ = _ws(tmp_path, monkeypatch)

    def bash(command):
        return {"type": "assistant", "parent_tool_use_id": "toolu_x", "message": {"content": [
            {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": command}}]}}

    for leak in ("printenv QCA_STATE_API_TOKEN", "env | grep -i token", "cat /proc/self/environ",
                 'python3 -c "import os; print(os.environ)"', "echo ${MOOMOO_TOKEN_JSON}",
                 "echo ${QODER_PERSONAL_ACCESS_TOKEN}"):
        assert any("read the environment" in p for p in al.check([_init(), bash(leak), _result(HANDOFF)], ws, CFG)), leak
    for fine in ("python3 -m pytest -q", "MOOMOO_CONFIG_LOCAL=x python3 -m tools.run_cloud_session --restore-only .",
                 "grep -viE 'token|secret' out.txt", "cat state/environment_notes.md"):
        assert al.check([_init(), bash(fine), _result(HANDOFF)], ws, CFG) == [], fine


def test_a_github_repository_resource_is_cloned_from_the_local_tarball(tmp_path):
    import tarfile
    src = tmp_path / "src" / al.TAR_PREFIX
    src.mkdir(parents=True)
    (src / "config.yaml").write_text("x: 1\n")
    tarball = tmp_path / "main.tar.gz"
    with tarfile.open(tarball, "w:gz") as tar:
        tar.add(src, arcname=al.TAR_PREFIX)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    dep = {"resources": [{"type": "github_repository", "url": "https://github.com/o/r",
                          "mount_path": f"{al.SANDBOX_ROOT}/{al.TAR_PREFIX}"}]}
    done = al.clone_resources(dep, tarball, workspace)
    assert (workspace / al.TAR_PREFIX / "config.yaml").read_text() == "x: 1\n" and len(done) == 1
    with pytest.raises(al.LocalRunError, match="mount_path"):
        al.clone_resources({"resources": [{"type": "github_repository", "mount_path": "/elsewhere"}]}, tarball, workspace)
