# Best Practices and Development Guidelines

This document serves as the ground-truth reference for architectural boundaries, structural conventions, and specific development rules across the repository. It is primarily designed to guide autonomous agents and human developers, ensuring consistency and preventing regressions across complex, multi-language cluster deployments.

---

## 1. Project Structure

The repository is a hybrid monorepo consisting of Ansible playbooks, Rust systems programming, Python backends, and cluster configuration. Key directories include:

*   **/ansible:** Contains playbooks, roles, and templates for cluster provisioning (Nomad, Consul, Docker, networking).
    *   *Rule:* All application port assignments must be centrally defined in `group_vars/all.yaml` (e.g., `pipecat_port: 8007`) to prevent collisions. Nomad job network stanzas must explicitly use these variables with `static = {{ port_var }}`.
*   **/pipecatapp:** The core Python service orchestrating the AI workflow engine (`TwinService`).
    *   *Rule:* When adding new Python modules or subdirectories here, explicitly append them to the `ansible.builtin.copy` tasks list in `ansible/roles/pipecatapp/tasks/main.yaml` (omitting tests).
*   **/colibri_io_uring:** The Rust-based prototype for high-performance SSD-to-VRAM streaming and `StreamingMoeLayer`.
    *   *Rule:* Project-specific task tracking for the Colibri prototype is maintained in `colibri_io_uring/TODO.md` rather than the repository root.
*   **/scripts:** Utility scripts for cluster management, cleanup (`cleanup.sh`, `clean_caches.sh`), cache deduplication (`dedup_venvs.py`), and pre-flight agent checks.
*   **/command_deck:** Contains clients and benchmarks for interaction, such as the `personaplex_client.py` websocket client for real-time audio capture and latency benchmarking.
*   **/tests:** Standardized unit tests (`tests/unit/`).

---

## 2. Core Architectural Principles

*   **Workflow Autonomy:** In the `pipecatapp` workflow engine, tools are managed dynamically. The `ToolExecutorNode` supports per-node configuration of tool autonomy via `autonomous_tools` and `requires_approval_tools` in workflow YAMLs.
*   **Routing and Escalation:** `DynamicSupervisorNode` handles dynamic routing by evaluating sub-agent execution against prompts, directing to `pass_route` or `escalate_route` based on an LLM judge.
*   **Agent-as-Ledger-Clerk Pattern:** The fuzzy semantic router (the agent) acts as a clerk writing deterministic commitments into an underlying REA (Resource/Event/Agent) ledger. Ephemeral UI/interaction state should be treated as an "intent scratchpad", while explicit actions form the "commit boundary" that writes to the verifiable ledger.
*   **Fuzzy Proposes, Deterministic Disposes (Dual-Speed Execution):** Un-grounded latent space search by frontier models drifts and hallucinates. Grounded agents must use a verification loop (`git apply --check` -> `build` -> `test` -> `port check`) as the dispositive layer. The agent searches a constrained space bounded by deterministic observations.
*   **SEAL Loop Constraints:** Self-modifying agents must explore cheaply but gate every commit with deterministic checks. Autonomy scales with the verifiability of the task. Destructive operations, state exfiltration, and modifications to the sealed enclave must remain strictly human-in-the-loop.
*   **Hardware Agnosticism (Rust):** To support direct NVMe-to-VRAM streaming across vendors (NVIDIA, AMD, Intel), use a hardware-agnostic trait abstraction (e.g., `DirectVramStreamer`).
*   **Zero-Copy Memory (Rust):** For Rust-based I/O streaming engines (`colibri_io_uring`), utilize `posix_memalign` with `O_DIRECT` to achieve zero-copy kernel DMA into page-aligned host buffers. When bridging tensors via `candle_core` from raw `&[u8]` buffers, safely use `unsafe { buf.align_to::<T>() }` for zero-copy transmutation.
*   **PersonaPlex Integration:** Relies on `state_adapter.py` to translate structured XML/JSON simulation states into natural language.
*   **Rust Dependency Management:** Prefer `edition = "2021"` or avoid overly restrictive edge versioning in `Cargo.toml` to prevent dependency hallucination build issues. Ensure `moshi-core` and `colibri_io_uring` compile together without debugging unrelated third-party trait bound conflicts (e.g., `axum-server`).
*   **Python Execution:** When executing workflows via `WorkflowRunner`, use `runner.run(global_inputs)`, NOT `runner.run_async()`.

---

## 3. Hierarchy of Stability & Anti-Looping Rules

To eliminate the recurring cycle where agents repeatedly break cluster infrastructure (Nomad, Consul, IPFS, TLS) while attempting to fix application or tool-level bugs, all code modifications MUST respect the **Hierarchy of Stability**:

*   **Level 0: Substrate & Mesh Core (Consul, Nomad, Tailscale, IPFS Gateway/Daemon, TLS/Certs)**
    *   *Inviolable Guarantee:* Application-level or tool-level fixes MUST NEVER modify cluster substrate ports, bypass TLS certificates, or reconfigure Nomad/Consul service blocks.
    *   *Fixed Infrastructure Ports:* Consul (`8500`), Nomad (`4646`), IPFS Gateway (`8092`), IPFS API (`5001`), Pipecat App (`8007`).
    *   *Health Check Rule:* Infrastructure health check targets (e.g., `/health`, `/api/status`) must NEVER be exposed to the wider mesh network. They must either utilize Consul's native authenticated mTLS checks or bind strictly to the local loopback interface (`127.0.0.1`) where the local Consul agent can scrape them securely without exposing topology or status to the Tailscale/Headscale network.
*   **Level 1: Core Runtime (`pipecatapp` Service Layer)**
    *   *Startup Budget:* Must initialize and pass Nomad health checks in under 3 seconds using < 300MB RAM.
    *   *Lazy Tool Loading:* Eager static imports of tools or heavy libraries (PyTorch, Playwright, OpenCV, Faiss) in `agent_factory.py` or `web_server.py` are strictly prohibited. All tools must be registered in `TOOL_CLASS_MAP` and imported on-demand.
    *   *Fault Tolerance:* External service dependencies (Consul KV, Whisper/Wyoming audio models) must have retry loops with fallbacks (e.g., text mode fallback if audio STT models are absent, default config fallback if Consul KV is briefly unreachable).
*   **Level 2: Background Services & Distributed Tool Layer (`tool_server`)**
    *   *Isolation:* Heavy tools (RAG, Docker code execution, WASM runner, Ansible executor) must run out-of-process via `tool_server` or separate Nomad batch jobs to protect Level 1 memory limits.
*   **Level 3: Experimental & Workflow Extensions (Tangle UI, VR Visualizer, Obsidian Gardener)**
    *   *Additive Degradation:* Experimental features must degrade gracefully. An unconfigured or missing experimental component must never prevent Level 0 or Level 1 from booting or passing health checks.

---

## 4. Security Guidelines

*   **Zero-Tolerance for TLS/SSL Bypasses:** Agents must never use arguments like `validate_certs: no` (Ansible), `--insecure` / `-k` (cURL), `verify=False` (Python/Requests), or `NODE_TLS_REJECT_UNAUTHORIZED=0` (Node.js). Fix the root cause (trust infrastructure, SANs).
*   **Defense in Depth:** Web applications (e.g., Uvicorn) must natively serve HTTPS at the application layer using internal CA certificates (injected via Nomad `template` blocks utilizing Consul/Vault PKI with short TTLs, e.g., 24 hours, with automatic rotation and service reloading). Python scripts must explicitly trust the internal CA.
*   **Tailscale / Headscale Mesh Security:** All automated (Ansible) and day-to-day Headscale pre-auth keys must be **ephemeral (single-use)** and dynamically generated. Static, cluster-wide reusable keys are strictly forbidden to prevent lateral movement.
*   **Consul KV Privilege Escalation Prevention:** Agents and applications interacting with Consul KV must be assigned strictly scoped Consul ACL tokens. Write operations are restricted strictly to the service's own namespace/prefix (e.g., `pipecatapp/*`). Reading global configurations is permitted, but global write operations are strictly forbidden.
*   **USB Break-Glass Key:** Maintained via `scripts/imprint_usb_keychain.sh`, generated with `tag:usb-bootstrap`, monitored via `scripts/alert_usb_bootstrap_usage.sh`, and revocable. Break-glass mechanisms must rely on hardware tokens requiring physical user presence (e.g., YubiKey touch policies or FIDO2 hardware challenge encryption) rather than static unencrypted keys on a FAT32 drive, preventing compromised hosts from silently harvesting bootstrap credentials.
*   **Multi-Swarm RAMOS Enrollment Gate:** Keep PXE RAMOS images swarm-agnostic with no embedded credentials. Automated enrollment requires a physical key + encrypted `keychain_bundle.tar.gz.fido2.enc` carrying a matching `swarm_id` (decrypted strictly into tmpfs `/run/cluster_keys`, mode `0700`, and cleaned up on exit). Without a verified key, `ramos-enroll-gate` fails closed to `MANUAL_REQUIRED` (human or SSH agent provisioning only).
*   **Ban Dynamic Python Evaluation:** The `PostProcessorNode` must NEVER use `eval()`, `exec()`, or dynamic expression evaluation on LLM-generated output. String formatting and interpolation must use strict sandboxed templating (e.g., `jinja2.sandbox.SandboxedEnvironment` or `string.Template` without access to Python built-ins). Any complex dynamic Python execution must be fully delegated to the Level 2 isolated `tool_server` container/WASM runtime.

---

## 5. Development & Testing Practices

*   **Environment Setup:** Initialize virtual environments with `uv venv` and install via `uv pip install -r pipecatapp/requirements.txt`. System dependencies (e.g., `portaudio19-dev` for `pyaudio`) must be installed first.
*   **Test Location & Imports:** Unit tests must reside in `tests/unit/`. Run internal package tests using PYTHONPATH correctly (e.g., `PYTHONPATH=$(pwd):$(pwd)/pipecatapp uv run pytest <test_file>`).
*   **Mocking:** Use standard library `unittest.mock.patch` (`AsyncMock` or `MagicMock`). Do NOT introduce external libraries like `pytest-httpx` or `pytest-mock`.
*   **Mocking `asyncio.wait_for`:** When mocking functions wrapped inside `asyncio.wait_for`, mock `asyncio.wait_for` to return the target directly and mock the inner function as a synchronous `MagicMock` to prevent `RuntimeWarning`.
*   **Pre-flight Checks:** Always run `scripts/agent_preflight.sh` or `scripts/agent_fast_check.sh` before submission. `AGENTS.md` mandates that all linters (`npm run lint`), `vulture` dead-code scans, and tests (`pytest`) must pass.
*   **Local Configuration:** Ensure `~/.config/pipecat/` exists when running tests like `test_app_hybrid.py`.
*   **LLM Configuration:** Passed dynamically via `--llm-config` command-line argument as JSON strings in reflection pipelines.

---

## 6. Infrastructure & Deployment Rules

*   **Nomad/Consul Raft Quorum:** Dynamically set `bootstrap_expect` to `{{ groups['controller_nodes'] | length }}`.
*   **Mesh Node Discovery:** Nomad/Consul configurations must populate their `retry_join` lists with ALL controller node IPs using `groups['controller_nodes']` (not just a single primary).
*   **Consul Retries (Ansible):** Wrap write operations (e.g., PUT requests to Consul) with retry logic (`retries: 6`, `delay: 10`) to handle 500 'No cluster leader' errors during early Raft leader elections.
*   **Parsing Consul Errors:** Always combine `stdout` and `stderr` when parsing errors in Ansible. If 'ACL bootstrap no longer allowed' occurs, dynamically extract the reset index from logs, write to `acl-bootstrap-reset`, and restart Consul before retrying.
*   **Ansible `uv pip install`:** Explicitly set `UV_CACHE_DIR` to a managed temp directory (e.g., `/var/tmp/ansible_pip_build/uv_cache`) to prevent 'No space left on device' errors in constrained home directories.
*   **Systemd Services:** When using `ansible.builtin.systemd` to start/enable a service immediately after copying a unit file, ALWAYS include `daemon_reload: yes` to prevent EBUSY errors. When forceful termination is needed, ensure the `.service` file is removed/disabled and `daemon-reload` is executed before `pkill`ing the process to prevent instant respawning.
*   **IPFS Caching & Cleanup:** If tasks like 'Warm up IPFS gateway cache' fail with 504 Gateway Timeout, increase `retries` (e.g., to 30). For cleanup, explicitly run `scripts/ipfs_cleanup.sh` to unpin orphaned objects since `ipfs repo gc` alone is insufficient.
*   **System Cleanup:** `--system-cleanup` in `bootstrap.sh` heavily relies on `scripts/cleanup.sh`, `scripts/clean_caches.sh` (clears large caches like `~/.cache/pip`, `~/.npm/_cacache`), and `scripts/dedup_venvs.py` (hardlinking `.so` files across venvs).
*   **FastAPI & Uvicorn:** Preferred stack for backend HTTP services in the cluster.
*   **Git Integrations:** When adding large external repositories (e.g., `moshi`), remove the internal `.git` folder and use a whitelist `.gitignore` approach (e.g., ignoring `moshi/*` but allowing `!moshi/rust/`) to avoid tracking artifacts.
*   **Local Backend Debugging:** The `ARCHIVIST_PORT` defaults to `8008` in bash scripts and Python services for local testing without Nomad's dynamic port allocation.