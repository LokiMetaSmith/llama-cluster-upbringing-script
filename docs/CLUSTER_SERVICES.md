# Cluster Services Reference

## security-agent

The **security-agent** (`ansible/roles/security_agent/`) is a lightweight log anomaly detection and alert-signing service running on the cluster.

- **Log ingestion:** Listens for incoming log streams on TCP port `9000` (`TCP_LISTEN_PORT`) and connects to the cluster MQTT broker (`mqtt.service.consul:1883`, with optional TLS client certificates from `/etc/nomad.d/tls/`).
- **Anomaly detection:** Tracks log volume over time windows using PyOD's Isolation Forest (`IForest`) model (`pyod`, `numpy`, `scikit-learn`, `scipy`) to detect anomalous spikes or drops.
- **Cryptographic alert signing:** Deterministically signs alert payloads with an ECDSA `SECP256R1` private key (`cryptography` library, configured via `ATPROTO_PRIVATE_KEY_HEX` and `ATPROTO_DID`, defaulting to `did:plc:security_agent`).

## homebox

**Homebox** (`ansible/roles/homebox/`) is the cluster's self-hosted home and lab asset inventory manager.

- **Runtime & Port:** Runs `ghcr.io/sysadminsmedia/homebox:latest` via Nomad's `containerd-driver` on static HTTP port `7745` (`homebox_port`), with a `/api/v1/status` HTTP health check.
- **Storage & Migration:** Uses SQLite with WAL mode (`HBOX_STORAGE_SQLITE_URL=/data/homebox.db?_pragma=busy_timeout(10000)&_pragma=journal_mode(WAL)`) backed by the shared SeaweedFS Nomad host volume `seaweedfs_homebox_data` (`/mnt/seaweedfs/homebox_data`), allowing Nomad spread scheduling across cluster nodes.
- **Ingress:** Registered in Consul as `homebox` with Traefik routing (`homebox.<cluster_domain>`) protected by `authentik@file` middleware.

## celld and minio

**celld** and **MinIO** (`ansible/roles/celld/`) provide distributed Deno cell execution backed by S3-compatible object storage.

- **celld:** Deployed as a Nomad `system` job (`ghcr.io/denoland/celld:latest`) on worker nodes (`meta.node_tier != core`), listening on port `8084` (`celld_port`) with internal port `8087` (`celld_internal_port`) and a TCP health check. Persists cell state in `s3://celld-cells` on MinIO.
- **minio:** Runs `cgr.dev/chainguard/minio:latest` on API port `9002` (`minio_api_port`, health check `/minio/health/live`) and console port `9091` (`minio_console_port`), backed by the `unified_fs` host volume. A `mc` poststart task (`minio-client`) automatically creates the `celld-cells` bucket.

## e2a

**e2a** (`ansible/roles/e2a/`) is an Email-to-Agent bridge that receives SMTP messages and exposes HTTP/webhook APIs for agent workflows.

- **Runtime & Sidecar:** Runs `ghcr.io/tokencanopy/e2a:latest` alongside a `postgres:16.0-alpine` prestart sidecar on port `5433`, persisting data in `{{ nomad_volumes_dir }}/e2a/data`.
- **Services & Health:** Registers `e2a` (dynamic HTTP port, `/api/health` check, Traefik HTTPS router `e2a.<cluster_domain>`) and `e2a-smtp` (dynamic SMTP port, Traefik TCP router).

## traceway

**traceway** (`ansible/roles/traceway/`) provides distributed tracing and execution analytics backed by DuckDB.

- **Runtime & Storage:** Runs `ghcr.io/tracewayapp/traceway:duckdb` on static HTTP port `8082` (`traceway_port`) with a `wait-for-traefik` prestart check and persistent `traceway` host volume mounted at `/data`.
- **Health & Ingress:** Checked via HTTP `/health` and exposed via Traefik HTTPS at `traceway.<cluster_domain>`.

## statsping

**statsping** (`ansible/roles/monitoring/templates/statsping.nomad.j2`) is an uptime monitoring and status-page service.

- **Runtime & Storage:** Runs `statping/statping:latest` on static HTTP port `8088` (`statsping_http_port`) using SQLite (`DB_CONN=sqlite`) stored in `{{ nomad_volumes_dir }}/statsping`, checked via HTTP `/health`.

## opengist

**opengist** (`ansible/roles/opengist/`) is a self-hosted Git-backed snippet and pastebin service.

- **Runtime & Storage:** Runs `ghcr.io/thomiceli/opengist:1.12` with `/opt/opengist/data` mounted at `/opengist` (`UID=1001`, `GID=1001`).
- **Services & Ports:** Exposes `opengist-http` on port `6157` (HTTP `/` health check, Traefik `opengist.<cluster_domain>` behind `authentik@file`) and `opengist-ssh` on port `2222` (TCP health check for Git-over-SSH).

## world-model-service and LocalWorldModel

The cluster **World Model** (`pipecatapp/local_world_model.py`, `pipecatapp/mqtt_world_model_client.py`, and `ansible/roles/world_model_service/`) models rooms/locations, occupants, infrastructure devices, and live cluster compute/service state.

- **LocalWorldModel:** Loads static definitions from `ontology.yaml`, polls Nomad over mTLS (`/v1/nodes`, `/v1/node/<id>`, `/v1/client/stats`, `/v1/allocations`) and Consul (`/v1/health/state/any`), and publishes fire-and-forget telemetry snapshots (`telemetry/nodes/<node>/stats`, `telemetry/cluster/summary`) to the MQTT TLS broker (`100.64.0.1:8883`).
- **world-model-service:** FastAPI service registered in Consul as `world-model-api` (dynamic HTTP port, `/health` and `/state` and `/dispatch-job`), subscribing to `#` on MQTT TLS (`:8883`) to aggregate live sensor and node telemetry.
- **API & Tool Access:** `MQTTWorldModelClient` discovers `world-model-api` via Consul (with `X-Consul-Token`) and merges live MQTT telemetry with `LocalWorldModel` state, powering `GET /api/world-model/state`, `POST /api/world-model/refresh`, and `WorldModelTool` (`WORLD_MODEL_MODE=distributed|local`).

## tap-orchestrator

**tap-orchestrator** (`ansible/roles/tap_orchestrator/`) bridges physical RFID/NFC tag readers to cluster authentication and orchestration.

- **Runtime & Discovery:** Runs as a `raw_exec` FastAPI application (`/opt/tap_orchestrator/main.py`) pinned to `pipecat`, registered in Consul as `tap-orchestrator` with an HTTP `/docs` health check.
- **Auth Flow:** Subscribes to MQTT TLS (`:8883`) topics `tagreader/auth/success` and `tagreader/auth/failure`, integrating with Authentik OAuth2, Nomad, Consul, and Vault using `/opt/tap_orchestrator/config.yaml`.

## tool-server and mcp-server

**tool-server** (`ansible/roles/tool_server/templates/tool_server.nomad.j2`) and **mcp-server** (`ansible/roles/mcp_server/`) provide out-of-process Level 2 tool execution so heavy dependencies do not bloat `pipecat-app`.

- **Split Task Groups in `tool-server`:** Uses Nomad `spread` scheduling and resilient `512` MB IPFS/containerd `load-image` prestart hooks across four independent task groups:
  - `tool-server-core`: Static port `8006` (registered as `tool-server-core` and `tool-server-api`), mounts `cluster-infra` (RO), `seaweedfs_mcp_config`, a 1 GB tmpfs workspace, and `/var/run/docker.sock`.
  - `tool-server-browser`: Dynamic HTTP port running Playwright headless Chromium (`shm_size = 1 GB`).
  - `tool-server-rea`: Dynamic HTTP port running `app_rea:app` (Node.js 22 + Headless Ghidra reverse-engineering agent, 1–4 GB RAM).
  - `tool-server-vision`: Dynamic HTTP port running computer vision/OCR inference (`180s` check grace).
- **mcp-server:** Reuses `tool-server-core:local` on a dynamic HTTP port with `seaweedfs_mcp_config` and `cluster-infra` for external MCP clients.

## Unwired and Optional Ansible Roles

The following roles under `ansible/roles/` are intentionally not imported into the default `playbook.yaml` bringup and remain opt-in, experimental, or specialized:

- `benchmark_models`: On-demand LLM throughput/latency benchmarking scripts.
- `clamav`: Optional antivirus scanning daemon for uploaded/ingested files.
- `common-tools`: Legacy shared CLI utilities (superseded by `common_setup.yaml`).
- `ds4`: DualShock 4 controller input support for teleoperation/kiosk testing.
- `ipmi_fan_control`: Hardware IPMI fan curve daemon for rackmount nodes; writes `/var/lib/telegraf/ipmi_fan_metrics.prom`.
- `kittentts`: Experimental lightweight local TTS engine.
- `librarian`: Legacy document indexing worker (superseded by `archivist` / `paperless` / `docs_search.py`).
- `lightweight_auth_proxy`: HMAC-SHA256 `safe-outputs` sidecar validating untrusted agent intents (`safe_outputs_schema.json`).
- `nats`: Experimental NATS messaging bus alternative.
- `openworkers`: Experimental worker sandboxing runtime.
- `pollen`: Distributed prompt/task distribution experiment.
- `postgres`: Standalone Postgres role (app jobs such as `paperless-db`, `authentik`, and `e2a` currently embed their own Nomad Postgres tasks).
- `semantic_router`: Standalone semantic routing experiment (routing is integrated in `moe_gateway` and `pipecatapp`).
- `strix_halo`: Host-specific AMD Strix Halo NPU/GPU setup (`halo-agent.nomad.j2`).

