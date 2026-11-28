# Running this agent on Qoder Cloud Agents (QCA)

The competition scores **Qoder & Cloud Agent usage at 30%** (§12.2), and a scheduled cloud agent
is the only way the book keeps running with the operator's laptop shut. This file is the
deployment spec: what to create, in what order, and what still blocks it today.

> **This file is a deployment record.** The cutover below and the sections after it describe the
> system as it was on the dates they name. The latest record is `AGENTS.md` §5 (change log) and §6
> (cloud roster), with the last checked-in export in `agent_config/qca_live.json`. Since 26 Nov there
> is no final flatten: the competition result is the value at the 27 Nov 13:00 ET close, the
> final-flatten deployment is paused, and the runs go on as a demo until the 10 Dec close.

## Current status (2026-11-19T01:58Z): cut over, cloud live

The operator completed the cutover below. Head `mem_00vx7mtgrqjghux27dqb` is at revision 3,
with orders enabled and kill and halt off. All six managed deployments are active; the legacy
deployment stays paused. The first scheduled run is risk-monitor at 05:00 ET on 19 Nov. The
local scheduler is stopped for good. `AGENTS.md` §5 has the details.

## Status before the cutover (2026-11-17T12:01:03Z)

| Item | Verified state |
| --- | --- |
| Workspace | `ws_00vqjj573rnr4sfswirl`, personal |
| Cloud schedules | All six managed deployments paused for persistence migration; legacy remains paused. Definitions and pinned versions retained. |
| Local execution | Existing 15-minute scheduler remains running; no cutover performed. |
| Broker Vault | `vault_00vr8gyj9yww14sdsqqf` contains `MOOMOO_ACC_ID` and `MOOMOO_TOKEN_JSON`. Metadata presence is not proof of credential validity. |
| State API Vault | `vault_00vrkur2ai5tt7ile2ak`, credential `vcred_00vrkvsxw23281vfsg17`; operator explicitly authorized secure PAT transfer under `QCA_STATE_API_TOKEN`. |
| Persistence API | Create/read/checksum/conditional update tested on synthetic data; stale checksum returned HTTP 409 and did not overwrite the winner. |
| Production state | `memstore_00vrkiw22d0xtdqiymdk` exists but is empty; no local history imported, no orders enabled. |
| Research/report state | `memstore_00vrkiw6ao1kxlj7n83i` exists separately and is empty. |
| New code | Local, uncommitted; `tools/qca_state.py`, `tools/cloud_checkpoint.py`, `tools/run_cloud_session.py`, durable broker hooks and regression tests. Not published or bound to an execution deployment. |
| Verification | 427 offline tests passed. Cross-sandbox acceptance blocked: creating the first QCA Session returned HTTP 402; follow-up listing found no Session. |
| Remaining gates | QCA session/credit access, two-sandbox acceptance, broker terminal-status interpretation and full reconciliation, secure grant refresh across fresh sessions, publication approval, and explicit cutover/activation approval. |

The original coordinator remains `agent_00vr9xx4agsu8uqslycl` v1 with four pinned v2 children. A broker-free acceptance agent `agent_00vrl5jud2ozkcwu0bej` v1 uses `efficient` and Bash only. The current model catalog marks the old `auto`/`ultimate`/`fast` tiers disabled; replacement role versions must be verified before any schedule is resumed.

### 2026-11-18: acceptance passed

After the credit top-up, both acceptance phases passed in QCA with the new state PAT. Phase 1,
`sess_00vu0ukyzyvpd8ubb2hk`, and phase 2, `sess_00vu0w8vla6f5k8lxhqa`, cost 0.15 credits in total.
A new sandbox restored the first sandbox's journal, the kill latch survived, a concurrent owner
was refused, and a crash marker kept the lock. The validation store now stays locked by that
marker, as designed. The spec was deployed at 2026-11-18T11:31:50Z (`AGENTS.md` §5, §6) with every
deployment still paused. The remaining gates are the session-lookup check during cutover and the
cutover itself.

### 2026-11-18: the spec uses the persistent runner (not deployed)

`agent_config/qca_spec.json` now runs every deployment through `tools/run_cloud_session.py`.
The ids for the store, the Vault and the credential are in `config.yaml` `qca.cloud_state`. The runner
finds the head by its path, `control/head.json`, and finds its own session from `--deployment-id`
(`GET /sessions?deployment_id=…`, one `running` session from the last 15 minutes).

- **Setup step:** each message runs `--restore-only .`, which copies the committed `state/` and
  `logs/` into the sandbox. It makes no broker call and takes no lock.
- **Trading step:** `--mirror . --execute` copies the result back into the sandbox after the run,
  so the reporter and research analyst read current logs.
- **Code:** the repository is private. Each deployment has a `github_repository` resource that QCA
  clones to `/workspace/Qoder-x-moomoo-Agent-Trading-Competition-main` before the agents start. The
  read-only token comes from `.env` (`GITHUB_REPO_TOKEN`) at deploy time and is never in the spec.
- **Slack:** after each trading run the runner posts one message, in the local scheduler's format,
  through `SLACK_WEBHOOK_URL` from Vault `vault_00vv4jt9ny9kxqbr7s3p`. A Slack failure never stops a run.
- **Live dashboard:** before that message, the runner rebuilds the dashboard from the run's logs and
  uploads it to the public page in `config.yaml` `dashboard`, with `DASHBOARD_PUSH_TOKEN` from the
  same Vault. The message then ends with the link. The upload is refused if the page holds a secret;
  a failed upload drops the link and never stops a run.
- **Pre-market:** the execution-trader writes Moomoo's economic calendar and English news with the read-only
  `python3 -m tools.run_cloud_session --news reports/moomoo_news.md`, which never refreshes the token (only the
  trading run may, because only it writes the grant back to the Vault). The research analyst reads that file
  and `python3 -m tools.news` (public feeds) and writes `state/overlay.json`.
  `--overlay state/overlay.json` keeps it as a recommendation (`state/overlay_pending.json`) and the
  Slack bot (`SLACK_BOT_TOKEN`, Slack Vault) posts it. The rebalance run applies it only if a person
  approved it in that thread before 09:55 ET (`tools/approval.py`, `docs/RUNBOOK.md` §1).

Defect found and fixed: the broker echoes each remark as `qoder:` plus the order key
(`broker/moomoo_mcp.py` `REMARK_PREFIX`), but `verify_history` compared the raw remark with the
journal key. Every real fill failed reconciliation. A read-only probe on 2026-11-18 now gives
evidence for the statuses:

- **Status `4`:** 7 orders with `cum_qty == qty`, which match the 7 journal fills.
- **Status `5`:** 2 IEF orders with `cum_qty == 0`, which match the two `order_cancel` decisions at
  17:22:28 and 17:27:47 UTC+8.

No other status has occurred, so any other status blocks a live run.

Defect found at the cutover, 2026-11-19, and fixed before any run: the import made 166 memories,
and every restore stopped with "missing or repeated QCA pagination cursor". The memories list
returns `first_id`/`last_id` and no `next_page`, so `QcaApi.pages` now sends `last_id` back as
`after_id` when `next_page` is absent. The acceptance store had fewer than 100 memories, so no
earlier run needed a second page. A restore of the production store then gave all 19 files; the
two `equity.csv` files differ from the laptop copies only in line endings (CRLF on the laptop).

Second defect, found before the first scheduled run: the environment. `tools/qca_deploy.py` applies
agents and deployments, never environments, so the live `env_00vqjqriccmbmhdypsdp` lacked
`exchange-calendars` (every run would stop at `pytest`) and had `limited` networking with no allowed
hosts (no Moomoo, Slack, GitHub or news). It was fixed through the API on 2026-11-19 (`AGENTS.md`
§5). The local gate builds its container from the spec, with full network, so it cannot see such a
gap: after any change to the spec's environment, compare it with `agent_config/qca_live.json`.

Third defect, the first decision run, 2026-11-19 10:00 ET (`sess_00vz71u3q31fk5o65l33`): the run took the
store lock, then judged its own Vault grant outdated and stopped before any broker call. It kept the lock,
so the later runs skipped until the operator ran `cloud_admin release`. Cause: a token refresh is recorded
rounded to the microsecond, and `validate_grant_generation` compared the grant's raw time with it, which
judges about 38% of fresh grants outdated. Fixed in `084c8b0`: the same rounding on both sides, and the
grant is checked before the lock is taken. `cloud_admin release` clears an owner only when no order is
pending and the owning session has stopped. No order was sent. The 18 runs that followed all completed,
and the token refreshed 5 times overnight.

Fourth defect, display only, found 2026-11-20: Moomoo's `last_price` is the last regular-hours trade.
Before 09:30 and after 16:00 ET the S&P line on the dashboard and the fund values in Slack stood still,
while the account's value moved with pre- and after-hours trading. On 19 Nov 05:00-09:01 SPY showed
730.20 (the 18 Nov close) against a real 737.9-739.7. Outside those hours the runner now reads the newest
15-minute bar with pre- and after-hours trading (`Session._display_prices`); no order or check uses it.

Fifth defect, 20 Nov 10:00 ET (`sess_00w2ri9h3p5oglpyaior`): the decision run closed an unanswered
recommendation and wrote `state/overlay_closed.json` as a JSON list. The snapshot accepts only JSON
objects in `state/*.json`, so the run's checkpoint failed while it held the lock, and the later runs
skipped until the operator ran `cloud_admin release` and pinned the fix (`b0d9c3c`). No order was
sent. The four-day approval scenario now checks every state file against that rule after each run.

Cutover, after the cloud acceptance passes. Only the operator does these steps, in a terminal:

1. Create a dedicated PAT at `qoder.com/cloud/pat-keys` with scope `qca.access` only and an expiry
   of 2026-11-30 (2026-11-28 in UTC+8 is 11:00 ET on 27 Nov, before the final flatten). Write it into credential `vcred_00vrkvsxw23281vfsg17` (`QCA_STATE_API_TOKEN`).
   Do not use this PAT anywhere else (`AGENTS.md` §6).
2. Stop the local scheduler and the waiter.
3. Run `python -m tools.cloud_admin import --operator NAME`. This copies the local `state/` and
   `logs/` into the empty store with orders disabled. Run it from a clean checkout of `main`.
4. Write the current Moomoo token JSON into credential `vcred_00vr8hyypp0jkbny0liy`. After this
   step, only the cloud refreshes the token.
5. Run `python -m tools.cloud_admin enable --operator NAME --terminal 4,5 --cancelled 5 --evidence docs/QCA_DEPLOYMENT.md`.
6. Unpause the deployments. Do not start the local scheduler again: the store is now authoritative.
7. After the final flatten on 27 Nov, revoke the dedicated PAT and the GitHub token (`GITHUB_REPO_TOKEN`).

After every later push to `main`, run `python -m tools.cloud_admin pin --operator NAME`. Until
then, the cloud runs refuse the new code hash.

### Persistence contract

The authoritative store is accessed by Python REST calls, not mounted read-write into agent awareness. A manifest commits immutable, checksummed snapshot/chunk references with `content_sha256` compare-and-swap. Logs append through chained chunks; content stays below 90 KB per memory. Non-expiring ownership blocks overlapping or crashed runs; no worker steals a lock or clears kill/halt controls. Missing or corrupt state never bootstraps a fresh competition account.

The cloud entry point requires explicit store/head/report/session/Vault identifiers. It restores into an empty scratch directory, checks account/code/config identity, reads paginated broker history, then calls the existing planner and risk gate. `--execute` additionally requires operator-enabled production state and verified terminal-status metadata. Dry-run strategy state is not promoted to production. No activation/import/reset command is provided as an automatic worker operation.

Refreshed grants are written to Vault through a persistence callback before further broker operations. Grant generations reject stale session snapshots. The state API PAT has account permissions, not a memory-only scope, and every Bash agent in a session with its Vault can read it. `AGENTS.md` §6 records why this is accepted and its conditions.

### Resume after the blocker is resolved

1. Check QCA billing/session entitlement for HTTP 402; do not bypass session budgets or increase model cost automatically.
2. Reuse acceptance agent `agent_00vrl5jud2ozkcwu0bej` v1, store `memstore_00vrl5gtizvghflk2pbn`, and head `mem_00vrl5j3g4hz6iwsqulc`. `python -m tools.qca_acceptance start --help` lists required identifiers. Run first/second phases only after inspecting current state; never duplicate an uncertain session creation.
3. Each acceptance session is capped at 10 credits, receives only the state API Vault, and has no broker grant. The second phase must restore the first phase's journal, preserve a synthetic kill latch, reject a concurrent owner, and retain a simulated crash marker.
4. Resolve the remaining broker and credential acceptance gates. Unknown numeric order statuses are not assumed terminal. Run no-order broker checks in an isolated namespace, not in the production store.
5. Obtain publication approval, pin tested code/dependencies/agent versions, and prepare the single `*/15 5-19 * * 1-5` coordinator. Keep schedules paused until approved reconciliation/import and handoff from the stopped local worker. Never resume local execution from an old snapshot after cloud activity.

## Historical deployment notes

The dated material below records earlier setup and proposals; references to missing Vaults, legacy agents, or mock fallback describe that earlier stage, not the current status above.

## Verified by running it, three times

| Session | Result |
| --- | --- |
| `sess_00vqjv8z5k6psjsx5qij` (no repo) | Python 3.12.13; packages present; `curl https://mcp.moomoo.com/mcp` → **HTTP/2 401**, so the sandbox *can* reach the broker; `/data` empty |
| `sess_00vqkhc2e1728roqdz48` (fetch + tests) | suite had **1 failure** — see the hermeticity defect below |
| `sess_00vqko9xuwao0as439ze` (after the fix) | suite green; mock session ran; 1 hedge order (SH) planned and **vetoed by `A3`** (kill-switch latch `K_not_competition`); 0 orders sent |

### Two constraints the schema only reveals when you try

1. **`github_repository` requires `authorization_token` even for a public repo.** The resource is otherwise unusable (`file` needs a `file_id` and there is no upload tool; `memory_store` is not a checkout). Workaround, verified: the sandbox has egress, so the run fetches
   `https://github.com/<owner>/<repo>/archive/refs/heads/main.tar.gz` with `curl`, untars it, and runs from there. No token, no secret, no mount.
2. **Networking is not settable through `update_environment`.** Only `config.type`, `config.setup_script` and `config.packages` are accepted; `networking` is read-only and reports `allowed_hosts: []`. Egress works anyway — verified by the 401 above — so the broker is reachable, but do not rely on host allow-lists to restrict a run.

### One real defect the cloud found

`test_the_endpoints_come_from_config_not_from_code` built a client from config and therefore demanded the operator's token file. It passed on the laptop and failed in the cloud, which means **every scheduled run would have stopped at the test step**. Fixed by supplying the token through `MOOMOO_TOKEN_JSON` in that test; the suite now also passes with `HOME` pointing at an empty directory and no token variables set. That property is the precondition for scheduling anything.

## Original plan (kept for the record)


## Layers, and which one we want

- **Managed (CAS)**: Agent + Environment → Session, and **Managed Deployment** for a recurring run.
  This is the layer for a custom agent like this one.
- **Forward (Template + Identity + Schedule)**: business-assistant conversations and the
  `POST /api/v1/forward/schedules` API quoted in the handbook (§12.4). Only use it if a
  Template/Identity already exists; do not create resources in that layer by hand.

We want **Managed**: one Agent, one Environment, one Deployment.

## What to create, in order

1. `list_accessible_workspaces` → record the personal `workspace_id`, `type`, `can_write`. Pass
   that id on every subsequent call. Do not infer an organization id from a workspace id.
2. `list_models` → pick the model and options actually offered. No model is assumed here.
3. **Agent** — name `moomoo-paper-trader`, instructions = this repo's [`AGENTS.md`](../AGENTS.md)
   plus [`docs/RUNBOOK.md`](RUNBOOK.md); the skills it needs are `run-session` and
   `moomoo-*` (quotes only until GO LIVE).
4. **Environment** — Python 3.12+ (the code runs on 3.14.5 locally and uses nothing newer than
   3.10 syntax), then `pip install -r requirements.txt` (`PyYAML`, `pytest`). No other services.
5. **Repository access** — this is a Git repository with public remote
   `yongkaikeat/Qoder-x-moomoo-Agent-Trading-Competition`. QCA still requires an access token for
   its managed repository mount, so the deployment uses the verified HTTPS tarball fallback.
6. **Smoke session** (no credentials, no orders): `python -m pytest -q` then
   `python -m tools.run_session --broker mock --as-of 2026-11-17`. Expect the canonical suite in
   `README.md` to pass and a completed session with `0 orders`.
7. **Deployment** (schedule) — only after the smoke session is green:

   | Field | Value |
   | --- | --- |
   | cron | `45 9 * * 1-5` |
   | timezone | `America/New_York` |
   | why that time | 09:45 ET is the first minute of the permitted session; a New York timezone makes it DST-safe without arithmetic |
   | session mode | `new_session` |
   | max concurrent runs | 1 |

8. **Live orders** — a separate, later change. Requires GO LIVE plus a broker credential that
   exists inside the cloud sandbox.

## The scheduled message

Scheduled runs are stateless; the message must carry the whole instruction:

```
Run one session for the moomoo paper-trading competition, following AGENTS.md and docs/RUNBOOK.md.
1. python -m pytest -q and stop if anything fails.
2. python -m tools.run_session --broker moomoo --rehearsal --no-dry-run
   (rehearsal only: the account is not the competition account, so the monitor latches
   K_not_competition and no live order may leave the building).
3. Rebuild reports/ and leave reports/last_run.md updated.
4. Report: regime, candidates, vetoes with check ids, any order, and the kill-switch state.
Never print or commit the broker token. Never edit config.yaml risk limits.
```

## Credentials in the cloud

The Moomoo grant is an OAuth token file (`~/.qoder/moomoo-mcp/token.json`, mode 0600) that lives
on the operator's laptop. It must never be pasted into a prompt, committed, or echoed into a log.
`list_vaults` returned no Vaults on 2026-11-17. `QODER_ACCESS_TOKEN` is now set in the local
environment, so the Vault can be created; none exists yet.

### Vault plan: inject what the Python client actually reads

The broker client accepts the complete token JSON through `MOOMOO_TOKEN_JSON`. QCA's Vault schema
has an `environment_variable` credential with `secret_name` and a write-only `secret_value`, so the
secret can be injected without putting it in a deployment definition. An `mcp_oauth` credential
alone is not enough for this repository: that authenticates QCA's MCP connections, not the Python
HTTP client used by `tools.run_session`.

1. The operator sets `QODER_ACCESS_TOKEN` locally and creates a Vault named
   `moomoo-competition-paper`. Do not put this PAT in the repo, a prompt or a shell transcript.
2. Through the Vault UI or the create-credential API, the operator creates one credential of this
   shape and supplies the token JSON directly through the secure channel:

   ```json
   {
     "auth": {
       "type": "environment_variable",
       "secret_name": "MOOMOO_TOKEN_JSON",
       "secret_value": "<the complete Moomoo token JSON; never store this value in the repo>"
     },
     "metadata": {"purpose": "competition-paper-only"}
   }
   ```

   The response must be sanitized. If it contains `secret_value`, stop and treat the transcript as
   exposed; do not copy it into the evidence pack.
3. Record only the returned `vault_id` and sanitized credential id. Bind that Vault to the live
   coordinator/execution deployment through `vault_ids`. Do not bind it to research or reporter.
4. Verify with a dry run that `broker/moomoo_mcp_client.py` reads `MOOMOO_TOKEN_JSON`, then run two
   consecutive sessions and prove the idempotency keys prevent duplicate orders. Never print the
   environment variable as a verification step.
5. Keep the local token file as the fallback. Rotation means replacing the Vault credential through
   the secure API, never editing a secret into `config.yaml`, `config.local.yaml` or a log.

## Skill archives and immutable QCA pins

`python -m tools.package_skills` builds the workflow archives under `dist/skills/`, plus
`manifest.json` with local content version `1.0.0`, SHA-256 hashes and file lists. Each archive has the documented
single top-level directory (`<skill-name>/SKILL.md`). Rebuilds are byte-identical and tested.

Upload requires the PAT in the environment, for example:

```bash
curl -X POST https://api.qoder.com/api/v1/cloud/skills \
  -H "Authorization: Bearer $QODER_ACCESS_TOKEN" \
  -F "files=@dist/skills/run-session-v1.0.0.zip"
```

QCA assigns an immutable epoch-microsecond `latest_version`; it is not the frontmatter version and
cannot be known before upload. After each upload, put the returned `skill_id` and `latest_version`
in `dist/skills/manifest.json`, then bind `{"type":"custom","skill_id":"...","version":"<immutable-version>"}`
to the intended agent. `update_agent` replaces the whole skills array, so preserve every existing
binding. Never use `latest` for the execution path.

All 8 archives were uploaded on 2026-11-17 and their immutable versions are recorded in
`dist/skills/manifest.json`; `python -m tools.package_skills` carries a pin forward while the
archive is byte-identical and drops it when the content changes. Binding the pins to agents is
still outstanding, and `update_agent` creates a new agent version, so the deployment that pins
the old version must be updated too before a binding reaches a run.

## How a commit reaches the agent (and how it does not)

| Question | Reality |
| --- | --- |
| Is there CI? | **Yes, since 2026-11-17**: `.github/workflows/ci.yml` runs on every push to `main` and every PR — pytest on Python 3.12 (the sandbox's version), a second run with no token variables and an empty `HOME`, and three assertions that the paper-only guards are still in `config.yaml`. |
| Does a green CI trigger a deploy? | **No.** GitHub Actions has no credential for QCA and no webhook exists. CI is advisory: it tells a human (and the badge) that `main` is sound. |
| Does a push reach the agent immediately? | **No.** The deployment *pulls*: each run fetches `archive/refs/heads/main.tar.gz` and runs whatever `main` contains at that moment. Lag is therefore up to one day, and up to three days across a weekend. |
| Will a broken commit be traded? | **No.** The run's first step is `python3 -m pytest -q`; if it fails the agent stops and reports instead of trading. That check, not CI, is the gate that protects the account. |
| Can I deploy now instead of waiting? | Yes: `run_deployment` with the deployment id starts a session immediately (costs model credits, ~0.2 for this payload). |
| Does editing `AGENTS.md` change the agent? | **Not yet — this is the one real gap.** The agent's system prompt and tool list live in QCA as `agent_00vqjud8cjy818nse5nw` **v1**, a snapshot taken when it was created. The deployment pins that version. A change to `AGENTS.md` in the repo changes what the *run reads*, not what the agent *is*. To change agent behaviour: `update_agent` (creates v2), then `update_deployment` so the deployment points at it. |
| Which commit did a run actually execute? | **Not recorded yet.** Recommended: add `curl -s https://api.github.com/repos/<owner>/<repo>/commits/main` and echo the `sha` at the top of each run's report, so the run log names its own version. Worth doing before the run history matters to a judge. |

So the honest summary: **CI yes, CD no.** The deployment is a scheduled pull that re-verifies the code before every session, which for a daily trading agent is a defensible design — but nothing propagates between runs, and the agent's own instructions are a copy that can drift from the repository.

## Blockers, honestly

- **The broker token is not in the cloud.** Until `MOOMOO_TOKEN_JSON` is bound to the deployment,
  every run does the full fetch, test and mock session and then reports that no broker call was
  attempted. That is a complete, honest run — but it is not trading. Binding it is one field on the
  deployment; the code path already supports it (`MOOMOO_TOKEN_JSON`, no file needed) and the
  refresh-without-a-file case is handled.
- **GO LIVE is authorised.** The operator gave GO LIVE on 2026-11-17 and bound local execution to
  competition account `5829882`. The cloud deployment still runs `--rehearsal` or mock while its
  broker credential is absent; this is a cloud credential gap, not a missing trade authorisation.
- **Closed days.** Handled 2026-11-17: `competition_rules.market_closed_dates` lists 26 November and
  the live path exits 0 with `market_closed_reason(...)`. Exit 0 is deliberate: a holiday is not a
  failed run, and the run history should say so.
- **Half day.** 27 November closes early, at 13:00 ET. Until 26 Nov a flatten at 12:30 ET was
  planned before that close; the operator then dropped it, and the value at the 13:00 ET close is
  the competition result that the dashboard marks.

## Evidence for the 30%

The verified resource ids, deployment run id, credits and two refusal transcripts are pinned in
[`docs/EVIDENCE.md`](EVIDENCE.md). Still to capture: scheduled (not manual) run history after the
coordinator cutover, repository persistence across two broker-backed runs, the dashboard reading
real sessions with the PAT, Slack delivery and a short screen capture. These are submission items,
not decorations: they distinguish "an agent that runs" from "a script someone ran once".
