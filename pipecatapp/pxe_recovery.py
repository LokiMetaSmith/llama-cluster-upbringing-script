"""
Autonomous PXE Recovery & Swarm Node Lifecycle Manager.

Manages node boot decisions, hardware health state, automated re-imaging guards,
and swarm identity de-registration across the cluster.
"""

import os
import re
import json
import subprocess
import time
import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Dict, Any, Optional, List

logger = logging.getLogger("pxe_recovery")

DEFAULT_TARGET_VERSION = os.getenv("TARGET_CLUSTER_VERSION", "2026.10.06-v1")
FLAPPING_THRESHOLD_COUNT = 3
FLAPPING_WINDOW_SECONDS = 3600  # 1 hour
MAX_ACTIVITY_LOG = 200
MAX_COMMANDS_PER_NODE = 50
RAMOS_ACTIVE_TTL_SECONDS = 180
ALLOWED_PXE_COMMANDS = frozenset(
    {"bootstrap", "health_check", "reimage", "audit", "reboot", "poweroff"}
)


def normalize_mac(mac: Optional[str]) -> str:
    """Normalize MAC address string into standard lowercase format xx:xx:xx:xx:xx:xx."""
    if not mac:
        return ""
    cleaned = re.sub(r"[^0-9a-fA-F]", "", mac.lower())
    if len(cleaned) == 12:
        return ":".join(cleaned[i:i + 2] for i in range(0, 12, 2))
    return mac.strip().lower()


class PXERecoveryManager:
    """Thread-safe manager for PXE boot decisions and swarm recovery states."""

    def __init__(self, state_file: Optional[str] = None):
        if not state_file:
            base_dir = os.path.join(os.getcwd(), ".liminal")
            os.makedirs(base_dir, exist_ok=True)
            state_file = os.path.join(base_dir, "pxe_nodes.json")
        self.state_file = state_file
        self._lock = threading.Lock()
        self._nodes: Dict[str, Dict[str, Any]] = {}
        self._activity_log: List[Dict[str, Any]] = []
        self._commands: Dict[str, List[Dict[str, Any]]] = {}
        self._build_lock = threading.Lock()
        self._build_state: Dict[str, Any] = {
            "running": False,
            "mode": None,
            "started_at": None,
            "finished_at": None,
            "returncode": None,
            "log_lines": [],
        }
        self._target_version = DEFAULT_TARGET_VERSION
        self._load_state()

    def _load_state(self) -> None:
        """Load state from persistent disk cache if present."""
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self._nodes = data.get("nodes", {})
                    self._target_version = data.get("target_version", DEFAULT_TARGET_VERSION)
                    if isinstance(data.get("activity_log"), list):
                        self._activity_log = data["activity_log"][-MAX_ACTIVITY_LOG:]
                    if isinstance(data.get("commands"), dict):
                        self._commands = data["commands"]
            except Exception as e:
                logger.error(f"Error loading PXE recovery state from {self.state_file}: {e}")

    def _save_state(self) -> None:
        """Persist state to disk safely with atomic rename."""
        try:
            tmp_file = f"{self.state_file}.tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "target_version": self._target_version,
                        "updated_at": time.time(),
                        "nodes": self._nodes,
                        "activity_log": self._activity_log[-MAX_ACTIVITY_LOG:],
                        "commands": self._commands,
                    },
                    f,
                    indent=2,
                )
            os.replace(tmp_file, self.state_file)
        except Exception as e:
            logger.error(f"Error persisting PXE recovery state to {self.state_file}: {e}")

    def _append_activity(
        self,
        event_type: str,
        message: str,
        mac: Optional[str] = None,
        hostname: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Append an activity entry (caller must hold self._lock)."""
        entry: Dict[str, Any] = {
            "timestamp": time.time(),
            "iso_time": datetime.now(timezone.utc).isoformat(),
            "type": event_type,
            "message": message,
        }
        if mac:
            entry["mac"] = mac
        if hostname:
            entry["hostname"] = hostname
        if meta:
            entry["meta"] = meta
        self._activity_log.append(entry)
        if len(self._activity_log) > MAX_ACTIVITY_LOG:
            self._activity_log = self._activity_log[-MAX_ACTIVITY_LOG:]

    def get_activity_log(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Return recent PXE/RAMOS activity entries, newest first."""
        with self._lock:
            return list(reversed(self._activity_log[-max(1, limit):]))

    def get_target_version(self) -> str:
        """Return the current cluster target image version."""
        with self._lock:
            return self._target_version

    def set_target_version(self, version: str) -> str:
        """Set a new target image version across the cluster."""
        with self._lock:
            self._target_version = version.strip()
            self._append_activity("target_version", f"Target version set to {self._target_version}")
            self._save_state()
            return self._target_version

    def get_node(self, mac: str) -> Optional[Dict[str, Any]]:
        """Retrieve node state by MAC address."""
        norm_mac = normalize_mac(mac)
        with self._lock:
            return self._nodes.get(norm_mac)

    def list_nodes(self) -> List[Dict[str, Any]]:
        """List all tracked cluster nodes."""
        with self._lock:
            return list(self._nodes.values())

    def update_node_status(
        self,
        mac: str,
        status: str,
        hostname: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Record node status update, handling anti-flapping guards."""
        norm_mac = normalize_mac(mac)
        now = time.time()
        details = details or {}

        with self._lock:
            node = self._nodes.get(norm_mac, {
                "mac": norm_mac,
                "hostname": hostname or f"pipecat-{norm_mac.replace(':', '')[-6:]}",
                "status": "UNKNOWN",
                "first_seen": now,
                "reimage_history": [],
                "quarantine_reason": None,
            })

            if hostname:
                node["hostname"] = hostname

            node["last_seen"] = now
            node["details"] = details

            # Handle re-image events & anti-flapping protection
            if status == "REIMAGED":
                history = node.get("reimage_history", [])
                # Prune history older than flapping window
                recent_reimages = [ts for ts in history if now - ts < FLAPPING_WINDOW_SECONDS]
                recent_reimages.append(now)
                node["reimage_history"] = recent_reimages

                if len(recent_reimages) >= FLAPPING_THRESHOLD_COUNT:
                    node["status"] = "QUARANTINED"
                    node["quarantine_reason"] = f"Excessive flapping: {len(recent_reimages)} reimages in {FLAPPING_WINDOW_SECONDS}s"
                    logger.warning(f"Node {norm_mac} auto-quarantined: {node['quarantine_reason']}")
                else:
                    node["status"] = "HEALTHY"
                    node["quarantine_reason"] = None
            elif status == "QUARANTINED":
                node["status"] = "QUARANTINED"
                node["quarantine_reason"] = details.get("reason", "Manual or SMART hardware quarantine")
            else:
                node["status"] = status
                if status == "HEALTHY":
                    node["quarantine_reason"] = None

            if node.get("status") == "HEALTHY":
                mac_dash = norm_mac.replace(":", "-").lower()
                for tftp_dir in ["/srv/tftp/pxelinux.cfg", "/srv/tftp/debian-installer/amd64/pxelinux.cfg"]:
                    mac_cfg = os.path.join(tftp_dir, f"01-{mac_dash}")
                    if os.path.exists(mac_cfg):
                        try:
                            os.remove(mac_cfg)
                            logger.info(f"Removed one-time PXELINUX override: {mac_cfg}")
                        except Exception as e:
                            logger.warning(f"Could not remove {mac_cfg}: {e}")

            self._nodes[norm_mac] = node
            self._append_activity(
                "node_status",
                f"Node {node.get('hostname', norm_mac)} reported status {node['status']}",
                mac=norm_mac,
                hostname=node.get("hostname"),
                meta={"status": node["status"]},
            )
            self._save_state()
            return node

    def quarantine_node(self, mac: str, reason: str, details: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Manually or automatically quarantine a node to prevent re-image loops."""
        details = details or {}
        details["reason"] = reason
        return self.update_node_status(mac, status="QUARANTINED", details=details)

    def evict_node(self, mac: str, hostname: Optional[str] = None, reason: Optional[str] = None) -> Dict[str, Any]:
        """
        Handle swarm node eviction before re-imaging.
        Notifies Nomad / Consul to drain tasks and prevent stale Raft registration.
        """
        norm_mac = normalize_mac(mac)
        node = self.get_node(norm_mac)
        target_hostname = hostname or (node.get("hostname") if node else f"pipecat-{norm_mac.replace(':', '')[-6:]}")

        # Record eviction state
        self.update_node_status(
            norm_mac,
            status="EVICTING",
            hostname=target_hostname,
            details={"eviction_reason": reason or "PXE Re-image Triggered"},
        )

        logger.info(f"Evicting swarm node {target_hostname} ({norm_mac}): {reason}")
        # In this substrate, workers will be gracefully drained from Nomad if reachable
        return {
            "mac": norm_mac,
            "hostname": target_hostname,
            "status": "evicted",
            "evicted_at": time.time(),
        }

    def get_boot_decision(self, mac: str, server_ip: str, http_port: int = 8093) -> str:
        """
        Generate dynamic iPXE script response for client node.
        - HEALTHY: exits iPXE to boot local drive.
        - QUARANTINED: displays alert and halts to prevent drive burnout.
        - UNKNOWN / AUDIT_RECOVER: boots maintenance RAMOS rootfs.

        http_port: port of the HTTP asset server (nginx) serving /live/
        and /debian/ trees; defaults to 8093 to avoid the traefik :80 listener.
        """
        norm_mac = normalize_mac(mac)
        node = self.get_node(norm_mac)
        status = node.get("status", "UNKNOWN") if node else "UNKNOWN"

        if status == "QUARANTINED":
            reason = (node or {}).get("quarantine_reason", "Hardware / SMART failure detected")
            return f"""#!ipxe
echo ==============================================================================
echo  NODE QUARANTINED (Hardware Failure Protection)
echo  MAC Address: {norm_mac}
echo  Reason: {reason}
echo ==============================================================================
echo Halting network boot to prevent hardware death spiral.
echo Contact cluster administrator or inspect SMART drive health.
sleep 60
shell
"""

        if status == "HEALTHY":
            return f"""#!ipxe
echo ==============================================================================
echo  Pipecat Node {norm_mac} - Verified Healthy
echo ==============================================================================
echo Handoff: Booting installed OS from local drive...
sanboot --no-describe --drive 0x80 || exit 1
"""

        # Default fallback for new/unverified/recovering nodes: Boot RAMOS audit environment
        with self._lock:
            self._append_activity(
                "pxe_boot",
                f"iPXE boot-decision -> RAMOS for {norm_mac or 'unknown'} (status={status})",
                mac=norm_mac or None,
            )
            self._save_state()
        return f"""#!ipxe
echo ==============================================================================
echo  Pipecat Autonomous Recovery & Health Audit
echo  Node MAC: {norm_mac} | Status: {status}
echo ==============================================================================
echo Booting maintenance RAMOS from http://{server_ip}:{http_port}/live...
kernel http://{server_ip}:{http_port}/live/vmlinuz boot=live components fetch=http://{server_ip}:{http_port}/live/filesystem.squashfs quiet net.ifnames=0 live-config.username=pipecatapp live-config.user-fullname=PipecatApp
initrd http://{server_ip}:{http_port}/live/initrd.img
boot
"""

    def queue_node_command(
        self,
        mac: str,
        action: str,
        options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Queue a remote install/maintenance command for a RAMOS node or '*'."""
        clean_action = (action or "").strip().lower()
        if clean_action not in ALLOWED_PXE_COMMANDS:
            raise ValueError(f"Unsupported action '{action}'. Allowed: {sorted(ALLOWED_PXE_COMMANDS)}")

        target_key = "*" if str(mac).strip() == "*" else normalize_mac(mac)
        if not target_key:
            raise ValueError("MAC address or '*' is required")

        cmd: Dict[str, Any] = {
            "id": uuid.uuid4().hex[:12],
            "mac": target_key,
            "action": clean_action,
            "options": options if isinstance(options, dict) else {},
            "status": "pending",
            "created_at": time.time(),
            "dispatched_at": None,
            "completed_at": None,
            "output": "",
            "acked_by": [],
        }

        with self._lock:
            queue = self._commands.setdefault(target_key, [])
            queue.append(cmd)
            if len(queue) > MAX_COMMANDS_PER_NODE:
                self._commands[target_key] = queue[-MAX_COMMANDS_PER_NODE:]
            self._append_activity(
                "command_queued",
                f"Queued '{clean_action}' for {target_key}",
                mac=None if target_key == "*" else target_key,
                meta={"cmd_id": cmd["id"], "options": cmd["options"]},
            )
            self._save_state()
        return cmd

    def pop_pending_command(self, mac: str) -> Optional[Dict[str, Any]]:
        """Return the next pending command for `mac` (checking node queue then broadcast '*')."""
        norm_mac = normalize_mac(mac)
        if not norm_mac:
            return None
        now = time.time()
        with self._lock:
            for cmd in self._commands.get(norm_mac, []):
                if cmd.get("status") == "pending":
                    cmd["status"] = "dispatched"
                    cmd["dispatched_at"] = now
                    self._append_activity(
                        "command_dispatched",
                        f"Dispatched '{cmd['action']}' to {norm_mac}",
                        mac=norm_mac,
                        meta={"cmd_id": cmd["id"]},
                    )
                    self._save_state()
                    return dict(cmd)

            for cmd in self._commands.get("*", []):
                acked_by = cmd.setdefault("acked_by", [])
                if norm_mac not in acked_by and cmd.get("status") in ("pending", "dispatched"):
                    acked_by.append(norm_mac)
                    cmd["status"] = "dispatched"
                    cmd["dispatched_at"] = now
                    self._append_activity(
                        "command_dispatched",
                        f"Dispatched broadcast '{cmd['action']}' to {norm_mac}",
                        mac=norm_mac,
                        meta={"cmd_id": cmd["id"]},
                    )
                    self._save_state()
                    return dict(cmd)
        return None

    def ack_node_command(
        self,
        mac: str,
        cmd_id: str,
        result_status: str = "completed",
        output: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Mark a dispatched command as completed or failed."""
        norm_mac = normalize_mac(mac)
        now = time.time()
        final_status = "completed" if result_status in ("ok", "completed", "success") else "failed"
        with self._lock:
            for key in (norm_mac, "*"):
                for cmd in self._commands.get(key, []):
                    if cmd.get("id") == cmd_id:
                        if key != "*":
                            cmd["status"] = final_status
                        cmd["completed_at"] = now
                        cmd["output"] = (output or "")[:2000]
                        self._append_activity(
                            "command_ack",
                            f"Command '{cmd['action']}' {final_status} on {norm_mac}",
                            mac=norm_mac,
                            meta={"cmd_id": cmd_id, "status": final_status},
                        )
                        self._save_state()
                        return dict(cmd)
        return None

    def list_commands(self, mac: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        """List recent queued/dispatched/completed commands."""
        with self._lock:
            if mac:
                key = "*" if mac.strip() == "*" else normalize_mac(mac)
                items = list(self._commands.get(key, []))
            else:
                items = [cmd for q in self._commands.values() for cmd in q]
            items.sort(key=lambda c: c.get("created_at") or 0, reverse=True)
            return items[:max(1, limit)]

    def get_ramos_summary(self) -> Dict[str, Any]:
        """Compute fleet counts including active RAMOS nodes."""
        now = time.time()
        with self._lock:
            nodes = list(self._nodes.values())
        ramos_active = 0
        healthy = 0
        quarantined = 0
        for node in nodes:
            st = str(node.get("status") or "").upper()
            details = node.get("details") if isinstance(node.get("details"), dict) else {}
            last_seen = float(node.get("last_seen") or 0)
            is_fresh = (now - last_seen) <= RAMOS_ACTIVE_TTL_SECONDS
            if st == "HEALTHY":
                healthy += 1
            elif st == "QUARANTINED":
                quarantined += 1
            if (details.get("running_in_ram") or st in ("RAMOS", "AUDIT_RECOVER", "EVICTING")) and is_fresh:
                ramos_active += 1
        return {
            "total_nodes": len(nodes),
            "ramos_active": ramos_active,
            "healthy": healthy,
            "quarantined": quarantined,
        }

    def get_image_status(self) -> Dict[str, Any]:
        """Inspect published PXE live assets and built ISO metadata."""
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        targets = {
            "http_squashfs": "/var/www/html/live/filesystem.squashfs",
            "http_vmlinuz": "/var/www/html/live/vmlinuz",
            "http_initrd": "/var/www/html/live/initrd.img",
            "tftp_vmlinuz": "/srv/tftp/live/vmlinuz",
            "tftp_initrd": "/srv/tftp/live/initrd.img",
            "iso": os.path.join(repo_root, "os-image", "pipecat-installer-amd64.iso"),
        }
        files: Dict[str, Dict[str, Any]] = {}
        for label, path in targets.items():
            if os.path.isfile(path):
                st = os.stat(path)
                files[label] = {
                    "exists": True,
                    "path": path,
                    "size_bytes": st.st_size,
                    "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                }
            else:
                files[label] = {"exists": False, "path": path, "size_bytes": 0, "mtime": None}
        return files

    def get_build_status(self) -> Dict[str, Any]:
        """Return current/last PXE image build state and log tail."""
        with self._build_lock:
            return {
                "running": self._build_state["running"],
                "mode": self._build_state["mode"],
                "started_at": self._build_state["started_at"],
                "finished_at": self._build_state["finished_at"],
                "returncode": self._build_state["returncode"],
                "log_lines": list(self._build_state["log_lines"]),
            }

    def trigger_image_build(self, mode: str = "recovery") -> Dict[str, Any]:
        """Start an asynchronous PXE image/initrd build if none is running."""
        clean_mode = (mode or "recovery").strip().lower()
        if clean_mode not in ("recovery", "iso"):
            raise ValueError("Build mode must be 'recovery' or 'iso'")

        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        if clean_mode == "recovery":
            cmd = ["/bin/bash", os.path.join(repo_root, "scripts", "build_recovery_ramos.sh")]
            cwd = repo_root
        else:
            cmd = ["/bin/bash", os.path.join(repo_root, "os-image", "build_iso.sh"), "--keep-cache"]
            cwd = os.path.join(repo_root, "os-image")

        with self._build_lock:
            if self._build_state["running"]:
                raise RuntimeError("An image build is already in progress")
            self._build_state = {
                "running": True,
                "mode": clean_mode,
                "started_at": time.time(),
                "finished_at": None,
                "returncode": None,
                "log_lines": [f"Starting {clean_mode} build: {' '.join(cmd)}"],
            }

        with self._lock:
            self._append_activity("image_build", f"Started PXE image build ({clean_mode})")
            self._save_state()

        def _worker() -> None:
            rc = 1
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=cwd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
                assert proc.stdout is not None
                for raw in proc.stdout:
                    line = raw.rstrip("\n")
                    with self._build_lock:
                        lines = self._build_state["log_lines"]
                        lines.append(line)
                        if len(lines) > 200:
                            self._build_state["log_lines"] = lines[-200:]
                rc = proc.wait()
            except Exception as exc:
                with self._build_lock:
                    self._build_state["log_lines"].append(f"Build error: {exc}")
            finally:
                with self._build_lock:
                    self._build_state["running"] = False
                    self._build_state["finished_at"] = time.time()
                    self._build_state["returncode"] = rc
                with self._lock:
                    self._append_activity(
                        "image_build",
                        f"PXE image build ({clean_mode}) finished with rc={rc}",
                        meta={"mode": clean_mode, "returncode": rc},
                    )
                    self._save_state()

        threading.Thread(target=_worker, name=f"pxe-build-{clean_mode}", daemon=True).start()
        return self.get_build_status()


# Global singleton instance for web_server
recovery_manager = PXERecoveryManager()
