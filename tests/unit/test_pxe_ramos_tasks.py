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