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
