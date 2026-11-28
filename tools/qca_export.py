"""Export the live QCA agent, deployment and environment definitions; GET requests only.

    python -m tools.qca_export            # writes agent_config/qca_live.json

This is what QCA runs now. `agent_config/qca_spec.json` starts as a copy of it and holds
the intended changes; `tools.agent_local` runs the spec, and a deploy makes QCA match it. The PAT is read from the
environment or the gitignored `.env`, is never printed, and the output passes
`reject_secrets` before it is written. Each pinned version is checked, never assumed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from tools.qca_state import PersistenceError, QcaApi, encode, reject_secrets

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "agent_config" / "qca_live.json"

# Pinned in AGENTS.md §6 and docs/EVIDENCE.md; a mismatch with QCA stops the export.
AGENTS = {
    "orchestrator": ("agent_00vr9xx4agsu8uqslycl", 3),
    "risk-officer": ("agent_00vqxzrtr7aipf7wlfjq", 3),
    "execution-trader": ("agent_00vqxzanrtq0wz2b6wpq", 3),
    "research-analyst": ("agent_00vqy0cpjm9dsq0bmagi", 3),
    "reporter": ("agent_00vqxyudwmgaoj1rmfon", 3),
}
DEPLOYMENTS = {
    "pre-market": "dep_00vr8j9uglwjk3wh0odc",
    "rebalance": "dep_00vr8jy8pd7ggr7rjigp",
    "risk-monitor": "dep_00vr8kn2wjsowdh8gscj",
    "close-report": "dep_00vr8l8d6wc8wdni3rd0",
    "research-run": "dep_00vr8lqtfuvwhdmftreg",
    "final-flatten": "dep_00vr8mezmz6yocygmtqm",
}


def _token() -> str:
    token = os.environ.get("QODER_ACCESS_TOKEN", "")
    env = ROOT / ".env"
    if not token and env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() == "QODER_ACCESS_TOKEN":
                token = value.strip().strip("'\"")
    if not token:
        raise PersistenceError("QODER_ACCESS_TOKEN is not set")
    return token


def _agent(api: QcaApi, agent_id: str, version: int) -> dict:
    for path in (f"/agents/{agent_id}?version={version}", f"/agents/{agent_id}/versions/{version}"):
        try:
            body = api.request("GET", path)
        except Exception:
            continue
        if body.get("id") == agent_id and int(body.get("version", -1)) == version:
            return body
    raise PersistenceError(f"{agent_id} v{version} could not be read at the pinned version")


def export(api: QcaApi) -> dict:
    agents = {role: _agent(api, aid, ver) for role, (aid, ver) in AGENTS.items()}
    deployments = {name: api.request("GET", f"/deployments/{did}") for name, did in DEPLOYMENTS.items()}
    env_ids = sorted({d.get("environment_id") for d in deployments.values() if d.get("environment_id")})
    environments = {eid: api.request("GET", f"/environments/{eid}") for eid in env_ids}
    return {"agents": agents, "deployments": deployments, "environments": environments}


def main() -> int:
    try:
        os.environ["QODER_ACCESS_TOKEN"] = _token()  # this process only, so reject_secrets sees it
        api = QcaApi()
        snapshot = export(api)
        text = json.dumps(snapshot, indent=2, sort_keys=True) + "\n"
        reject_secrets(text)
        OUT.write_text(text, encoding="utf-8")
        print(encode({"written": str(OUT.relative_to(ROOT)), "agents": len(snapshot["agents"]),
                      "deployments": len(snapshot["deployments"]),
                      "environments": len(snapshot["environments"])}))
        return 0
    except PersistenceError as exc:
        print(f"BLOCKED: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
