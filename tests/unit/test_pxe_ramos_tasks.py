import os
"""Regression tests for the PXE maintenance RAMOS build wiring.

The pxe_server role must never publish the debian-installer netboot
kernel/initrd as the RAMOS boot pair: the installer initrd ignores
`boot=live ... fetch=` and drops clients into the manual installation menu
instead of booting ``filesystem.squashfs``. The RAMOS kernel/initrd must be
built from the maintenance rootfs via ``scripts/build_recovery_ramos.sh``
(chroot + ``update-initramfs``, which pulls in the live-boot hook).
"""

import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ROLE_TASKS = REPO_ROOT / "ansible" / "roles" / "pxe_server" / "tasks" / "main.yaml"
RAMOS_SCRIPT = REPO_ROOT / "scripts" / "build_recovery_ramos.sh"


def _load_tasks():
    with ROLE_TASKS.open() as fh:
        return yaml.safe_load(fh)


def test_role_does_not_copy_installer_initrd_as_ramos():
    """The netboot populate task must be gone; no copy may publish the
    debian-installer initrd.gz as /var/www/html/live/initrd.img."""
    tasks = _load_tasks()
    for task in tasks:
        name = str(task.get("name", ""))
        assert "Populate maintenance RAMOS kernel and initrd from netboot" not in name
        copy = task.get("copy") or {}
        src = str(copy.get("src", ""))
        dest = str(copy.get("dest", ""))
        assert not (
            "debian-installer" in src and dest.endswith("live/initrd.img")
        ), f"role still publishes installer initrd as RAMOS initrd: {name}"


def test_role_checks_liveboot_support_before_building():
    """A registered check task must gate the RAMOS build on whether the
    current initrd actually contains live-boot support."""
    tasks = _load_tasks()
    check = next(
        (t for t in tasks if "live-boot" in str(t.get("name", ""))), None
    )
    assert check is not None, "missing live-boot check task in pxe_server role"
    assert check.get("register") == "ramos_liveboot_check"
    assert check.get("changed_when") is False
    assert check.get("failed_when") is False


def test_role_builds_ramos_from_rootfs_when_check_fails():
    """The build task must invoke scripts/build_recovery_ramos.sh and only
    run when the live-boot check fails."""
    tasks = _load_tasks()
    build = next(
        (
            t
            for t in tasks
            if "build_recovery_ramos.sh" in str(t.get("script", "") or "")
        ),
        None,
    )
    assert build is not None, "missing RAMOS build task invoking build_recovery_ramos.sh"
    assert build.get("when") == "ramos_liveboot_check.rc != 0"


def test_build_script_is_valid_bash():
    result = subprocess.run(
        ["bash", "-n", str(RAMOS_SCRIPT)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_build_script_builds_from_rootfs_and_verifies_liveboot():
    """The script must build the initrd from inside the rootfs chroot and
    verify live-boot support in the result."""
    text = RAMOS_SCRIPT.read_text()
    assert "update-initramfs -c -k" in text
    assert "chroot" in text
    assert "scripts/live-boot|usr/lib/live" in text
    # The installer netboot initrd may only appear as an explicit fallback
    # for the no-rootfs case, never as the primary publish path.
    assert text.index("update-initramfs -c -k") < text.index("initrd.gz")

AUDIT_SCRIPT = REPO_ROOT / "scripts" / "node_audit_report.sh"
DECK_HOOK = (
    REPO_ROOT
    / "os-image"
    / "config"
    / "hooks"
    / "live"
    / "03-setup-command-deck.chroot"
)


def test_node_audit_script_is_valid_bash_and_executable():
    """The CommandDeck self-assessment agent must parse and ship executable."""
    assert AUDIT_SCRIPT.is_file(), f"missing {AUDIT_SCRIPT}"
    assert os.access(AUDIT_SCRIPT, os.X_OK), f"{AUDIT_SCRIPT} is not executable"
    result = subprocess.run(
        ["bash", "-n", str(AUDIT_SCRIPT)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_node_audit_script_is_read_only():
    """The audit agent must never mutate the machine: no re-image, no writes to
    the target disk, no kexec. Destructive recovery belongs to
    node_health_check.sh so an operator can read the verdict first."""
    text = AUDIT_SCRIPT.read_text()
    for forbidden in ("node_reimage", "reimage-node", "kexec -e", "mkfs", "sgdisk", "parted"):
        assert forbidden not in text, f"audit agent must stay read-only, found: {forbidden}"
    # It may inspect the root filesystem, but only read-only.
    assert "mount -o ro" in text


def test_node_audit_distinguishes_missing_disk_from_blank_disk():
    """A present target disk with no root partition must report UPDATE_CORE,
    not 'No non-removable target disk detected'."""
    text = AUDIT_SCRIPT.read_text()
    assert 'elif [ -z "${TARGET_DISK}" ]; then' in text
    assert 'elif [ -z "${ROOT_PART}" ]; then' in text
    assert "no root partition found; install required." in text


def test_node_audit_script_derives_addresses_dynamically():
    """No hardcoded controller IPs: the agent discovers the control plane and
    must not fall back to a baked-in LAN address."""
    text = AUDIT_SCRIPT.read_text()
    for hardcoded in ("192.168.1.148", "192.168.1.216", "100.64.0.1"):
        assert hardcoded not in text, f"hardcoded address in audit agent: {hardcoded}"
    # Control plane resolution must consult routing/interface state.
    assert "ip route show default" in text


def test_node_audit_script_uses_cli_nomad_certs():
    """Nomad probes must use the dedicated CLI credentials, never the daemon
    cert.pem/key.pem identities (see the Nomad TLS invariant)."""
    text = AUDIT_SCRIPT.read_text()
    assert "cli.cert.pem" in text
    assert "cli.key.pem" in text
    # The daemon identities must only appear as things to reject, not to use.
    assert "basename" in text


def test_build_script_publishes_node_audit_agent():
    """The RAMOS build must deploy the audit agent next to the other
    maintenance scripts, or CommandDeck has nothing to run."""
    text = RAMOS_SCRIPT.read_text()
    assert "node_audit_report.sh" in text


def test_live_build_hook_installs_maintenance_agents():
    """The live-build chroot hook must place the maintenance agents on PATH so
    a freshly built RAMOS image can serve the self-assessment."""
    assert DECK_HOOK.is_file(), f"missing {DECK_HOOK}"
    text = DECK_HOOK.read_text()
    for agent in ("node-health-check", "reimage-node", "node-audit-report"):
        assert agent in text, f"chroot hook does not install {agent}"
    result = subprocess.run(
        ["sh", "-n", str(DECK_HOOK)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
