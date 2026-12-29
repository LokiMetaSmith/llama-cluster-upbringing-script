# Household & Development Partner Architecture

The **Household & Development Partner** turns the Pipecat cluster from passive infrastructure into an ambient, self-expanding partner that manages household files without duplicate copies, learns passively from daily work, tracks home/workstation context, and supercharges local coding sessions (`pi` and Antigravity).

## 1. Per-Machine Federation Tiers (`pipecatapp/federation_profile.py`)

Each machine configures its participation tier in `~/.config/pipecat-companion/machine.yaml`:

- **`autonomous_swarm`**: Cluster servers (`pipecat`, `pipecat-1-worker`, `pipecat-18n693`, `pipecat-jawhaw`) managed 100% by Nomad, Consul, and SeaweedFS.
- **`companion_lan`**: Desktop/gaming workstations (default for `loki-omega`). Runs strictly in user-space with zero Nomad workload scheduling, communicates over LAN HTTPS/SSH, and pauses sync/indexing when gaming/GPU workloads (`valheim`, `steam`, `gamescope`, `proton`) are active.
- **`companion_mesh`**: Roving development laptops joined to the Headscale/Tailscale `100.64.0.x` overlay as non-schedulable nodes for remote cluster access.
- **`surgical_assisted`**: Time-bounded operator-granted repair lease (`grant_surgical_lease(ttl_minutes, issue)`) allowing targeted cluster intervention on a personal machine until expiration or revocation.

### Local-First Inference & Cloud Token Quota

- `cloud_token_daily_quota` defaults to **`0`** (100% local inference).
- Fast classification and triage route to the Strix Halo XDNA2 NPU (`http://192.168.1.229:52625/v1`, `qwen3.5:2b`), while heavy coding/synthesis routes to the Strix Halo iGPU (`http://192.168.1.229:8080/v1`, `Qwen4-35B-A3B-UD-Q4_K_XL`) when idle.

## 2. Single-Copy HouseholdVault & Multi-View POSIX Trees (`pipecatapp/household_vault.py`)

- **Content-Addressed Storage (CAS):** Every file is hashed once (`SHA-256`) into `objects/<sha[:2]>/<sha>` and replicated to SeaweedFS (`/mnt/seaweedfs/household/<user>/objects/`, `010` replication across two nodes).
- **SQLite Metadata Catalog:** `catalog.sqlite` (WAL mode) tracks category, author, title, project, tags, access frequency, and origin paths.
- **Multi-View POSIX Projections (`~/HouseholdVault/views/`):** Materializes simultaneous directory trees (`by-category`, `books-by-author`, `app-library`, `by-project`, `by-usage`) pointing at the single CAS object store with zero duplicate copies.
- **Reversible Offloads:** Supports `approval_digest`, `symlink_stub`, and `clean_move` policies per folder (`FolderPolicy`). Every move records a `move_journal` entry reversible via `scripts/household_vault_cli.py undo <journal_id>`.

## 3. "Learn by Watching" Observer & Two-Speed Capability Expansion

- **Ambient Observer (`pipecatapp/ambient_observer.py`):** Passively watches git commits and post-agent human hand-edits, `~/.pi` and Antigravity session friction, filesystem activity, redacted shell command n-grams, and workstation focus/gaming state. All text passes through `pipecatapp.security._redact_cached` and sensitive-path denylists.
- **Continual Partner Loop (`pipecatapp/household_partner.py`):** Combines World Model state (including auto-discovered MQTT `zigbee2mqtt/+`, `homeassistant/#`, and `telemetry/federated/+` devices), Vault statistics, and Observer proposals into a non-intrusive `PartnerDigest` (`GET /api/partner/digest`), suppressing desktop notifications during `gaming` or `deep_focus`.
- **Two-Speed Self-Expansion:**
  - `sandboxed_readonly`: Verified by AST safety audit + isolated `pytest` and activated immediately under `~/.config/pipecat-companion/dynamic_tools/` (reversible via `disable_dynamic_capability`).
  - `core_privileged`: Queued to `.agent-factory/capability_backlog.jsonl` for `scripts/self_improve_loop.py` to implement in an isolated worktree, verify with `scripts/oracle_gate.py`, and open a Forgejo PR.

## 4. MCP Integration (`scripts/cluster_partner_mcp.py`)

Registered as `"cluster-partner"` in `~/.pi/agent/mcp.json` and `~/.gemini/config/mcp_config.json`, exposing `partner_session_digest`, `vault_catalog_and_views`, `watch_and_learn_scan`, `promote_synthesized_capability`, `run_dynamic_capability`, `disable_dynamic_capability_tool`, `synthesize_capability_from_observations`, `swarm_offload_dev_task`, and `federation_profile_control`.

## 5. Phase 2 Automation, FUSE Views & Notification Bridges

- **Virtual Multi-View FUSE (`pipecatapp/household_vault_fuse.py`):** Exposes `by-category`, `books-by-author`, `app-library`, `by-project`, and `by-usage` over `libfuse3`/`mfusepy` (with `materialize_views()` symlink fallback) and increments usage counters on read.
- **Workstation Companion Timer (`scripts/pipecat_companion_daemon.py`, `scripts/install_companion_systemd.sh`):** Runs every 10 minutes via `systemd --user` (`pipecat-companion.timer`), auto-pauses during gaming, syncs CAS objects to SeaweedFS, and posts heartbeats to `POST /api/partner/federation/heartbeat`.
- **Safe Staged Offloads (`scripts/household_vault_cli.py`):** `stage-offloads` ranks aged large files in `offload_staging` without modifying local paths; `apply-staged` replicates to SeaweedFS, verifies remote `sha256sum`, and records reversible `move_journal` entries.
- **Dev Laptop Onboarding (`scripts/join_companion.sh`):** Enrolls roving laptops as unschedulable `companion_mesh` nodes over Tailscale/Headscale.
- **Local-First Synthesizer & Bridges (`pipecatapp/capability_synthesizer.py`, `pipecatapp/partner_notifications.py`):** Synthesizes tools via local Strix Halo (`cloud_token_daily_quota=0`) and dispatches focus-aware alerts to Matrix, Discord, Telegram, Home Assistant, and Desktop (`POST /api/partner/notify`).

## 6. Phase 3 Full-Text Knowledge Index, Swarm Dev Runner & Mission Control UI

- **SQLite FTS5 Content Search & Idempotent Paperless Routing (`pipecatapp/household_vault.py`):** Indexes secret-redacted text/notes/code (`<= 512 KB`) into `vault_fts` (`search-content`) and routes tagged receipts/manuals once via `routed_destinations` (`route-paperless`).
- **Distributed Swarm Dev Runner (`pipecatapp/swarm_dev_runner.py`):** Runs parallel cluster checks (`parallel_fanout`) and isolated remote worktree `pytest` (`remote_pytest`), with automatic backlog completion tracking in `scripts/self_improve_loop.py`.
- **Mission Control `Household Partner` Tab (`pipecatapp/static/monitor.html`):** Live dashboard for federated companions, HouseholdVault CAS stats, Partner Digest, and capability backlog queueing (`POST /api/partner/backlog`).

## 7. Walk-Up `http://swarm.local` Portal, PC Self-Validation & Graceful Downgrade

- **`swarm.local` mDNS & LAN Port 80 Bridge (`ansible/roles/swarm_portal/`):** Publishes `swarm.local` via `avahi-daemon` and binds `swarm-lan-portal.service` strictly to the host's LAN IPv4 `:80` (forwarding `/` to `/portal` on `:8007` without colliding with Traefik on `100.64.0.1:80`).
- **Walk-Up Portal (`pipecatapp/static/portal.html`, `/portal`, `/onboard`):** Shows network-zone and auth-filtered accessible cluster apps, live browser + 7-point host PC self-validation (`scripts/validate_companion_pc.py`, `POST /api/onboard/report`), 1-line HTTP installers (`/api/onboard/install.sh`) for `companion_mesh`, `companion_lan`, `mcp_only`, `surgical_assisted`, and `autonomous_swarm`, and graceful downgrade/removal (`/api/onboard/downgrade.sh`, `scripts/downgrade_companion.sh`, `POST /api/onboard/deregister`).

## 8. Shared Multi-Machine Vault, 1-Paste Mesh Key, Writable FUSE & Coding Arena

- **Shared Multi-Machine Catalog (`ClusterVaultRegistry`):** Companion daemons push `export_catalog_snapshot()` to `POST /api/vault/catalog/sync` and execute operator-approved offloads/undos from `GET /api/vault/offload-intents/{machine_id}` (`http://swarm.local/portal` search + 1-click offload).
- **1-Paste Mesh Join + Root CA (`POST /api/onboard/mint-key`, `GET /api/onboard/ca.pem`):** Mints a 15-minute single-use Headscale pre-auth key and embeds Cluster Root CA trust setup directly into `/api/onboard/install.sh`.
- **Writable Multi-View FUSE (`pipecatapp/household_vault_fuse.py`):** Supports `mkdir`, `rmdir`, and `mv` (`rename`) across virtual view directories (`by-category`, `books-by-author`, `by-project`, `app-library`) to re-tag `catalog.sqlite` in place while keeping CAS file bytes immutable.
- **Swarm Coding Arena (`pipecatapp/swarm_coding_arena.py`):** Races two local Strix Halo models (`Qwen4-35B` vs. `Devstral-24B`, 0 cloud tokens) in isolated temporary git worktrees against `pytest` + `compileall`.
