"""Per-machine federation profile, inference budget, and surgical lease management."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from pydantic import BaseModel, Field


class MachineTier(str, Enum):
    """Participation tier for a machine in the household cluster."""

    AUTONOMOUS_SWARM = "autonomous_swarm"
    COMPANION_LAN = "companion_lan"
    COMPANION_MESH = "companion_mesh"
    MCP_ONLY = "mcp_only"
    STANDALONE = "standalone"
    SURGICAL_ASSISTED = "surgical_assisted"


class GardenerAutonomy(str, Enum):
    """Level of filesystem reorganization freedom."""

    ZONE_AUTO = "zone_auto"
    PROPOSE_ONLY = "propose_only"
    FULL_AUTO = "full_auto"
    READ_ONLY = "read_only"


class SyncMode(str, Enum):
    """Synchronization behavior for a local folder."""

    TWO_WAY = "two_way"
    ARCHIVE_OFFLOAD = "archive_offload"
    ONE_WAY_BACKUP = "one_way_backup"
    OFF = "off"


class OffloadStrategy(str, Enum):
    """How aged/large files are reclaimed locally after SeaweedFS verification."""

    CLEAN_MOVE = "clean_move"
    SYMLINK_STUB = "symlink_stub"
    APPROVAL_DIGEST = "approval_digest"


class FolderPolicy(BaseModel):
    """Sync, offload, and exclusion policy for a watched folder."""

    path: str
    sync_mode: SyncMode = SyncMode.TWO_WAY
    offload_strategy: OffloadStrategy = OffloadStrategy.APPROVAL_DIGEST
    offload_after_days: int = 14
    offload_min_mb: int = 100
    read_only_indexing: bool = False
    exclude_globs: List[str] = Field(
        default_factory=lambda: [
            ".git",
            ".venv",
            "venv",
            "node_modules",
            "__pycache__",
            ".cache",
            "target",
            "build",
            "dist",
        ]
    )


class InferenceBudgetConfig(BaseModel):
    """Local-first inference configuration with optional metered cloud quota."""

    cloud_token_daily_quota: int = 0
    strix_npu_url: str = "http://192.168.1.229:52625/v1"
    strix_npu_model: str = "qwen3.5:2b"
    strix_igpu_url: str = "http://192.168.1.229:8080/v1"
    strix_igpu_model: str = "Qwen4-35B-A3B-UD-Q4_K_XL"
    yield_when_user_active: bool = True


class SurgicalLease(BaseModel):
    """Time-bounded operator grant allowing cluster surgical intervention on a companion."""

    lease_id: str
    issue: str
    granted_by: str = "operator"
    granted_at: str
    expires_at: str
    allowed_paths: List[str] = Field(default_factory=list)
    active: bool = True


class FederationMachineProfile(BaseModel):
    """Per-machine federation, storage, privacy, and autonomy profile."""

    machine_id: str
    tier: MachineTier = MachineTier.COMPANION_LAN
    gardener_autonomy: GardenerAutonomy = GardenerAutonomy.ZONE_AUTO
    cluster_host: str = "192.168.1.216"
    cluster_api_url: str = "http://192.168.1.216:8007"
    cluster_ssh_target: str = "root@192.168.1.216"
    seaweedfs_remote_dir: str = "/mnt/seaweedfs/household/loki"
    gaming_processes: List[str] = Field(
        default_factory=lambda: ["valheim", "steam", "gamescope", "proton", "lutris"]
    )
    inference: InferenceBudgetConfig = Field(default_factory=InferenceBudgetConfig)
    folders: Dict[str, FolderPolicy] = Field(default_factory=dict)
    notifications: Dict[str, Any] = Field(default_factory=dict)
    surgical_lease: Optional[SurgicalLease] = None


DEFAULT_PROFILE_PATH = os.path.expanduser("~/.config/pipecat-companion/machine.yaml")
DEFAULT_TOKEN_STATE_PATH = os.path.expanduser("~/.config/pipecat-companion/token_budget.json")


def default_loki_omega_profile(home_dir: Optional[str] = None) -> FederationMachineProfile:
    """Builds the default non-intrusive companion_lan profile for loki-omega."""
    home = os.path.abspath(os.path.expanduser(home_dir or "~"))
    return FederationMachineProfile(
        machine_id="loki-omega",
        tier=MachineTier.COMPANION_LAN,
        gardener_autonomy=GardenerAutonomy.ZONE_AUTO,
        folders={
            "documents": FolderPolicy(
                path=os.path.join(home, "Documents"),
                sync_mode=SyncMode.TWO_WAY,
                offload_strategy=OffloadStrategy.APPROVAL_DIGEST,
            ),
            "downloads": FolderPolicy(
                path=os.path.join(home, "Downloads"),
                sync_mode=SyncMode.ARCHIVE_OFFLOAD,
                offload_strategy=OffloadStrategy.APPROVAL_DIGEST,
                offload_after_days=14,
                offload_min_mb=100,
            ),
            "mindforger": FolderPolicy(
                path=os.path.join(home, "mindforger-repository"),
                sync_mode=SyncMode.TWO_WAY,
                read_only_indexing=True,
            ),
            "projects": FolderPolicy(
                path=os.path.join(home, "Projects"),
                sync_mode=SyncMode.ONE_WAY_BACKUP,
                read_only_indexing=True,
            ),
            "pictures": FolderPolicy(
                path=os.path.join(home, "Pictures"),
                sync_mode=SyncMode.TWO_WAY,
                offload_strategy=OffloadStrategy.APPROVAL_DIGEST,
            ),
            "desktop": FolderPolicy(
                path=os.path.join(home, "Desktop"),
                sync_mode=SyncMode.TWO_WAY,
                offload_strategy=OffloadStrategy.APPROVAL_DIGEST,
            ),
        },
    )


def load_machine_profile(path: str = DEFAULT_PROFILE_PATH) -> FederationMachineProfile:
    """Loads the machine profile YAML or returns the safe default profile."""
    expanded = os.path.expanduser(path)
    if os.path.isfile(expanded):
        with open(expanded, "r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}
        if isinstance(raw, dict):
            return FederationMachineProfile.model_validate(raw)
    return default_loki_omega_profile()


def save_machine_profile(profile: FederationMachineProfile, path: str = DEFAULT_PROFILE_PATH) -> str:
    """Persists a machine profile atomically to YAML."""
    expanded = os.path.expanduser(path)
    os.makedirs(os.path.dirname(expanded), exist_ok=True)
    data = profile.model_dump(mode="json")
    tmp_path = f"{expanded}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        yaml.safe_dump(data, handle, sort_keys=False)
    os.replace(tmp_path, expanded)
    return expanded


def is_gaming_active(profile: FederationMachineProfile) -> bool:
    """Returns True if any configured gaming/GPU process is currently running."""
    if not profile.gaming_processes:
        return False
    try:
        res = subprocess.run(["ps", "-eo", "comm="], capture_output=True, text=True, timeout=2)
        if res.returncode != 0:
            return False
        running = {line.strip().lower() for line in res.stdout.splitlines() if line.strip()}
        return any(proc.lower() in running for proc in profile.gaming_processes)
    except Exception:
        return False


def get_active_surgical_lease(
    profile: FederationMachineProfile,
    now: Optional[datetime] = None,
) -> Optional[SurgicalLease]:
    """Returns the active surgical lease if present and not expired."""
    lease = profile.surgical_lease
    if lease is None or not lease.active:
        return None
    current = now or datetime.now(timezone.utc)
    try:
        expires = datetime.fromisoformat(lease.expires_at.replace("Z", "+00:00"))
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    if current >= expires:
        return None
    return lease


def grant_surgical_lease(
    profile: FederationMachineProfile,
    issue: str,
    ttl_minutes: int = 30,
    allowed_paths: Optional[List[str]] = None,
    path: str = DEFAULT_PROFILE_PATH,
    now: Optional[datetime] = None,
) -> SurgicalLease:
    """Grants a time-bounded surgical repair lease and saves the profile."""
    current = now or datetime.now(timezone.utc)
    expires = current + timedelta(minutes=max(1, ttl_minutes))
    lease = SurgicalLease(
        lease_id=f"lease-{int(current.timestamp())}",
        issue=issue.strip() or "operator-requested-repair",
        granted_at=current.isoformat(),
        expires_at=expires.isoformat(),
        allowed_paths=list(allowed_paths or []),
        active=True,
    )
    profile.surgical_lease = lease
    save_machine_profile(profile, path=path)
    return lease


def revoke_surgical_lease(
    profile: FederationMachineProfile,
    path: str = DEFAULT_PROFILE_PATH,
) -> bool:
    """Revokes any active surgical lease on the profile."""
    had_lease = profile.surgical_lease is not None and profile.surgical_lease.active
    profile.surgical_lease = None
    save_machine_profile(profile, path=path)
    return had_lease


def can_spend_cloud_tokens(
    profile: FederationMachineProfile,
    tokens_requested: int = 1,
    state_path: str = DEFAULT_TOKEN_STATE_PATH,
    today: Optional[str] = None,
) -> bool:
    """Enforces cloud_token_daily_quota (0 strictly forbids autonomous cloud token spend)."""
    quota = int(profile.inference.cloud_token_daily_quota or 0)
    if quota <= 0:
        return False
    day_key = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    used = 0
    expanded = os.path.expanduser(state_path)
    if os.path.isfile(expanded):
        try:
            with open(expanded, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if data.get("date") == day_key:
                used = int(data.get("used", 0))
        except Exception:
            used = 0
    return (used + max(0, tokens_requested)) <= quota


def record_cloud_tokens_spent(
    tokens_spent: int,
    state_path: str = DEFAULT_TOKEN_STATE_PATH,
    today: Optional[str] = None,
) -> int:
    """Records cloud tokens spent for the current UTC day and returns the updated total."""
    day_key = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    expanded = os.path.expanduser(state_path)
    os.makedirs(os.path.dirname(expanded), exist_ok=True)
    used = 0
    if os.path.isfile(expanded):
        try:
            with open(expanded, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if data.get("date") == day_key:
                used = int(data.get("used", 0))
        except Exception:
            used = 0
    total = used + max(0, tokens_spent)
    with open(expanded, "w", encoding="utf-8") as handle:
        json.dump({"date": day_key, "used": total}, handle)
    return total


def select_local_inference_endpoint(
    profile: FederationMachineProfile,
    task_kind: str = "classify",
) -> Dict[str, str]:
    """Selects Strix Halo NPU for fast triage/classification or iGPU for heavy coding."""
    if task_kind in ("classify", "triage", "summarize", "tag"):
        return {
            "backend": "strix_npu",
            "base_url": profile.inference.strix_npu_url,
            "model": profile.inference.strix_npu_model,
        }
    return {
        "backend": "strix_igpu",
        "base_url": profile.inference.strix_igpu_url,
        "model": profile.inference.strix_igpu_model,
    }
