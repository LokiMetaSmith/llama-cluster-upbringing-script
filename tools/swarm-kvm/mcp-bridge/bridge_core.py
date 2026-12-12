"""Session management, binding verification, and network bringup checks.

Pure Python logic with no FastMCP or hardware dependencies, making it fully
testable in isolation.
"""

from __future__ import annotations

import json
import re
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional


class SessionBusyError(Exception):
    """Raised when a target is already leased by another owner."""


class SessionNotAcquiredError(Exception):
    """Raised when a mutating action is attempted without an active session."""


class SessionNotOwnerError(Exception):
    """Raised when a non-owner attempts to release or mutate a session."""


class UnknownTargetError(Exception):
    """Raised when a target_id is not in the binding registry."""


@dataclass
class Session:
    target_id: str
    owner: str
    acquired_at: float
    expires_at: float


class SessionManager:
    """Enforces exclusive leases per target_id with TTL-based expiry.

    Two agents cannot type into the same server simultaneously.
    """

    def __init__(self, lease_ttl_s: float = 300.0):
        self.lease_ttl_s = lease_ttl_s
        self._sessions: dict[str, Session] = {}

    def acquire(self, target_id: str, owner: str) -> Session:
        """Acquire or extend a lease. Raises SessionBusyError if held by another."""
        now = time.monotonic()
        existing = self._sessions.get(target_id)

        if existing and existing.expires_at > now:
            if existing.owner != owner:
                raise SessionBusyError(
                    f"Target {target_id} is leased by {existing.owner} "
                    f"until {existing.expires_at:.1f}"
                )
            # Same owner re-acquiring: extend lease
            existing.expires_at = now + self.lease_ttl_s
            return existing

        # Expired or not present: create new session
        session = Session(
            target_id=target_id,
            owner=owner,
            acquired_at=now,
            expires_at=now + self.lease_ttl_s,
        )
        self._sessions[target_id] = session
        return session

    def release(self, target_id: str, owner: str) -> None:
        """Release a lease. Only the owner can release."""
        session = self._sessions.get(target_id)
        if not session:
            return  # already released
        if session.owner != owner:
            raise SessionNotOwnerError(f"Target {target_id} is owned by {session.owner}, not {owner}")
        del self._sessions[target_id]

    def get(self, target_id: str) -> Optional[Session]:
        """Return the active session if not expired, else None."""
        session = self._sessions.get(target_id)
        if session and session.expires_at > time.monotonic():
            return session
        return None

    def require_session(self, target_id: str, owner: str) -> Session:
        """Return the session or raise SessionNotAcquiredError."""
        session = self.get(target_id)
        if not session:
            raise SessionNotAcquiredError(f"No active session for {target_id}")
        if session.owner != owner:
            raise SessionNotOwnerError(f"Session for {target_id} is owned by {session.owner}")
        return session


class BindingRegistry:
    """Loads and resolves target_id -> (capture_url, actuator_id) bindings."""

    def __init__(self, bindings: dict[str, dict]):
        self._bindings = bindings

    @classmethod
    def from_file(cls, path: str | Path) -> "BindingRegistry":
        """Load bindings from a JSON file."""
        with open(path) as f:
            data = json.load(f)
        return cls(data.get("targets", {}))

    def resolve(self, target_id: str) -> dict:
        """Return the binding dict for target_id or raise UnknownTargetError."""
        if target_id not in self._bindings:
            raise UnknownTargetError(f"Unknown target: {target_id}")
        return self._bindings[target_id]

    def all_targets(self) -> list[str]:
        """Return all registered target IDs."""
        return list(self._bindings.keys())


def verify_binding(
    target_id: str,
    registry: BindingRegistry,
    actuator,
    capture,
    session_mgr: SessionManager,
    owner: str,
    threshold: float = 5.0,
) -> dict:
    """Verify that a target_id is correctly wired to its capture node and actuator.

    Toggles NumLock twice and checks if the screen changes between grabs.
    Requires an active session.
    """
    session_mgr.require_session(target_id, owner)
    binding = registry.resolve(target_id)

    frame_before = capture.grab_frame(settle=True)
    actuator.send_key("NUMLOCK")
    time.sleep(0.2)
    actuator.send_key("NUMLOCK")
    time.sleep(0.2)
    frame_after = capture.grab_frame(settle=True)

    # Simple diff check: if frames are identical, binding may be wrong
    # (This is a heuristic; real verification would decode and compare pixels)
    changed = frame_before != frame_after

    return {
        "target_id": target_id,
        "capture_url": binding["capture_url"],
        "actuator_id": binding["actuator_id"],
        "screen_changed": changed,
        "ok": changed,  # If screen didn't change, binding is suspect
    }


def check_network_bringup(
    target_id: str,
    mac_or_ip: str,
    registry: BindingRegistry,
    session_mgr: SessionManager,
    owner: str,
    dhcp_lease_path: Optional[str] = None,
    ssh_port: int = 22,
    ssh_timeout: float = 2.0,
    dhcp_lookup_fn: Optional[Callable[[str], Optional[str]]] = None,
    tcp_connect_fn: Optional[Callable[[str, int, float], bool]] = None,
) -> dict:
    """Check if a target has completed PXE boot and is ready for SSH.

    1. If mac_or_ip is a MAC, look it up in DHCP leases to get the IP.
    2. Try to connect to port 22 on the resolved IP.

    Requires an active session.
    """
    session_mgr.require_session(target_id, owner)
    binding = registry.resolve(target_id)

    # Detect if mac_or_ip is a MAC address
    is_mac = bool(re.match(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$", mac_or_ip))

    resolved_ip = mac_or_ip
    dhcp_info = None

    if is_mac:
        if dhcp_lookup_fn:
            resolved_ip = dhcp_lookup_fn(mac_or_ip)
        elif dhcp_lease_path:
            resolved_ip = _parse_dhcp_lease(dhcp_lease_path, mac_or_ip)
        else:
            resolved_ip = None

        if resolved_ip:
            dhcp_info = {"mac": mac_or_ip, "ip": resolved_ip}

    # Check SSH readiness
    ssh_ready = False
    if resolved_ip:
        if tcp_connect_fn:
            ssh_ready = tcp_connect_fn(resolved_ip, ssh_port, ssh_timeout)
        else:
            ssh_ready = _try_tcp_connect(resolved_ip, ssh_port, ssh_timeout)

    return {
        "target_id": target_id,
        "binding": binding,
        "dhcp": dhcp_info,
        "ssh_ready": ssh_ready,
        "ok": ssh_ready,
    }


def _parse_dhcp_lease(lease_path: str, mac: str) -> Optional[str]:
    """Parse an ISC DHCP lease file to find the IP for a given MAC."""
    try:
        with open(lease_path) as f:
            content = f.read()
        # Look for "host <hostname> { ... hardware ethernet <mac>; fixed-address <ip>; ... }"
        pattern = rf"hardware ethernet {mac};\s+fixed-address ([\d.]+);"
        match = re.search(pattern, content, re.IGNORECASE)
        return match.group(1) if match else None
    except Exception:
        return None


def _try_tcp_connect(ip: str, port: int, timeout: float) -> bool:
    """Try to open a TCP connection to ip:port."""
    try:
        sock = socket.create_connection((ip, port), timeout=timeout)
        sock.close()
        return True
    except Exception:
        return False
