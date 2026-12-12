"""Bringup-controller: deterministic BIOS -> PXE -> SSH state machine.

Cluster-native bare-metal bring-up. Runs as a Nomad parameterized batch job
(one dispatch per target) or standalone with --mock.

Phases (strict order, lock released in `finally`):
  LOCK         exclusive per-target lock (Consul KV session, file, or memory)
  VERIFY       capture-node health + actuator online + binding verification
  BIOS         deterministic entry (spam_key macro) + VLM-guided config loop
  PXE          network-first polling; VLM fault diagnosis only on stall/timeout
  SSH_HANDOFF  stop KVM, emit JSON summary, optional next-stage hook
  RELEASE      always runs (success, failure, SIGTERM)

Config via env (Nomad dispatch meta arrives as NOMAD_META_*):
  TARGET_ID / NOMAD_META_target_id   target to bring up (required)
  SWARM_KVM_TARGETS_FILE             targets.yaml path
  VLM_API_BASE                       OpenAI-compatible base, e.g. http://host:8080/v1
  VLM_MODEL                          model name (NOMAD_META_vlm_model overrides)
  VLM_API_KEY                        optional bearer token
  MQTT_HOST / MQTT_PORT              ESP32 actuator broker
  CONSUL_HTTP_ADDR                   optional; enables Consul KV locking
  BRINGUP_HOOK_CMD                   optional shell hook after SSH handoff
  DRY_RUN / NOMAD_META_dry_run       record HID commands instead of sending

Usage:
  python controller.py --mock                      # full mock end-to-end run
  TARGET_ID=node-04 python controller.py           # real run
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import yaml

# Reuse the existing swarm-kvm clients and core logic instead of duplicating.
# When run standalone (not via pytest), the sibling mcp-bridge dir must be
# on sys.path; conftest.py handles this for the test suite.
_MCP_BRIDGE_DIR = str(Path(__file__).resolve().parent.parent / "mcp-bridge")
if _MCP_BRIDGE_DIR not in sys.path:
    sys.path.insert(0, _MCP_BRIDGE_DIR)

from bridge_core import (
    BindingRegistry,
    SessionBusyError,
    SessionManager,
    check_network_bringup,
    verify_binding,
)
from capture_client import CaptureClient, MockCaptureClient
from actuator_client import MockActuatorClient, MqttActuatorClient
from vlm_client import (
    BIOS_STATES,
    MockVlmClient,
    VlmClient,
    VlmDiagnosis,
)

log = logging.getLogger("bringup-controller")

DEFAULT_MAX_BIOS_STEPS = 40
DEFAULT_PXE_TIMEOUT_SEC = 900
DEFAULT_PXE_POLL_SEC = 7
LOCK_DIR_DEFAULT = "/tmp/swarm-kvm-locks"
CONSUL_LOCK_KEY_PREFIX = "bringup-controller/locks"


class BringupError(Exception):
    """A bringup phase failed in a way that aborts the run."""


class BringupInterrupted(Exception):
    """SIGTERM received; unwind and release locks."""


# ---------------------------------------------------------------------------
# Locks
# ---------------------------------------------------------------------------


class InMemoryLock:
    """Process-local exclusive lock (tests, single-run standalone)."""

    def __init__(self):
        self._held: dict[str, str] = {}  # target_id -> owner

    def acquire(self, target_id: str, owner: str, ttl: float) -> bool:
        holder = self._held.get(target_id)
        if holder is not None and holder != owner:
            return False
        self._held[target_id] = owner
        return True

    def release(self, target_id: str, owner: str) -> None:
        if self._held.get(target_id) == owner:
            del self._held[target_id]

    def holder(self, target_id: str) -> Optional[str]:
        return self._held.get(target_id)


class FileLock:
    """Advisory fcntl lock file (standalone runs, single host)."""

    def __init__(self, lock_dir: str = LOCK_DIR_DEFAULT):
        self.lock_dir = lock_dir
        self._fd = None

    def _path(self, target_id: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", target_id)
        return os.path.join(self.lock_dir, f"{safe}.lock")

    def acquire(self, target_id: str, owner: str, ttl: float) -> bool:
        os.makedirs(self.lock_dir, exist_ok=True)
        fd = os.open(self._path(target_id), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, json.dumps({"owner": owner, "pid": os.getpid(), "ttl": ttl}).encode())
        os.fsync(fd)
        self._fd = fd
        return True

    def release(self, target_id: str, owner: str) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    def holder(self, target_id: str) -> Optional[str]:
        try:
            with open(self._path(target_id)) as f:
                data = json.load(f)
            return data.get("owner")
        except (OSError, json.JSONDecodeError):
            return None


class ConsulKvLock:
    """Consul KV session lock (multi-host safety across Nomad dispatches).

    Creates a Consul session with a TTL, then acquires
    /v1/kv/<prefix>/<target_id> with ?acquire=<session>. Any transport or
    API error is treated as "lock not acquired" (fail closed) unless the
    error indicates we already hold it.
    """

    def __init__(self, http_addr: str, client: object = None, ttl: int = 120):
        self.http_addr = http_addr.rstrip("/")
        if not self.http_addr.startswith(("http://", "https://")):
            self.http_addr = f"http://{self.http_addr}"
        self._client = client
        self.ttl = ttl
        self._session_id: Optional[str] = None

    def _request(self, method: str, path: str, **kwargs):
        if self._client is not None:
            return self._client.request(method, f"{self.http_addr}{path}", **kwargs)
        import httpx  # lazy heavy import

        with httpx.Client() as client:
            return client.request(method, f"{self.http_addr}{path}", **kwargs)

    def acquire(self, target_id: str, owner: str, ttl: float) -> bool:
        ttl_s = str(int(ttl))
        try:
            resp = self._request("PUT", "/v1/session/create", params={"ttl": ttl_s},
                                 json={"Name": f"bringup-controller/{owner}"})
            if resp.status_code != 200:
                log.warning("Consul session create failed: HTTP %s", resp.status_code)
                return False
            self._session_id = resp.json().get("ID")
            if not self._session_id:
                return False

            resp = self._request(
                "PUT",
                f"/v1/kv/{CONSUL_LOCK_KEY_PREFIX}/{target_id}",
                params={"acquire": self._session_id, "flags": "1"},
                json=owner,
            )
            # Consul returns 200 with empty body on successful acquire.
            return resp.status_code == 200
        except Exception as exc:  # fail closed
            log.warning("Consul lock acquire error: %s", exc)
            return False

    def release(self, target_id: str, owner: str) -> None:
        try:
            if self._session_id:
                self._request("PUT", f"/v1/kv/{CONSUL_LOCK_KEY_PREFIX}/{target_id}",
                              params={"release": self._session_id})
                self._request("DELETE", f"/v1/session/destroy/{self._session_id}")
        except Exception as exc:
            log.warning("Consul lock release error (session TTL will expire): %s", exc)
        finally:
            self._session_id = None

    def holder(self, target_id: str) -> Optional[str]:
        try:
            resp = self._request("GET", f"/v1/kv/{CONSUL_LOCK_KEY_PREFIX}/{target_id}",
                                 params={"raw": ""})
            if resp.status_code == 200 and resp.content:
                return resp.text
            return None
        except Exception:
            return None


# ---------------------------------------------------------------------------
# Target / profile loading
# ---------------------------------------------------------------------------


@dataclass
class TargetConfig:
    target_id: str
    capture_url: str
    actuator_id: str
    mac: str
    board_profile: str
    verification: dict = field(default_factory=dict)


def load_targets(path: str | Path) -> tuple[dict, dict, dict]:
    """Load targets.yaml -> (registry_bindings, profiles_dir, targets_config)."""
    with open(path) as f:
        data = yaml.safe_load(f) or {}

    targets = data.get("targets") or {}
    if not targets:
        raise BringupError(f"No targets defined in {path}")

    bindings = {tid: {"capture_url": t["capture_url"], "actuator_id": t["actuator_id"]}
                for tid, t in targets.items()}
    profiles_dir = data.get("profiles_dir", "profiles")
    return bindings, profiles_dir, targets


def load_board_profile(profiles_dir: str | Path, profile_name: str) -> dict:
    path = Path(profiles_dir) / f"{profile_name}.yaml"
    if not path.exists():
        raise BringupError(f"Board profile not found: {path}")
    with open(path) as f:
        profile = yaml.safe_load(f) or {}
    for required in ("post_and_entry", "target_settings", "safety_guards"):
        if required not in profile:
            raise BringupError(f"Board profile {profile_name} missing '{required}'")
    return profile


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------


class BringupController:
    """Deterministic BIOS -> PXE -> SSH state machine for one target."""

    def __init__(
        self,
        target_id: str,
        targets_path: str | Path,
        capture,
        actuator,
        vlm,
        registry: Optional[BindingRegistry] = None,
        session_mgr: Optional[SessionManager] = None,
        lock=None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        tcp_connect_fn: Optional[Callable[[str, int, float], bool]] = None,
        dhcp_lookup_fn: Optional[Callable[[str], Optional[str]]] = None,
        hook_cmd: Optional[str] = None,
        owner: Optional[str] = None,
        lock_ttl: float = 3600.0,
    ):
        self.target_id = target_id
        self.targets_path = Path(targets_path)
        self.capture = capture
        self.actuator = actuator
        self.vlm = vlm
        self.sleep = sleep_fn
        self.monotonic = monotonic_fn
        self.tcp_connect_fn = tcp_connect_fn
        self.dhcp_lookup_fn = dhcp_lookup_fn
        self.hook_cmd = hook_cmd
        self.owner = owner or f"bringup-{os.getpid()}"
        self.lock_ttl = lock_ttl

        bindings, self.profiles_dir, targets = load_targets(self.targets_path)
        if target_id not in targets:
            raise BringupError(f"Unknown target_id {target_id!r} in {targets_path}")
        self.target_cfg = TargetConfig(target_id=target_id, **targets[target_id])
        self.registry = registry or BindingRegistry(bindings)
        self.session_mgr = session_mgr or SessionManager(lease_ttl_s=lock_ttl)
        self.lock = lock or InMemoryLock()

        self.profile = load_board_profile(self._resolve_profiles_dir(), targets[target_id]["board_profile"])

        verification = targets[target_id].get("verification") or {}
        self.pxe_timeout_sec = float(verification.get("pxe_timeout_sec", DEFAULT_PXE_TIMEOUT_SEC))
        self.pxe_poll_sec = float(verification.get("poll_interval_sec", DEFAULT_PXE_POLL_SEC))
        self.dhcp_lease_path = verification.get("dhcp_lease_path")
        self.ssh_port = int(verification.get("ssh_port", 22))
        self.max_bios_steps = int(self.profile.get("max_bios_steps", DEFAULT_MAX_BIOS_STEPS))

        self._interrupted = False
        self.summary: dict = {"target_id": target_id, "status": "pending", "phases": []}
        self.violations: list[dict] = []

    def _resolve_profiles_dir(self) -> Path:
        p = Path(self.profiles_dir)
        if not p.is_absolute():
            p = self.targets_path.parent / p
        return p

    # -- phase bookkeeping -------------------------------------------------

    def _phase(self, name: str, status: str, **detail) -> None:
        entry = {"phase": name, "status": status}
        entry.update(detail)
        self.summary["phases"].append(entry)
        log.info("phase=%s status=%s %s", name, status, {k: v for k, v in detail.items() if k != "detail"})

    def _check_interrupt(self) -> None:
        if self._interrupted:
            raise BringupInterrupted(f"Interrupted during bringup of {self.target_id}")

    def _install_signal_handlers(self) -> None:
        def handler(signum, frame):
            log.warning("Received signal %s; unwinding and releasing locks", signum)
            self._interrupted = True

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, handler)
            except ValueError:
                pass  # not main thread (tests)

    # -- phases -------------------------------------------------------------

    def phase_lock(self) -> None:
        if not self.lock.acquire(self.target_id, self.owner, self.lock_ttl):
            holder = self.lock.holder(self.target_id)
            raise SessionBusyError(
                f"Target {self.target_id} lock held by {holder!r}; refusing to run"
            )
        self.session_mgr.acquire(self.target_id, self.owner)
        self._phase("LOCK", "acquired", owner=self.owner)

    def phase_verify(self) -> None:
        health = self.capture.health()
        if health.get("status") != "healthy":
            raise BringupError(f"Capture node not healthy for {self.target_cfg.capture_url}: {health}")
        self._phase("VERIFY", "capture_healthy", device=health.get("device"))

        connect = getattr(self.actuator, "connect", None)
        if callable(connect):
            connect()
        is_online = getattr(self.actuator, "is_online", None)
        if callable(is_online) and not is_online():
            raise BringupError(f"Actuator {self.target_cfg.actuator_id} is not online")
        self._phase("VERIFY", "actuator_online", actuator_id=self.target_cfg.actuator_id)

        result = verify_binding(
            self.target_id, self.registry, self.actuator, self.capture,
            self.session_mgr, self.owner,
        )
        if not result.get("ok"):
            raise BringupError(
                f"Binding verification failed for {self.target_id}: "
                f"screen_changed={result.get('screen_changed')} — check capture/actuator wiring"
            )
        self._phase("VERIFY", "binding_verified", screen_changed=result.get("screen_changed"))

    def phase_bios(self) -> None:
        entry_cfg = self.profile["post_and_entry"]
        forbidden = [m.lower() for m in self.profile["safety_guards"].get("forbidden_menus", [])]

        context = {
            "target_settings": self.profile["target_settings"],
            "navigation": self.profile.get("navigation", []),
            "forbidden_menus": self.profile["safety_guards"].get("forbidden_menus", []),
            "verified_settings": [],
            "max_steps": self.max_bios_steps,
        }

        # -- deterministic entry ------------------------------------------
        frame = self.capture.grab_frame(settle=True)
        self._check_interrupt()
        state = self.vlm.classify(frame)
        attempts = 0
        while state not in BIOS_STATES and attempts < 2:
            key = entry_cfg["bios_entry_key"] if attempts == 0 else entry_cfg.get("fallback_entry_key")
            if not key:
                raise BringupError(f"Never reached BIOS after {attempts} attempts; no fallback key configured")
            log.info("Not in BIOS (state=%s); spamming entry key %s", state, key)
            self.actuator.spam_key(
                key,
                int(entry_cfg["macro_interval_ms"]),
                int(entry_cfg["macro_duration_ms"]),
            )
            self.sleep(float(entry_cfg.get("post_settle_sec", 6)))
            frame = self.capture.grab_frame(settle=True)
            state = self.vlm.classify(frame)
            attempts += 1

        if state not in BIOS_STATES:
            raise BringupError(f"Failed to enter BIOS after {attempts} attempts (last state={state})")
        self._phase("BIOS", "entered", state=state, attempts=attempts)

        # -- bounded VLM-guided step loop -----------------------------------
        verified: list[str] = []
        keys_sent: list[str] = []
        for step in range(self.max_bios_steps):
            self._check_interrupt()
            frame = self.capture.grab_frame(settle=True)
            context["verified_settings"] = verified
            context["step"] = step

            decision = self.vlm.decide(frame, context)

            # Safety guard: reject actions targeting forbidden menus.
            menu = (decision.current_menu or "").lower()
            if menu and any(f in menu for f in forbidden):
                self.violations.append({
                    "step": step,
                    "menu": decision.current_menu,
                    "proposed_action": decision.action,
                    "proposed_key": decision.key,
                })
                log.warning("REJECTED step %d: action targets forbidden menu %r; backing out with ESC",
                            step, decision.current_menu)
                self.actuator.send_key("ESC")
                keys_sent.append("ESC")
                continue

            for setting in decision.verified_settings:
                if setting not in verified:
                    verified.append(setting)

            if decision.action == "done":
                self._phase("BIOS", "done", steps=step + 1, verified_settings=verified)
                self.summary["verified_settings"] = verified
                self.summary["keys_sent"] = keys_sent
                return
            if decision.action == "abort":
                raise BringupError(f"VLM aborted at step {step}: {decision.reason}")
            if decision.action == "save_and_exit":
                self.actuator.send_key("F10")
                self.sleep(1.0)
                self.actuator.send_key("ENTER")
                keys_sent.extend(["F10", "ENTER"])
                self._phase("BIOS", "saved_and_exit", steps=step + 1, verified_settings=verified)
                self.summary["verified_settings"] = verified
                self.summary["keys_sent"] = keys_sent
                return
            # send_key
            self.actuator.send_key(decision.key)
            keys_sent.append(decision.key)
            self.sleep(0.5)

        raise BringupError(f"BIOS step loop exhausted ({self.max_bios_steps} steps) without 'done'")

    def phase_pxe(self) -> dict:
        """Poll network bring-up; VLM-diagnose only on stall/timeout."""
        deadline = self.monotonic() + self.pxe_timeout_sec
        last_status: dict = {}
        diagnosed = False
        reentered_bios = False
        polls_done = 0
        diagnose_after_polls = 3  # only diagnose if no DHCP lease after N polls

        while self.monotonic() < deadline:
            self._check_interrupt()
            polls_done += 1
            last_status = check_network_bringup(
                self.target_id,
                self.target_cfg.mac,
                self.registry,
                self.session_mgr,
                self.owner,
                dhcp_lease_path=self.dhcp_lease_path,
                ssh_port=self.ssh_port,
                tcp_connect_fn=self.tcp_connect_fn,
                dhcp_lookup_fn=self.dhcp_lookup_fn,
            )
            if last_status.get("ssh_ready"):
                self._phase("PXE", "ssh_ready", dhcp=last_status.get("dhcp"))
                return last_status

            if not diagnosed and last_status.get("dhcp") is None and polls_done >= diagnose_after_polls:
                diagnosed = True
                diagnosis = self._diagnose_boot_fault(last_status)
                self.summary["diagnosis"] = diagnosis.raw
                self._phase("PXE", "diagnosed", diagnosis=diagnosis.raw)

                if diagnosis.recoverable and diagnosis.recommended_action == "reenter_bios" and not reentered_bios:
                    reentered_bios = True
                    log.info("Diagnosis recommends BIOS re-entry; retrying entry once")
                    self._reenter_bios_once()

            self.sleep(self.pxe_poll_sec)

        raise BringupPxeTimeout(
            f"PXE timed out after {self.pxe_timeout_sec}s for {self.target_id}",
            last_status=last_status,
        )

    def _diagnose_boot_fault(self, last_status: dict) -> VlmDiagnosis:
        frame = self.capture.grab_frame(settle=True)
        ocr_text = None
        try:
            ocr_text = self.capture.ocr()
        except Exception as exc:  # OCR is optional (graceful 503 without tesseract)
            log.debug("OCR unavailable for diagnosis: %s", exc)

        telemetry = {
            "mac": self.target_cfg.mac,
            "dhcp": last_status.get("dhcp"),
            "ssh_ready": last_status.get("ssh_ready"),
            "elapsed_hint": "machine has not obtained DHCP lease / SSH after PXE boot",
        }
        return self.vlm.diagnose(frame, ocr_text, telemetry)

    def _reenter_bios_once(self) -> None:
        entry_cfg = self.profile["post_and_entry"]
        self.actuator.spam_key(
            entry_cfg["bios_entry_key"],
            int(entry_cfg["macro_interval_ms"]),
            int(entry_cfg["macro_duration_ms"]),
        )
        self.sleep(float(entry_cfg.get("post_settle_sec", 6)))

    def phase_ssh_handoff(self, pxe_status: dict) -> dict:
        dhcp = pxe_status.get("dhcp") or {}
        ssh_host = dhcp.get("ip")
        summary = {
            **{k: v for k, v in self.summary.items() if k != "status"},
            "status": "success",
            "pxe_status": {
                "dhcp": dhcp,
                "ssh_ready": True,
                "ssh_port": self.ssh_port,
            },
            "ssh_host": ssh_host,
            "bios_changes": self.summary.get("verified_settings", []),
            "violations": self.violations,
        }
        self.summary = summary

        if self.hook_cmd:
            log.info("Running post-handoff hook: %s", self.hook_cmd)
            env = {**os.environ, "TARGET_ID": self.target_id, "SSH_HOST": ssh_host or ""}
            try:
                subprocess.run(self.hook_cmd, shell=True, env=env, check=False, timeout=300)
            except Exception as exc:
                log.warning("Handoff hook failed (non-fatal): %s", exc)

        self._phase("SSH_HANDOFF", "complete", ssh_host=ssh_host)
        return summary

    # -- orchestration -------------------------------------------------------

    def run(self) -> dict:
        """Run the full state machine. Returns the summary dict.

        Raises BringupError / BringupInterrupted on failure; the lock is
        always released in `finally`.
        """
        self._install_signal_handlers()
        try:
            self.phase_lock()
            try:
                self.phase_verify()
                self.phase_bios()
                pxe_status = self.phase_pxe()
                summary = self.phase_ssh_handoff(pxe_status)
                log.info("Bringup complete: %s", json.dumps(summary, default=str)[:500])
                return summary
            finally:
                self.session_mgr.release(self.target_id, self.owner)
        finally:
            self.lock.release(self.target_id, self.owner)
            self._phase("RELEASE", "released")


class BringupPxeTimeout(BringupError):
    def __init__(self, message: str, last_status: dict):
        super().__init__(message)
        self.last_status = last_status


# ---------------------------------------------------------------------------
# Wiring & CLI
# ---------------------------------------------------------------------------


def _env(*names: str) -> Optional[str]:
    """First non-empty env var from a list (Nomad dispatch meta fallback)."""
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return None


def build_controller(args) -> BringupController:
    target_id = args.target_id or _env("TARGET_ID", "NOMAD_META_target_id")
    if not target_id:
        raise BringupError("TARGET_ID not set (env or --target-id)")

    targets_path = args.targets or _env("SWARM_KVM_TARGETS_FILE")
    if not targets_path:
        raise BringupError("SWARM_KVM_TARGETS_FILE not set (env or --targets)")

    mqtt_host = _env("MQTT_HOST") or "localhost"
    mqtt_port = int(_env("MQTT_PORT") or "1883")

    dry_run = bool(args.dry_run) or (_env("DRY_RUN", "NOMAD_META_dry_run") or "").lower() in ("1", "true", "yes")

    if args.mock:
        capture = MockCaptureClient(vary=True)
        actuator = MockActuatorClient()
        vlm = MockVlmClient()
        lock = InMemoryLock()
        tcp_connect_fn = lambda ip, port, timeout: True  # noqa: E731
        dhcp_lookup_fn = lambda mac: "192.168.1.240"  # noqa: E731
    else:
        capture = CaptureClient(_resolve_capture_url(args, targets_path, target_id))
        actuator = MqttActuatorClient(
            _resolve_actuator_id(args, targets_path, target_id),
            mqtt_host=mqtt_host,
            mqtt_port=mqtt_port,
        )
        if dry_run:
            log.warning("dry_run: recording HID commands via mock actuator instead of sending")
            actuator = MockActuatorClient()
        vlm_model = args.vlm_model or _env("VLM_MODEL", "NOMAD_META_vlm_model")
        vlm_base = _env("VLM_API_BASE")
        if not vlm_base or not vlm_model:
            raise BringupError("VLM_API_BASE and VLM_MODEL required outside --mock")
        vlm = VlmClient(vlm_base, vlm_model, api_key=_env("VLM_API_KEY"))
        lock = _build_lock()
        tcp_connect_fn = None  # bridge_core default: real TCP connect
        dhcp_lookup_fn = None  # bridge_core default: parse dhcp_lease_path

    return BringupController(
        target_id=target_id,
        targets_path=targets_path,
        capture=capture,
        actuator=actuator,
        vlm=vlm,
        lock=lock,
        tcp_connect_fn=tcp_connect_fn,
        dhcp_lookup_fn=dhcp_lookup_fn,
        hook_cmd=_env("BRINGUP_HOOK_CMD"),
        owner=args.owner,
    )


def _resolve_capture_url(args, targets_path: str, target_id: str) -> str:
    if args.capture_url:
        return args.capture_url
    _, _, targets = load_targets(targets_path)
    return targets[target_id]["capture_url"]


def _resolve_actuator_id(args, targets_path: str, target_id: str) -> str:
    if args.actuator_id:
        return args.actuator_id
    _, _, targets = load_targets(targets_path)
    return targets[target_id]["actuator_id"]


def _build_lock():
    consul_addr = _env("CONSUL_HTTP_ADDR")
    if consul_addr:
        return ConsulKvLock(consul_addr)
    return FileLock(_env("SWARM_KVM_LOCK_DIR") or LOCK_DIR_DEFAULT)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Swarm KVM bringup-controller")
    parser.add_argument("--mock", action="store_true", help="Full mock run (no hardware, no VLM)")
    parser.add_argument("--target-id", help="Target id (env: TARGET_ID / NOMAD_META_target_id)")
    parser.add_argument("--targets", help="targets.yaml path (env: SWARM_KVM_TARGETS_FILE)")
    parser.add_argument("--capture-url", help="Override capture node URL from targets.yaml")
    parser.add_argument("--actuator-id", help="Override actuator id from targets.yaml")
    parser.add_argument("--vlm-model", help="Override VLM model (env: VLM_MODEL / NOMAD_META_vlm_model)")
    parser.add_argument("--dry-run", action="store_true", help="Record HID commands instead of sending")
    parser.add_argument("--owner", help="Lock owner id (default: bringup-<pid>)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        controller = build_controller(args)
        summary = controller.run()
    except BringupInterrupted as exc:
        log.error("Interrupted: %s", exc)
        print(json.dumps({"target_id": args.target_id, "status": "interrupted", "error": str(exc)}))
        return 2
    except (BringupError, SessionBusyError) as exc:
        log.error("Bringup failed: %s", exc)
        last = getattr(exc, "last_status", None)
        print(json.dumps({"status": "failed", "error": str(exc), "last_status": last}, default=str))
        return 1

    print(json.dumps(summary, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
