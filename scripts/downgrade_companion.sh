#!/bin/bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_TIER="standalone"
CLUSTER_URL=""
MACHINE_ID="$(hostname)"
DRY_RUN=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --target-tier) TARGET_TIER="$2"; shift 2 ;;
        --cluster-url) CLUSTER_URL="$2"; shift 2 ;;
        --machine-id) MACHINE_ID="$2"; shift 2 ;;
        --dry-run) DRY_RUN=true; shift ;;
        -h|--help)
            echo "Usage: $0 [--target-tier companion_lan|mcp_only|standalone] [--cluster-url <url>] [--machine-id <name>] [--dry-run]"
            exit 0
            ;;
        *) echo "Unknown arg: $1" >&2; exit 1 ;;
    esac
done

echo "Graceful downgrade: machine=${MACHINE_ID} -> target_tier=${TARGET_TIER} (dry_run=${DRY_RUN})"
if [[ "$DRY_RUN" == true ]]; then
    exit 0
fi

# 1. Warn on any active symlink_stub offloads before disconnecting FUSE/timers
if [[ -f "${HOME}/.local/share/household-vault/catalog.sqlite" ]] && [[ -x "${REPO_ROOT}/.venv/bin/python" ]]; then
    "${REPO_ROOT}/.venv/bin/python" - <<'PY' || true
import sqlite3, os
db = os.path.expanduser("~/.local/share/household-vault/catalog.sqlite")
conn = sqlite3.connect(db)
stubs = conn.execute("SELECT COUNT(*) FROM move_journal WHERE reverted = 0 AND strategy = 'symlink_stub'").fetchone()[0]
conn.close()
if stubs:
    print(f"Notice: {stubs} offloaded symlink_stub file(s) remain archived on SeaweedFS/Archive (use household_vault_cli.py undo <id> to hydrate).")
PY
fi

# 2. Step-down systemd units when moving to mcp_only or standalone
if [[ "$TARGET_TIER" == "mcp_only" ]] || [[ "$TARGET_TIER" == "standalone" ]]; then
    if command -v systemctl >/dev/null 2>&1; then
        systemctl --user disable --now pipecat-companion.timer pipecat-vault-fuse.service 2>/dev/null || true
    fi
    if mountpoint -q "${HOME}/HouseholdVault/mnt" 2>/dev/null; then
        fusermount3 -u "${HOME}/HouseholdVault/mnt" 2>/dev/null || fusermount -u "${HOME}/HouseholdVault/mnt" 2>/dev/null || true
    fi
fi

# 3. Update local profile & cleanly remove cluster-partner MCP hook on standalone
if [[ -x "${REPO_ROOT}/.venv/bin/python" ]]; then
    "${REPO_ROOT}/.venv/bin/python" - <<PY
import json, os, httpx
from pipecatapp.federation_profile import MachineTier, load_machine_profile, revoke_surgical_lease, save_machine_profile

prof = load_machine_profile()
revoke_surgical_lease(prof)
prof.tier = MachineTier("${TARGET_TIER}")
if "${TARGET_TIER}" == "companion_lan":
    prof.cluster_host = "192.168.1.216"
    prof.cluster_api_url = "http://192.168.1.216:8007"
save_machine_profile(prof)

if "${TARGET_TIER}" == "standalone":
    for cfg in ("~/.pi/agent/mcp.json", "~/.gemini/config/mcp_config.json"):
        exp = os.path.expanduser(cfg)
        if os.path.isfile(exp):
            with open(exp, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            if "cluster-partner" in (d.get("mcpServers") or {}):
                del d["mcpServers"]["cluster-partner"]
                with open(exp, "w", encoding="utf-8") as fh:
                    json.dump(d, fh, indent=2)
                    fh.write("\n")

api_url = ("${CLUSTER_URL}" or prof.cluster_api_url).rstrip("/")
try:
    with httpx.Client(timeout=3.0) as client:
        client.post(f"{api_url}/api/onboard/deregister", json={"machine_id": "${MACHINE_ID}", "target_tier": "${TARGET_TIER}"})
except Exception:
    pass
PY
fi

echo "✅ Graceful downgrade to '${TARGET_TIER}' complete."
