#!/usr/bin/env bash
# Safe, non-destructive Raft quorum manager for Consul + Nomad.
# Preserves existing cluster CAs (never wipes /etc/consul.d or /etc/nomad.d/tls).
#
# Usage:
#   scripts/promote_quorum.sh status
#   scripts/promote_quorum.sh degrade-to-single
#   scripts/promote_quorum.sh remerge <leader_ts_ip>
#   scripts/promote_quorum.sh update-expect <1|3> <retry_join_csv>
#
# Environment:
#   CONSUL_MGMT_TOKEN_FILE  default: /etc/consul.d/management_token
#   NOMAD_ADDR              default: https://100.64.0.1:4646
#   NOMAD_TLS_DIR           default: /etc/nomad.d/tls
#   CONSUL_DATA_DIR         default: /opt/consul
#   NOMAD_DATA_DIR          default: /opt/nomad
set -euo pipefail

CONSUL_MGMT_TOKEN_FILE="${CONSUL_MGMT_TOKEN_FILE:-/etc/consul.d/management_token}"
NOMAD_TLS_DIR="${NOMAD_TLS_DIR:-/etc/nomad.d/tls}"
CONSUL_DATA_DIR="${CONSUL_DATA_DIR:-/opt/consul}"
NOMAD_DATA_DIR="${NOMAD_DATA_DIR:-/opt/nomad}"
CONSUL_CONF="${CONSUL_CONF:-/etc/consul.d/consul.hcl}"
NOMAD_CONF="${NOMAD_CONF:-/etc/nomad.d/server.hcl}"

get_ts_ip() {
    ip -4 addr show tailscale0 | awk '/inet /{print $2}' | cut -d/ -f1
}

nomad_env() {
    local ip
    ip="${1:-$(get_ts_ip)}"
    export NOMAD_ADDR="${NOMAD_ADDR:-https://${ip}:4646}"
    export NOMAD_CACERT="${NOMAD_TLS_DIR}/ca.pem"
    export NOMAD_CLIENT_CERT="${NOMAD_TLS_DIR}/cli.cert.pem"
    export NOMAD_CLIENT_KEY="${NOMAD_TLS_DIR}/cli.key.pem"
}

consul_token() {
    if [ -n "${CONSUL_HTTP_TOKEN:-}" ]; then
        printf '%s' "$CONSUL_HTTP_TOKEN"
    elif [ -r "$CONSUL_MGMT_TOKEN_FILE" ]; then
        cat "$CONSUL_MGMT_TOKEN_FILE"
    elif command -v sudo >/dev/null 2>&1; then
        sudo cat "$CONSUL_MGMT_TOKEN_FILE"
    fi
}

cmd_status() {
    local tok
    tok="$(consul_token || true)"
    echo "=== Consul Raft Peers ==="
    CONSUL_HTTP_TOKEN="$tok" consul operator raft list-peers || echo "(Consul quorum unavailable)"
    echo "=== Nomad Raft Peers ==="
    nomad_env
    nomad operator raft list-peers || echo "(Nomad quorum unavailable)"
}

cmd_update_expect() {
    local expect="${1:?Usage: update-expect <1|3> <retry_join_csv>}"
    local join_csv="${2:?Usage: update-expect <1|3> <retry_join_csv>}"
    local ts
    ts="$(date +%Y%m%d_%H%M%S)"
    sudo cp "$CONSUL_CONF" "${CONSUL_CONF}.bak.${ts}"
    sudo cp "$NOMAD_CONF" "${NOMAD_CONF}.bak.${ts}"

    sudo python3 - "$CONSUL_CONF" "$NOMAD_CONF" "$expect" "$join_csv" <<'PY'
import re, sys

consul_conf, nomad_conf, expect, join_csv = sys.argv[1:]
ips = [ip.strip() for ip in join_csv.split(",") if ip.strip()]
join_hcl = "[" + ", ".join(f'"{ip}"' for ip in ips) + "]"

for path in (consul_conf, nomad_conf):
    with open(path, encoding="utf-8") as f:
        txt = f.read()
    txt = re.sub(r"bootstrap_expect\s*=\s*\d+", f"bootstrap_expect = {expect}", txt)
    if re.search(r"retry_join\s*=\s*\[[^\]]*\]", txt, flags=re.S):
        txt = re.sub(r"retry_join\s*=\s*\[[^\]]*\]", f"retry_join = {join_hcl}", txt, flags=re.S)
    elif path == consul_conf:
        txt = txt.rstrip() + f"\nretry_join = {join_hcl}\n"
    with open(path, "w", encoding="utf-8") as f:
        f.write(txt)
PY
    echo "Updated bootstrap_expect=${expect} and retry_join=[${join_csv}] (backups *.bak.${ts})"
}

cmd_degrade_to_single() {
    local ts_ip consul_id nomad_id
    ts_ip="$(get_ts_ip)"
    [ -n "$ts_ip" ] || { echo "FATAL: could not determine tailscale0 IPv4" >&2; exit 1; }

    echo "=== Degrading local node (${ts_ip}) to single-controller quorum ==="
    echo "Ensure other controllers are stopped or isolated before continuing."

    # Read stable node IDs before stopping agents
    consul_id="$(sudo cat "${CONSUL_DATA_DIR}/node-id" 2>/dev/null || true)"
    nomad_id="$(sudo cat "${NOMAD_DATA_DIR}/server/node-id" 2>/dev/null || true)"
    [ -n "$consul_id" ] || { echo "FATAL: missing ${CONSUL_DATA_DIR}/node-id" >&2; exit 1; }
    [ -n "$nomad_id" ] || { echo "FATAL: missing ${NOMAD_DATA_DIR}/server/node-id" >&2; exit 1; }

    sudo systemctl stop nomad consul
    cmd_update_expect 1 "$ts_ip"

    # Consul Raft single-voter peers.json
    sudo tee "${CONSUL_DATA_DIR}/raft/peers.json" >/dev/null <<EOF
[
  {
    "id": "${consul_id}",
    "address": "${ts_ip}:8300",
    "non_voter": false
  }
]
EOF
    sudo chown consul:consul "${CONSUL_DATA_DIR}/raft/peers.json"

    # Nomad Raft single-voter peers.json
    sudo tee "${NOMAD_DATA_DIR}/server/raft/peers.json" >/dev/null <<EOF
[
  {
    "id": "${nomad_id}",
    "address": "${ts_ip}:4647",
    "non_voter": false
  }
]
EOF

    sudo systemctl start consul
    sleep 3
    sudo systemctl start nomad
    sleep 5
    cmd_status
}

cmd_remerge() {
    local leader_ip="${1:?Usage: remerge <leader_ts_ip>}"
    local ts_ip
    ts_ip="$(get_ts_ip)"
    [ -n "$ts_ip" ] || { echo "FATAL: could not determine tailscale0 IPv4" >&2; exit 1; }

    echo "=== Re-merging ${ts_ip} into leader ${leader_ip} ==="
    sudo systemctl stop nomad consul
    # Clear stale local Raft log so the returning server catches up cleanly from leader
    # instead of causing a split-brain election.
    sudo rm -rf "${CONSUL_DATA_DIR}/raft" "${CONSUL_DATA_DIR}/serf/local.snapshot" "${CONSUL_DATA_DIR}/serf/remote.snapshot"
    sudo rm -rf "${NOMAD_DATA_DIR}/server/raft" "${NOMAD_DATA_DIR}/server/serf.snapshot"

    cmd_update_expect 3 "${leader_ip},${ts_ip}"
    sudo systemctl start consul
    sleep 4
    sudo systemctl start nomad
    sleep 5
    echo "Re-merge initiated. Run 'scripts/promote_quorum.sh status' on leader ${leader_ip} to confirm Voter=true."
}

case "${1:-status}" in
    status)
        cmd_status
        ;;
    update-expect)
        shift
        cmd_update_expect "$@"
        ;;
    degrade-to-single)
        cmd_degrade_to_single
        ;;
    remerge)
        shift
        cmd_remerge "$@"
        ;;
    *)
        echo "Usage: $0 {status|update-expect <1|3> <ips_csv>|degrade-to-single|remerge <leader_ts_ip>}" >&2
        exit 2
        ;;
esac
