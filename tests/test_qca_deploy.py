import pytest

from tools import qca_deploy
from tools.qca_state import PersistenceError

SPEC = {
    "agents": {
        "child": {"id": "agent_c", "version": 2, "model": "efficient", "system": "new"},
        "boss": {"id": "agent_b", "version": 1, "model": "efficient", "system": "s",
                 "multiagent": {"type": "coordinator", "agents": [{"id": "agent_c", "type": "agent", "version": 2}]}},
    },
    "deployments": {"run": {
        "id": "dep_r", "agent": {"id": "agent_b", "type": "agent", "version": 1},
        "initial_events": [{"type": "user.message", "content": [{"type": "text", "text": "new"}]}],
        "vault_ids": ["vault_a"], "schedule": {"type": "cron", "expression": "0 5 * * 1-5", "timezone": "America/New_York"},
        "resources": [{"type": "github_repository", "url": "https://github.com/o/r", "mount_path": "/workspace/r-main"}]}},
}
LIVE = {"agents": {"agent_c": {**SPEC["agents"]["child"], "system": "old"}, "agent_b": SPEC["agents"]["boss"]},
        "deployments": {"run": {**SPEC["deployments"]["run"], "vault_ids": [], "status": "paused"}}}


class Api:
    def __init__(self, unpause=False):
        self.calls, self.unpause = [], unpause

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path.startswith("/agents/"):
            return {"version": body["version"] + 1}
        if path.endswith("/pause"):
            return {"status": "paused"}
        return {"status": "active" if self.unpause else "paused"}


def test_apply_versions_children_then_the_coordinator_then_paused_deployments():
    api = Api()
    qca_deploy.apply(api, SPEC, LIVE, repo_token="tok")
    assert [c[1] for c in api.calls] == ["/agents/agent_c", "/agents/agent_b", "/deployments/dep_r"]
    # The coordinator has no field change of its own, but its roster must name the new child version.
    assert api.calls[1][2]["multiagent"]["agents"] == [{"id": "agent_c", "type": "agent", "version": 3}]
    assert api.calls[2][2]["agent"] == {"id": "agent_b", "type": "agent", "version": 2}
    assert api.calls[2][2]["vault_ids"] == ["vault_a"]


def test_a_deployment_that_is_not_paused_after_the_update_is_paused_and_the_run_stops():
    api = Api(unpause=True)
    with pytest.raises(PersistenceError, match="paused again"):
        qca_deploy.apply(api, SPEC, LIVE, repo_token="tok")
    assert api.calls[-1][:2] == ("POST", "/deployments/dep_r/pause")


def test_the_repo_token_goes_only_into_the_request_and_is_required():
    api = Api()
    qca_deploy.apply(api, SPEC, LIVE, repo_token="tok")
    assert api.calls[2][2]["resources"][0]["authorization_token"] == "tok"
    assert "authorization_token" not in SPEC["deployments"]["run"]["resources"][0]  # the spec never holds it
    api = Api()
    with pytest.raises(PersistenceError, match="GITHUB_REPO_TOKEN"):
        qca_deploy.apply(api, SPEC, LIVE, repo_token="")
    assert api.calls == []  # refused before any change


def test_an_active_deployment_stays_active_and_is_never_paused_by_an_update():
    live = {**LIVE, "deployments": {"run": {**LIVE["deployments"]["run"], "status": "active"}}}
    api = Api(unpause=True)  # the update answers "active"
    qca_deploy.apply(api, SPEC, live, repo_token="tok")
    assert not any(path.endswith("/pause") for _, path, _ in api.calls)

    api = Api()  # the update answers "paused": a live deployment stopped, so the deploy stops loudly
    with pytest.raises(PersistenceError, match="was active and is paused"):
        qca_deploy.apply(api, SPEC, live, repo_token="tok")
