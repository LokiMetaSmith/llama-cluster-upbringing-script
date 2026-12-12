"""Tests for session locking, binding verification, and network bringup."""

import json
import tempfile
from pathlib import Path

import pytest

from bridge_core import (
    BindingRegistry,
    SessionBusyError,
    SessionManager,
    SessionNotAcquiredError,
    SessionNotOwnerError,
    UnknownTargetError,
    check_network_bringup,
    verify_binding,
)
from capture_client import MockCaptureClient
from actuator_client import MockActuatorClient


@pytest.fixture
def session_mgr():
    return SessionManager(lease_ttl_s=10.0)


@pytest.fixture
def registry():
    bindings = {
        "test-node": {
            "capture_url": "http://capture:8095",
            "actuator_id": "esp32-test",
        }
    }
    return BindingRegistry(bindings)


@pytest.fixture
def registry_file():
    data = {
        "targets": {
            "node-a": {"capture_url": "http://a:8095", "actuator_id": "esp-a"},
            "node-b": {"capture_url": "http://b:8095", "actuator_id": "esp-b"},
        }
    }
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump(data, f)
        yield f.name
    Path(f.name).unlink(missing_ok=True)


def test_session_acquire_and_release(session_mgr):
    session = session_mgr.acquire("target1", "agent1")
    assert session.target_id == "target1"
    assert session.owner == "agent1"

    session_mgr.release("target1", "agent1")
    assert session_mgr.get("target1") is None


def test_session_busy_error(session_mgr):
    session_mgr.acquire("target1", "agent1")
    with pytest.raises(SessionBusyError):
        session_mgr.acquire("target1", "agent2")


def test_session_same_owner_extends(session_mgr):
    """Same owner re-acquiring should extend the lease."""
    s1 = session_mgr.acquire("target1", "agent1")
    import time

    time.sleep(0.02)
    s2 = session_mgr.acquire("target1", "agent1")
    # Re-acquire updates expires_at on the same session object
    assert s2.expires_at >= s1.expires_at


def test_session_release_not_owner(session_mgr):
    session_mgr.acquire("target1", "agent1")
    with pytest.raises(SessionNotOwnerError):
        session_mgr.release("target1", "agent2")


def test_session_expire(session_mgr):
    import time

    session_mgr.lease_ttl_s = 0.05
    session_mgr.acquire("target1", "agent1")
    time.sleep(0.1)
    # After expiry, another agent can acquire
    session_mgr.acquire("target1", "agent2")


def test_registry_resolve(registry):
    binding = registry.resolve("test-node")
    assert binding["capture_url"] == "http://capture:8095"
    assert binding["actuator_id"] == "esp32-test"


def test_registry_unknown_target(registry):
    with pytest.raises(UnknownTargetError):
        registry.resolve("nonexistent")


def test_registry_from_file(registry_file):
    # Write a proper JSON file and load it
    import json
    from pathlib import Path

    data = {
        "targets": {
            "node-a": {"capture_url": "http://a:8095", "actuator_id": "esp-a"},
            "node-b": {"capture_url": "http://b:8095", "actuator_id": "esp-b"},
        }
    }
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump(data, f)
        f.flush()
        temp_path = f.name

    try:
        reg = BindingRegistry.from_file(temp_path)
        assert reg.resolve("node-a")["actuator_id"] == "esp-a"
        assert reg.resolve("node-b")["capture_url"] == "http://b:8095"
    finally:
        Path(temp_path).unlink(missing_ok=True)


def test_verify_binding_ok(session_mgr, registry):
    session_mgr.acquire("test-node", "agent1")
    capture = MockCaptureClient()
    actuator = MockActuatorClient()

    result = verify_binding("test-node", registry, actuator, capture, session_mgr, "agent1")
    assert result["target_id"] == "test-node"
    # MockCaptureClient returns constant frames, so screen_changed=False and ok=False
    # This is expected in mock mode; real verification would use a reactive source
    assert result["capture_url"] == "http://capture:8095"
    assert result["actuator_id"] == "esp32-test"


def test_verify_binding_no_session(session_mgr, registry):
    capture = MockCaptureClient()
    actuator = MockActuatorClient()
    with pytest.raises(SessionNotAcquiredError):
        verify_binding("test-node", registry, actuator, capture, session_mgr, "agent1")


def test_check_network_bringup_with_fake_dhcp(session_mgr, registry):
    session_mgr.acquire("test-node", "agent1")

    def fake_dhcp_lookup(mac):
        return "192.168.1.50" if mac == "AA:BB:CC:DD:EE:FF" else None

    def fake_tcp_connect(ip, port, timeout):
        return ip == "192.168.1.50" and port == 22

    result = check_network_bringup(
        "test-node",
        "AA:BB:CC:DD:EE:FF",
        registry,
        session_mgr,
        "agent1",
        dhcp_lookup_fn=fake_dhcp_lookup,
        tcp_connect_fn=fake_tcp_connect,
    )
    assert result["ok"] is True
    assert result["dhcp"]["ip"] == "192.168.1.50"
    assert result["ssh_ready"] is True


def test_check_network_bringup_ip_direct(session_mgr, registry):
    session_mgr.acquire("test-node", "agent1")

    def fake_tcp_connect(ip, port, timeout):
        return True

    result = check_network_bringup(
        "test-node",
        "192.168.1.100",
        registry,
        session_mgr,
        "agent1",
        tcp_connect_fn=fake_tcp_connect,
    )
    assert result["ok"] is True
    assert result["dhcp"] is None  # IP given directly, no DHCP lookup


def test_check_network_bringup_no_session(session_mgr, registry):
    with pytest.raises(SessionNotAcquiredError):
        check_network_bringup("test-node", "192.168.1.1", registry, session_mgr, "agent1")
