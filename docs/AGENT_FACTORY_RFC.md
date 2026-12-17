# RFC: Self-Hosted Agent Factory Architecture

**Status:** Draft / Prototype Scaffolding  
**Date:** 2026-11-29  
**Target Infrastructure:** `llama-cluster-upbringing-script` (Ansible, Nomad, Consul, Tailscale/Headscale Mesh, Forgejo, Radicle federated mesh)

---

## 1. Executive Summary

This RFC defines the architecture and initial scaffolding to evolve our self-hosted cluster into a **privilege-separated, deterministic, parallel-capable Agent Factory**. Rather than relying on external SaaS CI/CD (`.github/workflows/jules-queue.yml`, `unblocked-issues.yml`, `auto-merge.yml`) or running agents with broad host credentials, all orchestration moves onto our existing self-hosted substrate:

- **Forgejo** (`ansible/roles/forgejo/`, port `3002` HTTP / `3022` SSH) replaces GitHub as the self-hosted Git & issue tracker.
- **Rust `lightweight_auth_proxy`** (`ansible/roles/lightweight_auth_proxy/`) + **MCP Server** (`ansible/roles/mcp_server/`) provide the **Safe-Outputs** mediation boundary.
- **Nomad** + **Consul** + **Tailscale/Headscale (`100.x.x.x`)** dispatch, isolate, and resume parameterized agent batch jobs (`hermes_agent`, `gemini_cli`, `llxprt_code`, `smol-agent-server`, `code-runner-service`).
- **Memory Service** (`ansible/roles/memory_service/`, port `8000`) + `AGENTS.md` + `docs/` form the durable knowledge persistence loop.

All designs strictly adhere to `AGENTS.md` and `.julesrules`:
- Zero TLS/SSL verification bypasses.
- All cluster-internal traffic routes over `tailscale0` (`100.x.x.x`).
- 100% self-hosted inference (`smol-agent-server` `:8091`, `moe-gateway`, `vllm`, `llama.cpp` RPC) and zero external SaaS dependencies.

---

## 2. Gap Analysis of Existing Components

| Area | Existing Component | Current Capability | Identified Gap |
| :--- | :--- | :--- | :--- |
| **Git & Issue Automation** | `ansible/roles/forgejo/`, `.github/workflows/*.yml` | Forgejo runs on Nomad (`:3002`); GitHub Actions implement a single-issue `jules` queue, `on-unblocked`, and `auto-merge`. | Workflows are coupled to GitHub (`gh` CLI, `google-labs-code/jules-invoke`); no self-hosted Forgejo webhook listener or `stage/*` state machine exists yet. |
| **Auth & Secret Isolation** | `ansible/roles/lightweight_auth_proxy/`, `ansible/roles/authentik/tasks/bootstrap_m2m.yml`, `.sops.yaml` | `lightweight_auth_proxy` performs HMAC-SHA256 challenge-response (`:9080`) and IP-allowlisted TCP splicing (`:8080`). SOPS (`age`) template exists. | No HTTP/JSON intent-validation layer (`safe-outputs`); agents running on host/containers can still see env vars if not explicitly isolated into separate Nomad task groups/sidecars. |
| **Agent Runtimes & Sandboxes** | `hermes_agent`, `gemini_cli`, `llxprt_code`, `ansible/jobs/smol-agent-server.nomad.j2`, `code-runner-service.nomad` | Hermes uses Apptainer (`hermes_sandbox.sif`); `code-runner-service` uses Docker socket; `rogue_agent.ldb` provides ClamAV signatures. | No standardized deterministic session ID binding across Nomad allocation restarts/preemption; `code-runner-service.nomad` mounts `/var/run/docker.sock` directly. |
| **Workspace Isolation** | `WorktreeDelegationManager` (`pipecatapp/workflow/routing_and_delegation.py`), `WorktreeSubagentNode` | Python in-process worktree helper creates `.worktrees/` inside the active repo checkout. | Coupled to `pipecatapp` workflow runtime; does not maintain a clean bare/mirror cache for arbitrary Forgejo repos or expose a standalone CLI for Nomad batch jobs. |
| **Knowledge Persistence** | `AGENTS.md`, `.jules/memory.md`, `MemoryCandidateTool`, `ansible/roles/memory_service/` | `MemoryCandidateTool` stages candidates in SQLite (`PMMMemoryBackend`); `memory_service` serves remote memory over `:8000`. | Ephemeral agent containers/worktrees have no automated pre-teardown hook to emit learnings to `memory_service` or propose `AGENTS.md`/`docs/` updates. |

---

## 3. Architecture Design

### 3.1 Privilege Separation & Safe-Outputs Proxy

Untrusted or scheduled agent tasks (error triage, web research, cron-triggered Nomad batch jobs, `hermes_agent`, `gemini_cli`, `llxprt_code`) **must never hold**:
- Forgejo Personal Access Tokens (PATs) or OAuth client secrets.
- SSH private keys with push access.
- `sudo` privileges or `/var/run/docker.sock` mounts.

#### Two-Zone Nomad Task Group Topology

```
┌─────────────────────────────────────────────────────────────────────────┐
│ Nomad Allocation (Bridge / Mesh Network)                                │
│                                                                         │
│  ┌───────────────────────────────┐    ┌──────────────────────────────┐  │
│  │ Task: agent-worker (Unpriv)   │    │ Task: safe-outputs (Sidecar) │  │
│  │ - Runs in Apptainer / non-root│    │ - Holds SOPS-decrypted token │  │
│  │ - Mounts ephemeral worktree   │───▶│ - Validates intent manifest  │  │
│  │ - Writes intent JSON/YAML     │    │ - Enforces caps & branch rules│ │
│  │ - NO Forgejo token / SSH key  │    │ - Executes Forgejo API calls │  │
│  └───────────────────────────────┘    └──────────────┬───────────────┘  │
└──────────────────────────────────────────────────────┼──────────────────┘
                                                       │ tailscale0 (100.x.x.x)
                                                       ▼
                                         ┌──────────────────────────────┐
                                         │ Forgejo (:3002) &            │
                                         │ lightweight_auth_proxy       │
                                         └──────────────────────────────┘
```

#### Mediation Flow
1. **Intent Emission:** Instead of calling `git push` or `curl` against Forgejo directly, the agent writes a structured intent manifest (conforming to `ansible/roles/lightweight_auth_proxy/files/safe_outputs_schema.json`) to a shared allocation directory (`/alloc/intents/<intent-id>.json`) or posts it to the local `safe-outputs` sidecar endpoint authenticated via `lightweight_auth_proxy` HMAC challenge-response (`:9080` $\rightarrow$ `:8080`).
2. **Schema & Policy Enforcement:** The privileged sidecar validates:
   - **Action allowlist:** `create_issue`, `comment_issue`, `open_pull_request`, `add_label`, `promote_memory`.
   - **Quota caps:** At most `max_issues_per_run` (default `3`) issues or `max_prs_per_run` (default `1`) PR per allocation.
   - **Branch protection:** Rejects any target or source branch equal to `main`, `master`, or `production` for direct pushes; PRs must originate from `agent/<repo>-issue-<N>*` and target `main`.
   - **Content scanning:** Runs ClamAV (`rogue_agent.ldb`) / secret-regex checks on diffs and bodies before pushing.
3. **Secret Isolation:** Forgejo tokens and Authentik M2M credentials (`bootstrap_m2m.yml`) are encrypted at rest with SOPS + `age` (`.sops.yaml`), decrypted only into the `safe-outputs` sidecar's Nomad `secrets/` tmpfs (`/secrets/forgejo.env`), and never injected into `agent-worker`'s environment.

---

### 3.2 Forgejo Issue-Label State Machine & Deterministic Session Resume

A lightweight Nomad service (`forgejo-dispatcher`, replacing `.github/workflows/jules-queue.yml` and `unblocked-issues.yml`) subscribes to Forgejo issue/PR webhooks over `tailscale0`.

#### Label State Machine

| Required Labels | Stage | Workspace Mode | Allowed Safe-Outputs | Gate / Transition |
| :--- | :--- | :--- | :--- | :--- |
| `status/ready` + `stage/research` | Research | Read-only worktree | `comment_issue`, `open_pull_request` (restricted to `docs/**` only) | Removes `status/ready`, adds `status/review` |
| `status/ready` + `stage/plan` | Planning | Read-only worktree | `comment_issue` (structured plan), `open_pull_request` (`docs/plans/**`) | Awaits human `status/approved` or `stage/implement` |
| `status/ready` + `stage/implement` | Implementation | Read-write ephemeral worktree | `comment_issue`, `open_pull_request` (max 1 PR) | Runs `./scripts/agent_fast_check.sh`, opens PR, sets `status/review` |

- **Rate Limiting & Stall Detection:** Mirroring `.github/workflows/jules-queue.yml`, the dispatcher tracks active Nomad batch jobs in Consul KV (`v1/kv/agent-factory/active/<repo>/<issue>`) with a configurable daily cap (`agent_factory_max_daily_runs`, default `10`) and 2-hour stall alerts commented back to the Forgejo issue.
- **Unblocked Issue Cascade:** When a blocking Forgejo issue closes, the dispatcher checks issue dependencies and promotes newly unblocked issues to `status/ready`.

#### Deterministic Session & Task ID Binding

To survive Nomad node preemption, OOM kills, or cluster restarts:
1. **Deterministic Session ID:** Derived purely from repository slug, issue number, and stage:
   ```text
   session_id = sha256(f"{repo_slug}:issue-{issue_number}:{stage}")[:16]
   human_slug = f"{repo_name}-issue-{issue_number}-{stage}"
   ```
2. **Nomad Allocation Binding:** Dispatched as a Nomad parameterized batch job (`agent-runner/<human_slug>`) with `meta.session_id = session_id`.
3. **Checkpoint Persistence:** Before execution and after each step, the wrapper checkpoints `{session_id, branch, worktree_head_sha, agent_cli, turn_count}` to Consul KV (`v1/kv/agent-factory/sessions/<session_id>`) and `memory_service` (`http://<cluster_ip>:8000`).
4. **CLI Resume:** On restart, `scripts/agent_worktree.sh` checks Consul KV / local `.agent_session` state and passes the deterministic session ID to the configured runtime (`gemini --resume <session_id>`, `hermes --session <session_id>`, or `llxprt_code --session <session_id>`).

---

### 3.3 Ephemeral Git Worktree Lifecycle

Managed by `scripts/agent_worktree.sh` (prototype in Phase 2) and designed to complement `WorktreeDelegationManager`:

1. **Mirror Cache Sync (`prepare`):**
   - Maintains a clean bare mirror under `${WORKTREE_CACHE_DIR}/mirrors/<repo>.git` (`git clone --mirror`).
   - Before spawning a worker, runs `git fetch --prune origin` and fast-forwards local `main` ref without touching any working tree.
2. **Isolated Provisioning (`create`):**
   - Creates `${WORKTREE_ROOT}/<repo>-issue-<N>` on branch `agent/<repo>-issue-<N>` branched from `origin/main`.
   - Writes `.agent_session.json` (excluded via `.git/info/exclude`) containing `session_id`, `issue_number`, `stage`, and `created_at`.
3. **Verification Gate:**
   - Before `safe-outputs` accepts a `open_pull_request` intent, the worker or sidecar runs `./scripts/agent_fast_check.sh` inside the worktree.
4. **Teardown (`cleanup`):**
   - Triggered on Nomad `poststop` hook or Forgejo PR merge/close webhook: runs `git worktree remove --force <path>`, deletes local branch `agent/<repo>-issue-<N>`, and runs `git worktree prune`.

---

### 3.4 Knowledge Persistence Loop

Ephemeral worktrees are destroyed after every job; durable knowledge must be promoted out-of-band:

1. **Pre-Teardown Reflection:** On successful `stage/implement` or `stage/research` completion, the agent emits a `promote_memory` intent (or calls `MemoryCandidateTool`) containing:
   - Concise operational rules $\rightarrow$ appended to `AGENTS.md` (included in the PR).
   - Deep architectural notes $\rightarrow$ written to `docs/` (included in the PR).
   - Runtime facts/pitfalls $\rightarrow$ posted to `memory_service` (`http://<cluster_ip>:8000/events`) tagged with `session_id` and `issue_number`.
2. **Pre-Seeded Context:** When a new `stage/*` worktree boots, the dispatcher queries `memory_service` for prior events matching `<repo>` / `<issue_number>` and injects them into the agent's initial prompt alongside `AGENTS.md` and `.julesrules`.

---

### 3.5 Federated Git Mesh & Selective Update Decisions (Forgejo $\rightarrow$ Radicle)

As `ansible/roles/radicle/` (`radicle-node` `:8776`, `radicle-http` `:8080`) comes online alongside local **Forgejo** (`:3002`) and external **GitHub** mirrors, **no single Git repository acts as a permanent global source of truth**. Instead, repositories operate as a federation of self-hosted peers exchanging patches and branches over the Tailscale mesh:

1. **Per-Agent Selective Intake (`review_required` $\rightarrow$ `accept_candidate` / `reject`):** Each agent or cluster node pulls candidate PRs or Radicle patches into isolated non-protected review branches (`peer/*`), validates them locally against `scripts/oracle_gate.py`, its hardware/topology constraints, and security invariants (`AGENTS.md`), and independently decides whether to accept, cherry-pick, defer, or reject each change.
2. **Bidirectional Mirror & PR Promotion (`scripts/federated_pr_sync.py`):**
   - `peers`: lists configured git remotes and federated peers (`github`, `forgejo`, `radicle`) with their trust policies.
   - `sync-mirror`: pulls verified upstream changes (e.g., GitHub `origin/main`) down into local Forgejo (`http://100.64.0.1:3002`).
   - `list-prs` / `pull-pr <N> --verify`: fetches a local Forgejo PR into `peer/forgejo-pr-<N>` and gates acceptance with `oracle_gate.py`.
   - `push-pr <ref> --target-branch <agent/...>`: re-runs `oracle_gate.py` in a detached worktree before pushing any reviewed PR branch upstream to GitHub (optionally opening a GitHub PR via `gh`) or another federated peer — never pushing directly to `main`, `master`, or `production`.

---

### 3.6 Guarded Level 2/3 Service Redeploy, Coherence Gate & WIP Limits

To repair broken cluster services safely without risking Level 0/1 substrate regressions or unattended PR floods (`pipecatapp/service_redeploy.py`, `scripts/self_improve_loop.py`, `pipecatapp/web_server.py`):

1. **Hull Protection (Explicit Denylist):** Automated candidate selection and redeploy execution block Level 0/1 core infrastructure (`consul`, `nomad`, `tls`, `tailscale`, `headscale`, `ipfs`, `traefik`, `pipecat-app`, `self-improve-loop`, `meta-reflect`, `forgejo`, `memory-service`, `lightweight-auth-proxy`) and protected core files (`group_vars/`, `scripts/oracle_gate.py`, `.githooks/`, core roles).
2. **Coherence Gate:** Even on allowlisted Level 2/3 `.nomad.j2` templates, auto-redeploy/1-click qualification requires `oracle_gate.py` pass, `<= 2` changed files, `<= 30` changed diff lines, zero dependency manifest edits, zero port-table changes, and zero TLS bypass or Nomad daemon-cert patterns. Larger or structural fixes remain PR-only for human review.
3. **Reversible Redeploy & 1-Click UI:** Gated behind `self_improve_auto_redeploy: false` by default, validated job plans (rendered via `jinja2.sandbox.SandboxedEnvironment` and verified with Nomad `/v1/jobs/parse`) are staged under `/var/lib/agent-factory/redeploy/<session_id>.json` and exposed in `/monitor` via `GET/POST /api/self-improve/redeploy`. Submitting a redeploy snapshots the prior Nomad job spec, polls Consul health up to a bounded timeout, and auto-rolls back if checks stay failing.
4. **Anti-Flood WIP Cap & Child Privilege Hygiene:** Open `agent/*` PRs are capped by `self_improve_max_open_prs` (default `3`), Consul sub-services are coalesced to their parent Nomad job, and `run_pi_in_worktree()` strips `FORGEJO_TOKEN*`, `NOMAD_CLIENT_*`, `NOMAD_TOKEN`, and `GITHUB_TOKEN`/`GH_TOKEN` from the child `pi` process environment.

---

## 4. Phased Rollout Plan

1. **Phase 1 (Complete):** Author this RFC (`docs/AGENT_FACTORY_RFC.md`).
2. **Phase 2 (Complete):** `scripts/agent_worktree.sh`, `safe_outputs_schema.json`, `scripts/self_configure.py`, `scripts/self_improve_loop.py`, and `scripts/safe_outputs_executor.py` deployed with unit tests.
3. **Phase 3 (Complete):** Live Forgejo (`:3002`), `memory_service` (`:8000`), Prometheus/Grafana observability, and `scripts/federated_pr_sync.py` bidirectional PR bridge.
4. **Phase 4 (Planned — Federated Radicle Mesh):** Wire `rad://` peer discovery and cryptographic patch verification into `scripts/federated_pr_sync.py` so cluster nodes selectively accept or reject patches from peer Radicle nodes without relying on a central Git server.
