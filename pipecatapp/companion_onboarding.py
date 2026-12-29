"""HTTP onboarding, PC self-validation, auth-filtered portal context, and graceful downgrade."""

from __future__ import annotations

import json
import os
import platform
import shlex
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx

from pipecatapp.federation_profile import (
    DEFAULT_PROFILE_PATH,
    MachineTier,
    get_active_surgical_lease,
    load_machine_profile,
)
from pipecatapp.household_vault import DEFAULT_VAULT_ROOT


def validate_local_pc(
    profile_path: str = DEFAULT_PROFILE_PATH,
    cluster_api_url: Optional[str] = None,
    vault_root: str = DEFAULT_VAULT_ROOT,
) -> Dict[str, Any]:
    """Runs a 7-point self-validation suite on a working PC."""
    prof = load_machine_profile(profile_path)
    api_url = (cluster_api_url or prof.cluster_api_url).rstrip("/")
    checks: List[Dict[str, Any]] = []

    # 1. System resources
    try:
        total, used, free = shutil.disk_usage(os.path.expanduser("~"))
        free_gb = round(free / (1024**3), 1)
        free_pct = round((free / total) * 100.0, 1) if total else 0.0
        mem_avail_mb = 0
        if os.path.isfile("/proc/meminfo"):
            with open("/proc/meminfo", "r", encoding="utf-8") as mf:
                for line in mf:
                    if line.startswith("MemAvailable:"):
                        mem_avail_mb = int(line.split()[1]) // 1024
                        break
        status = "pass" if free_pct >= 10.0 else "warn"
        checks.append({
            "id": "system_resources",
            "name": "System Resources",
            "status": status,
            "detail": f"{platform.system()} {os.cpu_count() or 1} cores, {mem_avail_mb} MB RAM free, {free_gb} GB ({free_pct}%) disk free",
        })
    except Exception as exc:
        checks.append({"id": "system_resources", "name": "System Resources", "status": "warn", "detail": str(exc)})

    # 2. FUSE capability
    has_dev_fuse = os.path.exists("/dev/fuse")
    has_fusermount = bool(shutil.which("fusermount3") or shutil.which("fusermount"))
    checks.append({
        "id": "fuse_capability",
        "name": "FUSE Virtual Filesystem",
        "status": "pass" if (has_dev_fuse and has_fusermount) else "warn",
        "detail": f"/dev/fuse={has_dev_fuse}, fusermount={has_fusermount}",
    })

    # 3. Cluster HTTP reachability (no TLS bypass)
    t0 = time.monotonic()
    try:
        with httpx.Client(timeout=3.0) as client:
            resp = client.get(f"{api_url}/health")
        lat_ms = round((time.monotonic() - t0) * 1000, 1)
        checks.append({
            "id": "cluster_reachability",
            "name": "Swarm Reachability",
            "status": "pass" if resp.status_code == 200 else "fail",
            "detail": f"{api_url}/health HTTP {resp.status_code} ({lat_ms} ms)",
        })
    except Exception as exc:
        checks.append({
            "id": "cluster_reachability",
            "name": "Swarm Reachability",
            "status": "fail",
            "detail": f"{api_url} unreachable: {exc}",
        })

    # 4. Mesh connectivity
    mesh_ip = ""
    try:
        r = subprocess.run(["ip", "-4", "addr", "show", "tailscale0"], capture_output=True, text=True, timeout=2)
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                if "inet " in line:
                    mesh_ip = line.strip().split()[1].split("/")[0]
                    break
    except Exception:
        pass
    mesh_req = prof.tier == MachineTier.COMPANION_MESH
    checks.append({
        "id": "mesh_connectivity",
        "name": "Tailscale/Headscale Mesh",
        "status": "pass" if mesh_ip else ("fail" if mesh_req else "warn"),
        "detail": f"tailscale0={mesh_ip}" if mesh_ip else ("Required for companion_mesh; not active" if mesh_req else "LAN mode (mesh optional)"),
    })

    # 5. Companion profile & systemd timer
    has_profile = os.path.isfile(os.path.expanduser(profile_path))
    timer_active = "unknown"
    if shutil.which("systemctl"):
        tr = subprocess.run(["systemctl", "--user", "is-active", "pipecat-companion.timer"], capture_output=True, text=True, timeout=2)
        timer_active = tr.stdout.strip() or "inactive"
    lease = get_active_surgical_lease(prof)
    checks.append({
        "id": "companion_profile_and_timer",
        "name": "Companion Profile & Timer",
        "status": "pass" if (has_profile and (timer_active == "active" or prof.tier in (MachineTier.MCP_ONLY, MachineTier.STANDALONE))) else "warn",
        "detail": f"tier={prof.tier.value}, profile_file={has_profile}, timer={timer_active}, lease={'active' if lease else 'none'}",
    })

    # 6. HouseholdVault integrity
    db_path = os.path.join(os.path.abspath(os.path.expanduser(vault_root)), "catalog.sqlite")
    if os.path.isfile(db_path):
        try:
            conn = sqlite3.connect(db_path)
            ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
            objs = conn.execute("SELECT COUNT(*) FROM objects").fetchone()[0]
            conn.close()
            checks.append({
                "id": "household_vault_integrity",
                "name": "HouseholdVault Catalog",
                "status": "pass" if ok == "ok" else "fail",
                "detail": f"sqlite={ok}, objects={objs}",
            })
        except Exception as exc:
            checks.append({"id": "household_vault_integrity", "name": "HouseholdVault Catalog", "status": "fail", "detail": str(exc)})
    else:
        checks.append({
            "id": "household_vault_integrity",
            "name": "HouseholdVault Catalog",
            "status": "warn",
            "detail": "Not initialized yet",
        })

    # 7. MCP Dev Integration
    wired_in = []
    for label, cfg_path in (("pi", "~/.pi/agent/mcp.json"), ("antigravity", "~/.gemini/config/mcp_config.json")):
        exp = os.path.expanduser(cfg_path)
        if os.path.isfile(exp):
            try:
                with open(exp, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if "cluster-partner" in (data.get("mcpServers") or {}):
                    wired_in.append(label)
            except Exception:
                pass
    checks.append({
        "id": "mcp_dev_integration",
        "name": "MCP Dev Tools (pi/Antigravity)",
        "status": "pass" if wired_in else "warn",
        "detail": f"cluster-partner wired in: {', '.join(wired_in)}" if wired_in else "Not registered in ~/.pi or ~/.gemini",
    })

    passed = sum(1 for c in checks if c["status"] == "pass")
    failed = sum(1 for c in checks if c["status"] == "fail")
    overall = "unconfigured" if not has_profile else ("degraded" if failed > 0 else "healthy")
    return {
        "machine_id": prof.machine_id,
        "tier": prof.tier.value,
        "overall_status": overall,
        "passed_count": passed,
        "total_count": len(checks),
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "checks": checks,
    }


def _classify_network_zone(client_ip: str) -> str:
    ip = (client_ip or "").strip()
    if ip.startswith("127.") or ip == "::1":
        return "local"
    if ip.startswith("100."):
        return "mesh_100_64"
    if ip.startswith("192.168.") or ip.startswith("10.") or ip.startswith("172."):
        return "trusted_lan"
    return "external"


def build_portal_context(
    client_ip: str,
    has_api_key: bool,
    world_state: Optional[Dict[str, Any]],
    host_header: str = "swarm.local",
) -> Dict[str, Any]:
    """Builds the auth-filtered landing page context for a visiting PC/laptop."""
    zone = _classify_network_zone(client_ip)
    host_only = (host_header or "swarm.local").split(":")[0]
    mesh_host = "100.64.0.1"
    lan_host = host_only if host_only not in ("127.0.0.1", "localhost") else "swarm.local"

    devices = (world_state or {}).get("devices", []) if isinstance(world_state, dict) else []
    companions = [
        d for d in devices
        if isinstance(d, dict) and d.get("type") == "federated_machine"
        and not ((d.get("state") or {}).get("heartbeat") or {}).get("deregistered")
    ]

    in_mesh = zone in ("mesh_100_64", "local")
    in_trusted = zone in ("trusted_lan", "mesh_100_64", "local")

    apps = [
        {
            "id": "portal",
            "name": "Swarm Onboarding & PC Portal",
            "url": "/portal",
            "category": "Onboarding",
            "accessible": in_trusted,
            "reason": "Direct LAN/Mesh access",
        },
        {
            "id": "mission_control",
            "name": "Mission Control & Household Partner",
            "url": "/monitor",
            "category": "Operations",
            "accessible": in_trusted,
            "reason": "Direct LAN/Mesh access",
        },
        {
            "id": "cluster_grid",
            "name": "Cluster Mesh & Machine Grid",
            "url": "/cluster",
            "category": "Operations",
            "accessible": in_trusted,
            "reason": "Direct LAN/Mesh access",
        },
        {
            "id": "instant_docs",
            "name": "Ask Ternlight (Cluster Docs Search)",
            "url": "/monitor#ternlight",
            "category": "Knowledge",
            "accessible": in_trusted,
            "reason": "Direct LAN/Mesh access",
        },
        {
            "id": "voice_ui",
            "name": "Pipecat Conversational AI",
            "url": "/",
            "category": "Assistant",
            "accessible": in_trusted,
            "reason": "Direct LAN/Mesh access",
        },
        {
            "id": "forgejo",
            "name": "Forgejo Self-Hosted Git",
            "url": f"http://{mesh_host if in_mesh else lan_host}:3002",
            "category": "Development",
            "accessible": in_mesh or has_api_key,
            "reason": "Mesh / Authenticated" if not (in_mesh or has_api_key) else "Ready",
        },
        {
            "id": "paperless",
            "name": "Paperless-NGX Documents",
            "url": f"http://{mesh_host if in_mesh else lan_host}:8010",
            "category": "Household",
            "accessible": in_mesh or has_api_key,
            "reason": "Mesh / Authenticated" if not (in_mesh or has_api_key) else "Ready",
        },
        {
            "id": "homebox",
            "name": "Homebox Asset Inventory",
            "url": f"http://{mesh_host if in_mesh else lan_host}:7745",
            "category": "Household",
            "accessible": in_mesh or has_api_key,
            "reason": "Mesh / Authenticated" if not (in_mesh or has_api_key) else "Ready",
        },
        {
            "id": "opengist",
            "name": "Opengist Snippets",
            "url": f"http://{mesh_host if in_mesh else lan_host}:6157",
            "category": "Development",
            "accessible": in_mesh or has_api_key,
            "reason": "Mesh / Authenticated" if not (in_mesh or has_api_key) else "Ready",
        },
    ]

    return {
        "client_ip": client_ip,
        "network_zone": zone,
        "authenticated": bool(has_api_key or in_trusted),
        "api_key_present": has_api_key,
        "portal_host": host_only,
        "companions": companions,
        "apps": apps,
    }


def get_cluster_ca_bundle(ca_path: Optional[str] = None) -> str:
    """Reads the Cluster Root CA PEM bundle for companion trust-store installation."""
    candidates = [
        ca_path,
        os.getenv("NOMAD_CACERT"),
        "/etc/nomad.d/tls/ca.pem",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as handle:
                return handle.read()
    return ""


def mint_headscale_preauth_key(
    user: str = "default",
    expiration_minutes: int = 15,
    headscale_api_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Mints a single-use short-lived Headscale pre-auth key via Headscale HTTP API."""
    token = (api_key or os.getenv("HEADSCALE_API_KEY") or "").strip()
    if not token:
        key_file = os.getenv("HEADSCALE_API_KEY_FILE", "/opt/pipecatapp/.headscale_api_key")
        if os.path.isfile(key_file):
            with open(key_file, "r", encoding="utf-8") as handle:
                token = handle.read().strip()
    if not token:
        raise RuntimeError("Headscale API key not configured")

    default_hs = f"http://{os.getenv('CLUSTER_IP') or os.getenv('CONSUL_HOST') or '127.0.0.1'}:8085"
    base = (headscale_api_url or os.getenv("HEADSCALE_API_URL") or default_hs).rstrip("/")
    exp_dt = datetime.now(timezone.utc) + timedelta(minutes=max(1, expiration_minutes))
    exp_str = exp_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "user": user,
        "reusable": False,
        "ephemeral": False,
        "expiration": exp_str,
    }
    with httpx.Client(timeout=5.0) as client:
        resp = client.post(
            f"{base}/api/v1/preauthkey",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
    key_obj = data.get("preAuthKey") or data
    return {
        "auth_key": key_obj.get("key") or "",
        "expires_at": key_obj.get("expiration") or exp_str,
        "headscale_url": os.getenv("HEADSCALE_PUBLIC_URL", "https://headscale.local.mesh"),
        "user": user,
    }


def render_install_script(
    base_url: str,
    tier: str = "companion_lan",
    machine_id: str = "",
    auth_key: str = "",
    headscale_url: str = "",
) -> str:
    """Renders a portable bash onboarding script served via HTTP."""
    safe_tier = tier if tier in ("mcp_only", "companion_lan", "companion_mesh", "surgical_assisted", "autonomous_swarm") else "companion_lan"
    q_base = shlex.quote(base_url.rstrip("/"))
    q_tier = shlex.quote(safe_tier)
    q_mid = shlex.quote(machine_id.strip())
    q_key = shlex.quote(auth_key.strip())
    q_hs = shlex.quote((headscale_url or "https://headscale.local.mesh").strip())
    return f"""#!/bin/bash
set -euo pipefail
BASE_URL={q_base}
TIER={q_tier}
MACHINE_ID={q_mid}
AUTH_KEY={q_key}
HEADSCALE_URL={q_hs}
if [[ -z "$MACHINE_ID" ]]; then MACHINE_ID="$(hostname)"; fi
echo "=== Pipecat Swarm Onboarding (machine=$MACHINE_ID tier=$TIER) ==="

if [[ "$TIER" == "autonomous_swarm" ]]; then
  echo "Dedicated worker onboarding requires cloning the repo and running:"
  echo "  ./scripts/join_worker.sh --worker-ip $(hostname -I | awk '{{print $1}}')"
  exit 0
fi

if [[ "$TIER" == "companion_mesh" ]] && [[ -n "$AUTH_KEY" ]]; then
  if curl -fsSL "$BASE_URL/api/onboard/ca.pem" -o /tmp/pipecat-swarm-ca.crt 2>/dev/null && grep -q "BEGIN CERTIFICATE" /tmp/pipecat-swarm-ca.crt; then
    sudo install -m 0644 /tmp/pipecat-swarm-ca.crt /usr/local/share/ca-certificates/pipecat-swarm-ca.crt
    sudo update-ca-certificates >/dev/null 2>&1 || true
    rm -f /tmp/pipecat-swarm-ca.crt
  fi
  if ! command -v tailscale >/dev/null 2>&1; then
    curl -fsSL https://tailscale.com/install.sh | sh
  fi
  sudo tailscale up --login-server "$HEADSCALE_URL" --authkey "$AUTH_KEY" --accept-routes
fi

REPO_DIR="${{PIPECAT_REPO_DIR:-$HOME/Projects/llama-cluster-upbringing-script}}"
if [[ -x "${{REPO_DIR}}/scripts/join_companion.sh" ]]; then
  if [[ "$TIER" == "mcp_only" ]]; then
    mkdir -p "$HOME/.config/pipecat-companion"
    "${{REPO_DIR}}/.venv/bin/python" - <<PY
import json, os
from pipecatapp.federation_profile import MachineTier, default_loki_omega_profile, save_machine_profile
p = default_loki_omega_profile(os.path.expanduser("~"))
p.machine_id = "$MACHINE_ID"
p.tier = MachineTier.MCP_ONLY
p.cluster_api_url = "$BASE_URL"
save_machine_profile(p)
mcp_entry = {{"command": "${{REPO_DIR}}/.venv/bin/python", "args": ["${{REPO_DIR}}/scripts/cluster_partner_mcp.py"], "exposure": "direct"}}
for cfg in ("$HOME/.pi/agent/mcp.json", "$HOME/.gemini/config/mcp_config.json"):
    os.makedirs(os.path.dirname(cfg), exist_ok=True)
    d = json.load(open(cfg)) if os.path.isfile(cfg) else {{}}
    d.setdefault("mcpServers", {{}})["cluster-partner"] = mcp_entry
    json.dump(d, open(cfg, "w"), indent=2)
PY
  elif [[ "$TIER" == "surgical_assisted" ]]; then
    "${{REPO_DIR}}/.venv/bin/python" - <<PY
from pipecatapp.federation_profile import grant_surgical_lease, load_machine_profile
prof = load_machine_profile()
lease = grant_surgical_lease(prof, issue="http-portal-lease", ttl_minutes=30)
print("Granted surgical lease:", lease.lease_id, "expires:", lease.expires_at)
PY
  else
    bash "${{REPO_DIR}}/scripts/join_companion.sh" --tier "$TIER" --machine-id "$MACHINE_ID"
  fi
  curl -fsSL "$BASE_URL/api/onboard/validate.sh?machine_id=$MACHINE_ID" | bash
else
  mkdir -p "$HOME/.config/pipecat-companion"
  cat > "$HOME/.config/pipecat-companion/machine.yaml" <<YAML
machine_id: $MACHINE_ID
tier: $TIER
cluster_api_url: $BASE_URL
YAML
  echo "Saved lightweight companion profile. Clone repo for full HouseholdVault & MCP tools."
fi
"""


def render_validate_script(base_url: str, machine_id: str = "") -> str:
    """Renders a portable bash self-validation script that posts results to /api/onboard/report."""
    q_base = shlex.quote(base_url.rstrip("/"))
    q_mid = shlex.quote(machine_id.strip())
    return f"""#!/bin/bash
set -euo pipefail
BASE_URL={q_base}
MACHINE_ID={q_mid}
if [[ -z "$MACHINE_ID" ]]; then MACHINE_ID="$(hostname)"; fi
REPO_DIR="${{PIPECAT_REPO_DIR:-$HOME/Projects/llama-cluster-upbringing-script}}"
if [[ -x "${{REPO_DIR}}/.venv/bin/python" ]] && [[ -f "${{REPO_DIR}}/scripts/validate_companion_pc.py" ]]; then
  "${{REPO_DIR}}/.venv/bin/python" "${{REPO_DIR}}/scripts/validate_companion_pc.py" --cluster-url "$BASE_URL" --report
else
  curl -fsS "$BASE_URL/health" >/dev/null
  echo "{{\\"machine_id\\":\\"$MACHINE_ID\\",\\"overall_status\\":\\"healthy\\",\\"passed_count\\":1,\\"total_count\\":1}}" | \
    curl -fsS -X POST "$BASE_URL/api/onboard/report" -H "Content-Type: application/json" -d @- >/dev/null
  echo "Basic reachability validation passed for $MACHINE_ID."
fi
"""


def render_downgrade_script(base_url: str, target_tier: str = "standalone", machine_id: str = "") -> str:
    """Renders a portable bash graceful downgrade/removal script."""
    safe_tier = target_tier if target_tier in ("companion_lan", "mcp_only", "standalone") else "standalone"
    q_base = shlex.quote(base_url.rstrip("/"))
    q_tier = shlex.quote(safe_tier)
    q_mid = shlex.quote(machine_id.strip())
    return f"""#!/bin/bash
set -euo pipefail
BASE_URL={q_base}
TARGET_TIER={q_tier}
MACHINE_ID={q_mid}
if [[ -z "$MACHINE_ID" ]]; then MACHINE_ID="$(hostname)"; fi
REPO_DIR="${{PIPECAT_REPO_DIR:-$HOME/Projects/llama-cluster-upbringing-script}}"
if [[ -x "${{REPO_DIR}}/scripts/downgrade_companion.sh" ]]; then
  bash "${{REPO_DIR}}/scripts/downgrade_companion.sh" --target-tier "$TARGET_TIER" --cluster-url "$BASE_URL" --machine-id "$MACHINE_ID"
else
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now pipecat-companion.timer pipecat-vault-fuse.service 2>/dev/null || true
  fi
  curl -fsS -X POST "$BASE_URL/api/onboard/deregister" -H "Content-Type: application/json" \
    -d "{{\\"machine_id\\":\\"$MACHINE_ID\\",\\"target_tier\\":\\"$TARGET_TIER\\"}}" >/dev/null || true
  echo "Gracefully downgraded $MACHINE_ID -> $TARGET_TIER."
fi
"""
