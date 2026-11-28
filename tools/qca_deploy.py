"""Make QCA match agent_config/qca_spec.json. `plan` only reads; `apply` writes.

    python -m tools.qca_deploy plan              # what differs between live QCA and the spec
    python -m tools.qca_deploy apply --confirm   # operator-approved; needs a passing agent_local gate

Live state is read by following each live deployment's agent pin and the coordinator's
roster, so nothing here hardcodes a version. `apply` gives each changed child agent a new
version, then the coordinator (its roster names the new child versions), then points every
deployment at the new version with the spec's message, Vaults and schedule. Each update
preserves the deployment's existing status: a paused deployment stays paused, and an active
deployment stays active. A status change caused by the update stops the run.
The spec keeps its own version numbers; the server assigns the live ones.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from tools.qca_state import PersistenceError, QcaApi, encode

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "agent_config" / "qca_spec.json"
AGENT_FIELDS = ("name", "description", "model", "system", "tools", "skills", "mcp_servers", "metadata")
DEPLOYMENT_FIELDS = ("initial_events", "vault_ids", "schedule", "environment_id", "resources")


def _norm(value):
    return json.dumps(value, sort_keys=True)


def _schedule(dep: dict) -> dict:
    return {k: (dep.get("schedule") or {}).get(k) for k in ("type", "expression", "timezone")}


def _deployment_view(dep: dict) -> dict:
    view = {k: dep.get(k) for k in DEPLOYMENT_FIELDS}
    view["schedule"], view["vault_ids"] = _schedule(dep), sorted(dep.get("vault_ids") or [])
    view["resources"] = [{k: r.get(k) for k in ("type", "url", "mount_path")} for r in dep.get("resources") or []]
    view["agent"] = (dep.get("agent") or {}).get("id")
    return view


def _roster(agent: dict) -> dict[str, int]:
    return {a["id"]: int(a["version"]) for a in (agent.get("multiagent") or {}).get("agents") or []}


def read_live(api: QcaApi, spec: dict) -> dict:
    """Live agents at the versions the live deployments and the coordinator's roster pin."""
    from tools.qca_export import _agent
    deployments = {name: api.request("GET", f"/deployments/{d['id']}") for name, d in spec["deployments"].items()}
    pins = {(d["agent"]["id"], int(d["agent"]["version"])) for d in deployments.values()}
    agents = {(aid, ver): _agent(api, aid, ver) for aid, ver in pins}
    for agent in list(agents.values()):
        for aid, ver in _roster(agent).items():
            agents.setdefault((aid, ver), _agent(api, aid, ver))
    by_id: dict[str, dict] = {}
    for (aid, ver), agent in agents.items():
        if aid in by_id and by_id[aid]["version"] != ver:
            raise PersistenceError(f"live deployments pin two versions of {aid}; resolve that by hand first")
        by_id[aid] = agent
    return {"agents": by_id, "deployments": deployments}


def plan(spec: dict, live: dict) -> list[dict]:
    """Every change apply would make, in order: children, coordinator, deployments."""
    changes = []
    roles = {a["id"]: role for role, a in spec["agents"].items()}
    coordinators = [r for r, a in spec["agents"].items() if a.get("multiagent")]
    for role in sorted(spec["agents"], key=lambda r: r in coordinators):
        want, have = spec["agents"][role], live["agents"].get(spec["agents"][role]["id"])
        if have is None:
            raise PersistenceError(f"{role} {want['id']} is not pinned by any live deployment or roster")
        fields = [k for k in AGENT_FIELDS if _norm(want.get(k)) != _norm(have.get(k))]
        if role in coordinators and set(_roster(want)) != set(_roster(have)):
            fields.append("multiagent")
        changes.append({"kind": "agent", "role": role, "id": want["id"], "live_version": have["version"],
                        "fields": fields, "children": sorted(roles.get(a, a) for a in _roster(want))})
    for name, want in spec["deployments"].items():
        have = live["deployments"][name]
        a, b = _deployment_view(want), _deployment_view(have)
        changes.append({"kind": "deployment", "name": name, "id": want["id"], "agent": roles.get(a["agent"]),
                        "fields": [k for k in a if _norm(a[k]) != _norm(b[k])], "status": have.get("status")})
    return changes


def apply(api: QcaApi, spec: dict, live: dict, repo_token: str = "") -> list[dict]:
    """The GitHub token comes from the caller (.env), never from the spec, and QCA never returns it."""
    if any(r.get("type") == "github_repository" for d in spec["deployments"].values() for r in d.get("resources") or []) \
            and not repo_token:
        raise PersistenceError("a github_repository resource needs GITHUB_REPO_TOKEN in .env; nothing was changed")
    done, versions = [], {}
    for change in plan(spec, live):
        if change["kind"] == "agent":
            want = spec["agents"][change["role"]]
            # A coordinator always gets a new version when a child did: its roster pins versions.
            roster = {aid: versions.get(aid, ver) for aid, ver in _roster(want).items()}
            stale = roster and any(v != _roster(live["agents"][want["id"]]).get(aid) for aid, v in roster.items())
            if not change["fields"] and not stale:
                versions[want["id"]] = change["live_version"]
                continue
            body = {"version": change["live_version"], **{k: want[k] for k in AGENT_FIELDS if k in want}}
            if roster:
                body["multiagent"] = {**want["multiagent"], "agents": [
                    {"id": aid, "type": "agent", "version": ver} for aid, ver in roster.items()]}
            reply = api.request("POST", f"/agents/{want['id']}", body)
            versions[want["id"]] = int(reply["version"])
            done.append({"agent": change["role"], "id": want["id"], "version": versions[want["id"]]})
        else:
            want = spec["deployments"][change["name"]]
            body = {"agent": {"id": want["agent"]["id"], "type": "agent", "version": versions[want["agent"]["id"]]},
                    "initial_events": want["initial_events"], "vault_ids": want["vault_ids"],
                    "schedule": _schedule(want),
                    "resources": [{**r, "authorization_token": repo_token} if r.get("type") == "github_repository" else r
                                  for r in want.get("resources") or []]}
            reply = api.request("POST", f"/deployments/{want['id']}", body)
            # An update keeps the status the deployment had: a paused one must not start, and a
            # live one (after the cutover) must not stop.
            was = change.get("status") or "paused"
            if was == "paused" and reply.get("status") != "paused":
                api.request("POST", f"/deployments/{want['id']}/pause")
                raise PersistenceError(f"{change['name']} was not paused after the update; it was paused again. Stop.")
            if was != "paused" and reply.get("status") != was:
                raise PersistenceError(f"{change['name']} was {was} and is {reply.get('status')} after the update. "
                                       "Stop and check it in the console.")
            done.append({"deployment": change["name"], "id": want["id"], "agent_version": body["agent"]["version"],
                         "status": reply["status"]})
    return done


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("plan", "apply"))
    parser.add_argument("--confirm", action="store_true")
    args = parser.parse_args(argv)
    try:
        from tools.qca_export import _token
        api, spec = QcaApi(_token()), json.loads(SPEC.read_text())
        live = read_live(api, spec)
        if args.action == "plan":
            for change in plan(spec, live):
                print(encode(change))
            return 0
        from tools.agent_local import gate
        problems = gate()
        if problems or not args.confirm:
            raise PersistenceError("apply needs --confirm and a passing gate: " + "; ".join(problems or ["no --confirm"]))
        from tools.agent_local import dotenv
        for step in apply(api, spec, live, dotenv("GITHUB_REPO_TOKEN")):
            print(encode(step))
        return 0
    except PersistenceError as exc:
        print(f"BLOCKED: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
