"""Unit tests for the console-only RAMOS status panel."""

import importlib.machinery
import importlib.util
import io
from pathlib import Path

RAMOS_STATUS_PATH = (
    Path(__file__).resolve().parents[2]
    / "os-image/config/includes.chroot/usr/local/bin/ramos-status"
)


def _load_ramos_status():
    loader = importlib.machinery.SourceFileLoader("ramos_status", str(RAMOS_STATUS_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_render_includes_network_swarm_and_ssh(tmp_path, monkeypatch):
    mod = _load_ramos_status()
    state_dir = tmp_path / "ramos-status"
    state_dir.mkdir()
    state_file = state_dir / "state"
    state_file.write_text("STAGE=AUDIT\nSTATUS=warning\nMESSAGE=No root partition\n", encoding="utf-8")
    gate_file = state_dir / "enroll-gate.env"
    gate_file.write_text(
        "ENROLL_DECISION=MANUAL_PROVISION\nENROLL_SWARM_ID=swarm-test\nENROLL_REASON=no_token\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(mod, "STATE_DIR", str(state_dir))
    monkeypatch.setattr(mod, "STATE_FILE", str(state_file))

    def fake_run(args, timeout=2.0):
        if args[:3] == ["ip", "-4", "-o"]:
            return "2: eth0    inet 192.168.1.200/24 brd 192.168.1.255 scope global eth0"
        if args[:4] == ["ip", "-4", "route", "show"]:
            return "default via 192.168.1.254 dev eth0"
        if args[:2] == ["systemctl", "is-active"]:
            return "active"
        if args[:2] == ["ssh-keygen", "-lf"]:
            return "256 SHA256:abc123def456 root@ramos (ED25519)"
        return ""

    monkeypatch.setattr(mod, "_run_cmd", fake_run)
    monkeypatch.setattr(
        mod,
        "_read_first_line",
        lambda path: {
            "/etc/pipecat_controller_ip": "192.168.1.216",
            "/etc/pipecat_swarm_id": "swarm-192-168-1-216",
            "/opt/cluster_keys/swarm_id": "swarm-test",
        }.get(path, ""),
    )
    monkeypatch.setattr(
        mod,
        "_ssh_config_effective",
        lambda: {"port": "22", "passwordauthentication": "no", "permitrootlogin": "no"},
    )

    buf = io.StringIO()
    rendered = mod.render(out=buf, color=False)

    assert "NETWORK" in rendered
    assert "eth0=192.168.1.200/24" in rendered
    assert "192.168.1.254" in rendered
    assert "192.168.1.216" in rendered
    assert "SWARM" in rendered
    assert "swarm-192-168-1-216" in rendered
    assert "swarm-test" in rendered
    assert "MANUAL_PROVISION | swarm-test | no_token" in rendered
    assert "SSH" in rendered
    assert "active | port=22 | pass_auth=no | root=no" in rendered
    assert "SHA256:abc123def456" in rendered
    assert "ACTIONS (press key)" in rendered
    assert "[1] Install / Bootstrap" in rendered
    assert "[4] Open Root Shell on tty1" in rendered


def test_uninitialized_state_leaves_stages_pending(tmp_path, monkeypatch):
    mod = _load_ramos_status()
    missing_state = tmp_path / "ramos-status" / "state"
    monkeypatch.setattr(mod, "STATE_DIR", str(tmp_path / "ramos-status"))
    monkeypatch.setattr(mod, "STATE_FILE", str(missing_state))
    monkeypatch.setattr(mod, "_run_cmd", lambda args, timeout=2.0: "")
    monkeypatch.setattr(mod, "_read_first_line", lambda path: "")
    monkeypatch.setattr(
        mod,
        "_ssh_config_effective",
        lambda: {"port": "22", "passwordauthentication": "no", "permitrootlogin": "no"},
    )

    buf = io.StringIO()
    rendered = mod.render(out=buf, color=False)

    assert "[ ] FETCH" in rendered
    assert "[ ] VERIFY" in rendered
    assert "[ ] AUDIT" in rendered
    assert "[ ] VERDICT" in rendered
    assert "[x]" not in rendered
    assert "Waiting for boot audit (ramos-audit.service)..." in rendered


def test_dispatch_menu_key_runs_expected_commands():
    mod = _load_ramos_status()
    calls = []

    def fake_runner(cmd, out=None, pause=True):
        calls.append((cmd, pause))
        return 0

    buf = io.StringIO()
    assert mod._dispatch_menu_key("3", out=buf, runner=fake_runner) is True
    assert mod._dispatch_menu_key("4", out=buf, runner=fake_runner) is True
    assert mod._dispatch_menu_key("5", out=buf, runner=fake_runner, confirmer=lambda *a, **k: False) is True
    assert mod._dispatch_menu_key("6", out=buf, runner=fake_runner, confirmer=lambda *a, **k: True) is True
    assert mod._dispatch_menu_key("z", out=buf, runner=fake_runner) is False

    assert calls[0] == (["systemctl", "restart", "ramos-audit.service"], False)
    assert calls[1][0][1] == "-l"
    assert calls[2] == (["systemctl", "poweroff"], False)
    assert len(calls) == 3


def test_render_includes_hardware_audit_and_unprefixed_gate(tmp_path, monkeypatch):
    mod = _load_ramos_status()
    state_dir = tmp_path / "ramos-status"
    state_dir.mkdir()
    (state_dir / "state").write_text("STAGE=VERDICT\nSTATUS=ok\nMESSAGE=Ready\n", encoding="utf-8")
    (state_dir / "enroll-gate.env").write_text(
        "DECISION=MANUAL_REQUIRED\nREASON=no_bundle\n",
        encoding="utf-8",
    )
    (state_dir / "audit.json").write_text(
        '{"verdict":"STAY_IN_RAM","verdict_reason":"No root partition",'
        '"node":{"cpu":"Intel Xeon","ram_mb":16384},'
        '"storage":{"target_disk":"/dev/nvme0n1","root_partition":""},'
        '"drivers":{"ok":["nvme","e1000e"],"missing":["amdgpu"]},'
        '"os":{"installed_version":"","target_version":"v1.27.0"}}',
        encoding="utf-8",
    )

    monkeypatch.setattr(mod, "STATE_DIR", str(state_dir))
    monkeypatch.setattr(mod, "STATE_FILE", str(state_dir / "state"))
    monkeypatch.setattr(mod, "_run_cmd", lambda args, timeout=2.0: "")
    monkeypatch.setattr(mod, "_read_first_line", lambda path: "")
    monkeypatch.setattr(
        mod,
        "_ssh_config_effective",
        lambda: {"port": "22", "passwordauthentication": "no", "permitrootlogin": "no"},
    )

    buf = io.StringIO()
    rendered = mod.render(out=buf, color=False)

    assert "HARDWARE AUDIT" in rendered
    assert "STAY_IN_RAM (No root partition)" in rendered
    assert "Intel Xeon | 16384 MB | disk=/dev/nvme0n1 (root=none)" in rendered
    assert "ok=2, missing=amdgpu" in rendered
    assert "none (target=v1.27.0)" in rendered
    assert "MANUAL_REQUIRED | no_bundle" in rendered


def test_sync_with_controller_sends_heartbeat_and_acks_command(tmp_path, monkeypatch):
    mod = _load_ramos_status()
    state_dir = tmp_path / "ramos-status"
    state_dir.mkdir()
    (state_dir / "state").write_text("STAGE=VERDICT\nSTATUS=ok\nMESSAGE=Ready\n", encoding="utf-8")
    monkeypatch.setattr(mod, "STATE_DIR", str(state_dir))
    monkeypatch.setattr(mod, "STATE_FILE", str(state_dir / "state"))
    monkeypatch.setenv("RAMOS_CONTROLLER_URL", "http://192.168.1.148:8007")
    monkeypatch.setattr(mod, "_primary_mac_and_ip", lambda: ("00:11:22:33:44:55", "192.168.1.205"))

    calls = []

    def fake_http_json(url, payload=None, timeout=2.0):
        calls.append((url, payload))
        if "/api/pxe/node-command?" in url:
            return {"command": {"id": "cmd123", "action": "audit", "options": {}}}
        return {"status": "ok"}

    monkeypatch.setattr(mod, "_http_json", fake_http_json)
    monkeypatch.setattr(mod, "_execute_remote_command", lambda cmd, out=None: ("completed", "rc=0"))

    mod._sync_with_controller()

    assert len(calls) == 3
    assert calls[0][0].endswith("/api/cluster/node-status")
    assert calls[0][1]["status"] == "RAMOS"
    assert calls[0][1]["details"]["running_in_ram"] is True
    assert "/api/pxe/node-command?mac=" in calls[1][0]
    assert calls[2][0].endswith("/api/pxe/node-command/ack")
    assert calls[2][1]["cmd_id"] == "cmd123"
    assert calls[2][1]["status"] == "completed"
