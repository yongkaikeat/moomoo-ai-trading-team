"""Cloud run history for the dashboard.

Two properties matter more than the table looking nice: the panel must be built from the
real API shape (not a hand-typed guess), and the access token must never survive into the
artifact a reviewer opens. Both are asserted here.
"""

from __future__ import annotations

import json
import urllib.error

import pytest

from tests import helpers
from tools import build_dashboard, qca_runs

SECRET = "unit-test-qoder-token"
SESSION = {
    "id": "sess_00vqko9xuwao0as439ze",
    "status": "idle",
    "title": "daily paper session",
    "created_at": "2026-11-17T14:45:00Z",
    "agent": {"id": "agent_x", "version": 1},
    "usage": {"total_credits": 0.21},
}


class Sessions:
    """QcaApi as the credits panel uses it: one paged list of every session."""

    rows: list = [SESSION]

    def __init__(self, token):
        assert token == SECRET

    def pages(self, path):
        assert path == "/sessions"
        return iter(self.rows)


class FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _opener(payload, seen: list):
    def open_url(request):
        seen.append(request)
        return FakeResponse(payload)

    return open_url


def test_no_token_means_no_request_at_all(monkeypatch):
    monkeypatch.delenv(qca_runs.TOKEN_ENV, raising=False)

    def forbidden(request):  # pragma: no cover - must never run
        raise AssertionError("a dashboard build without a token must not touch the network")

    panel = qca_runs.fetch_runs("dep_123", opener=forbidden)

    assert panel.configured is False
    assert panel.runs == []
    assert qca_runs.TOKEN_ENV in panel.error


def test_no_deployment_id_is_explained():
    panel = qca_runs.fetch_runs("", token=SECRET)
    assert panel.configured is False
    assert "deployment id" in panel.error


def test_the_token_is_a_header_and_the_deployment_is_the_filter():
    seen: list = []
    panel = qca_runs.fetch_runs(
        "dep_00vqkvro070u88du85de",
        token=SECRET,
        opener=_opener({"data": [SESSION], "next_page": None}, seen),
    )

    request = seen[0]
    assert request.get_header("Authorization") == f"Bearer {SECRET}"
    assert "deployment_id=dep_00vqkvro070u88du85de" in request.full_url
    assert panel.configured is True and panel.error == ""
    assert panel.runs[0]["id"] == SESSION["id"]
    assert panel.runs[0]["credits"] == 0.21
    assert panel.runs[0]["agent_version"] == 1
    assert panel.truncated is False


def test_pagination_is_reported_rather_than_silently_dropped():
    panel = qca_runs.fetch_runs(
        "dep_1", token=SECRET, opener=_opener({"data": [SESSION], "next_page": "page-2"}, [])
    )
    assert panel.truncated is True


def test_an_http_error_is_reported_not_raised():
    def failing(request):
        raise urllib.error.HTTPError(request.full_url, 401, "unauthorized", {}, None)

    panel = qca_runs.fetch_runs("dep_1", token=SECRET, opener=failing)
    assert panel.error == "cloud API returned HTTP 401"
    assert SECRET not in panel.error
    assert panel.runs == []


def test_an_unreachable_api_does_not_break_the_build():
    def failing(request):
        raise urllib.error.URLError("nodename nor servname provided")

    panel = qca_runs.fetch_runs("dep_1", token=SECRET, opener=failing)
    assert "unreachable" in panel.error


def test_a_non_json_body_is_reported():
    class NotJson:
        def read(self):
            return b"<html>not json</html>"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    panel = qca_runs.fetch_runs("dep_1", token=SECRET, opener=lambda request: NotJson())
    assert "not JSON" in panel.error


def test_the_dashboard_embeds_runs_but_never_the_token(tmp_path, monkeypatch):
    """End to end: real mapping, real template, and the secret must not appear."""
    monkeypatch.setenv(qca_runs.TOKEN_ENV, SECRET)
    monkeypatch.setattr(build_dashboard, "QcaApi", Sessions)
    monkeypatch.setattr(
        build_dashboard,
        "fetch_runs",
        lambda deployment_id, **kw: qca_runs.fetch_runs(
            deployment_id, token=kw["token"], opener=_opener({"data": [SESSION], "next_page": None}, [])
        ),
    )
    cfg = helpers.cfg()
    cfg.raw["paths"]["log_dir"] = str(tmp_path / "logs")
    cfg.raw["paths"]["state_dir"] = str(tmp_path / "state")
    out = tmp_path / "index.html"

    payload = build_dashboard.build(cfg, out)
    html = out.read_text(encoding="utf-8")

    assert payload["cloud"]["runs"][0]["id"] == SESSION["id"]
    assert payload["cloud"]["credits"]["days"] == [{"day": "2026-11-17", "runs": 1, "credits": 0.21, "kinds": {"Other": 0.21}}]
    assert 'id="credits"' in html
    assert SESSION["id"] in html
    assert SECRET not in html, "the access token must never reach the artifact"
    assert SECRET not in json.dumps(payload)


def test_an_offline_dashboard_build_still_renders_the_panel(tmp_path, monkeypatch):
    monkeypatch.delenv(qca_runs.TOKEN_ENV, raising=False)
    monkeypatch.delenv("QCA_STATE_API_TOKEN", raising=False)
    cfg = helpers.cfg()
    cfg.raw["paths"]["log_dir"] = str(tmp_path / "logs")
    cfg.raw["paths"]["state_dir"] = str(tmp_path / "state")
    out = tmp_path / "index.html"

    payload = build_dashboard.build(cfg, out)

    assert payload["cloud"] == {"configured": False, "runs": [], "errors": []}  # no token, no request
    assert out.exists()


def test_the_run_that_builds_the_page_shows_its_own_result_not_running(monkeypatch):
    """Its session is still running while it posts, so its row shows the run's own result."""
    monkeypatch.setenv(qca_runs.TOKEN_ENV, SECRET)
    monkeypatch.setattr(build_dashboard, "QcaApi", Sessions)
    older = {**SESSION, "id": "sess_older", "status": "running", "created_at": "2026-11-23T07:00:00Z"}
    newest = {**SESSION, "id": "sess_newest", "status": "running", "created_at": "2026-11-23T08:00:00Z"}
    monkeypatch.setattr(build_dashboard, "fetch_runs", lambda deployment_id, **kw: qca_runs.fetch_runs(
        deployment_id, token=kw["token"], opener=_opener({"data": [older, newest], "next_page": None}, [])))
    deployments = json.loads(build_dashboard.SPEC.read_text())["deployments"]
    mine = deployments["risk-monitor"]["id"]

    runs = build_dashboard._cloud_runs(f"{mine}=complete")["runs"]
    own = [r for r in runs if r.get("this_run")]
    assert len(own) == 1 and own[0]["id"] == "sess_newest" and own[0]["job"] == build_dashboard.JOBS["risk-monitor"]
    assert own[0]["status"] == "complete" and own[0]["credits"] == 0.21, "the cost so far; the page says so"
    assert sum(r["status"] == "running" for r in runs) == 2 * len(deployments) - 1, "other runs keep their status"
    assert not any(r.get("this_run") for r in build_dashboard._cloud_runs("")["runs"])


def test_the_credits_panel_adds_each_new_york_day_by_kind_of_job(monkeypatch):
    deployments = json.loads(build_dashboard.SPEC.read_text())["deployments"]
    check, research = deployments["risk-monitor"]["id"], deployments["pre-market"]["id"]
    monkeypatch.setattr(Sessions, "rows", [
        {"deployment_id": check, "created_at": "2026-11-20T23:30:00Z", "usage": {"total_credits": 1.5}},   # 18:30 ET
        {"deployment_id": check, "created_at": "2026-11-21T00:30:00Z", "usage": {"total_credits": 1.3}},   # 19:30 ET, 20 Nov
        {"deployment_id": research, "created_at": "2026-11-20T08:45:00Z", "usage": {"total_credits": 12.0}},
        {"created_at": "2026-11-19T02:00:00Z", "usage": {"total_credits": 23.85}},                         # manual, 18 Nov ET
        {"deployment_id": check, "created_at": "2026-11-16T15:00:00Z", "usage": {"total_credits": 9.0}},   # before the start
        {"deployment_id": check, "created_at": "2026-11-23T08:00:00Z", "usage": {}},                       # running, no cost yet
    ])
    monkeypatch.setattr(build_dashboard, "QcaApi", Sessions)
    panel = build_dashboard._credit_days(SECRET)
    assert [(d["day"], d["runs"], d["credits"]) for d in panel["days"]] == [
        ("2026-11-23", 1, 0.0), ("2026-11-20", 3, 14.8), ("2026-11-18", 1, 23.85)]
    assert panel["days"][1]["kinds"] == {"Checks": 2.8, "Research": 12.0}
    assert panel["per_run_day"] == "2026-11-23" and panel["per_run"] == {"Checks": 0.0}, "the newest day only"
    monkeypatch.setattr(Sessions, "rows", Sessions.rows[:-1])
    assert build_dashboard._credit_days(SECRET)["per_run"] == {"Research": 12.0, "Checks": 1.4}, "most credits first"

    class Down(Sessions):
        def pages(self, path):
            raise OSError("offline")
    monkeypatch.setattr(build_dashboard, "QcaApi", Down)
    assert build_dashboard._credit_days(SECRET) == {"days": [], "per_run_day": "", "per_run": {},
                                                    "error": "credits not read (OSError)"}
