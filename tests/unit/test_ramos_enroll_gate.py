import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GATE = REPO_ROOT / "os-image" / "config" / "includes.chroot" / "usr" / "local" / "bin" / "ramos-enroll-gate"
IMPRINT = REPO_ROOT / "initial-setup" / "modules" / "00-usb-imprint.sh"
USB_IMPRINT_TOOL = REPO_ROOT / "scripts" / "imprint_usb_keychain.sh"
AUDIT_SVC = REPO_ROOT / "os-image" / "config" / "includes.chroot" / "etc" / "systemd" / "system" / "ramos-audit.service"
ENABLE_HOOK = REPO_ROOT / "os-image" / "config" / "hooks" / "live" / "02-enable-services.chroot"


def _run_gate(env_overrides: dict[str, str]) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.update(
        {
            "RAMOS_SKIP_BLKID": "true",
            "RAMOS_TOKEN_PRESENT": "false",
        }
    )
    env.update(env_overrides)
    return subprocess.run(
        ["bash", str(GATE)],
        env=env,
        capture_output=True,
        text=True,
    )


def test_scripts_parse_cleanly():
    for path in (GATE, IMPRINT, USB_IMPRINT_TOOL, ENABLE_HOOK):
        res = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
        assert res.returncode == 0, f"bash -n failed for {path}: {res.stderr}"
    assert os.access(GATE, os.X_OK), f"{GATE} must be executable"
    assert AUDIT_SVC.is_file()


def test_no_bundle_parks_manual_required(tmp_path):
    res = _run_gate(
        {
            "RAMOS_KEYS_DIR": str(tmp_path / "missing"),
            "RAMOS_NODE_SWARM_FILE": str(tmp_path / "node_swarm"),
        }
    )
    assert res.returncode == 0
    assert "DECISION=MANUAL_REQUIRED" in res.stdout
    assert "REASON=no_bundle" in res.stdout


def test_encrypted_bundle_without_hardware_token_fails_closed(tmp_path):
    keys_dir = tmp_path / "keys"
    keys_dir.mkdir()
    (keys_dir / "keychain_bundle.tar.gz.fido2.enc").write_bytes(b"encrypted")
    res = _run_gate(
        {
            "RAMOS_KEYS_DIR": str(keys_dir),
            "RAMOS_NODE_SWARM_FILE": str(tmp_path / "node_swarm"),
            "RAMOS_TOKEN_PRESENT": "false",
        }
    )
    assert res.returncode == 0
    assert "DECISION=MANUAL_REQUIRED" in res.stdout
    assert "REASON=no_hardware_token" in res.stdout


def test_swarm_id_mismatch_refuses_enrollment(tmp_path):
    keys_dir = tmp_path / "keys"
    keys_dir.mkdir()
    (keys_dir / "keychain_bundle.tar.gz.fido2.enc").write_bytes(b"encrypted")
    (keys_dir / "swarm_id").write_text("swarm-alpha\n", encoding="utf-8")
    node_swarm = tmp_path / "node_swarm"
    node_swarm.write_text("swarm-beta\n", encoding="utf-8")

    res = _run_gate(
        {
            "RAMOS_KEYS_DIR": str(keys_dir),
            "RAMOS_NODE_SWARM_FILE": str(node_swarm),
            "RAMOS_TOKEN_PRESENT": "true",
        }
    )
    assert res.returncode == 1
    assert "DECISION=MISMATCH" in res.stdout
    assert "NODE_SWARM_ID=swarm-beta" in res.stdout
    assert "BUNDLE_SWARM_ID=swarm-alpha" in res.stdout


def test_matching_swarm_id_with_token_authorizes_enroll(tmp_path):
    keys_dir = tmp_path / "keys"
    keys_dir.mkdir()
    (keys_dir / "keychain_bundle.tar.gz.fido2.enc").write_bytes(b"encrypted")
    (keys_dir / "swarm_id").write_text("swarm-alpha\n", encoding="utf-8")
    node_swarm = tmp_path / "node_swarm"
    node_swarm.write_text("swarm-alpha\n", encoding="utf-8")

    res = _run_gate(
        {
            "RAMOS_KEYS_DIR": str(keys_dir),
            "RAMOS_NODE_SWARM_FILE": str(node_swarm),
            "RAMOS_TOKEN_PRESENT": "true",
        }
    )
    assert res.returncode == 0
    assert "DECISION=ENROLL" in res.stdout
    assert "SWARM_ID=swarm-alpha" in res.stdout


def test_usb_imprint_decrypts_into_tmpfs_and_enforces_cli_key_mode():
    text = IMPRINT.read_text(encoding="utf-8")
    assert 'DECRYPT_DIR="/run/cluster_keys"' in text
    assert "chmod 700" in text
    assert "trap cleanup_imprint_tmp EXIT" in text
    assert "chmod 640 /etc/nomad.d/tls/cli.key.pem" in text
    assert "chmod 644 /etc/nomad.d/tls/cli.key.pem" not in text
    assert "/etc/pipecat_swarm_id" in text


def test_imprint_tool_embeds_swarm_id():
    text = USB_IMPRINT_TOOL.read_text(encoding="utf-8")
    assert "--swarm-id" in text
    assert '$STAGING_DIR/swarm_id' in text


def test_enable_hook_enables_audit_service():
    text = ENABLE_HOOK.read_text(encoding="utf-8")
    assert "systemctl enable ramos-audit.service" in text
