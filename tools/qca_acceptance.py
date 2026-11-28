"""Bounded, broker-free QCA acceptance sessions for the persistence implementation.

The session fetches the public `main` tarball, as the deployments do, and runs
`python3 -m tools.qca_acceptance proof` with four ids. The message carries no code: an agent
that must copy a 12 KB base64 payload changes characters (2026-11-18, sess_00vu073enc4cg3w4uhhn).
The API token arrives from a dedicated Vault. Never attaches the Moomoo Vault.
"""
from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

from tools.qca_state import MemoryStore, PersistenceError, QcaApi, encode, identifier

TARBALL = "https://github.com/yongkaikeat/Qoder-x-moomoo-Agent-Trading-Competition/archive/refs/heads/main.tar.gz"
REPO_DIR = "/workspace/Qoder-x-moomoo-Agent-Trading-Competition-main"
SYNTHETIC = {"account": "synthetic-paper", "code_hash": "acceptance", "config_hash": "acceptance"}
CREATED = "2026-11-17T11:00:00+00:00"


def proof(api: QcaApi, *, store_id: str, head_id: str, phase: str, session_id: str) -> dict:
    """One sandbox's half of the two-sandbox proof, on the synthetic validation store only.

    Both phases: the kill latch survives the restore and a concurrent owner is refused. The
    second phase also finds the first sandbox's journal line, then leaves a crash marker that
    must keep the lock. No broker code is imported.
    """
    from tools.cloud_checkpoint import Busy, Checkpoint
    store = MemoryStore(api, store_id)
    checkpoint = Checkpoint(store, head_id)
    if checkpoint.value["purpose"] != "validation":
        raise PersistenceError("the proof runs only on a validation store")
    slot = "2026-11-17T06:" + ("15" if phase == "first" else "30") + ":00-05:00"
    checkpoint.acquire(**SYNTHETIC, session_id=session_id, slot=slot, created_at=CREATED)
    with tempfile.TemporaryDirectory() as directory:
        checkpoint.restore(Path(directory))
        if checkpoint.value["controls"]["kill"] is not True:
            raise PersistenceError("the kill latch did not survive the restore")
        if phase == "second" and "first-sandbox" not in checkpoint.files["logs/decisions.jsonl"]:
            raise PersistenceError("the first sandbox's journal line was not restored")
        try:
            Checkpoint(store, head_id).acquire(**SYNTHETIC, session_id="sess_competing", slot=slot, created_at=CREATED)
        except Busy:
            pass
        else:
            raise PersistenceError("a concurrent owner was admitted")
        files = dict(checkpoint.files)
        files["logs/decisions.jsonl"] += encode({"proof": phase + "-sandbox"}) + "\n"
        checkpoint.save(files)
        checkpoint.release(completed=True)
    output = {"phase": phase, "head_id": head_id, "revision": checkpoint.value["revision"],
              "kill_preserved": True, "ownership_exclusion": True, "orders_sent": 0}
    if phase == "second":
        checkpoint.acquire(**SYNTHETIC, session_id=session_id, slot="2026-11-17T06:45:00-05:00", created_at=CREATED)
        checkpoint.event({"event": "synthetic_crash_marker", "broker_called": False})
        output["crash_lock_retained"] = True
    return output


def initialize(api: QcaApi) -> dict:
    from tools.cloud_checkpoint import Checkpoint
    store_id = api.create_store("moomoo-checkpoint-acceptance-20261117", purpose="synthetic checkpoint acceptance")
    files = {
        "state/strategy_state.json": encode({"halted": False, "account_id": "synthetic-paper"}),
        "state/risk_state.json": encode({"kill": True, "halt": False}),
        "state/kill_state.json": encode({"engaged": True, "resets": []}),
        "state/target_weights.json": "{}", "logs/fills.jsonl": "",
        "logs/equity.csv": "session,nav\n2026-11-17,100000\n", "logs/decisions.jsonl": "",
    }
    checkpoint = Checkpoint.initialize(MemoryStore(api, store_id), files, account="synthetic-paper",
                                      code_hash="acceptance", config_hash="acceptance",
                                      purpose="validation", operator="synthetic acceptance fixture")
    return {"store_id": store_id, "head_id": checkpoint.head_id}


def create_agent(api: QcaApi) -> dict:
    models = api.request("GET", "/models")
    if not any(m["id"] == "efficient" and m.get("is_enabled") for m in models["data"]):
        raise PersistenceError("efficient model is unavailable; no automatic cost escalation")
    result = api.request("POST", "/agents", {
        "name": "moomoo-persistence-acceptance",
        "model": "efficient",
        "system": "Run only the supplied broker-free Python acceptance command using Bash. "
                  "Never inspect or print environment variables or credentials. No other commands, "
                  "network calls, delegated agents or file edits. Return the command JSON result and stop.",
        "tools": [{"type": "agent_toolset_20260401", "enabled_tools": ["Bash"],
                   "default_config": {"permission_policy": {"type": "always_allow"}}}],
        "skills": [], "mcp_servers": [], "metadata": {"purpose": "synthetic persistence acceptance"},
    })
    return {"id": result["id"], "version": result["version"]}


def start(api: QcaApi, *, agent_id: str, environment_id: str, vault_id: str,
          store_id: str, head_id: str, phase: str) -> dict:
    checkpoint = json.loads(MemoryStore(api, store_id).get(head_id).content)
    if checkpoint.get("purpose") != "validation" or checkpoint.get("orders_enabled"):
        raise PersistenceError("acceptance refuses a production or enabled manifest")
    credential_meta = list(api.pages(f"/vaults/{identifier(vault_id, 'vault_')}/credentials"))
    if not credential_meta or any(c.get("auth", {}).get("secret_name") != "QCA_STATE_API_TOKEN"
                                  for c in credential_meta):
        raise PersistenceError("acceptance Vault must contain only the state API token")
    session = api.request("POST", "/sessions", {
        "agent": {"id": identifier(agent_id, "agent_"), "type": "agent", "version": 1},
        "environment_id": identifier(environment_id, "env_"),
        "vault_ids": [vault_id], "resources": [],
        "title": f"Persistence acceptance: {phase}",
        "budget": {"type": "limit", "max_credit_cost": "10.00"},
        "metadata": {"purpose": "broker-free persistence acceptance", "phase": phase},
    })
    sid = identifier(session["id"], "sess_")
    command = (f"mkdir -p /workspace && curl -sL {TARBALL} | tar xz -C /workspace && cd {REPO_DIR} && "
               f"python3 -m tools.qca_acceptance proof --store-id {store_id} --head-id {head_id} "
               f"--phase {phase} --session-id {sid}")
    api.request("POST", f"/sessions/{sid}/events", {"events": [{
        "type": "user.message", "content": [{"type": "text", "text":
            "Execute this exact broker-free acceptance command once with Bash, return its result, and stop.\n" + command}],
    }]})
    return {"session_id": sid, "phase": phase, "budget_limit": "10.00", "broker_credentials_attached": False}


def inspect(api: QcaApi, session_id: str) -> dict:
    result = api.request("GET", f"/sessions/{identifier(session_id, 'sess_')}")
    return {"session_id": result["id"], "status": result["status"], "usage": result.get("usage"),
            "error": bool(result.get("error"))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("initialize", "create-agent", "start", "inspect", "proof"))
    for option in ("agent-id", "environment-id", "vault-id", "store-id", "head-id", "session-id"):
        parser.add_argument(f"--{option}")
    parser.add_argument("--phase", choices=("first", "second"))
    args = parser.parse_args()
    api = QcaApi()
    if args.action == "proof":
        result = proof(api, store_id=args.store_id, head_id=args.head_id, phase=args.phase, session_id=args.session_id)
    elif args.action == "initialize":
        result = initialize(api)
    elif args.action == "create-agent":
        result = create_agent(api)
    elif args.action == "inspect":
        result = inspect(api, args.session_id)
    else:
        result = start(api, agent_id=args.agent_id, environment_id=args.environment_id,
                       vault_id=args.vault_id, store_id=args.store_id, head_id=args.head_id, phase=args.phase)
    print(encode(result))


if __name__ == "__main__":
    main()
