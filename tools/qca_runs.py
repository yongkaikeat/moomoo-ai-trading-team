"""Read-only run history from Qoder Cloud Agents, for the dashboard.

The competition scores Cloud Agent usage, so the dashboard should show the runs that
actually happened rather than a claim that they did. This module is the whole network
surface for that panel: one GET, stdlib only, injectable transport for tests.

Credential rule: the token is read from the `QODER_ACCESS_TOKEN` environment variable
and sent as an Authorization header. It is never returned in a panel, never logged and
never embedded in dashboard HTML - the payload carries run rows, not the credential.

API shape verified against docs.qoder.com/cloud-agents/sessions.md (2026-11-17):
`GET /api/v1/cloud/sessions` with `deployment_id` and `limit`, `Authorization: Bearer`,
list responses in `data` with `next_page` pagination, per-session `usage.total_credits`.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime

BASE_URL = "https://api.qoder.com/api/v1/cloud"
TOKEN_ENV = "QODER_ACCESS_TOKEN"
TIMEOUT_SECONDS = 20.0


@dataclass
class CloudPanel:
    """What the dashboard may render. Contains no credential, by construction."""

    deployment_id: str
    configured: bool = False
    runs: list[dict] = field(default_factory=list)
    error: str = ""
    truncated: bool = False
    fetched_at: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


def _row(session: dict) -> dict:
    """Project one Session object onto the columns the panel shows."""
    usage = session.get("usage") or {}
    agent = session.get("agent") or {}
    return {
        "id": session.get("id", ""),
        "status": session.get("status", ""),
        "created_at": session.get("created_at", ""),
        "title": session.get("title", ""),
        "agent_version": agent.get("version"),
        "credits": usage.get("total_credits"),
    }


def fetch_runs(
    deployment_id: str,
    *,
    token: str | None = None,
    opener=None,
    limit: int = 12,
) -> CloudPanel:
    """List the most recent sessions for one deployment. Never raises for the caller.

    With no token there is no request at all: the panel explains how to enable it
    instead of failing, because a dashboard build must work offline and in CI.
    """
    panel = CloudPanel(deployment_id=deployment_id)
    secret = token if token is not None else os.environ.get(TOKEN_ENV, "")
    if not deployment_id:
        panel.error = "no deployment id configured (qca.deployment_id)"
        return panel
    if not secret:
        panel.error = f"set {TOKEN_ENV} in the environment to list cloud runs"
        return panel

    panel.configured = True
    url = f"{BASE_URL}/sessions?deployment_id={deployment_id}&limit={int(limit)}"
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {secret}", "Accept": "application/json"},
        method="GET",
    )
    open_url = opener or (lambda req: urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS))
    try:
        with open_url(request) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # The URL carries no secret, but read the status only: a response body could
        # quote a request back at us and is not needed to explain the failure.
        panel.error = f"cloud API returned HTTP {exc.code}"
        return panel
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        panel.error = f"cloud API unreachable: {type(exc).__name__}"
        return panel
    except (json.JSONDecodeError, UnicodeDecodeError):
        panel.error = "cloud API returned a body that was not JSON"
        return panel

    sessions = body.get("data") or []
    panel.runs = [_row(s) for s in sessions if isinstance(s, dict)]
    panel.truncated = bool(body.get("next_page"))
    panel.fetched_at = datetime.now().astimezone().isoformat(timespec="seconds")
    return panel
