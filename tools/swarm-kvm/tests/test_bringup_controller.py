"""Tests for the bringup-controller state machine.

All hardware is mocked: MockCaptureClient (vary=True so binding
verification sees frame changes), MockActuatorClient (records HID
commands), MockVlmClient (scripted decisions), and injected
tcp_connect/dhcp_lookup/clock functions. No network, no ESP32, no VLM.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from actuator_client import MockActuatorClient
from bridge_core import SessionBusyError, SessionManager
from capture_client import MockCaptureClient
from controller import (
    BringupController,
    BringupError,
    BringupPxeTimeout,
    ConsulKvLock,
    InMemoryLock,
    load_board_profile,
    load_targets,
    main,
)
from vlm_client import MockVlmClient, VlmError, extract_json, validate_decision

REPO_TARGETS = Path(__file__).parent.parent / "bringup-controller" / "targets.yaml"


def make_controller(
    tmp_path: Path,
    *,
    classify_script=None,
    decide_script=None,
    diagnose_script=None,
    dhcp_fn=lambda mac: "192.168.1.240",
    tcp_fn=lambda ip, port, timeout: True,
    timeout_sec=60,
    poll_sec=1,
    profile_name="test_board",
    target_id="test-node",
    lock=None,
) -> BringupController:
    """Build a controller against a synthetic targets file + board profile."""
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir(exist_ok=True)
    (profiles_dir / f"{profile_name}.yaml").write_text(
        f"""
name: {profile_name}
post_and_entry:
  bios_entry_key: "F2"
  fallback_entry_key: "DEL"
  macro_interval_ms: 150
  macro_duration_ms: 8000
  post_settle_sec: 0
target_settings:
  - "UEFI network stack enabled"
navigation: []
safety_guards:
  forbidden_menus:
    - "Flash Update"
    - "Secure Erase"
max_bios_steps: 40
"""
    )
    targets_file = tmp_path / "targets.yaml"
    targets_file.write_text(
        f"""
profiles_dir: profiles
targets:
  {target_id}:
    capture_url: "http://capture.test:8095"
    actuator_id: "kvm-{target_id}"
    mac: "52:54:00:aa:bb:04"
    board_profile: "{profile_name}"
    verification:
      pxe_timeout_sec: {timeout_sec}
      poll_interval_sec: {poll_sec}
      ssh_port: 22
"""
    )

    capture = MockCaptureClient(vary=True)
    actuator = MockActuatorClient()
    vlm = MockVlmClient(classify_script=classify_script, decide_script=decide_script,
                        diagnose_script=diagnose_script)
    session_mgr = SessionManager(lease_ttl_s=3600)

    return BringupController(
        target_id=target_id,
        targets_path=targets_file,
        capture=capture,
        actuator=actuator,
        vlm=vlm,
        session_mgr=session_mgr,
        lock=lock or InMemoryLock(),
        sleep_fn=lambda s: None,
        tcp_connect_fn=tcp_fn,
        dhcp_lookup_fn=dhcp_fn,
        owner="test-owner",
    )


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------


def test_load_targets_and_profile():
    bindings, profiles_dir, targets = load_targets(REPO_TARGETS)
    assert "node-04" in targets
    assert bindings["node-04"]["actuator_id"] == "kvm-node-04"

    profile = load_board_profile(REPO_TARGETS.parent / profiles_dir, "dell_optiplex_7090")
    assert profile["post_and_entry"]["bios_entry_key"] == "F2"
    assert "Flash Update" in profile["safety_guards"]["forbidden_menus"]


def test_unknown_target_raises(tmp_path):
    (tmp_path / "targets.yaml").write_text(
        "profiles_dir: profiles\n"
        "targets:\n"
        "  other-node:\n"
        "    capture_url: http://x:8095\n"
        "    actuator_id: kvm-other\n"
        "    mac: 52:54:00:00:00:01\n"
        "    board_profile: p\n"
    )
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "p.yaml").write_text(
        "name: p\npost_and_entry: {}\ntarget_settings: []\nsafety_guards: {}\n"
    )
    with pytest.raises(BringupError, match="Unknown target_id"):
        BringupController(
            target_id="missing-node",
            targets_path=tmp_path / "targets.yaml",
            capture=MockCaptureClient(),
            actuator=MockActuatorClient(),
            vlm=MockVlmClient(),
        )


# ---------------------------------------------------------------------------
# Happy path: BIOS -> PXE -> SSH handoff
# ---------------------------------------------------------------------------


def test_happy_path_full_run(tmp_path):
    ctrl = make_controller(
        tmp_path,
        classify_script=["os_boot", "bios_menu"],  # first grab misses BIOS -> spam F2
        decide_script=[
            {"screen_state": "bios_menu", "current_menu": "Boot", "action": "send_key",
             "key": "DOWN", "verified_settings": [], "reason": "move to UEFI option"},
            {"screen_state": "save_dialog", "current_menu": "Exit", "action": "save_and_exit",
             "key": None, "verified_settings": ["uefi_network_stack"], "reason": "all set"},
        ],
    )
    summary = ctrl.run()

    assert summary["status"] == "success"
    assert summary["ssh_host"] == "192.168.1.240"
    assert "uefi_network_stack" in summary["bios_changes"]

    # Entry macro fired once (first classify said os_boot), then F2 spam.
    actions = [c["action"] for c in ctrl.actuator.commands]
    assert actions.count("macro") == 1
    macro = next(c for c in ctrl.actuator.commands if c["action"] == "macro")
    assert macro["key"] == "F2"
    assert macro["interval_ms"] == 150
    assert macro["duration_ms"] == 8000

    # Navigation key + save-and-exit keys were sent.
    sent_keys = [c["key"] for c in ctrl.actuator.commands if c["action"] == "key"]
    assert "DOWN" in sent_keys
    assert sent_keys[-2:] == ["F10", "ENTER"]

    # Lock and session released after success.
    assert ctrl.lock.holder("test-node") is None
    assert ctrl.session_mgr.get("test-node") is None


def test_happy_path_via_cli_mock(monkeypatch, capsys):
    """End-to-end --mock run through main() exits 0 with JSON summary."""
    monkeypatch.setenv("SWARM_KVM_TARGETS_FILE", str(REPO_TARGETS))
    rc = main(["--mock", "--target-id", "node-04"])
    out = capsys.readouterr().out.strip()
    assert rc == 0
    summary = json.loads(out.splitlines()[-1])
    assert summary["status"] == "success"
    assert summary["ssh_host"] == "192.168.1.240"


# ---------------------------------------------------------------------------
# Forbidden-menu safety guard
# ---------------------------------------------------------------------------


def test_forbidden_menu_action_rejected(tmp_path):
    ctrl = make_controller(
        tmp_path,
        classify_script=["bios_menu"],
        decide_script=[
            # VLM proposes ENTER while sitting on a forbidden menu.
            {"screen_state": "bios_menu", "current_menu": "Flash Update",
             "action": "send_key", "key": "ENTER", "verified_settings": [],
             "reason": "bad proposal"},
            # Recovers and completes.
            {"screen_state": "save_dialog", "current_menu": "Exit",
             "action": "save_and_exit", "key": None,
             "verified_settings": ["uefi_network_stack"], "reason": "done"},
        ],
    )
    summary = ctrl.run()
    assert summary["status"] == "success"

    # The forbidden ENTER was never sent; controller backed out with ESC.
    sent_keys = [c["key"] for c in ctrl.actuator.commands if c["action"] == "key"]
    # verify_binding sends NUMLOCK x2, guard sends ESC, save sends F10+ENTER.
    assert sent_keys == ["NUMLOCK", "NUMLOCK", "ESC", "F10", "ENTER"]

    assert len(ctrl.violations) == 1
    assert ctrl.violations[0]["menu"] == "Flash Update"
    assert ctrl.violations[0]["proposed_key"] == "ENTER"
    assert summary["violations"][0]["menu"] == "Flash Update"


# ---------------------------------------------------------------------------
# PXE timeout + VLM fault diagnosis
# ---------------------------------------------------------------------------


def test_pxe_timeout_triggers_vlm_diagnosis(tmp_path):
    ctrl = make_controller(
        tmp_path,
        classify_script=["bios_menu"],
        decide_script=[
            {"screen_state": "save_dialog", "current_menu": "Exit",
             "action": "save_and_exit", "key": None,
             "verified_settings": ["uefi_network_stack"], "reason": "done"},
        ],
        diagnose_script=[
            {"root_cause": "DHCP offered no lease; PXE client stuck at NBP download",
             "recoverable": False, "recommended_action": "manual_intervention"},
        ],
        dhcp_fn=lambda mac: None,          # lease never appears
        tcp_fn=lambda ip, port, timeout: False,
        timeout_sec=10,
        poll_sec=1,
    )

    with pytest.raises(BringupPxeTimeout):
        ctrl.run()

    # Diagnosis was called (after 3 stalled polls) and recorded in summary.
    diag_calls = [c for c in ctrl.vlm.calls if c["method"] == "diagnose"]
    assert len(diag_calls) == 1
    assert ctrl.summary["diagnosis"]["recoverable"] is False
    assert "NBP" in ctrl.summary["diagnosis"]["root_cause"]

    # Lock released even on failure.
    assert ctrl.lock.holder("test-node") is None
    assert ctrl.session_mgr.get("test-node") is None


def test_pxe_diagnosis_recoverable_reenters_bios_once(tmp_path):
    ctrl = make_controller(
        tmp_path,
        classify_script=["bios_menu"],
        decide_script=[
            {"screen_state": "save_dialog", "current_menu": "Exit",
             "action": "save_and_exit", "key": None,
             "verified_settings": [], "reason": "done"},
        ],
        diagnose_script=[
            {"root_cause": "POST missed the boot window",
             "recoverable": True, "recommended_action": "reenter_bios"},
        ],
        dhcp_fn=lambda mac: None,
        tcp_fn=lambda ip, port, timeout: False,
        timeout_sec=20,
        poll_sec=1,
    )

    # DHCP resolves (and SSH answers) only after the BIOS re-entry kick.
    polls = {"n": 0}

    def flaky_dhcp(mac):
        polls["n"] += 1
        return "192.168.1.240" if polls["n"] > 5 else None

    ctrl.dhcp_lookup_fn = flaky_dhcp
    ctrl.tcp_connect_fn = lambda ip, port, timeout: polls["n"] > 5

    summary = ctrl.run()

    assert summary["status"] == "success"
    assert summary["ssh_host"] == "192.168.1.240"
    # Exactly one BIOS re-entry macro (initial classify was already bios_menu).
    macros = [c for c in ctrl.actuator.commands if c["action"] == "macro"]
    assert len(macros) == 1
    assert ctrl.summary["diagnosis"]["recoverable"] is True
    assert ctrl.summary["diagnosis"]["recommended_action"] == "reenter_bios"


# ---------------------------------------------------------------------------
# Lock guarantees
# ---------------------------------------------------------------------------


def test_lock_released_on_exception(tmp_path):
    class ExplodingVlm(MockVlmClient):
        def decide(self, frame_jpeg, context):
            raise VlmError("simulated VLM outage")

    ctrl = make_controller(
        tmp_path,
        classify_script=["bios_menu"],
    )
    ctrl.vlm = ExplodingVlm(classify_script=["bios_menu"])

    with pytest.raises(VlmError):
        ctrl.run()

    # Both the exclusive lock and the session lease are released.
    assert ctrl.lock.holder("test-node") is None
    assert ctrl.session_mgr.get("test-node") is None


def test_lock_busy_refuses_second_run(tmp_path):
    lock = InMemoryLock()
    lock.acquire("test-node", "other-agent", 3600)

    ctrl = make_controller(tmp_path, lock=lock)
    with pytest.raises(SessionBusyError):
        ctrl.run()

    # The other agent's lock is untouched.
    assert lock.holder("test-node") == "other-agent"


# ---------------------------------------------------------------------------
# Consul KV lock (fake http client)
# ---------------------------------------------------------------------------


class FakeConsulResponse:
    def __init__(self, status_code=200, body=None, text=""):
        self.status_code = status_code
        self._body = body
        self.text = text
        self.content = text.encode() if text else b""

    def json(self):
        return self._body or {}


class FakeConsulClient:
    def __init__(self, kv_status=200):
        self.kv_status = kv_status
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if "/v1/session/create" in url:
            return FakeConsulResponse(200, {"ID": "sess-123"})
        if "/v1/kv/" in url and kwargs.get("params", {}).get("acquire"):
            return FakeConsulResponse(self.kv_status)
        return FakeConsulResponse(200, text="test-owner")


def test_consul_lock_acquire_success_and_busy():
    client = FakeConsulClient(kv_status=200)
    lock = ConsulKvLock("consul.test:8500", client=client)
    assert lock.acquire("node-04", "owner-a", 120) is True
    assert lock.holder("node-04") == "test-owner"

    busy = ConsulKvLock("consul.test:8500", client=FakeConsulClient(kv_status=412))
    assert busy.acquire("node-04", "owner-b", 120) is False


def test_consul_lock_release_destroys_session():
    client = FakeConsulClient()
    lock = ConsulKvLock("consul.test:8500", client=client)
    lock.acquire("node-04", "owner-a", 120)
    lock.release("node-04", "owner-a")
    urls = [url for _, url, _ in client.calls]
    assert any("/v1/kv/bringup-controller/locks/node-04" in u and "release" in str(client.calls) for u in urls)
    assert any("/v1/session/destroy/sess-123" in u for u in urls)


# ---------------------------------------------------------------------------
# VLM output validation
# ---------------------------------------------------------------------------


def test_extract_json_tolerates_fences():
    data = extract_json('```json\n{"screen_state": "bios_menu", "action": "done", "key": null}\n```')
    assert data["screen_state"] == "bios_menu"


def test_validate_decision_rejects_bad_key():
    with pytest.raises(VlmError):
        validate_decision({"screen_state": "bios_menu", "action": "send_key", "key": "F13"})
    with pytest.raises(VlmError):
        validate_decision({"screen_state": "nonsense", "action": "done", "key": None})
