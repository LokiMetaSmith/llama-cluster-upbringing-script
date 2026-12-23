#!/usr/bin/env bash
# ==============================================================================
# Pipecat Swarm - CommandDeck Node Audit Reporter
#
# Inventory-only counterpart to node_health_check.sh. Collects the station's
# hardware capabilities, driver coverage, golden-image contents and cluster
# health, then renders the verdict (BOOT_CORE / UPDATE_CORE / STAY_IN_RAM) as
# JSON for CommandDeck to display.
#
# This agent NEVER mutates the machine: it never re-images, never writes to the
# target disk, and never kexec's. Destructive recovery stays in the hands of
# node_health_check.sh so that an operator can read a verdict before acting.
#
# Usage:
#   node-audit-report [--json-only] [--no-cluster]
#
#   --json-only   Emit only the JSON document (no human-readable banner).
#   --no-cluster  Skip the (slow) cluster health probes.
# ==============================================================================
set -uo pipefail

JSON_ONLY=0
SKIP_CLUSTER=0
for arg in "$@"; do
    case "${arg}" in
        --json-only) JSON_ONLY=1 ;;
        --no-cluster) SKIP_CLUSTER=1 ;;
        *) echo "Unknown argument: ${arg}" >&2; exit 2 ;;
    esac
done

# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
have() { command -v "$1" >/dev/null 2>&1; }

# Update the console-only RAMOS visual status indicator when present.
# Writes to /run/ramos-status/state (never stdout), so --json-only stays clean.
ramos_status_set() {
    local stage="$1" status="$2" message="${3:-}"
    if have ramos-status; then
        ramos-status set "${stage}" "${status}" "${message}" >/dev/null 2>&1 || true
    fi
}

# --------------------------------------------------------------------------
# Identity & control-plane discovery (no hardcoded IPs)
# --------------------------------------------------------------------------
DEFAULT_IFACE=$(ip route show default 2>/dev/null | awk '/default/ {print $5; exit}')
if [ -n "${DEFAULT_IFACE}" ] && [ -f "/sys/class/net/${DEFAULT_IFACE}/address" ]; then
    MAC_ADDR=$(tr -d '[:space:]' < "/sys/class/net/${DEFAULT_IFACE}/address" | tr '[:upper:]' '[:lower:]')
else
    MAC_ADDR=$(cat /sys/class/net/*/address 2>/dev/null | head -n1 | tr '[:upper:]' '[:lower:]')
    MAC_ADDR=${MAC_ADDR:-"00:00:00:00:00:00"}
fi

# The default gateway is a router, not necessarily the control plane, so a
# naive `ip route` fallback yields the wrong host. Resolve in priority order:
#   1. an explicit env override (CONTROL_PLANE_IP / PXE_SERVER_IP)
#   2. a Tailscale/Headscale peer that advertises the PXE asset root
#   3. the default gateway (last resort, keeps the agent runnable standalone)
CONTROL_PLANE_IP=${CONTROL_PLANE_IP:-${PXE_SERVER_IP:-}}

# A node that hosts the PXE web root is itself the controller, so prefer the
# local addresses before reaching for the gateway.
probe_controller() {
    have curl || return 1
    curl -sSf --connect-timeout 2 --max-time 3 "http://$1:8093/live/" >/dev/null 2>&1
}

is_controller_host() {
    [ -d /srv/tftp ] && [ -d /var/www/html/live ] && return 0
    return 1
}

if [ -z "${CONTROL_PLANE_IP}" ]; then
    # Candidate peers: local global addresses first, then the default gateway.
    # Probed concurrently so discovery stays bounded to a couple of seconds.
    candidates=$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | awk -F'/' '{print $1}')
    gateway=$(ip route show default 2>/dev/null | awk '/default/ {print $3; exit}')
    [ -n "${gateway}" ] && candidates="${candidates}"$'\n'"${gateway}"

    for candidate in ${candidates}; do
        probe_controller "${candidate}" >/dev/null 2>&1 &
    done
    wait
    for candidate in ${candidates}; do
        if probe_controller "${candidate}"; then
            CONTROL_PLANE_IP="${candidate}"
            break
        fi
    done
fi

# Still nothing? If this host owns the PXE tree it is the controller.
if [ -z "${CONTROL_PLANE_IP}" ] && is_controller_host; then
    CONTROL_PLANE_IP=$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | awk -F'/' '{print $1}' | head -n1)
fi

CONTROL_PLANE_IP=${CONTROL_PLANE_IP:-127.0.0.1}

# Prefer an explicit override, then this script's own checkout, then the usual
# on-node install location.
_self_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)
for candidate in "${REPO_ROOT:-}" "${_self_dir}/.." /opt/pipecat-cluster; do
    [ -n "${candidate}" ] && [ -f "${candidate}/pipecatapp/web_server.py" ] && {
        REPO_ROOT=$(cd "${candidate}" && pwd)
        break
    }
done
REPO_ROOT=${REPO_ROOT:-${_self_dir:-.}/..}

API_URL="http://${CONTROL_PLANE_IP}:8007/api"
HTTP_PORT=${PXE_HTTP_PORT:-8093}
VERSION_FILE="${REPO_ROOT}/.repo_version"

# The version file is an append-only changelog (one entry per release); the
# authoritative version is its final line.
read_version_file() {
    [ -f "$1" ] || return 0
    tail -n1 "$1" 2>/dev/null | tr -d '[:space:]'
}

# Boot context: a live-boot session runs entirely in RAM. Require both the
# live-boot initramfs marker and a RAM-backed root, so a normal installed boot
# is never mistaken for RAMOS.
RUNNING_IN_RAM=0
if [ -d /run/initramfs ] || [ -f /etc/live/config.conf ]; then
    case "$(findmnt -no SOURCE / 2>/dev/null)" in
        overlay*|tmpfs*|rootfs) RUNNING_IN_RAM=1 ;;
    esac
fi
LIVE_SQUASHFS=/run/initramfs/live/filesystem.squashfs
[ -f "${LIVE_SQUASHFS}" ] || LIVE_SQUASHFS=/var/www/html/live/filesystem.squashfs

json_escape() {
    printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr -d '\n\r\t'
}

# Emit a JSON array of strings from stdin (one item per line).
json_string_array() {
    local first=1 out="[" line
    while IFS= read -r line; do
        [ -z "${line}" ] && continue
        [ ${first} -eq 0 ] && out="${out},"
        out="${out}\"$(json_escape "${line}")\""
        first=0
    done
    printf '%s' "${out}]"
}

# --------------------------------------------------------------------------
# 1. Target disk discovery (read-only: never partition, never write)
# --------------------------------------------------------------------------
ramos_status_set AUDIT working "Discovering target disk and hardware..."
TARGET_DISK=""
if have lsblk; then
    # Prefer the disk that already carries the live root filesystem (the one we
    # would kexec into); otherwise the first non-removable disk that is not loop
    # or optical media.
    ROOT_PART=""
    live_root_dev=$(findmnt -no SOURCE / 2>/dev/null)
    case "${live_root_dev}" in
        /dev/*)
            ROOT_PART="${live_root_dev}"
            TARGET_DISK=$(lsblk -sno PKNAME "${ROOT_PART}" 2>/dev/null | tail -n1)
            [ -n "${TARGET_DISK}" ] && TARGET_DISK="/dev/${TARGET_DISK}"
            ;;
    esac
    if [ -z "${TARGET_DISK}" ]; then
        while read -r part; do
            [ -z "${part}" ] && continue
            parent=$(lsblk -sno PKNAME "/dev/${part}" 2>/dev/null | tail -n1)
            [ -z "${parent}" ] && continue
            rm_flag=$(lsblk -dpno RM "/dev/${parent}" 2>/dev/null | tr -d '[:space:]')
            [ "${rm_flag}" = "1" ] && continue
            ROOT_PART="/dev/${part}"
            TARGET_DISK="/dev/${parent}"
            break
        done <<EOF_PARTS
$(lsblk -rno NAME,FSTYPE 2>/dev/null | awk '$2 ~ /ext4|xfs|btrfs|LVM2_crypto/ {print $1}')
EOF_PARTS
    fi
    if [ -z "${TARGET_DISK}" ]; then
        TARGET_DISK=$(lsblk -dpno NAME,TYPE,RM 2>/dev/null | awk '$2=="disk" && $3=="0" && $1 !~ /loop|sr/ {print $1; exit}')
    fi
fi

if [ -z "${ROOT_PART}" ] && [ -n "${TARGET_DISK}" ] && have lsblk; then
    for part in $(lsblk -lnpo NAME,FSTYPE "${TARGET_DISK}" 2>/dev/null | awk '$2 ~ /ext4|xfs|btrfs/ {print $1}'); do
        ROOT_PART="${part}"
        break
    done
fi

# --------------------------------------------------------------------------
# 2. Driver coverage
# --------------------------------------------------------------------------
REQUIRED_DRIVERS="r8169 e1000e igc igb i40e mlx5_core nvme amdgpu i915 xhci_pci ahci"
DRIVER_OK=()
DRIVER_MISSING=()
for drv in ${REQUIRED_DRIVERS}; do
    if have modprobe && modprobe -n -v "${drv}" >/dev/null 2>&1; then
        DRIVER_OK+=("${drv}")
    else
        DRIVER_MISSING+=("${drv}")
    fi
done

# NIC firmware present in the running image. In RAMOS the firmware lives in the
# extracted rootfs overlay, so probe the live mount points as well as /lib.
FIRMWARE_OK=0
FW_SEARCH=""
for fwroot in /lib/firmware /usr/lib/firmware /run/initramfs/rw/cow /run/live/rootfs; do
    [ -d "${fwroot}" ] && FW_SEARCH="${FW_SEARCH} ${fwroot}"
done
for fwdir in ${FW_SEARCH}; do
    if ls "${fwdir}"/rtl_nic/rtl8168* >/dev/null 2>&1; then
        FIRMWARE_OK=1
        break
    fi
done

# --------------------------------------------------------------------------
# 3. Installed core OS inspection (read-only mount)
# --------------------------------------------------------------------------
INSTALLED_VERSION=""
INSTALLED_OS=""
INSTALLED_KERNEL=""
MOUNT_DIR=""
cleanup_mount() {
    [ -n "${MOUNT_DIR}" ] && mountpoint -q "${MOUNT_DIR}" 2>/dev/null && umount "${MOUNT_DIR}" 2>/dev/null
    [ -n "${MOUNT_DIR}" ] && rmdir "${MOUNT_DIR}" 2>/dev/null
    return 0
}
trap cleanup_mount EXIT

if [ -n "${ROOT_PART}" ] && have mount; then
    MOUNT_DIR=$(mktemp -d /tmp/node-audit.XXXXXX)
    if mount -o ro "${ROOT_PART}" "${MOUNT_DIR}" 2>/dev/null; then
        [ -f "${MOUNT_DIR}/etc/cluster-version" ] && \
            INSTALLED_VERSION=$(tr -d '[:space:]' < "${MOUNT_DIR}/etc/cluster-version")
        if [ -z "${INSTALLED_VERSION}" ]; then
            INSTALLED_VERSION=$(read_version_file "${MOUNT_DIR}/opt/pipecat-cluster/.repo_version")
        fi
        [ -f "${MOUNT_DIR}/etc/os-release" ] && \
            INSTALLED_OS=$(. "${MOUNT_DIR}/etc/os-release" 2>/dev/null; printf '%s' "${PRETTY_NAME:-}")
        INSTALLED_KERNEL=$(ls -1 "${MOUNT_DIR}/boot" 2>/dev/null | grep -oE 'vmlinuz-[0-9].*' | sort -V | tail -n1)
        cleanup_mount
    else
        cleanup_mount
        ROOT_PART_UNMOUNTABLE=1
    fi
fi

if [ -z "${INSTALLED_VERSION}" ]; then
    INSTALLED_VERSION=$(read_version_file "${VERSION_FILE}")
fi

# --------------------------------------------------------------------------
# 4. Golden image inventory (what the served rootfs can actually do)
# --------------------------------------------------------------------------
GOLDEN_IMAGE=""
GOLDEN_SIZE="0"
GOLDEN_KERNEL=""
GOLDEN_HAS_DECK=0
GOLDEN_HAS_ANSIBLE=0
GOLDEN_HAS_RECOVERY=0
if have unsquashfs && [ -f "${LIVE_SQUASHFS}" ]; then
    GOLDEN_IMAGE="${LIVE_SQUASHFS}"
    GOLDEN_SIZE=$(stat -c %s "${LIVE_SQUASHFS}" 2>/dev/null || echo 0)
    listing=$(unsquashfs -l "${LIVE_SQUASHFS}" 2>/dev/null)
    GOLDEN_KERNEL=$(grep -oE 'boot/vmlinuz-[0-9][^/]*' <<< "${listing}" | head -n1 | sed 's#boot/vmlinuz-##')
    grep -q 'usr/local/bin/command-deck-session' <<< "${listing}" && GOLDEN_HAS_DECK=1
    grep -q 'opt/pipecat-cluster/playbooks/' <<< "${listing}" && GOLDEN_HAS_ANSIBLE=1
    grep -qE 'usr/local/bin/(node_health_check|node-health-check)' <<< "${listing}" && GOLDEN_HAS_RECOVERY=1
fi

# --------------------------------------------------------------------------
# 5. Control-plane & cluster health probes
# --------------------------------------------------------------------------
# Nomad is TLS-mutual: use the dedicated CLI credentials, never the daemon
# cert.pem/key.pem (see the Nomad TLS invariant in AGENTS.md).
NOMAD_CA=${NOMAD_CACERT:-/etc/nomad.d/tls/ca.pem}
NOMAD_CERT=${NOMAD_CLIENT_CERT:-/etc/nomad.d/tls/cli.cert.pem}
NOMAD_KEY=${NOMAD_CLIENT_KEY:-/etc/nomad.d/tls/cli.key.pem}
case "$(basename "${NOMAD_CERT}")" in
    cert.pem) NOMAD_CERT=/etc/nomad.d/tls/cli.cert.pem ;;
esac
case "$(basename "${NOMAD_KEY}")" in
    key.pem) NOMAD_KEY=/etc/nomad.d/tls/cli.key.pem ;;
esac

NOMAD_BASE=${NOMAD_ADDR:-}
if [ -z "${NOMAD_BASE}" ]; then
    if [ -f "${NOMAD_CA}" ] && [ -f "${NOMAD_CERT}" ] && [ -f "${NOMAD_KEY}" ]; then
        NOMAD_BASE="https://${CONTROL_PLANE_IP}:4646"
    else
        NOMAD_BASE="http://${CONTROL_PLANE_IP}:4646"
    fi
fi

HEALTHY_NODES=0
TOTAL_NODES=0
NOMAD_REACHABLE=0
if [ ${SKIP_CLUSTER} -eq 0 ] && have curl; then
    nomad_args=()
    if [ "${NOMAD_BASE#https://}" != "${NOMAD_BASE}" ]; then
        nomad_args=(--cacert "${NOMAD_CA}" --cert "${NOMAD_CERT}" --key "${NOMAD_KEY}")
    fi
    nodes_json=$(curl -sS --connect-timeout 4 --max-time 8 "${nomad_args[@]}" "${NOMAD_BASE}/v1/nodes" 2>/dev/null) || nodes_json=""
    if [ -n "${nodes_json}" ]; then
        NOMAD_REACHABLE=1
        if have jq; then
            TOTAL_NODES=$(jq -r 'if type=="array" then length else 0 end' <<< "${nodes_json}" 2>/dev/null)
            HEALTHY_NODES=$(jq -r '[.[] | select(.Status=="ready")] | length' <<< "${nodes_json}" 2>/dev/null)
        else
            # Without jq, count occurrences of the status field directly.
            TOTAL_NODES=$(grep -o '"Status"' <<< "${nodes_json}" | wc -l | tr -d '[:space:]')
            HEALTHY_NODES=$(grep -o '"Status":"ready"' <<< "${nodes_json}" | wc -l | tr -d '[:space:]')
        fi
    fi
fi

# The boot-decision endpoint answers with an iPXE script, not JSON, so it is
# summarised into a small structured record rather than inlined verbatim.
boot_action="unknown"
boot_ramos_url=""
boot_kernel_url=""
if [ ${SKIP_CLUSTER} -eq 0 ] && have curl; then
    decision_script=$(curl -sSf --connect-timeout 4 --max-time 8 \
        "${API_URL}/pxe/boot-decision?mac=${MAC_ADDR}" 2>/dev/null) || decision_script=""
    if [ -n "${decision_script}" ]; then
        boot_kernel_url=$(grep -oE 'kernel +https?://[^ ]+' <<< "${decision_script}" | head -n1 | awk '{print $2}')
        if grep -q 'boot=live' <<< "${decision_script}"; then
            boot_action="ramos_audit"
        elif grep -q 'sanboot' <<< "${decision_script}"; then
            boot_action="boot_local"
        elif grep -qE 'halt|quit' <<< "${decision_script}"; then
            boot_action="quarantine"
        else
            boot_action="menu"
        fi
        boot_ramos_url=$(grep -oE 'fetch=https?://[^ ]+' <<< "${decision_script}" | head -n1 | awk '{print $2}')
    fi
fi

TARGET_VERSION=$(curl -sSf --connect-timeout 4 --max-time 8 "${API_URL}/cluster/target-version" 2>/dev/null) || TARGET_VERSION=""
if [ -z "${TARGET_VERSION}" ]; then
    TARGET_VERSION=$(read_version_file "${VERSION_FILE}")
fi
[ -n "${TARGET_VERSION}" ] || TARGET_VERSION="unknown"

# --------------------------------------------------------------------------
# 6. Verdict: BOOT_CORE | UPDATE_CORE | STAY_IN_RAM
# --------------------------------------------------------------------------
if [ ${RUNNING_IN_RAM} -eq 0 ]; then
    VERDICT="BOOT_CORE"
    VERDICT_REASON="Already running from the installed core OS; no recovery needed."
elif [ -z "${TARGET_DISK}" ]; then
    VERDICT="STAY_IN_RAM"
    VERDICT_REASON="No non-removable target disk detected; nothing to boot into."
elif [ -z "${ROOT_PART}" ]; then
    VERDICT="UPDATE_CORE"
    VERDICT_REASON="Target disk ${TARGET_DISK} detected, but no root partition found; install required."
elif [ -n "${ROOT_PART_UNMOUNTABLE:-}" ]; then
    VERDICT="UPDATE_CORE"
    VERDICT_REASON="Root filesystem on ${ROOT_PART} could not be mounted read-only; re-image required."
elif [ -z "${INSTALLED_VERSION}" ]; then
    VERDICT="UPDATE_CORE"
    VERDICT_REASON="No installed core OS found on ${TARGET_DISK:-the target disk}."
elif [ "${INSTALLED_VERSION}" != "${TARGET_VERSION}" ] && [ "${TARGET_VERSION}" != "unknown" ]; then
    VERDICT="UPDATE_CORE"
    VERDICT_REASON="Installed core ${INSTALLED_VERSION} lags target ${TARGET_VERSION}."
elif [ ${#DRIVER_MISSING[@]} -gt 0 ]; then
    VERDICT="UPDATE_CORE"
    VERDICT_REASON="Missing required kernel drivers: ${DRIVER_MISSING[*]}."
elif [ "${FIRMWARE_OK}" -eq 0 ]; then
    VERDICT="UPDATE_CORE"
    VERDICT_REASON="Realtek NIC firmware absent from the maintenance image."
else
    VERDICT="BOOT_CORE"
    VERDICT_REASON="Hardware, drivers and core version ${INSTALLED_VERSION} all verified current."
fi

if [ -n "${ROOT_PART_UNMOUNTABLE:-}" ]; then
    ramos_status_set VERDICT error "${VERDICT_REASON}"
elif [ "${VERDICT}" = "BOOT_CORE" ]; then
    ramos_status_set VERDICT ok "${VERDICT_REASON}"
else
    ramos_status_set VERDICT warning "${VERDICT_REASON}"
fi

# --------------------------------------------------------------------------
# 7. Render
# --------------------------------------------------------------------------
CPU_MODEL=$(awk -F': ' '/model name/ {print $2; exit}' /proc/cpuinfo 2>/dev/null)
TOTAL_RAM_MB=$(awk '/MemTotal/ {printf "%d", $2/1024}' /proc/meminfo 2>/dev/null)
KERNEL_RELEASE=$(uname -r)
HOSTNAME_VAL=$(hostname 2>/dev/null)
DECK_PRESENT=0
[ -f "${REPO_ROOT}/command_deck/backend/app.py" ] && DECK_PRESENT=1
ANSIBLE_PRESENT=0
[ -f "${REPO_ROOT}/ansible.cfg" ] && ANSIBLE_PRESENT=1
RECOVERY_PRESENT=0
for bin in /usr/local/bin/node-health-check /usr/local/bin/node_health_check.sh; do
    [ -f "${bin}" ] && { RECOVERY_PRESENT=1; break; }
done

DRIVERS_OK_JSON=$(printf '%s\n' "${DRIVER_OK[@]:-}" | json_string_array)
DRIVERS_MISSING_JSON=$(printf '%s\n' "${DRIVER_MISSING[@]:-}" | json_string_array)
DISKS_JSON=$(lsblk -dpno NAME,SIZE,TYPE 2>/dev/null | awk '$3=="disk" && $1 !~ /loop|sr/ {print}' | json_string_array)
NICS_JSON=$(ls /sys/class/net 2>/dev/null | json_string_array)

if [ "${JSON_ONLY}" -eq 0 ]; then
    echo "=============================================================================="
    echo " Pipecat CommandDeck Node Audit  (${HOSTNAME_VAL} / ${MAC_ADDR})"
    echo "=============================================================================="
    echo "  Running in RAMOS:      ${RUNNING_IN_RAM}"
    echo "  Kernel:                ${KERNEL_RELEASE}"
    echo "  Control plane:         ${CONTROL_PLANE_IP} (API ${API_URL})"
    echo "  Target disk:           ${TARGET_DISK:-none}"
    echo "  Root partition:        ${ROOT_PART:-none}"
    echo "  Installed core:        ${INSTALLED_VERSION:-none} ${INSTALLED_OS}"
    echo "  Target version:        ${TARGET_VERSION}"
    echo "  Drivers missing:       ${DRIVER_MISSING[*]:-none}"
    echo "  Nomad nodes ready:     ${HEALTHY_NODES}/${TOTAL_NODES} (${NOMAD_BASE})"
    echo "------------------------------------------------------------------------------"
    echo "  VERDICT: ${VERDICT}"
    echo "  ${VERDICT_REASON}"
    echo "=============================================================================="
fi

cat <<EOF
{
  "verdict": "${VERDICT}",
  "verdict_reason": "$(json_escape "${VERDICT_REASON}")",
  "timestamp": $(date -u +%s),
  "node": {
    "hostname": "$(json_escape "${HOSTNAME_VAL}")",
    "mac": "${MAC_ADDR}",
    "iface": "${DEFAULT_IFACE}",
    "kernel": "${KERNEL_RELEASE}",
    "cpu": "$(json_escape "${CPU_MODEL}")",
    "ram_mb": ${TOTAL_RAM_MB:-0},
    "control_plane_ip": "${CONTROL_PLANE_IP}"
  },
  "boot_mode": {
    "running_in_ram": ${RUNNING_IN_RAM},
    "squashfs": "$(json_escape "${LIVE_SQUASHFS}")"
  },
  "storage": {
    "target_disk": "$(json_escape "${TARGET_DISK}")",
    "root_partition": "$(json_escape "${ROOT_PART}")",
    "disks": ${DISKS_JSON:-[]}
  },
  "os": {
    "installed_version": "$(json_escape "${INSTALLED_VERSION}")",
    "target_version": "$(json_escape "${TARGET_VERSION}")",
    "pretty_name": "$(json_escape "${INSTALLED_OS}")"
  },
  "drivers": {
    "ok": ${DRIVERS_OK_JSON:-[]},
    "missing": ${DRIVERS_MISSING_JSON:-[]},
    "nic_firmware_present": ${FIRMWARE_OK}
  },
  "golden_image": {
    "path": "$(json_escape "${GOLDEN_IMAGE}")",
    "size_bytes": ${GOLDEN_SIZE:-0},
    "kernel": "$(json_escape "${GOLDEN_KERNEL}")",
    "has_command_deck": ${GOLDEN_HAS_DECK},
    "has_ansible_playbooks": ${GOLDEN_HAS_ANSIBLE},
    "has_recovery_scripts": ${GOLDEN_HAS_RECOVERY}
  },
  "capabilities": {
    "command_deck": ${DECK_PRESENT},
    "ansible": ${ANSIBLE_PRESENT},
    "recovery_scripts": ${RECOVERY_PRESENT},
    "kexec": $( [ -x /usr/sbin/kexec ] || have kexec && echo 1 || echo 0 ),
    "smartctl": $( have smartctl && echo 1 || echo 0 ),
    "unsquashfs": $( have unsquashfs && echo 1 || echo 0 )
  },
  "cluster": {
    "api_reachable": $([ "${boot_action}" != "unknown" ] && echo 1 || echo 0),
    "nomad_reachable": ${NOMAD_REACHABLE},
    "nomad_nodes_total": ${TOTAL_NODES:-0},
    "nomad_nodes_ready": ${HEALTHY_NODES:-0},
    "boot_action": "${boot_action}",
    "boot_kernel_url": "$(json_escape "${boot_kernel_url}")",
    "ramos_fetch_url": "$(json_escape "${boot_ramos_url}")"
  }
}
EOF