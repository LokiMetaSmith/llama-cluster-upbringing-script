"""End-to-end mock bringup test: acquire session -> verify binding -> send keys -> check network."""

import pytest

from bridge_core import BindingRegistry, SessionManager, check_network_bringup, verify_binding
from capture_client import MockCaptureClient
from actuator_client import MockActuatorClient


def test_mock_bringup_flow():
    """Simulate a full repair session with mock components."""
    # Setup
    bindings = {
        "node-1": {
            "capture_url": "http://mock-capture:8095",
            "actuator_id": "mock-esp32-1",
        }
    }
    registry = BindingRegistry(bindings)
    session_mgr = SessionManager(lease_ttl_s=60.0)
    capture = MockCaptureClient()
    actuator = MockActuatorClient()

    # Step 1: Acquire session
    session = session_mgr.acquire("node-1", "agent-repair")
    assert session.owner == "agent-repair"

    # Step 2: Verify binding (mock capture returns constant frame, so changed=False)
    binding_result = verify_binding("node-1", registry, actuator, capture, session_mgr, "agent-repair")
    assert binding_result["target_id"] == "node-1"
    # In mock mode, frames don't change, so ok=False is expected
    assert binding_result["capture_url"] == "http://mock-capture:8095"
    assert binding_result["actuator_id"] == "mock-esp32-1"

    # Step 3: Send keys via actuator (note: verify_binding already sent 2 NUMLOCK keys)
    initial_cmd_count = len(actuator.commands)
    actuator.send_key("DEL")
    actuator.send_key("F2", ["shift"])
    actuator.type_text("test-string")
    actuator.spam_key("F12", interval_ms=200, duration_ms=3000)

    assert len(actuator.commands) == initial_cmd_count + 4
    # Check our commands (skip the NUMLOCK toggles from verify_binding)
    assert actuator.commands[initial_cmd_count] == {"action": "key", "key": "DEL", "modifiers": []}
    assert actuator.commands[initial_cmd_count + 1]["key"] == "F2"
    assert actuator.commands[initial_cmd_count + 2]["text"] == "test-string"
    assert actuator.commands[initial_cmd_count + 3]["interval_ms"] == 200

    # Step 4: Check network bringup with fake DHCP and TCP
    def fake_dhcp(mac):
        return "192.168.1.200"

    def fake_tcp(ip, port, timeout):
        return True

    network_result = check_network_bringup(
        "node-1",
        "AA:BB:CC:DD:EE:01",
        registry,
        session_mgr,
        "agent-repair",
        dhcp_lookup_fn=fake_dhcp,
        tcp_connect_fn=fake_tcp,
    )
    assert network_result["ok"] is True
    assert network_result["ssh_ready"] is True
    assert network_result["dhcp"]["ip"] == "192.168.1.200"

    # Step 5: Release session
    session_mgr.release("node-1", "agent-repair")
    assert session_mgr.get("node-1") is None


def test_cross_agent_safety():
    """Ensure two agents cannot acquire the same target simultaneously."""
    bindings = {"shared-target": {"capture_url": "http://x", "actuator_id": "y"}}
    registry = BindingRegistry(bindings)
    session_mgr = SessionManager()

    session_mgr.acquire("shared-target", "agent-1")

    from bridge_core import SessionBusyError

    with pytest.raises(SessionBusyError):
        session_mgr.acquire("shared-target", "agent-2")

    # Agent 1 can still use it
    session = session_mgr.require_session("shared-target", "agent-1")
    assert session.owner == "agent-1"
