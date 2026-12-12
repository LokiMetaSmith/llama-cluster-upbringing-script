"""Swarm KVM MCP Bridge: exposes KVM-over-IP tools to the agent swarm.

Run with --mock for hardware-free operation.
"""

from __future__ import annotations

import argparse
import os
import sys

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:
    print("Error: mcp package not installed. Run: uv pip install 'mcp<2'")
    sys.exit(1)

try:
    from bridge_core import (
        BindingRegistry,
        SessionManager,
        SessionBusyError,
        SessionNotAcquiredError,
        SessionNotOwnerError,
        UnknownTargetError,
        check_network_bringup,
        verify_binding,
    )
    from capture_client import CaptureClient, MockCaptureClient
    from actuator_client import MqttActuatorClient, MockActuatorClient
except ImportError:
    from tools_swarm_kvm_mcp_bridge.bridge_core import (
        BindingRegistry,
        SessionManager,
        SessionBusyError,
        SessionNotAcquiredError,
        SessionNotOwnerError,
        UnknownTargetError,
        check_network_bringup,
        verify_binding,
    )
    from tools_swarm_kvm_mcp_bridge.capture_client import CaptureClient, MockCaptureClient
    from tools_swarm_kvm_mcp_bridge.actuator_client import MqttActuatorClient, MockActuatorClient


def create_mock_stack():
    """Build a mock stack for testing without hardware."""
    bindings = {
        "targets": {
            "test-node-1": {
                "capture_url": "http://mock-capture:8095",
                "actuator_id": "mock-esp32-1",
            }
        }
    }
    registry = BindingRegistry(bindings)
    session_mgr = SessionManager()
    capture = MockCaptureClient()
    actuator = MockActuatorClient()
    return registry, session_mgr, capture, actuator


def create_real_stack(bindings_path: str, mqtt_host: str, mqtt_port: int):
    """Build a real stack from a bindings file and MQTT broker."""
    registry = BindingRegistry.from_file(bindings_path)
    session_mgr = SessionManager()
    # Capture and actuator clients are created per-target in the tools below
    return registry, session_mgr, mqtt_host, mqtt_port


def main():
    parser = argparse.ArgumentParser(description="Swarm KVM MCP Bridge")
    parser.add_argument("--mock", action="store_true", help="Run in mock mode")
    parser.add_argument("--bindings", default="bindings.json", help="Path to bindings JSON")
    parser.add_argument("--mqtt-host", default="localhost", help="MQTT broker host")
    parser.add_argument("--mqtt-port", type=int, default=1883, help="MQTT broker port")
    args = parser.parse_args()

    app = FastMCP("swarm-kvm-bridge")

    if args.mock:
        registry, session_mgr, capture, actuator = create_mock_stack()

        @app.tool()
        def acquire_session(target_id: str, owner: str) -> dict:
            """Acquire an exclusive lease on a target for repair operations."""
            try:
                session = session_mgr.acquire(target_id, owner)
                return {"ok": True, "target_id": target_id, "owner": owner, "expires_at": session.expires_at}
            except SessionBusyError as e:
                return {"ok": False, "error": str(e)}

        @app.tool()
        def release_session(target_id: str, owner: str) -> dict:
            """Release a lease on a target."""
            try:
                session_mgr.release(target_id, owner)
                return {"ok": True}
            except SessionNotOwnerError as e:
                return {"ok": False, "error": str(e)}

        @app.tool()
        def verify_binding_tool(target_id: str, owner: str) -> dict:
            """Verify that a target is correctly wired to its capture node and actuator."""
            try:
                return verify_binding(target_id, registry, actuator, capture, session_mgr, owner)
            except (SessionNotAcquiredError, SessionNotOwnerError, UnknownTargetError) as e:
                return {"ok": False, "error": str(e)}

        @app.tool()
        def grab_screen(target_id: str, owner: str, wait_for_settle: bool = True) -> dict:
            """Grab a screen frame from the target's capture node."""
            try:
                session_mgr.require_session(target_id, owner)
                binding = registry.resolve(target_id)
                frame = capture.grab_frame(settle=wait_for_settle)
                return {"ok": True, "size_bytes": len(frame), "settled": wait_for_settle}
            except (SessionNotAcquiredError, SessionNotOwnerError, UnknownTargetError) as e:
                return {"ok": False, "error": str(e)}

        @app.tool()
        def send_key(target_id: str, owner: str, key: str, modifiers: list[str] = []) -> dict:
            """Send a keystroke to the target via the actuator."""
            try:
                session_mgr.require_session(target_id, owner)
                binding = registry.resolve(target_id)
                actuator.send_key(key, modifiers)
                return {"ok": True, "key": key}
            except (SessionNotAcquiredError, SessionNotOwnerError, UnknownTargetError, ValueError) as e:
                return {"ok": False, "error": str(e)}

        @app.tool()
        def type_text(target_id: str, owner: str, text: str) -> dict:
            """Type a text string to the target."""
            try:
                session_mgr.require_session(target_id, owner)
                binding = registry.resolve(target_id)
                actuator.type_text(text)
                return {"ok": True, "length": len(text)}
            except (SessionNotAcquiredError, SessionNotOwnerError, UnknownTargetError) as e:
                return {"ok": False, "error": str(e)}

        @app.tool()
        def enter_bios_macro(
            target_id: str,
            owner: str,
            key: str = "DEL",
            interval_ms: int = 150,
            duration_ms: int = 10000,
        ) -> dict:
            """Spam a key for a duration (e.g. to enter BIOS setup)."""
            try:
                session_mgr.require_session(target_id, owner)
                binding = registry.resolve(target_id)
                actuator.spam_key(key, interval_ms, duration_ms)
                return {"ok": True, "key": key, "interval_ms": interval_ms, "duration_ms": duration_ms}
            except (SessionNotAcquiredError, SessionNotOwnerError, UnknownTargetError, ValueError) as e:
                return {"ok": False, "error": str(e)}

        @app.tool()
        def check_network_bringup_tool(target_id: str, owner: str, mac_or_ip: str) -> dict:
            """Check if a target has completed PXE boot and is ready for SSH."""
            try:
                return check_network_bringup(target_id, mac_or_ip, registry, session_mgr, owner)
            except (SessionNotAcquiredError, SessionNotOwnerError, UnknownTargetError) as e:
                return {"ok": False, "error": str(e)}

    else:
        if not os.path.exists(args.bindings):
            print(f"Error: bindings file not found: {args.bindings}")
            sys.exit(1)

        registry, session_mgr, mqtt_host, mqtt_port = create_real_stack(
            args.bindings, args.mqtt_host, args.mqtt_port
        )

        @app.tool()
        def acquire_session(target_id: str, owner: str) -> dict:
            """Acquire an exclusive lease on a target for repair operations."""
            try:
                session = session_mgr.acquire(target_id, owner)
                return {"ok": True, "target_id": target_id, "owner": owner, "expires_at": session.expires_at}
            except SessionBusyError as e:
                return {"ok": False, "error": str(e)}

        @app.tool()
        def release_session(target_id: str, owner: str) -> dict:
            """Release a lease on a target."""
            try:
                session_mgr.release(target_id, owner)
                return {"ok": True}
            except SessionNotOwnerError as e:
                return {"ok": False, "error": str(e)}

        @app.tool()
        def verify_binding_tool(target_id: str, owner: str) -> dict:
            """Verify that a target is correctly wired to its capture node and actuator."""
            try:
                binding = registry.resolve(target_id)
                session_mgr.require_session(target_id, owner)
                capture = CaptureClient(binding["capture_url"])
                actuator = MqttActuatorClient(binding["actuator_id"], mqtt_host, mqtt_port)
                return verify_binding(target_id, registry, actuator, capture, session_mgr, owner)
            except (SessionNotAcquiredError, SessionNotOwnerError, UnknownTargetError) as e:
                return {"ok": False, "error": str(e)}

        @app.tool()
        def grab_screen(target_id: str, owner: str, wait_for_settle: bool = True) -> dict:
            """Grab a screen frame from the target's capture node."""
            try:
                session_mgr.require_session(target_id, owner)
                binding = registry.resolve(target_id)
                capture = CaptureClient(binding["capture_url"])
                frame = capture.grab_frame(settle=wait_for_settle)
                return {"ok": True, "size_bytes": len(frame), "settled": wait_for_settle}
            except (SessionNotAcquiredError, SessionNotOwnerError, UnknownTargetError) as e:
                return {"ok": False, "error": str(e)}

        @app.tool()
        def send_key(target_id: str, owner: str, key: str, modifiers: list[str] = []) -> dict:
            """Send a keystroke to the target via the actuator."""
            try:
                session_mgr.require_session(target_id, owner)
                binding = registry.resolve(target_id)
                actuator = MqttActuatorClient(binding["actuator_id"], mqtt_host, mqtt_port)
                actuator.send_key(key, modifiers)
                return {"ok": True, "key": key}
            except (SessionNotAcquiredError, SessionNotOwnerError, UnknownTargetError, ValueError) as e:
                return {"ok": False, "error": str(e)}

        @app.tool()
        def type_text(target_id: str, owner: str, text: str) -> dict:
            """Type a text string to the target."""
            try:
                session_mgr.require_session(target_id, owner)
                binding = registry.resolve(target_id)
                actuator = MqttActuatorClient(binding["actuator_id"], mqtt_host, mqtt_port)
                actuator.type_text(text)
                return {"ok": True, "length": len(text)}
            except (SessionNotAcquiredError, SessionNotOwnerError, UnknownTargetError) as e:
                return {"ok": False, "error": str(e)}

        @app.tool()
        def enter_bios_macro(
            target_id: str,
            owner: str,
            key: str = "DEL",
            interval_ms: int = 150,
            duration_ms: int = 10000,
        ) -> dict:
            """Spam a key for a duration (e.g. to enter BIOS setup)."""
            try:
                session_mgr.require_session(target_id, owner)
                binding = registry.resolve(target_id)
                actuator = MqttActuatorClient(binding["actuator_id"], mqtt_host, mqtt_port)
                actuator.spam_key(key, interval_ms, duration_ms)
                return {"ok": True, "key": key, "interval_ms": interval_ms, "duration_ms": duration_ms}
            except (SessionNotAcquiredError, SessionNotOwnerError, UnknownTargetError, ValueError) as e:
                return {"ok": False, "error": str(e)}

        @app.tool()
        def check_network_bringup_tool(target_id: str, owner: str, mac_or_ip: str) -> dict:
            """Check if a target has completed PXE boot and is ready for SSH."""
            try:
                return check_network_bringup(target_id, mac_or_ip, registry, session_mgr, owner)
            except (SessionNotAcquiredError, SessionNotOwnerError, UnknownTargetError) as e:
                return {"ok": False, "error": str(e)}

    app.run(transport="stdio")


if __name__ == "__main__":
    main()
