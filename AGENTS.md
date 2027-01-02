# AGENTS.md

Welcome, Agent. This file contains the mandatory operating procedures, execution constraints, CLI cheatcodes, and playbooks for working within this repository.
This document serves a **dual target audience**: primarily Jules and autonomous AI coding agents requiring strict, deterministic guardrails and actionable CLI playbooks, but also human engineers seeking a clear reference for system operations.
You must strictly adhere to the following rules, tools, and workflows. Do not deviate, shortcut, or attempt to bypass these instructions
---

## 🔒 SECURITY ENFORCEMENT: Zero-Tolerance for TLS/SSL Bypasses

* **Core Rule:** You are strictly prohibited from bypassing, disabling, or ignoring TLS/SSL certificate validation to resolve connection errors or force a failing pipeline to pass.
* **Forbidden Mechanisms:** You must never use arguments such as `validate_certs: no` (Ansible), `--insecure` / `-k` (cURL), `verify=False` (Python/Requests), `NODE_TLS_REJECT_UNAUTHORIZED=0` (Node.js), or any equivalent bypass.
* **Fix the Root Cause:** If a TLS handshake fails (e.g., "invalid certificate", "unknown issuer"), you must diagnose and fix the underlying cryptographic trust infrastructure.
* **Certificate Requirements:** When troubleshooting mesh or cluster SSL errors, verify that the Root CA has the correct `basicConstraints` (`CA:TRUE`) and `keyUsage`, ensure Subject Alternative Names (SANs) include the correct mesh IPs (e.g., Tailscale `100.x.y.z`) and DNS names, and verify the CA is correctly appended to the target system's trust store.
* **No Band-Aids:** "Green" pipelines achieved by disabling security are considered critical failures. Absolute mesh security and zero-trust integrity supersede task completion speed.

---

## 🔐 NOMAD TLS & PRIVILEGE INVARIANT

* **Daemon certs vs CLI certs:** `cert.pem`/`key.pem` in `/etc/nomad.d/tls/` (`0600 nomad:nomad`) are the Nomad **server/client daemon** identities and are off-limits to users. `cli.cert.pem`/`cli.key.pem` (`0640 nomad:nomad`) are the dedicated **CLI** credentials.
* **Who uses CLI certs:** All Ansible `nomad` CLI tasks (`command`/`shell`/`raw`), `pipecatapp`, and `smol_agent` workloads — the latter two access the CLI key via `nomad` group membership (managed in `ansible/roles/nomad/tasks/main.yaml`).
* **Single source of truth:** Every Nomad CLI task must set `environment: "{{ nomad_cli_env }}"` (defined in `group_vars/all.yaml`). If a task needs extra env vars, merge with `combine`, e.g. `environment: "{{ nomad_cli_env | combine({'NOMAD_TOKEN': ...}) }}"`. Never hand-roll `NOMAD_CLIENT_CERT`/`NOMAD_CLIENT_KEY` paths.
* **Never `become: true` for TLS errors:** If `nomad` fails with `open /etc/nomad.d/tls/*.pem: permission denied`, do NOT add `become: true` (running the CLI as root masks the real defect and violates least privilege). Fix the cert path (use the `cli.*` certs) or the `nomad` group membership instead.
* **Enforced by CI:** `scripts/agent_preflight.sh` and `.githooks/pre-commit` fail if any file under `playbooks/` or `ansible/` points `NOMAD_CLIENT_CERT`/`NOMAD_CLIENT_KEY` at the daemon `cert.pem`/`key.pem`.

---

## 🧱 ARCHITECTURAL STABILITY: The Hierarchy of Stability (Anti-Looping Guardrails)

Agents working in this repository frequently fall into an "agent loop" (fixing an application-level bug by breaking Nomad, Consul, IPFS, or TLS, then breaking the application while trying to fix the mesh). To permanently eliminate this loop, you MUST obey the **Hierarchy of Stability**:

* **Level 0: Substrate & Mesh Core (Consul, Nomad, Tailscale, IPFS Gateway/Daemon, TLS/Certs)**
* **Inviolable Invariant:** You must NEVER modify substrate ports, disable TLS verification, or alter cluster discovery to resolve higher-level app issues.
* **Fixed Ports:** Consul (`8500`), Nomad (`4646`), IPFS Gateway (`8092`), IPFS API (`5001`), Pipecat App (`8007`).
* **Health Check Invariant:** Endpoints checked by Nomad/Consul (e.g., `/health`, `/api/status`) MUST remain unauthenticated. Never attach API keys or auth middleware to these routes.
* **Level 1: Core Runtime (`pipecatapp` Service Layer)**
* **Startup Budget:** The core application must initialize and pass health checks in < 3 seconds using < 300 MB RAM.
* **Lazy Tool Loading:** Zero static imports of heavy tool libraries (PyTorch, Playwright, OpenCV, Faiss) in `agent_factory.py` or `web_server.py`. All tools must be registered in `TOOL_CLASS_MAP` and loaded on demand.
* **Fault Recovery:** External service lookups (Consul KV, Whisper/Wyoming audio models) must use retry loops with graceful fallbacks (e.g. text-only fallback if audio STT models are absent, default config fallback if Consul KV is unreachable).
* **Mandatory Syntax Audit:** Always run `python3 -m compileall -q pipecatapp` to detect f-string syntax regressions before testing.
* **Level 2: Background Services & Distributed Tool Layer (`tool_server`)**
* **Out-of-Process Execution:** Heavy workloads (RAG indexers, Docker sandboxes, WASM runners, Ansible executors) must run out-of-process via `tool_server` or dedicated Nomad batch jobs to prevent OOM kills of the Level 1 web server.
* **Level 3: Experimental & Workflow Extensions (Tangle UI, VR Visualizer, Obsidian Gardener)**
* **Additive & Graceful:** Experimental extensions must fail gracefully. If an experimental dependency is missing, the core service must continue running unaffected.

---

## Project overview

The repository is a Distributed Conversational AI Pipeline: A stateful, embodied AI agent pipeline on a cluster of legacy computers, powered by Ansible, Nomad, Consul, and Pipecat.
You must consult and strictly adhere to the `docs/BEST_PRACTICES.md` document. It contains the ground-truth reference for architectural boundaries, directory structures, testing requirements, and specific system memory rules (like zero-copy Rust DMA, ephemeral Tailscale keys, and `uv pip install` caching) that govern development in this repository

## 🔓 Vendor Lock-In / Harness-Agnostic Rules

Lock-in lives in harnesses, hidden memory, and hosted ecosystem features — not in the model. See `docs/ANTI_LOCKIN.md`.

* **State in the repo only:** Specs, decisions, and learnings go to version-controlled Markdown (`AGENTS.md`, `TODO.md`, `docs/`). **Turn off / ignore vendor-cloud memory tools** — never rely on chat history, hosted artifacts, or scheduled tasks for project knowledge.
* **`AGENTS.md` is canonical.** `GEMINI.md`, `CLAUDE.md`, and `.opencode/opencode.json` are thin shims pointing here; update `AGENTS.md`, never just a shim.
* **Providers via routers, local fallback always:** Use the LiteLLM/OpenRouter router configured in `group_vars/`; never hardcode a vendor API key or base URL in app code. Keep the llama.cpp/vLLM open-weight fallback (`ansible/roles/llama_cpp`, `ansible/roles/vllm`) working — 3 models / 2 providers / 1 open-weight.
* **CLI over MCP** for repo automation (plain scripts with `--help`). Prefer deterministic code over recurring prompts; use cross-vendor review.
* **Migrate, don't rebuild:** Switch harnesses via `scripts/agent_worktree.sh` and point the new harness at `AGENTS.md` plus any old harness config folder.
* **Oracle:** `python3 scripts/harness_inventory.py --strict` must pass before submitting.
---

## Project structure
* `ansible/` - Contains all Ansible playbooks, roles, and templates for provisioning and deploying the entire system.
* `ansible/roles/` - Individual, reusable components (e.g., `nomad`, `consul`, `pipecatapp`).
* `ansible/roles/pipecatapp/files/` - The core Python source code for the conversational agent (e.g., `app.py`, `memory.py`, `tools/`).
* `pipecatapp/workflows/` - YAML definitions for the agent's behavior and thought processes.
* `verification/` - Scripts and tools for verifying the system's frontend and functionality.
* `prompt_engineering/` - Scripts and tools for evaluating and improving the AI's prompts.
* `reflection/` - Scripts related to the agent's self-reflection and self-healing capabilities.
* `scripts/` - Utility and linting scripts for maintaining code quality.
* `testing/` - Contains unit and integration tests for the various components of the project.
* `group_vars/` - Ansible configuration files that apply to all hosts, such as `all.yaml` and `models.yaml`.

---

## Setup & build

### Execution Environment Profile

Autonomous agents operating in this sandbox environment run under the following operational specifications and constraints:

* **Hardware & Virtualization:** Intel(R) Xeon(R) Processor @ 2.30GHz (4 Cores / 4 Threads, x86_64), ~7.8 GiB Total RAM, 98 GB Disk Space (OverlayFS) under KVM / Containerized setup.
* **OS & User Context:** Ubuntu 24.04 Headless running under user `jules` (uid=1001, gid=1001) with passwordless `sudo` privileges.

### Resource Optimization Guidelines

* **Build Concurrency:** Keep memory-heavy build/compilation processes single-threaded or capped at `-j2` / `-j4` to prevent Out-Of-Memory (OOM) failures on 7.8 GiB RAM.
* **Headless Operations:** Always run tests, plotting libraries, and browser/UI engines headlessly (e.g., `export MPLBACKEND=Agg` for matplotlib, headless browser arguments for Playwright/Puppeteer).
* **Compute Fallbacks:** Do not assume host GPU/CUDA hardware is present during agent tasks; enforce CPU fallbacks for PyTorch, ONNX, and OpenCV executions.

### Modern Python & Ansible Tooling Protocols

```bash
uv venv                # Create virtual environment
uv pip install -r ...  # Install dependencies
```

* **`uv` Package Manager:** Always use `uv` for Python virtual environments and package installations (`uv venv`, `uv pip install`, `uv run`).
* **`uvx` Ephemeral Tooling:** Run CLI tools (such as Ansible playbooks and linter tools) using `uvx` to ensure isolated execution (e.g., `uvx --from ansible-core ansible-playbook`, `uvx ansible-lint`).
* **Directory Sync & State Exclusions:** In Ansible roles and deployment scripts (e.g., `ansible.posix.synchronize`), perform recursive syncs while strictly preserving runtime state files (such as SQLite DBs, `.liminal`, `chromadb/`, `holographic_memory/`, `visualizations/`, `pipecat.env`, `pw-browsers/`, and `venv/`) using rsync exclusion patterns.

---

## Testing

You are provided with several executable oracles to verify your work. You must use these tools to test your code before considering a task complete.

```bash
./scripts/agent_fast_check.sh    # Rapid Local Verification loop.
pytest                           # Python unit/integration tests
npm run test                     # JavaScript/TypeScript tests
```

### Executable Oracles & Verification Scripts

* **Rapid Local Verification (Fast-Check Loop):** During rapid local development and iteration, run `scripts/agent_fast_check.sh` to quickly check code formatting, dry-run Ansible playbooks, and run Python unit tests without full bootstrap overhead.
* *Usage:* Run `./scripts/agent_fast_check.sh` for all fast checks, or pass filters/targets directly (e.g., `./scripts/agent_fast_check.sh --tests-only tests/unit/test_safe_flatten.py`).
* **Automated Tests:** Run unit and integration tests using `pytest` (Python) or `npm run test` (JavaScript/TypeScript).
* *Oracle Rule:* A failing test is a showstopper. You must fix the code until the test passes. Every new feature or bug fix MUST include a corresponding automated test.
* **Code Runner Sandbox:** Use the `code_runner` tool to execute Python code in an isolated container sandbox.
* *Oracle Rule:* Validate your logic in the sandbox before modifying host files.
* **Autoresearch Iteration:** Use the `autoresearch` tool for automated hypothesize-edit-evaluate loops.
* *Oracle Rule:* The tool will evaluate your code against a test command (e.g., `pytest`). A non-zero exit code means failure, and the change will be reverted.

### Updating Local Cluster Infrastructure

When updating the `bootstrap.sh` script (the primary upbringing script that manages and scales the cluster infrastructure), you MUST verify the changes using the local ROCm simulation to avoid recursive crash loops (the "Ouroboros Effect").

* **Mandatory Action:** You must run `act` locally (the local GitHub Action runner) and verify workflows pass before proposing or submitting a merge to the primary branch.
* If the simulation fails with a 'VGPR Mismatch' or 'KFD Error', or other container crash, roll back the changes and search for recent amdgpu firmware patches or logic errors in the code. Do not bypass these local tests under any circumstances.

---

## Code style

### Linters & Static Analysis

Run `npm run lint` or `scripts/lint.sh` to check for formatting and syntax errors. Static analysis (`mypy`) and dead-code detection (`vulture`) are included.

* *Oracle Rule:* All code must pass linting without errors or warnings. You MUST remove any orphaned code identified by `vulture`.
* Formatter: Follow the patterns already in neighboring files. Do not hand-format or reformat code you are not otherwise changing. Do not add comments that restate the code.

### Code Quality Standards

* **Software Architecture:** Ensure your code is modular, readable, and follows existing design patterns. Do not paint yourself into a corner with poor architecture.
* **Duplication:** Do not write nearly-duplicate functions or excessive defensive code. Abstract properly.
* **Dead Code:** Remove code that becomes dead or unreachable as you work. Do not leave it behind. You must actively look for and delete orphaned functions and classes that you replace. Use `vulture` to assist in finding dead code.
* **Definition of Done:** All work must include relevant unit tests and updated documentation before being considered complete.

---

## Git workflow

### Mandatory Playbooks

When modifying or creating code, you must follow this linear sequence of steps. **These steps are mandatory; deviations are not allowed.**

1. **Understand the Goal:** Read the issue description, `README.md`, and use the `rag` tool to search the knowledge base for relevant context.
2. **Explore the Codebase:** Use `project_mapper` or `shell` (with `find`/`grep`) to locate the relevant source files. **Do not edit build artifacts** (e.g., `/dist`, `/build`). Trace back to the source.
3. **Hypothesize & Plan:** Formulate a plan and use the `set_plan` tool. If the task is complex, write a failing test first.
4. **Edit Source:** Modify the source code using the `file_editor` or `shell` tools.
5. **Run Executable Oracles:** Immediately run the relevant tests (`pytest`, `npm run test`) and linters (`npm run lint` / `./scripts/agent_fast_check.sh`).
6. **Analyze & Iterate:** If an oracle fails, analyze the error output (the concise counterexample or stack trace). Do not ignore the error. Fix the code and re-run the oracle.
7. **Finalize:** Only mark the step complete when all oracles pass, including `./scripts/agent_preflight.sh`. Test artifacts should not be tracked. Changes must be committed to a local branch and pushed.

### Pre-commit Hook

Always ensure the custom pre-commit hook is active by running `git config core.hooksPath .githooks`. This hook provides a safety net against logic errors and missing ROCm checks
---

## Boundaries

Be aware that executable oracles cannot easily measure everything. You must strictly avoid the following anti-patterns and exercise human-like judgment.

### Pre-flight Checks (Always Do)

* **Always run the `scripts/agent_preflight.sh` script prior to submitting any code.** This wrapper runs tests, linters, and static analysis tools.
* **Always include the output** (or a statement of its success) when you submit a task. All checks within it must pass.

### Explicit Anti-Patterns (Never Do)

* **Never edit generated files, compiled bundles (`dist/`, `build/`), or runtime database files directly.** Always trace to original source files.
* **Never execute GUI tests, browser automation, or plotting libraries without explicit headless configurations** (`MPLBACKEND=Agg`, headless browser flags).
* **Never write non-defensive GPU/CUDA code assuming host GPU presence.** Always implement CPU fallback mechanisms.
* **Never copy `.venv`, `node_modules`, or uncommitted temporary build files across node targets.** Use explicit rsync exclusion rules.

---

## 🛠 Tool Usage and Queryable Interfaces

* **`shell` (Persistent Tmux Session):**
* *Usage:* Use this for navigating directories, running scripts, and executing git commands.
* *Long-Running Processes:* **Warning:** Do not wait synchronously for a long-running process (like a server) that will never finish. To run a process in the background, append `&` and redirect output to a file (e.g., `npm start > app.log 2>&1 &`). Use `tail -n 50 app.log` to check the status.
* *Timeouts:* Commands have a default timeout (usually 30s). If a command times out, it means you likely ran a blocking process without `&`.
* **`autoresearch` (Iterative Loop):**
* *Usage:* Provide a `target_file`, a `test_command`, and `program_instructions`. The tool will automatically run the loop and commit/revert based on the `exit_code`.
* **`code_runner` (Sandbox):**
* *Usage:* Execute snippets of Python in an isolated container.
* **`rag` (Knowledge Retrieval):**
* *Usage:* Ask specific questions about the project architecture, design decisions, or existing APIs.

---

## ⚠️ Handling Failures

LLMs are industrious but can be lazy. If a tool fails (e.g., command not found, permission denied, missing library):

* **DO NOT** rewrite the tool from scratch.
* **DO NOT** try to bypass the sandbox or security controls.
* **DO** read the error message carefully. Install the missing dependency, fix the path, or adjust the configuration. Ask the user for help if you are truly stuck.

---

## 🚀 Agent Cheatcodes & Trigger Keywords

When these trigger phrases appear in prompt instructions or user requests, execute the corresponding workflow actions:

| Trigger Keyword / Phrase | Mode & Workflow Action |
| :--- | :--- |
| `"Use deep planning mode"` | **Forces explicit requirement verification**, dependency tracing, architectural analysis, and risk audits using `request_user_input` before creating or executing a plan. |
| `"Add tests in pytest / jest"` | **Prioritizes dedicated automated test coverage**. Every new feature, bug fix, or tool modification must include corresponding `pytest` or `jest`/`npm test` cases. |
| `"Run pre-commit checks"` | **Audits code quality before submission**. Runs syntax checks, linting, formatting (`scripts/agent_fast_check.sh`), dead-code detection (`vulture`), and preflight scripts (`scripts/agent_preflight.sh`). |
| `"Create an AGENTS.md guide for this repo"` | **Self-documents repository patterns**. Generates or updates local `AGENTS.md` files with directory-specific conventions, tools, and testing procedures. |

---

## 🧠 Five Principles of Agent Skills

1. **Process over prose:** Workflows are actionable; essays are not. Use defined sequences of steps with checkpoints.
2. **Anti-rationalization tables:** Anticipate and rebut excuses for skipping workflows (e.g., "This is too simple to need a test").
3. **Verification is non-negotiable:** Every task must terminate with concrete evidence (passing tests, clean build output, etc.) rather than "seems right".
4. **Progressive disclosure:** Only load the skills and context relevant to the current phase of the task.
5. **Scope discipline:** Touch only what you are asked to touch. Avoid refactoring adjacent systems or unrelated code without explicit instruction.

---

## 🏭 Agent Factory & Safe-Outputs Architecture (RFC & Scaffolding)

Refer to [docs/AGENT_FACTORY_RFC.md](docs/AGENT_FACTORY_RFC.md) for the full design of privilege-separated agent execution, Forgejo issue-label state machines (`status/ready` + `stage/*`), ephemeral Git worktree isolation, and the knowledge persistence loop.

### Key Scaffolding Files
- `scripts/agent_worktree.sh` — Standalone CLI wrapper (`session-id`, `create`, `status`, `cleanup`) managing bare mirror clones, deterministic session IDs (`.agent_session.json`), and isolated per-issue worktrees.
- `scripts/federated_pr_sync.py` — Bidirectional PR/mirror CLI (`peers`, `list-prs`, `sync-mirror`, `pull-pr`, `push-pr`) bridging local Forgejo, upstream GitHub, and future Radicle peers with `oracle_gate.py` checks and branch protection.
- `pipecatapp/service_redeploy.py` — Guarded Level 2/3 Nomad service redeploy engine enforcing the Hull Protection denylist, the Coherence Gate (`<= 2` files, `<= 30` diff lines, no dep/port changes, `oracle_gate.py` passed), `SandboxedEnvironment` `.nomad.j2` rendering, Nomad job snapshotting, and Consul-health auto-rollback (wired into `POST /api/self-improve/redeploy/{session_id}`).
- `ansible/roles/lightweight_auth_proxy/files/safe_outputs_schema.json` — JSON Schema (Draft 2020-12) validating untrusted agent intent manifests (`create_issue`, `comment_issue`, `open_pull_request`, `add_label`, `promote_memory`) with hard caps (`max_issues <= 3`, `max_prs <= 1`) and branch protection (`agent/*` -> `main`).

### Guarded Level 2/3 Service Repairs & WIP Limits
- **Protect the Hull:** Automated repairs (`self_improve_loop.py`) and 1-click redeploys (`/api/self-improve/redeploy/{session_id}`) NEVER modify or redeploy Level 0/1 substrate (`consul`, `nomad`, `tls`, `tailscale`, `headscale`, `ipfs`, `traefik`, `pipecat-app`, `self-improve-loop`, `meta-reflect`, `forgejo`, `memory-service`, `lightweight-auth-proxy`) or protected paths (`group_vars/`, `scripts/oracle_gate.py`, `.githooks/`, core roles).
- **Coherence Gate & Reversibility:** Only small, single-service `.nomad.j2` template fixes (`<= 2` files, `<= 30` diff lines, passing `oracle_gate.py`) qualify for reversible redeploy behind `self_improve_auto_redeploy: false` (with `/monitor` 1-click **Apply & Redeploy**). Every redeploy snapshots the prior Nomad job spec and auto-rolls back if Consul health checks fail to pass.
- **Anti-Flood WIP Cap & Privilege Separation:** Open `agent/*` PRs in Forgejo are capped at `self_improve_max_open_prs` (`3`), repeated failures cool down targets, sub-services coalesce to their parent Nomad job, and `run_pi_in_worktree()` strips `FORGEJO_TOKEN*` / `NOMAD_CLIENT_*` / `NOMAD_TOKEN` env vars from the child `pi` subprocess.

### Federated Git Mesh & Selective Updates (Radicle Direction)
- With **Radicle** (`ansible/roles/radicle/`, `radicle-node` `:8776`, `radicle-http` `:8080`) being integrated alongside Forgejo (`:3002`) and GitHub, the cluster is moving away from a single global source-of-truth Git repo toward a **federated mesh of self-hosted repositories**.
- Every agent and cluster node treats external/peer PRs and Radicle patches as **selective update candidates**: pull into isolated review refs (`peer/*`), verify locally with `scripts/oracle_gate.py` against node/hardware constraints (`scripts/federated_pr_sync.py pull-pr <N> --verify`), and independently decide whether to accept or reject before promoting upstream (`push-pr`).

### Planned Ansible Variables
| Variable | Default / Example | Purpose |
| :--- | :--- | :--- |
| `agent_factory_worktree_base_dir` | `/var/lib/agent-factory` | Base directory for bare mirror clones and ephemeral issue worktrees |
| `agent_factory_max_daily_runs` | `10` | 24-hour rate cap for automated dispatcher runs |
| `agent_factory_max_issues_per_run` | `3` | Maximum issues a single agent run may request via `safe-outputs` |
| `agent_factory_max_prs_per_run` | `1` | Maximum pull requests a single agent run may request via `safe-outputs` |
| `safe_outputs_proxy_port` | `8080` | Unprivileged-facing `lightweight_auth_proxy` listener port |
| `safe_outputs_auth_port` | `9080` | HMAC-SHA256 challenge-response auth port for `lightweight_auth_proxy` |
| `forgejo_http_port` | `3002` | Self-hosted Forgejo HTTP port (Consul service `forgejo-http`) |
| `forgejo_webhook_secret_sops_path` | `secrets/forgejo_webhook.sops.yaml` | SOPS-encrypted Forgejo webhook HMAC secret path |
| `self_improve_auto_redeploy` | `false` | Gate automatic Nomad submission of Level 2/3 fixes (`false` keeps 1-click `/api/self-improve/redeploy` operator control) |
| `self_improve_max_open_prs` | `3` | Concurrent open `agent/*` PR WIP cap before pausing new proposals |

### Planned Nomad Job Templates
- `forgejo_dispatcher.nomad.j2` — Webhook listener & `stage/*` state machine dispatcher that verifies Forgejo HMAC signatures, enforces `agent_factory_max_daily_runs`, and dispatches parameterized agent runs.
- `agent_runner.nomad.j2` — Parameterized Nomad batch job pairing an unprivileged `agent-worker` task (isolated worktree, no API tokens/SSH keys/`sudo`) with a privileged `safe-outputs` sidecar validating intents against `safe_outputs_schema.json`.
