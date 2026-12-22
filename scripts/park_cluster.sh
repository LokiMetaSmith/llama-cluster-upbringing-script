#!/usr/bin/env bash
# Safely park (gracefully stop) or resume a cluster node so databases, Nomad
# state, Consul catalog entries, and /dev survive shutdown cleanly.
#
# Usage:
#   ./scripts/park_cluster.sh [--dry-run] [--drain] [--poweroff]
#   ./scripts/park_cluster.sh --resume
#
# Defaults: stops stateful DB jobs first, stops nomad -> consul -> docker ->
# containerd, verifies no chroot/RAMOS bind mounts remain, and runs sync.
# Does NOT power off unless --poweroff is explicitly passed.

set -euo pipefail

DRY_RUN=false
USE_DRAIN=false
POWEROFF=false
RESUME=false
DRAIN_DEADLINE="${DRAIN_DEADLINE:-2m}"

STATEFUL_JOBS=(
  paperless-app
  paperless-db
  influxdb
  forgejo
  authentik
  minio
  e2a
  radicle
)

export NOMAD_ADDR="${NOMAD_ADDR:-https://100.64.0.1:4646}"
export NOMAD_CACERT="${NOMAD_CACERT:-/etc/nomad.d/tls/ca.pem}"
export NOMAD_CLIENT_CERT="${NOMAD_CLIENT_CERT:-/etc/nomad.d/tls/cli.cert.pem}"
export NOMAD_CLIENT_KEY="${NOMAD_CLIENT_KEY:-/etc/nomad.d/tls/cli.key.pem}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)  DRY_RUN=true ;;
    --drain)    USE_DRAIN=true ;;
    --poweroff) POWEROFF=true ;;
    --resume)   RESUME=true ;;
    -h|--help)
      sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "Unknown flag: $1" >&2
      exit 2
      ;;
  esac
  shift
done

run() {
  if [[ "$DRY_RUN" == "true" ]]; then
    echo "[dry-run] $*"
  else
    echo "+ $*"
    "$@"
  fi
}

if [[ "$RESUME" == "true" ]]; then
  echo "=== Resuming cluster node ==="
  for svc in containerd docker consul nomad; do
    run sudo systemctl start "$svc"
  done
  if [[ "$DRY_RUN" != "true" ]]; then
    for i in $(seq 1 20); do
      if nomad node status -self >/dev/null 2>&1; then
        break
      fi
      sleep 2
    done
  fi
  run nomad node eligibility -enable -self
  if [[ "$DRY_RUN" != "true" ]]; then
    echo "DEV_COUNT=$(ls -1 /dev | wc -l)"
  fi
  echo "=== Resume complete ==="
  exit 0
fi

echo "=== Parking cluster node safely ==="

if [[ "$USE_DRAIN" == "true" ]]; then
  run nomad node drain -enable -self -deadline "$DRAIN_DEADLINE"
else
  for job in "${STATEFUL_JOBS[@]}"; do
    if [[ "$DRY_RUN" == "true" ]] || nomad job status "$job" >/dev/null 2>&1; then
      run nomad job stop "$job" || true
    fi
  done
fi

echo "=== Stopping substrate daemons in reverse dependency order ==="
for svc in nomad consul docker containerd; do
  if [[ "$DRY_RUN" == "true" ]] || systemctl is-active --quiet "$svc"; then
    run sudo systemctl stop "$svc"
  else
    echo "  (skip $svc: already inactive)"
  fi
done

echo "=== Checking for leftover chroot/RAMOS bind mounts ==="
if mount | grep -qE "root/dev|ramos"; then
  echo "[!] WARNING: Active chroot/RAMOS bind mounts detected:" >&2
  mount | grep -E "root/dev|ramos" >&2
  exit 1
fi
echo "OK: no leftover bind mounts"

echo "=== Flushing filesystems ==="
run sync
run sync

if [[ "$POWEROFF" == "true" ]]; then
  echo "=== Powering off ==="
  run sudo systemctl poweroff
else
  echo "=== Node parked safely (run 'sudo systemctl poweroff' when ready) ==="
fi
