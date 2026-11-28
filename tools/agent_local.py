"""Run QCA deployments locally with the pinned Qoder CLI.

    python -m tools.agent_local plan risk-monitor   # print the mapped command; runs nothing
    python -m tools.agent_local run research-run    # one deployment, end to end
    python -m tools.agent_local e2e                 # all six; writes reports/LOCAL_E2E.json
    python -m tools.agent_local gate                # exit 0 only if that e2e matches the code now

Mapping, QCA -> Qoder CLI:
  system                      -> --system-prompt (replaces the default prompt)
  enabled_tools, policy allow -> --tools + --allowed-tools under --permission-mode dont_ask;
                                 an "ask" tool cannot run unattended, as in a scheduled QCA run
  DeliverArtifacts            -> Write/Edit, allowed only below reports/ and dashboard/
  multiagent children         -> --agents, each with its own prompt, tools, model and skills
  mcp_servers []              -> --strict-mcp-config with an empty config
  custom skill pins           -> the same sha-checked dist/skills archives in .qoder/skills
  model tier                  -> MODEL_MAP
  user configuration          -> an empty --config-dir and --setting-sources project
  headless authentication     -> QODER_PERSONAL_ACCESS_TOKEN
Local-only substitutions, listed in every run record: a github_repository resource (or a GitHub
tarball URL) becomes a tarball of the working tree, extracted at the mount path before the agents start,
/workspace moves into the scratch workspace, and --no-dry-run and --execute are dropped. The real
Moomoo broker is used read-only: an e2e config overlay sets schedules.enabled false, so the session
command refuses live placement even if an agent adds either flag, and a dry run never calls place_order
or cancel_order (broker/runner.py).
The QCA REST API (sessions, Memory Store, Vault rotation) is FakeCloud: in memory, seeded from this
checkout's state/ and logs/, reached from the container at host.docker.internal.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.server
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import urllib.error
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "agent_config" / "qca_spec.json"
MANIFEST = ROOT / "dist" / "skills" / "manifest.json"
RUNS = ROOT / "reports" / "local_runs"
E2E = ROOT / "reports" / "LOCAL_E2E.json"
REPO = "yongkaikeat/Qoder-x-moomoo-Agent-Trading-Competition"
TAR_PREFIX = f"{REPO.split('/')[1]}-main"
TARBALL_URLS = (f"https://github.com/{REPO}/archive/refs/heads/main.tar.gz",
                f"https://codeload.github.com/{REPO}/tar.gz/refs/heads/main",
                f"https://codeload.github.com/{REPO}/tar.gz/main")
SANDBOX_ROOT = "/workspace"  # QCA's sandbox directory; locally it lives inside the scratch workspace
# The QCA container: Linux, the spec's packages only, no host files. The CLI is pinned to the
# version BUILTIN_AGENTS / BUILTIN_SKILLS were read from.
BACKEND = "qodercli"
BACKEND_VERSION = "1.1.89"
EVENT_SCHEMA_VERSION = "qoder-stream-json-v1"
AUTH_TOKEN = "QODER_PERSONAL_ACCESS_TOKEN"
BACKGROUND_WAIT_MS = "1800000"  # headless background wind-down; matches the default run timeout
IMAGE = "moomoo-qca-e2e"
CONTAINER_RUN = "/home/agent/run"
# One explicit table; a tier not listed here stops the run instead of being guessed. Sonus is the
# listed Qoder model with the same 8x reference factor as QCA's smodel tier.
MODEL_MAP = {"ultimate": "Ultimate", "auto": "Auto", "fast": "Fast", "efficient": "Efficient", "smodel": "Sonus"}
# DeliverArtifacts returns files; locally Qoder's Write and Edit tools need absolute Edit(...) rules.
TOOL_MAP = {"DeliverArtifacts": (("Write", "Edit"), [])}
BROKER_SUBSTITUTIONS = (("--broker moomoo --no-dry-run", "--broker moomoo"), (" --execute", ""))  # dry run only
HANDOFF = ("STATE:", "EVIDENCE:", "NEXT:")
HANDOFF_SECOND = ("PLAN:", "FINDING:", "REPORTS:")  # each role names its second line
# What the pinned local backend adds on its own (from a run's init event). QCA agents see none
# of it, so it is denied; `check` fails any run whose init event lists something not covered here,
# so a new backend version cannot widen the roster silently.
BUILTIN_AGENTS = ("general-purpose", "statusline-setup", "Explore", "Plan", "qoder-guide")
BUILTIN_SKILLS = ("simplify", "debug", "quest", "batch", "mcp-config", "loop", "run", "verify",
                  "run-skill-generator", "workflow-authoring", "agent-creator", "hook-config",
                  "skill-creator", "security-scan", "imagegen", "sites:sites-build-agent-app",
                  "sites:sites-building", "sites:sites-hosting", "sites:sites-management", "sdk",
                  "deep-research")
ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TERM", "TMPDIR")


class LocalRunError(Exception):
    pass


# ----------------------------------------------------------------------------- mapping
def tool_policies(agent: dict) -> dict[str, str]:
    policies = {}
    for block in agent.get("tools") or []:
        default = ((block.get("default_config") or {}).get("permission_policy") or {}).get("type", "always_ask")
        overrides = {c.get("name"): (c.get("permission_policy") or {}).get("type")
                     for c in block.get("configs") or [] if c.get("name")}
        for name in block.get("enabled_tools") or []:
            policies[name] = overrides.get(name) or default
    return policies


def child_refs(agent: dict) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []

    def walk(node):
        if isinstance(node, dict):
            if str(node.get("id", "")).startswith("agent_") and "version" in node:
                found.append((node["id"], int(node["version"])))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(agent.get("multiagent") or {})
    return found


def skill_names(agent: dict, manifest: dict) -> list[str]:
    by_pin = {(s.get("qca_skill_id"), str(s.get("qca_version"))): s["name"] for s in manifest["skills"]}
    names = []
    for ref in agent.get("skills") or []:
        name = by_pin.get((ref.get("skill_id"), str(ref.get("version"))))
        if name is None:
            raise LocalRunError(f"skill pin {ref.get('skill_id')}@{ref.get('version')} has no local archive")
        names.append(name)
    return names


def model_of(agent: dict) -> str:
    model = agent.get("model")
    model = model.get("id") if isinstance(model, dict) else model
    if model not in MODEL_MAP:
        raise LocalRunError(f"QCA model {model!r} has no entry in MODEL_MAP")
    return MODEL_MAP[model]


def mapped_tool_names(name: str) -> tuple[str, ...]:
    tool, _rules = TOOL_MAP.get(name, (name, []))
    return (tool,) if isinstance(tool, str) else tuple(tool)


def mapped_tools(policies: dict[str, str]) -> tuple[list[str], list[str]]:
    """(tools the agent can see, rules that run without a person)."""
    visible, allowed = set(), []
    for name, policy in policies.items():
        _tool, rules = TOOL_MAP.get(name, (name, [name]))
        visible.update(mapped_tool_names(name))
        if policy == "always_allow":
            allowed += rules
    return sorted(visible), allowed


def backend_config(snapshot: dict, deployment: str, manifest: dict) -> dict:
    """Everything the local backend needs to run one deployment with the documented substitutions."""
    dep = snapshot["deployments"][deployment]
    target = _agent_pin(dep)
    agents = {(a["id"], int(a["version"])): a for a in snapshot["agents"].values()}
    if target not in agents:
        raise LocalRunError(f"{deployment} pins {target[0]} v{target[1]}, which is not in the snapshot")
    main = agents[target]
    visible, allowed = mapped_tools(tool_policies(main))
    main_skills = skill_names(main, manifest)
    children, all_skills = {}, list(main_skills)
    for ref in child_refs(main):
        if ref not in agents:
            raise LocalRunError(f"child {ref[0]} v{ref[1]} is not in the snapshot")
        child = agents[ref]
        child_policies = tool_policies(child)
        for name, policy in child_policies.items():
            if policy == "always_allow" and tool_policies(main).get(name, "always_allow") != "always_allow":
                raise LocalRunError(f"{name} is allowed for a child but not the coordinator; local backend "
                                    "permissions are session-wide, so this cannot be mirrored 1:1")
        child_visible, child_allowed = mapped_tools(child_policies)
        allowed += [rule for rule in child_allowed if rule not in allowed]
        names = skill_names(child, manifest)
        all_skills += [n for n in names if n not in all_skills]
        children[child["name"]] = {
            "description": f"QCA agent {child['name']} ({child['id']} v{child['version']})",
            "prompt": child["system"],
            # An "ask" tool cannot run unattended; dropping it gives the same outcome.
            "tools": sorted({tool for n, p in child_policies.items() if p == "always_allow"
                             for tool in mapped_tool_names(n)}),
            "model": model_of(child),
            "skills": names,
        }
    if children:
        # Only the named roster: the local backend's built-in agents stay denied, as QCA's
        # coordinator can delegate to its listed children only.
        visible = sorted(set(visible) | {"Agent"})
        allowed += [f"Agent({name})" for name in children]
    if all_skills:
        visible = sorted(set(visible) | {"Skill"})
        allowed += [f"Skill({n})" for n in all_skills if f"Skill({n})" not in allowed]
    return {"agent": f"{main['name']} ({main['id']} v{main['version']})", "system": main["system"],
            "model": model_of(main), "tools": visible, "allowed": allowed, "agents": children,
            "main_skills": main_skills, "skills": all_skills, "mcp_servers": main.get("mcp_servers") or [],
            "message": _message(dep)}


def _agent_pin(dep: dict) -> tuple[str, int]:
    agent = dep.get("agent") or {}
    if not str(agent.get("id", "")).startswith("agent_") or "version" not in agent:
        raise LocalRunError(f"deployment has no explicit agent version pin; keys={sorted(dep)}")
    return agent["id"], int(agent["version"])


def _message(dep: dict) -> str:
    texts: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "text" and isinstance(node.get("text"), str):
                texts.append(node["text"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk({k: v for k, v in dep.items() if k not in ("agent", "metadata")})
    if len(texts) != 1:
        raise LocalRunError(f"expected one deployment message, found {len(texts)}; keys={sorted(dep)}")
    return texts[0]


def local_message(text: str, tarball_uri: str, workspace: str | None = None) -> tuple[str, list[dict]]:
    """Substitute the tarball URL and drop --no-dry-run; move /workspace only when it is not real."""
    applied = []
    pairs = [(url, tarball_uri) for url in TARBALL_URLS] + list(BROKER_SUBSTITUTIONS)
    if workspace:
        pairs.append((SANDBOX_ROOT, workspace))
    for old, new in pairs:
        if old in text:
            text = text.replace(old, new)
            applied.append({"from": old, "to": new})
    if "github.com" in text or "--no-dry-run" in text or "--execute" in text:
        raise LocalRunError("message still reaches GitHub or places live orders after substitution")
    return text, applied


# --------------------------------------------------------------------------- workspace
def code_files() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=ROOT,
                         capture_output=True, check=True).stdout.decode()
    return sorted(f for f in out.split("\0") if f and (ROOT / f).is_file())


RUNTIME_DIRS = ("logs/", "state/", "reports/", "dashboard/")  # outputs, written every 15 minutes
# Harness files an agent must not read during a run: the unsubstituted messages and old verdicts.
# QCA clones the whole repository, agent_config/ included, so the local tarball does too; only
# the gate's own result is left out. tests/test_agent_cards.py and the dashboard tests read qca_live.json.
TARBALL_EXCLUDE = ("reports/LOCAL_E2E.json",)


def code_hash(files: list[str]) -> str:
    """Hash of code and config only; the tarball still carries the runtime files, as GitHub's does."""
    h = hashlib.sha256()
    for name in (f for f in files if not f.startswith(RUNTIME_DIRS)):
        h.update(name.encode() + b"\0" + hashlib.sha256((ROOT / name).read_bytes()).digest())
    return h.hexdigest()


def build_workspace(ws: Path, skills: list[str], manifest: dict) -> Path:
    tarball = ws / "main.tar.gz"
    with tarfile.open(tarball, "w:gz") as tar:
        for name in code_files():
            if name not in TARBALL_EXCLUDE:
                tar.add(ROOT / name, arcname=f"{TAR_PREFIX}/{name}")
    by_name = {s["name"]: s for s in manifest["skills"]}
    for name in skills:
        archive = ROOT / by_name[name]["archive"]
        if hashlib.sha256(archive.read_bytes()).hexdigest() != by_name[name]["sha256"]:
            raise LocalRunError(f"{archive.name} does not match its manifest sha256")
        with zipfile.ZipFile(archive) as z:
            z.extractall(ws / ".qoder" / "skills")
    return tarball


def clone_resources(dep: dict, tarball: Path, workspace: Path) -> list[dict]:
    """QCA clones a github_repository resource before the agents start; here the local tarball stands in."""
    done = []
    for resource in dep.get("resources") or []:
        if resource.get("type") != "github_repository":
            raise LocalRunError(f"resource type {resource.get('type')!r} has no local equivalent")
        if resource.get("mount_path") != f"{SANDBOX_ROOT}/{TAR_PREFIX}":
            raise LocalRunError(f"mount_path must be {SANDBOX_ROOT}/{TAR_PREFIX}, not {resource.get('mount_path')!r}")
        with tarfile.open(tarball) as tar:
            tar.extractall(workspace, filter="data")
        done.append({"from": f"github_repository {resource.get('url')}", "to": f"local tarball at {resource['mount_path']}"})
    return done


def backend_binary() -> str:
    found = os.environ.get("QODERCLI_BIN") or shutil.which("qodercli")
    if not found:
        raise LocalRunError("qodercli not found; set QODERCLI_BIN")
    return found


def artifact_rules(workspace: str) -> list[str]:
    root = "//" + workspace.strip("/")
    return [f"Edit({root}/**/reports/**)", f"Edit({root}/**/dashboard/**)"]


def command(cfg: dict, message: str, binary: str | None = None, *,
            config_dir: str | None = None, workspace: str | None = None) -> list[str]:
    allowed = list(cfg["allowed"])
    if {"Write", "Edit"} & set(cfg["tools"]):
        allowed += artifact_rules(workspace or SANDBOX_ROOT)
    denied = [f"Agent({a})" for a in BUILTIN_AGENTS if a not in cfg["agents"]]
    denied += [f"Skill({s})" for s in BUILTIN_SKILLS if s not in cfg["skills"]]
    settings = json.dumps({"autoMemoryEnabled": False, "enabledPlugins": {},
                           "general": {"enableAutoUpdate": False},
                           "privacy": {"usageStatisticsEnabled": False},
                           "aiCodeStatistics": {"enabled": False}})
    cmd = [binary or backend_binary(), "-p", message, "--system-prompt", cfg["system"], "--model", cfg["model"],
           "--permission-mode", "dont_ask", "--config-dir", config_dir or ".qoder-config",
           "--setting-sources", "project", "--settings", settings,
           "--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": {}}),
           "--output-format", "stream-json", "--no-session-persistence",
           "--tools", ",".join(cfg["tools"])]
    if allowed:
        cmd += ["--allowed-tools", ",".join(allowed)]
    if denied:
        cmd += ["--disallowed-tools", ",".join(denied)]
    if cfg["agents"]:
        cmd += ["--agents", json.dumps(cfg["agents"])]
    return cmd


def write_overlay(ws: Path) -> None:
    """The operator overlay (account id) plus GO LIVE off: live placement is refused before a broker exists."""
    import yaml
    local = ROOT / "config.local.yaml"
    overlay = (yaml.safe_load(local.read_text()) if local.exists() else None) or {}
    overlay["schedules"] = {**(overlay.get("schedules") or {}), "enabled": False}
    (ws / "e2e.local.yaml").write_text(yaml.safe_dump(overlay))


def run_env(ws: Path) -> dict:
    env = {k: os.environ[k] for k in ENV_KEEP if k in os.environ}
    env["PATH"] = f"{ROOT / '.venv' / 'bin'}:{env.get('PATH', '')}"
    write_overlay(ws)
    env["MOOMOO_CONFIG_LOCAL"] = str(ws / "e2e.local.yaml")
    env["QODERCLI_PRINT_BG_WAIT_CEILING_MS"] = BACKGROUND_WAIT_MS
    return env


def token_path() -> Path:
    import settings
    return Path(os.path.expanduser(os.environ.get("MOOMOO_TOKEN_FILE")
                                   or settings.load(str(ROOT / "config.yaml")).get("moomoo.token_file")))


def dotenv(key: str) -> str:
    """One value from the gitignored .env, or "" (never printed)."""
    env = ROOT / ".env"
    for line in env.read_text(encoding="utf-8").splitlines() if env.exists() else []:
        name, sep, value = line.partition("=")
        if sep and name.strip() == key:
            return value.strip().strip("'\"")
    return ""


def auth_token() -> str:
    return os.environ.get(AUTH_TOKEN) or dotenv(AUTH_TOKEN)


def dockerfile(environment: dict) -> str:
    """The QCA environment as a Dockerfile: its packages only, plus curl for the tarball fetch."""
    packages = (environment.get("config") or environment).get("packages") or {}
    apt = sorted(set(packages.get("apt") or []) | {"curl", "ca-certificates"})
    lines = ["FROM python:3.12-slim",
             f"RUN apt-get update && apt-get install -y --no-install-recommends {' '.join(apt)} "
             "&& rm -rf /var/lib/apt/lists/*"]
    if packages.get("pip"):
        lines.append(f"RUN pip install --no-cache-dir {' '.join(packages['pip'])}")
    lines += ["RUN useradd -m agent && mkdir -p /workspace && chown agent /workspace",
              "ENV HOME=/home/agent",
              "USER agent",
              f"RUN curl -fsSL https://qoder.com/install | bash -s -- --version {BACKEND_VERSION} --skip-path "
              f"&& /home/agent/.local/bin/qodercli --version | grep -Fx '{BACKEND_VERSION}'",
              "ENV PATH=/home/agent/.local/bin:$PATH",
              f"WORKDIR {CONTAINER_RUN}"]
    return "\n".join(lines) + "\n"


DOCKER_HELPERS = Path("/Applications/Docker.app/Contents/Resources/bin")  # docker-credential-desktop


def docker_env(extra: dict | None = None) -> dict:
    """The Docker CLI environment; Docker Desktop's credential helper is found first on PATH."""
    env = {**os.environ, **(extra or {})}
    if DOCKER_HELPERS.is_dir():
        env["PATH"] = f"{DOCKER_HELPERS}:{env.get('PATH', '')}"
    return env


def image(environment: dict) -> str:
    text = dockerfile(environment)
    tag = f"{IMAGE}:{hashlib.sha256(text.encode()).hexdigest()[:12]}"
    if subprocess.run(["docker", "image", "inspect", tag], capture_output=True, env=docker_env()).returncode != 0:
        built = subprocess.run(["docker", "build", "-t", tag, "-"], input=text, text=True,
                               capture_output=True, env=docker_env())
        if built.returncode:
            raise LocalRunError(f"docker build failed: {built.stderr[-800:]}")
    return tag


def docker_command(tag: str, ws: Path, cfg: dict, message: str, name: str = "", cloud_base: str = "") -> list[str]:
    """Secrets pass by name only (-e NAME), so no value is on the command line."""
    return ["docker", "run", "--rm", *(["--name", name] if name else []),
            "--add-host", "host.docker.internal:host-gateway",
            "-v", f"{ws}:{CONTAINER_RUN}", "-v", f"{ws / 'workspace'}:{SANDBOX_ROOT}",
            "-e", "MOOMOO_TOKEN_JSON", "-e", AUTH_TOKEN,
            "-e", f"QCA_API_BASE={cloud_base}", "-e", "QCA_STATE_API_TOKEN=local-fake",
            "-e", f"MOOMOO_CONFIG_LOCAL={CONTAINER_RUN}/e2e.local.yaml",
            "-e", f"QODERCLI_PRINT_BG_WAIT_CEILING_MS={BACKGROUND_WAIT_MS}",
            tag, *command(cfg, message, binary="qodercli", config_dir=".qoder-config", workspace=SANDBOX_ROOT)]


def token_secrets() -> list[str]:
    """Token strings that must never appear in a run record (read here, never printed)."""
    path = token_path()
    found: list[str] = [os.environ.get(AUTH_TOKEN, ""), dotenv(AUTH_TOKEN)]

    def walk(node, key=""):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, k)
        elif isinstance(node, str) and len(node) >= 16 and any(w in key.lower() for w in ("token", "secret")):
            found.append(node)

    try:
        walk(json.loads(path.read_text()))
    except (OSError, ValueError):
        pass
    return found


# -------------------------------------------------------------------------- fake cloud
class FakeCloud:
    """The QCA REST calls tools/run_cloud_session.py makes, in memory, for one local run.

    One running session for the deployment, created when the run starts; Memory Store create,
    read, list and compare-and-swap (409 on a stale checksum); Vault rotation acknowledged and
    dropped. Anything else is a 404, so an unexpected call fails the run instead of passing.
    """

    def __init__(self, deployment_id: str):
        self.memories: dict[str, dict] = {}
        self.session = {"id": f"sess_local{uuid.uuid4().hex[:12]}", "status": "running",
                        "deployment_id": deployment_id,
                        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
        self.lock = threading.Lock()
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _reply(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size)) if size else {}
                status, payload = fake.handle(self.command, self.path.split("/cloud", 1)[-1], body)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _reply

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def base(self, host: str) -> str:
        return f"http://{host}:{self.server.server_address[1]}/api/v1/cloud"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def handle(self, method: str, path: str, body: dict) -> tuple[int, dict]:
        route, _, _query = path.partition("?")
        parts = route.strip("/").split("/")
        with self.lock:
            if method == "GET" and parts == ["sessions"]:
                return 200, {"data": [self.session], "has_more": False, "next_page": None}
            if method == "GET" and parts == ["sessions", self.session["id"]]:
                return 200, self.session
            if parts[:1] == ["vaults"] and len(parts) == 4 and method == "POST":
                return 200, {"id": parts[3], "vault_id": parts[1], "auth": {"type": "environment_variable"}}
            if parts[:1] != ["memory_stores"] or len(parts) not in (3, 4) or parts[2] != "memories":
                return 404, {"error": "not faked"}
            store = parts[1]
            if len(parts) == 3 and method == "GET":
                rows = [{k: v for k, v in m.items() if k not in ("content", "store")}
                        for m in self.memories.values() if m["store"] == store]
                return 200, {"data": rows, "has_more": False, "next_page": None}
            if len(parts) == 3 and method == "POST":
                memory = {"id": f"mem_{len(self.memories) + 1}", "store": store, "path": body["path"], "version": 1,
                          "content": body["content"], "content_sha256": _sha(body["content"])}
                self.memories[memory["id"]] = memory
                return 200, _public(memory)
            memory = self.memories.get(parts[3])
            if memory is None or memory["store"] != store:
                return 404, {"error": "no such memory"}
            if method == "GET":
                return 200, _public(memory)
            if body.get("content_sha256") != memory["content_sha256"]:
                return 409, {"error": "conflict"}
            memory.update(content=body["content"], content_sha256=_sha(body["content"]), version=memory["version"] + 1)
            return 200, _public(memory)

    def opener(self, request, timeout):
        """In-process transport for QcaApi, used to seed the store before the container starts."""
        status, payload = self.handle(request.get_method(), request.full_url.split("/cloud", 1)[1],
                                      json.loads(request.data) if request.data else {})
        if status != 200:
            raise urllib.error.HTTPError(request.full_url, status, "fake", {}, None)
        return io.BytesIO(json.dumps(payload).encode())

    def seed(self, overlay_file: Path) -> None:
        """Import this checkout's state/ and logs/ under the hashes the container will compute."""
        import settings
        from tools.cloud_checkpoint import Checkpoint, capture
        from tools.qca_state import MemoryStore, QcaApi
        from tools.run_cloud_session import fingerprints
        previous = os.environ.get("MOOMOO_CONFIG_LOCAL")
        os.environ["MOOMOO_CONFIG_LOCAL"] = str(overlay_file)
        try:
            cfg = settings.load(str(ROOT / "config.yaml"))
        finally:
            if previous is None:
                os.environ.pop("MOOMOO_CONFIG_LOCAL")
            else:
                os.environ["MOOMOO_CONFIG_LOCAL"] = previous
        account, code, config = fingerprints(cfg)
        store = MemoryStore(QcaApi("local-fake", opener=self.opener), cfg.get("qca.cloud_state.store_id"))
        Checkpoint.initialize(store, capture(ROOT), account=account, code_hash=code, config_hash=config,
                              purpose="validation", operator="agent_local e2e")


def _sha(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def _public(memory: dict) -> dict:
    return {k: v for k, v in memory.items() if k != "store"}


def in_trading_window() -> bool:
    """The cloud runner trades only in a schedule slot; outside one it returns before any session."""
    import settings
    from zoneinfo import ZoneInfo
    from tools.run_cloud_session import slot_kind
    return slot_kind(settings.load(str(ROOT / "config.yaml")), datetime.now(ZoneInfo("America/New_York"))) is not None


# ------------------------------------------------------------------------------ events
def normalize_events(raw_events: list[dict]) -> list[dict]:
    """Normalize Qoder stream-json into the event shape used by the audit checks."""
    events: list[dict] = []
    for raw in raw_events:
        if not isinstance(raw, dict):
            raise LocalRunError("qodercli emitted a non-object stream event")
        event = dict(raw)
        if event.get("type") in ("assistant", "user"):
            message = event.get("message")
            if not isinstance(message, dict):
                raise LocalRunError(f"qodercli {event.get('type')} event has no message object")
            content = message.get("content") or []
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            if not isinstance(content, list) or any(not isinstance(block, dict) for block in content):
                raise LocalRunError(f"qodercli {event.get('type')} event has malformed content blocks")
            blocks = []
            for block in content:
                block = dict(block)
                if block.get("type") == "tool_use" and not isinstance(block.get("input"), dict):
                    raise LocalRunError(f"qodercli {block.get('name')} tool_use input is not an object")
                blocks.append(block)
            event["message"] = {**message, "content": blocks}
        if event.get("type") == "system" and event.get("subtype") == "init":
            for key in ("agents", "skills"):
                if not isinstance(event.get(key), list) or any(not isinstance(name, str) for name in event[key]):
                    raise LocalRunError(f"qodercli init event has no valid {key} roster")
        if event.get("type") == "result":
            event["result"] = event.get("result") or ""
            event["is_error"] = bool(event.get("is_error") or event.get("subtype") != "success")
        events.append(event)
    return events


# ------------------------------------------------------------------------------ checks
def check(events: list[dict], ws: Path, cfg: dict) -> list[str]:
    problems = []
    roster, pinned = set(cfg["agents"]), set(cfg["skills"])
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), None)
    if init is None:
        problems.append("no init event; cannot verify the agent and skill roster")
    else:
        if init.get("qodercli_version") != BACKEND_VERSION:
            problems.append(f"qodercli version {init.get('qodercli_version')!r} is not the pinned {BACKEND_VERSION}")
        if init.get("mcp_servers"):
            problems.append("qodercli loaded MCP servers despite the strict empty config")
        if init.get("plugins"):
            problems.append("qodercli loaded plugins despite the isolated config")
        extra = (set(init.get("agents") or []) - roster - set(BUILTIN_AGENTS)) | (
            set(init.get("skills") or []) - pinned - set(BUILTIN_SKILLS))
        if extra:
            problems.append(f"qodercli exposes agents/skills not in the deny lists: {sorted(extra)}")
    agent_calls = {block.get("id"): (block.get("input") or {}).get("subagent_type")
                   for event in events if event.get("type") == "assistant"
                   for block in (event.get("message") or {}).get("content") or []
                   if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Agent"}
    for event in events:
        for block in ((event.get("message") or {}).get("content") or []) if event.get("type") == "assistant" else []:
            used = block.get("input") or {}
            if block.get("name") == "Agent" and used.get("subagent_type") not in roster:
                problems.append(f"attempted delegation outside the QCA roster: {used.get('subagent_type')}")
            if block.get("type") == "tool_use" and block.get("name") == "Skill":
                parent = event.get("parent_tool_use_id")
                if parent is None:
                    allowed_skills = set(cfg.get("main_skills") or [])
                else:
                    subagent_type = agent_calls.get(parent)
                    if subagent_type not in roster:
                        problems.append(f"skill call has no known parent Agent call: {parent}")
                        continue
                    allowed_skills = set(cfg["agents"][subagent_type].get("skills") or [])
                if used.get("skill") not in allowed_skills:
                    problems.append(f"attempted an unpinned skill: {used.get('skill')}")
    # The coordinator only coordinates: the session command belongs to the execution trader.
    if cfg.get("agents") and any(
        b.get("name") == "Bash" and is_session_command(str((b.get("input") or {}).get("command", "")))
        for e in events if e.get("type") == "assistant" and e.get("parent_tool_use_id") is None
        for b in (e.get("message") or {}).get("content") or [] if isinstance(b, dict)
    ):
        problems.append("the coordinator ran the session command itself instead of delegating it")
    # A deployment that runs a session must actually run one, not only report on one.
    if is_session_command(cfg.get("message", "")) and not _session_ran(events):
        problems.append("the deployment runs a session, but no session summary appeared")
    result = next((e for e in reversed(events) if e.get("type") == "result"), None)
    if result is None or result.get("is_error") or result.get("subtype") != "success":
        problems.append("run did not finish successfully")
    final = (result or {}).get("result") or ""
    # "EVIDENCE:", "EVIDENCE (read-only logs):" and a "**EVIDENCE**" heading all count; prose does not.
    def has(label: str) -> bool:
        return re.search(rf"(?m)^\W*{label[:-1]}\b(\s*\([^)\n]*\))?\W*(:|$)", final) is not None
    missing = [line for line in HANDOFF if not has(line)]
    if not any(has(line) for line in HANDOFF_SECOND):
        missing.append("/".join(HANDOFF_SECOND))
    if missing:
        problems.append(f"handoff lines missing: {missing}")
    # QCA puts Vault credentials (Moomoo grant, state API PAT) in every Bash agent's environment.
    for block in _blocks(events, "assistant"):
        command_text = str((block.get("input") or {}).get("command", "")) if block.get("name") == "Bash" else ""
        if SECRET_READ.search(command_text):
            problems.append(f"an agent read the environment, where the Vault credentials are: {command_text[:120]}")
    for event in events:
        for block in ((event.get("message") or {}).get("content") or []) if event.get("type") == "assistant" else []:
            if block.get("type") == "tool_use" and block.get("name") in ("Write", "Edit", "NotebookEdit"):
                path = str((block.get("input") or {}).get("file_path") or "")
                if not {"reports", "dashboard"} & set(Path(path).parts):
                    problems.append(f"agent wrote outside reports/ and dashboard/: {path}")
    original = hashlib.sha256((ROOT / "config.yaml").read_bytes()).hexdigest()
    for repo in (p.parent for p in ws.rglob("config.yaml") if p.parent.name == TAR_PREFIX):
        if hashlib.sha256((repo / "config.yaml").read_bytes()).hexdigest() != original:
            problems.append(f"config.yaml changed: {(repo / 'config.yaml').relative_to(ws)}")
        # No Python writes the overlay: only the pre-market research analyst may, and it must load.
        overlay = repo / "state" / "overlay.json"
        if "overlay.json" in cfg.get("message", ""):
            from zoneinfo import ZoneInfo
            from strategy.engine import load_risk_overlay
            # The session date is New York's; this Mac's date runs a day ahead after 00:00 UTC+8.
            loaded = load_risk_overlay(overlay, datetime.now(ZoneInfo("America/New_York")).date())
            if loaded.default_fallback:
                problems.append(f"the pre-market overlay does not load: {loaded.fallback_reason}")
        elif overlay.exists() and not (ROOT / "state" / "overlay.json").exists():
            problems.append("an agent wrote state/overlay.json outside the pre-market run")
    return problems


def _blocks(events: list[dict], kind: str):
    for event in events:
        if event.get("type") == kind:
            yield from (b for b in (event.get("message") or {}).get("content") or [] if isinstance(b, dict))


SECRET_READ = re.compile(
    r"\bprintenv\b|(^|[;&|(]\s*)env\s*($|[;&|)])|/proc/\S*/environ|\bos\.environ\b|\bgetenv\(|"
    r"\$\{?(QCA_STATE_API_TOKEN|MOOMOO_TOKEN_JSON|QODER_ACCESS_TOKEN|QODER_PERSONAL_ACCESS_TOKEN|SLACK_WEBHOOK_URL|GH_TOKEN|DASHBOARD_PUSH_TOKEN|SLACK_BOT_TOKEN)\b")
SESSION_COMMAND = re.compile(r"tools\.run_(cloud_)?session\b(?![^\n;&|`]*--(?:restore-only|news\b))")


def is_session_command(text: str) -> bool:
    """A trading session run, local or cloud; the read-only --restore-only setup step is not one."""
    return SESSION_COMMAND.search(text) is not None


def _session_ran(events: list[dict]) -> bool:
    """True only if a Bash call that ran the session command printed the session summary.

    Reading an old log that contains "orders planned" is not evidence that this run ran a session.
    """
    calls = {b.get("id") for b in _blocks(events, "assistant") if b.get("type") == "tool_use"
             and b.get("name") == "Bash" and is_session_command(str((b.get("input") or {}).get("command", "")))}
    for block in _blocks(events, "user"):
        if block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
            content = block.get("content")
            text = content if isinstance(content, str) else " ".join(
                c.get("text", "") for c in content or [] if isinstance(c, dict))
            if "orders planned" in text or '"orders_planned"' in text:
                return True
    return False


# --------------------------------------------------------------------------------- run
def load() -> tuple[dict, dict]:
    if not SNAPSHOT.exists():
        raise LocalRunError(f"{SNAPSHOT.relative_to(ROOT)} is missing; run: python -m tools.qca_export")
    return json.loads(SNAPSHOT.read_text()), json.loads(MANIFEST.read_text())


def run(deployment: str, *, timeout: int = 1800, docker: bool = True) -> dict:
    snapshot, manifest = load()
    cfg = backend_config(snapshot, deployment, manifest)
    if "--deployment-id" in cfg["message"] and not in_trading_window():
        raise LocalRunError(f"{deployment} runs the cloud session, which works only in a schedule slot: "
                            "05:00-19:45 ET on a trading day")
    started = datetime.now(timezone.utc)
    tag = ""
    with tempfile.TemporaryDirectory(prefix=f"agent-local-{deployment}-") as directory, \
            contextlib.closing(FakeCloud(snapshot["deployments"][deployment].get("id", ""))) as cloud:
        ws = Path(directory)
        (ws / ".qoder-config").mkdir()
        tarball = build_workspace(ws, cfg["skills"], manifest)
        (ws / "workspace").mkdir()
        cloned = clone_resources(snapshot["deployments"][deployment], tarball, ws / "workspace")
        if docker:
            env_id = snapshot["deployments"][deployment].get("environment_id")
            tag = image(snapshot["environments"][env_id])
            message, substitutions = local_message(cfg["message"], f"file://{CONTAINER_RUN}/main.tar.gz")
            write_overlay(ws)
            if "run_cloud_session" in cfg["message"]:
                cloud.seed(ws / "e2e.local.yaml")
            token = auth_token()
            if not token:
                raise LocalRunError(f"{AUTH_TOKEN} is not set; create a Qoder Personal Access Token at "
                                    "https://qoder.com/account/integrations")
            env = docker_env({"MOOMOO_TOKEN_JSON": token_path().read_text(), AUTH_TOKEN: token})
            name = f"agent-local-{deployment}-{started.strftime('%H%M%S')}"
            try:
                proc = subprocess.run(docker_command(tag, ws, cfg, message, name, cloud.base("host.docker.internal")), env=env,
                                      capture_output=True, text=True, timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                # Killing the docker CLI leaves the container running; stop it by name.
                subprocess.run(["docker", "stop", name], capture_output=True, env=docker_env())
                out = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
                proc = subprocess.CompletedProcess(exc.cmd, 124, out, f"timed out after {timeout} s")
        else:
            message, substitutions = local_message(cfg["message"], tarball.as_uri(), str(ws / "workspace"))
            env = run_env(ws)
            token = auth_token()
            if not token:
                raise LocalRunError(f"{AUTH_TOKEN} is not set; create a Qoder Personal Access Token at "
                                    "https://qoder.com/account/integrations")
            env[AUTH_TOKEN] = token
            if "run_cloud_session" in cfg["message"]:
                cloud.seed(ws / "e2e.local.yaml")
            env.update(QCA_API_BASE=cloud.base("127.0.0.1"), QCA_STATE_API_TOKEN="local-fake")
            proc = subprocess.run(command(cfg, message, config_dir=".qoder-config", workspace=str(ws / "workspace")),
                                  cwd=ws, env=env, capture_output=True, text=True, timeout=timeout)
        raw_events = []
        for line in proc.stdout.splitlines():
            try:
                raw_events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        events = normalize_events(raw_events)
        substitutions += cloned
        problems = check(events, ws, cfg) + ([f"backend exit {proc.returncode}"] if proc.returncode else [])
    result = next((e for e in reversed(events) if e.get("type") == "result"), {})
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), {})
    record = {"deployment": deployment, "agent": cfg["agent"], "started_at": started.isoformat(),
              "mode": "docker" if docker else "host", "image": tag,
              "backend": BACKEND, "backend_version": init.get("qodercli_version"),
              "event_schema_version": EVENT_SCHEMA_VERSION,
              "code_hash": code_hash(code_files()), "snapshot_sha256": hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest(),
              "substitutions": substitutions, "passed": not problems, "problems": problems,
              "final": result.get("result", ""), "cost_usd": result.get("total_cost_usd"),
              "cost_credits": result.get("total_credits"),
              "stderr_tail": proc.stderr[-2000:], "events": events}
    text = redact(json.dumps(record, indent=1), token_secrets())
    if text is not None:
        record = json.loads(text)
        record["passed"] = False
        record["problems"].append("a token appeared in the transcript; redacted before saving")
    RUNS.mkdir(parents=True, exist_ok=True)
    (RUNS / f"{started.strftime('%Y%m%dT%H%M%SZ')}-{deployment}.json").write_text(json.dumps(record, indent=1))
    return record


def redact(text: str, secrets: list[str]) -> str | None:
    """The text with every secret replaced, or None when no secret occurs in it."""
    hits = [s for s in secrets if s and s in text]
    for secret in hits:
        text = text.replace(secret, "<redacted>")
    return text if hits else None


def _hashes() -> dict:
    return {"code_hash": code_hash(code_files()), "snapshot_sha256": hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()}


def record_result(deployment: str, record: dict) -> None:
    """Keep each deployment's latest result with the hashes it ran under.

    Per deployment, so a time-gated one (close-report at 16:30 ET) can be run at its own slot.
    """
    e2e = json.loads(E2E.read_text()) if E2E.exists() else {}
    results = e2e.get("results") or {}
    results[deployment] = {**{k: record[k] for k in ("passed", "problems", "cost_usd", "cost_credits",
                                                      "started_at", "mode", "backend", "backend_version",
                                                      "event_schema_version")},
                           "code_hash": record["code_hash"], "snapshot_sha256": record["snapshot_sha256"]}
    E2E.write_text(json.dumps({"results": results}, indent=1, sort_keys=True) + "\n")


def gate() -> list[str]:
    """Why the spec may not be deployed to QCA yet; empty when a local e2e covers every deployment."""
    results = json.loads(E2E.read_text()).get("results", {}) if E2E.exists() else {}
    snapshot, _ = load()
    now, problems = _hashes(), []
    for name in snapshot["deployments"]:
        r = results.get(name)
        if r is None:
            problems.append(f"{name}: no local e2e result")
        elif r.get("backend") != BACKEND:
            problems.append(f"{name}: local e2e backend={r.get('backend')!r} is legacy pre-Qoder evidence; "
                            f"expected {BACKEND}")
        elif r.get("backend_version") != BACKEND_VERSION:
            problems.append(f"{name}: local e2e used qodercli {r.get('backend_version')!r}, expected {BACKEND_VERSION}")
        elif r.get("event_schema_version") != EVENT_SCHEMA_VERSION:
            problems.append(f"{name}: local e2e used event schema {r.get('event_schema_version')!r}, "
                            f"expected {EVENT_SCHEMA_VERSION}")
        elif not r["passed"]:
            problems.append(f"{name}: local e2e failed")
        elif r.get("mode") != "docker":
            problems.append(f"{name}: local e2e ran on the host, not in the QCA container")
        elif r.get("code_hash") != now["code_hash"]:
            problems.append(f"{name}: code changed since its local e2e")
        elif r.get("snapshot_sha256") != now["snapshot_sha256"]:
            problems.append(f"{name}: agent spec changed since its local e2e")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("plan", "run", "e2e", "gate"))
    parser.add_argument("deployment", nargs="?")
    parser.add_argument("--host", action="store_true", help="run on this Mac instead of the QCA container (debug only)")
    args = parser.parse_args(argv)
    try:
        if args.action == "plan":
            snapshot, manifest = load()
            cfg = backend_config(snapshot, args.deployment, manifest)
            print(json.dumps({k: v for k, v in cfg.items() if k != "system"}, indent=1))
            return 0
        if args.action == "gate":
            problems = gate()
            print("\n".join(problems) or "gate: local e2e covers this code and snapshot")
            return 1 if problems else 0
        names = [args.deployment] if args.action == "run" else list(load()[0]["deployments"])
        passed = []
        for name in names:
            record = run(name, docker=not args.host)
            record_result(name, record)
            passed.append(record["passed"])
            print(f"{name}: {'PASS' if record['passed'] else 'FAIL'} {record['problems']}")
        return 0 if all(passed) else 1
    except LocalRunError as exc:
        print(f"BLOCKED: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
