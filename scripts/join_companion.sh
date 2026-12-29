#!/bin/bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TIER="companion_mesh"
MACHINE_ID="$(hostname)"
CLUSTER_HOST=""
HEADSCALE_URL=""
AUTH_KEY=""
DRY_RUN=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --tier) TIER="$2"; shift 2 ;;
        --machine-id) MACHINE_ID="$2"; shift 2 ;;
        --cluster-host) CLUSTER_HOST="$2"; shift 2 ;;
        --headscale-url) HEADSCALE_URL="$2"; shift 2 ;;
        --auth-key) AUTH_KEY="$2"; shift 2 ;;
        --dry-run) DRY_RUN=true; shift ;;
        -h|--help)
            echo "Usage: $0 [--tier companion_mesh|companion_lan] [--machine-id <name>] [--cluster-host <ip>] [--headscale-url <url>] [--auth-key <key>] [--dry-run]"
            exit 0
            ;;
        *) echo "Unknown arg: $1" >&2; exit 1 ;;
    esac
done

if [[ -z "$CLUSTER_HOST" ]]; then
    if [[ "$TIER" == "companion_mesh" ]]; then
        CLUSTER_HOST="100.64.0.1"
    else
        CLUSTER_HOST="192.168.1.216"
    fi
fi

echo "Configuring companion machine '${MACHINE_ID}' (tier=${TIER}, cluster_host=${CLUSTER_HOST}, dry_run=${DRY_RUN})"
if [[ "$DRY_RUN" == true ]]; then
    exit 0
fi

if [[ "$TIER" == "companion_mesh" ]] && command -v tailscale >/dev/null 2>&1; then
    TS_ARGS=(up --accept-routes)
    [[ -n "$HEADSCALE_URL" ]] && TS_ARGS+=(--login-server "$HEADSCALE_URL")
    [[ -n "$AUTH_KEY" ]] && TS_ARGS+=(--authkey "$AUTH_KEY")
    sudo tailscale "${TS_ARGS[@]}"
fi

"${REPO_ROOT}/.venv/bin/python" - <<PY
import json, os
from pipecatapp.federation_profile import MachineTier, default_loki_omega_profile, save_machine_profile

prof = default_loki_omega_profile(os.path.expanduser("~"))
prof.machine_id = "${MACHINE_ID}"
prof.tier = MachineTier("${TIER}")
prof.cluster_host = "${CLUSTER_HOST}"
prof.cluster_api_url = "http://${CLUSTER_HOST}:8007"
prof.cluster_ssh_target = "root@${CLUSTER_HOST}"
save_machine_profile(prof)

mcp_entry = {
    "command": "${REPO_ROOT}/.venv/bin/python",
    "args": ["${REPO_ROOT}/scripts/cluster_partner_mcp.py"],
}
for cfg_path, extra in (
    (os.path.expanduser("~/.pi/agent/mcp.json"), {"exposure": "direct", "description": "Pipecat Cluster Partner MCP"}),
    (os.path.expanduser("~/.gemini/config/mcp_config.json"), {"disabled": False}),
):
    os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
    data = json.load(open(cfg_path)) if os.path.isfile(cfg_path) else {}
    data.setdefault("mcpServers", {})["cluster-partner"] = {**mcp_entry, **extra}
    json.dump(data, open(cfg_path, "w"), indent=2)
PY

bash "${REPO_ROOT}/scripts/install_companion_systemd.sh"
echo "✅ Companion '${MACHINE_ID}' enrolled (${TIER})."
