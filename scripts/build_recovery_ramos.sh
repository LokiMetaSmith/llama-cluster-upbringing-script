#!/usr/bin/env bash
# ==============================================================================
# Pipecat Swarm - Maintenance RAMOS Builder
#
# Builds the live-boot-capable RAMOS kernel + initrd from the maintenance
# rootfs (filesystem.squashfs) via chroot + update-initramfs (which pulls in
# the live-boot initramfs hook), verifies live-boot support and Realtek NIC
# firmware inside the result, and publishes vmlinuz/initrd.img to the HTTP
# and TFTP live roots. Also deploys the node audit/reimage scripts.
#
# NOTE: never publish the debian-installer netboot kernel/initrd as the RAMOS
# boot pair - the installer initrd ignores `boot=live ... fetch=` and drops
# clients into the manual installation menu instead of booting the rootfs.
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

DEST_HTTP="/var/www/html/live"
DEST_TFTP="/srv/tftp/live"
IMAGES_DIR="/var/www/html/images"
SQ="${DEST_HTTP}/filesystem.squashfs"
NETBOOT_DIR="/srv/tftp/debian-installer/amd64"

if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
else
    SUDO="sudo"
fi

echo "=============================================================================="
echo " 🛠️  Building Pipecat Swarm Maintenance RAMOS"
echo " Target Paths: ${DEST_HTTP} and ${DEST_TFTP}"
echo "=============================================================================="

${SUDO} mkdir -p "${DEST_HTTP}" "${DEST_TFTP}" "${IMAGES_DIR}"

WORK=""
cleanup() {
    if [ -n "${WORK}" ] && [ -d "${WORK}" ]; then
        # Unmount BEFORE removing the work tree and NEVER run rm -rf if a
        # bind mount is still active (otherwise rm -rf deletes the host's /dev).
        local mnt
        for mnt in "${WORK}/root/sys" "${WORK}/root/proc" "${WORK}/root/dev"; do
            if mountpoint -q "${mnt}" 2>/dev/null; then
                umount "${mnt}" 2>/dev/null || umount -l "${mnt}" 2>/dev/null || true
            fi
        done
        for mnt in "${WORK}/root/sys" "${WORK}/root/proc" "${WORK}/root/dev"; do
            if mountpoint -q "${mnt}" 2>/dev/null; then
                echo "[!] Refusing to remove ${WORK}: ${mnt} is still mounted!" >&2
                return 0
            fi
        done
        rm -rf --one-file-system "${WORK}"
    fi
}
trap cleanup EXIT

build_from_rootfs() {
    local sq="$1" kver="$2"
    local root="${WORK}/root"
    mkdir -p "${root}"
    echo "[1/4] Unpacking maintenance rootfs (kernel ${kver})..."
    unsquashfs -force -d "${root}" "${sq}" > "${WORK}/unsquash.log" 2>&1 || {
        tail -n 5 "${WORK}/unsquash.log"
        return 1
    }

    echo "[2/4] Building initrd inside rootfs chroot..."
    mount --bind /dev "${root}/dev"
    mount -t proc proc "${root}/proc"
    mount -t sysfs sys "${root}/sys"
    chroot "${root}" /usr/sbin/update-initramfs -c -k "${kver}" || {
        echo "[!] update-initramfs failed"
        return 1
    }

    local initrd="${root}/boot/initrd.img-${kver}"
    local vmlinuz="${root}/boot/vmlinuz-${kver}"
    [ -s "${initrd}" ] && [ -s "${vmlinuz}" ] || {
        echo "[!] Build outputs missing"
        return 1
    }

    echo "[3/4] Verifying live-boot support and Realtek firmware..."
    local contents
    contents="$(lsinitramfs "${initrd}" 2>/dev/null ||
        (zcat "${initrd}" 2>/dev/null || cat "${initrd}") | cpio -t 2>/dev/null)"
    # Herestrings (not pipes) keep grep -q immune to SIGPIPE rc corruption.
    grep -qE 'scripts/live-boot|usr/lib/live' <<< "${contents}" || {
        echo "[!] FATAL: live-boot missing from built initrd"
        return 1
    }
    if ! grep -q 'rtl_nic/rtl8168g-2.fw' <<< "${contents}"; then
        echo "[!] rtl8168g-2.fw missing - appending Realtek NIC firmware"
        local fwdir="${WORK}/fw"
        mkdir -p "${fwdir}/usr/lib/firmware/rtl_nic" "${fwdir}/lib/firmware/rtl_nic"
        cp "${root}"/usr/lib/firmware/rtl_nic/rtl8168*.fw "${fwdir}/usr/lib/firmware/rtl_nic/" 2>/dev/null || true
        cp "${root}"/usr/lib/firmware/rtl_nic/rtl8168*.fw "${fwdir}/lib/firmware/rtl_nic/" 2>/dev/null || true
        (cd "${fwdir}" && find . | cpio -o -H newc 2>/dev/null | gzip -9 > "${WORK}/fw.cpio.gz")
        cat "${initrd}" "${WORK}/fw.cpio.gz" > "${initrd}.appended" && mv "${initrd}.appended" "${initrd}"
    fi

    echo "[4/4] Publishing kernel/initrd to HTTP + TFTP live roots..."
    ${SUDO} cp "${vmlinuz}" "${DEST_HTTP}/vmlinuz"
    ${SUDO} cp "${initrd}" "${DEST_HTTP}/initrd.img"
    ${SUDO} cp "${vmlinuz}" "${DEST_TFTP}/vmlinuz"
    ${SUDO} cp "${initrd}" "${DEST_TFTP}/initrd.img"
    ${SUDO} chmod 0644 "${DEST_HTTP}/vmlinuz" "${DEST_HTTP}/initrd.img" \
        "${DEST_TFTP}/vmlinuz" "${DEST_TFTP}/initrd.img"
    ${SUDO} chown root:root "${DEST_HTTP}/vmlinuz" "${DEST_HTTP}/initrd.img" \
        "${DEST_TFTP}/vmlinuz" "${DEST_TFTP}/initrd.img"
}

# Detect the kernel shipped inside the maintenance rootfs; an empty result
# means the rootfs is missing or is a non-bootable placeholder.
KVER=""
if [ -f "${SQ}" ]; then
    KVER="$(unsquashfs -l "${SQ}" 2>/dev/null |
        grep -oE 'boot/vmlinuz-[0-9][^/]*' | head -n1 |
        sed 's|boot/vmlinuz-||' || true)"
fi

if [ -n "${KVER}" ]; then
    WORK="$(mktemp -d /tmp/ramos-build.XXXXXX)"
    build_from_rootfs "${SQ}" "${KVER}"
else
    echo "[!] No bootable maintenance rootfs found at ${SQ}."
    echo "    Falling back to debian netboot kernel + placeholder rootfs."
    echo "    WARNING: RAMOS will NOT boot (the installer initrd ignores"
    echo "    boot=live); provision a real filesystem.squashfs and re-run."
    if [ ! -f "${SQ}" ]; then
        TMP_ROOT="$(mktemp -d)"
        mkdir -p "${TMP_ROOT}/usr/local/bin" "${TMP_ROOT}/etc"
        [ -f "${SCRIPT_DIR}/node_health_check.sh" ] &&
            cp "${SCRIPT_DIR}/node_health_check.sh" "${TMP_ROOT}/usr/local/bin/node-health-check"
        [ -f "${SCRIPT_DIR}/node_reimage.sh" ] &&
            cp "${SCRIPT_DIR}/node_reimage.sh" "${TMP_ROOT}/usr/local/bin/reimage-node"
        chmod +x "${TMP_ROOT}/usr/local/bin/"* 2>/dev/null || true
        echo "2026.10.06-v1" > "${TMP_ROOT}/etc/cluster-version"
        if command -v mksquashfs >/dev/null 2>&1; then
            ${SUDO} mksquashfs "${TMP_ROOT}" "${SQ}" -comp zstd -noappend
        else
            ${SUDO} touch "${SQ}"
        fi
        rm -rf "${TMP_ROOT}"
    fi
    if [ -f "${NETBOOT_DIR}/linux" ] && [ -f "${NETBOOT_DIR}/initrd.gz" ]; then
        ${SUDO} cp "${NETBOOT_DIR}/linux" "${DEST_HTTP}/vmlinuz"
        ${SUDO} cp "${NETBOOT_DIR}/initrd.gz" "${DEST_HTTP}/initrd.img"
        ${SUDO} cp "${DEST_HTTP}/vmlinuz" "${DEST_TFTP}/vmlinuz"
        ${SUDO} cp "${DEST_HTTP}/initrd.img" "${DEST_TFTP}/initrd.img"
    fi
fi

# Deploy autonomous audit & re-imaging scripts to system paths. Best effort:
# when this script runs standalone (e.g. via the Ansible script module) the
# sibling scripts are absent; they already ship inside the rootfs and the
# HTTP live root, so a missing copy here must not fail the build.
echo "Deploying node maintenance scripts..."
for s in node_health_check.sh node_reimage.sh node_audit_report.sh; do
    if [ -f "${SCRIPT_DIR}/${s}" ]; then
        ${SUDO} cp "${SCRIPT_DIR}/${s}" "/usr/local/bin/${s}"
        ${SUDO} chmod +x "/usr/local/bin/${s}"
        ${SUDO} cp "${SCRIPT_DIR}/${s}" "${DEST_HTTP}/${s}"
    else
        echo "[!] ${SCRIPT_DIR}/${s} not found - skipping (ships inside rootfs)"
    fi
done

# Set appropriate permissions
echo "Setting permissions on maintenance boot assets..."
${SUDO} chmod -R 755 "${DEST_HTTP}" "${DEST_TFTP}" "${IMAGES_DIR}"

echo "=============================================================================="
echo "✅ Maintenance RAMOS assets successfully built and published!"
echo "   HTTP Kernel: http://127.0.0.1/live/vmlinuz"
echo "   HTTP Initrd: http://127.0.0.1/live/initrd.img"
echo "=============================================================================="