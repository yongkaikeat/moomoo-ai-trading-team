import io
import json
import urllib.error
from datetime import datetime, timezone

import pytest

from tools import build_dashboard, run_cloud_session, slack_notify
from tools.qca_state import PersistenceError


def opener(existing_sha=None):
    calls = []

    def open_(request, timeout):
        calls.append(request)
        if request.get_method() == "GET" and existing_sha is None:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)
        return io.BytesIO(json.dumps({"sha": existing_sha}).encode())
    return open_, calls


def test_the_first_upload_creates_the_page_and_a_later_one_replaces_it():
    open_, calls = opener()
    build_dashboard.publish("<html>ok</html>", "o/r", "tok", opener=open_)
    put = json.loads(calls[1].data)
    assert calls[1].get_method() == "PUT" and "sha" not in put
    assert calls[1].full_url == "https://api.github.com/repos/o/r/contents/index.html"
    assert calls[1].get_header("Authorization") == "Bearer tok"

    open_, calls = opener("abc")
    build_dashboard.publish("<html>ok</html>", "o/r", "tok", opener=open_)
    assert json.loads(calls[1].data)["sha"] == "abc"


def test_a_page_that_holds_a_credential_is_never_uploaded(monkeypatch):
    monkeypatch.setenv("QCA_STATE_API_TOKEN", "secret-123")
    open_, calls = opener()
    with pytest.raises(PersistenceError):
        build_dashboard.publish("<html>secret-123</html>", "o/r", "tok", opener=open_)
    assert calls == []


def test_the_cloud_run_publishes_only_with_the_token_and_never_fails_on_it(monkeypatch, tmp_path):
    monkeypatch.delenv("DASHBOARD_PUSH_TOKEN", raising=False)
    assert run_cloud_session.publish_dashboard(tmp_path) == ""

    monkeypatch.setenv("DASHBOARD_PUSH_TOKEN", "tok")
    monkeypatch.setattr(build_dashboard, "main", lambda argv: open(argv[-1], "w").write("<html></html>"))
    sent = []
    monkeypatch.setattr(build_dashboard, "publish", lambda html, repo, token: sent.append((repo, token)))
    assert run_cloud_session.publish_dashboard(tmp_path) == "https://yongkaikeat.github.io/moomoo-dashboard/"
    assert sent == [("yongkaikeat/moomoo-dashboard", "tok")]

    def down(*_):
        raise urllib.error.URLError("offline")
    monkeypatch.setattr(build_dashboard, "publish", down)
    assert run_cloud_session.publish_dashboard(tmp_path) == ""


def test_slack_links_the_dashboard_only_when_this_run_refreshed_it(tmp_path):
    since = datetime.now(timezone.utc)
    plain = slack_notify.build_message("cloud close at 16:15 ET: blocked", since, 2, "x", tmp_path / "logs")
    linked = slack_notify.build_message("cloud close at 16:15 ET: blocked", since, 2, "x", tmp_path / "logs",
                                        "https://example.test/")
    assert "dashboard" not in plain
    assert linked == plain + "\n📈 <https://example.test/|Open the live dashboard>"
