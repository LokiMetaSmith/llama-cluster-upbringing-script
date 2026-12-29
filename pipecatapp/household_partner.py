"""Continual Household Partner loop and Two-Speed Capability Self-Expansion engine."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from pipecatapp.ambient_observer import AmbientObserver, redact_text
from pipecatapp.federation_profile import (
    FederationMachineProfile,
    can_spend_cloud_tokens,
    load_machine_profile,
)
from pipecatapp.household_vault import HouseholdVault

DEFAULT_DYNAMIC_TOOLS_DIR = os.path.expanduser("~/.config/pipecat-companion/dynamic_tools")
DEFAULT_PARTNER_STATE_PATH = os.path.expanduser("~/.config/pipecat-companion/partner_digest.json")
DEFAULT_BACKLOG_RELATIVE = os.path.join(".agent-factory", "capability_backlog.jsonl")

_FORBIDDEN_IMPORTS = {"ctypes", "pty", "telnetlib"}
_FORBIDDEN_CALLS = {
    ("os", "remove"),
    ("os", "unlink"),
    ("os", "rmdir"),
    ("shutil", "rmtree"),
    ("subprocess", "Popen"),
}


def audit_sandboxed_tool_code(code: str) -> List[str]:
    """Performs an AST safety audit on synthesized sandboxed_readonly tool code."""
    violations: List[str] = []
    if "verify=False" in code or "tls_insecure_set(True)" in code or "--insecure" in code:
        violations.append("TLS/SSL bypass forbidden by AGENTS.md")

    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return [f"SyntaxError: {exc}"]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in _FORBIDDEN_IMPORTS:
                    violations.append(f"Forbidden import: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.module.split(".")[0] in _FORBIDDEN_IMPORTS:
                violations.append(f"Forbidden import: {node.module}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in ("eval", "exec"):
                violations.append(f"Forbidden builtin call: {node.func.id}")
            elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                pair = (node.func.value.id, node.func.attr)
                if pair in _FORBIDDEN_CALLS:
                    violations.append(f"Forbidden call: {pair[0]}.{pair[1]}")
            for kw in getattr(node, "keywords", []):
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    violations.append("subprocess shell=True is forbidden")
    return violations


def promote_sandboxed_tool(
    name: str,
    description: str,
    code: str,
    test_code: str,
    tools_dir: str = DEFAULT_DYNAMIC_TOOLS_DIR,
) -> Dict[str, Any]:
    """Verifies a synthesized sandboxed tool via AST audit + pytest and activates it reversibly."""
    safe_name = "".join(c if (c.isalnum() or c == "_") else "_" for c in name.strip()).strip("_")
    if not safe_name:
        return {"promoted": False, "reason": "Invalid tool name"}

    violations = audit_sandboxed_tool_code(code)
    if violations:
        return {"promoted": False, "reason": "AST safety audit failed", "violations": violations}

    dest_dir = os.path.abspath(os.path.expanduser(tools_dir))
    os.makedirs(dest_dir, exist_ok=True)
    tool_path = os.path.join(dest_dir, f"{safe_name}.py")
    test_path = os.path.join(dest_dir, f"test_{safe_name}.py")
    meta_path = os.path.join(dest_dir, f"{safe_name}.meta.json")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_tool = os.path.join(tmpdir, f"{safe_name}.py")
        tmp_test = os.path.join(tmpdir, f"test_{safe_name}.py")
        with open(tmp_tool, "w", encoding="utf-8") as handle:
            handle.write(code)
        with open(tmp_test, "w", encoding="utf-8") as handle:
            handle.write(test_code)

        env = os.environ.copy()
        env["PYTHONPATH"] = f"{tmpdir}{os.pathsep}{env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
        res = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", tmp_test],
            cwd=tmpdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res.returncode != 0:
            return {
                "promoted": False,
                "reason": "Verification pytest failed",
                "output": redact_text((res.stdout + "\n" + res.stderr).strip()),
            }

    with open(tool_path, "w", encoding="utf-8") as handle:
        handle.write(code)
    with open(test_path, "w", encoding="utf-8") as handle:
        handle.write(test_code)
    with open(meta_path, "w", encoding="utf-8") as handle:
        json.dump(
            {
                "name": safe_name,
                "description": description,
                "tier": "sandboxed_readonly",
                "enabled": True,
                "tool_path": tool_path,
                "test_path": test_path,
                "promoted_at": datetime.now(timezone.utc).isoformat(),
            },
            handle,
            indent=2,
        )
    return {"promoted": True, "name": safe_name, "tool_path": tool_path, "enabled": True}


def disable_dynamic_capability(name: str, tools_dir: str = DEFAULT_DYNAMIC_TOOLS_DIR) -> Dict[str, Any]:
    """Disables a previously auto-promoted sandboxed dynamic capability cleanly."""
    safe_name = "".join(c if (c.isalnum() or c == "_") else "_" for c in name.strip()).strip("_")
    meta_path = os.path.join(os.path.abspath(os.path.expanduser(tools_dir)), f"{safe_name}.meta.json")
    if not os.path.isfile(meta_path):
        return {"disabled": False, "reason": f"Dynamic capability '{safe_name}' not found"}
    with open(meta_path, "r", encoding="utf-8") as handle:
        meta = json.load(handle)
    meta["enabled"] = False
    meta["disabled_at"] = datetime.now(timezone.utc).isoformat()
    with open(meta_path, "w", encoding="utf-8") as handle:
        json.dump(meta, handle, indent=2)
    return {"disabled": True, "name": safe_name}


def list_dynamic_capabilities(tools_dir: str = DEFAULT_DYNAMIC_TOOLS_DIR) -> List[Dict[str, Any]]:
    """Lists installed dynamic capabilities and their enabled status."""
    dest_dir = os.path.abspath(os.path.expanduser(tools_dir))
    if not os.path.isdir(dest_dir):
        return []
    items: List[Dict[str, Any]] = []
    for fname in sorted(os.listdir(dest_dir)):
        if fname.endswith(".meta.json"):
            try:
                with open(os.path.join(dest_dir, fname), "r", encoding="utf-8") as handle:
                    items.append(json.load(handle))
            except Exception:
                continue
    return items


def queue_core_capability_backlog(
    title: str,
    description: str,
    repo_root: Optional[str] = None,
    source: str = "partner_observer",
    evidence: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Queues a privileged/core capability request for self_improve_loop.py Forgejo PR workflow."""
    root = os.path.abspath(repo_root or os.path.join(os.path.dirname(__file__), ".."))
    backlog_path = os.path.join(root, DEFAULT_BACKLOG_RELATIVE)
    os.makedirs(os.path.dirname(backlog_path), exist_ok=True)
    entry = {
        "id": f"cap-{int(time.time() * 1000)}",
        "title": redact_text(title),
        "description": redact_text(description),
        "source": source,
        "status": "pending",
        "evidence": evidence or {},
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    with open(backlog_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")
    return {"queued": True, "backlog_path": backlog_path, "entry": entry}


class HouseholdPartnerLoop:
    """Continual household & development partner combining World Model, Vault, and Observer."""

    def __init__(
        self,
        profile: Optional[FederationMachineProfile] = None,
        vault: Optional[HouseholdVault] = None,
        observer: Optional[AmbientObserver] = None,
    ):
        self.profile = profile or load_machine_profile()
        self.vault = vault
        self.observer = observer or AmbientObserver(profile=self.profile)

    def maybe_notify(
        self,
        title: str,
        message: str,
        priority: str = "normal",
        focus_state: Optional[Dict[str, Any]] = None,
        webhook_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Sends non-intrusive notifications, suppressing alerts during gaming or deep focus."""
        focus = focus_state or self.observer.detect_presence_and_focus()
        if focus.get("suppress_notifications") and priority != "urgent":
            return {"sent": False, "suppressed_reason": focus.get("state")}

        delivered = []
        if priority == "high" or priority == "urgent":
            try:
                subprocess.run(["notify-send", title, message], timeout=2, check=False)
                delivered.append("notify-send")
            except Exception:
                pass

        if webhook_url:
            try:
                with httpx.Client(timeout=3.0) as client:
                    client.post(webhook_url, json={"title": title, "message": message, "priority": priority})
                delivered.append("webhook")
            except Exception:
                pass

        return {"sent": bool(delivered), "channels": delivered, "suppressed_reason": None}

    def build_digest(
        self,
        world_state: Optional[Dict[str, Any]] = None,
        include_observation: bool = True,
        digest_path: str = DEFAULT_PARTNER_STATE_PATH,
    ) -> Dict[str, Any]:
        """Builds and persists a concise PartnerDigest for MCP session injection and Mission Control."""
        obs = self.observer.run_observation_cycle() if include_observation else {
            "focus": self.observer.detect_presence_and_focus(),
            "tool_proposals": [],
        }

        vault_summary: Dict[str, Any] = {}
        if self.vault is not None:
            vault_summary = self.vault.get_summary()
        else:
            try:
                v = HouseholdVault()
                vault_summary = v.get_summary()
                v.close()
            except Exception:
                vault_summary = {}

        digest = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "machine_id": self.profile.machine_id,
            "tier": self.profile.tier.value,
            "cloud_token_daily_quota": self.profile.inference.cloud_token_daily_quota,
            "cloud_tokens_available": can_spend_cloud_tokens(self.profile),
            "focus": obs.get("focus", {}),
            "active_repos": (obs.get("git") or {}).get("active_repos", []),
            "implicit_preferences": (obs.get("git") or {}).get("implicit_preferences", []),
            "tool_proposals": obs.get("tool_proposals", []),
            "dynamic_capabilities": list_dynamic_capabilities(),
            "vault_summary": vault_summary,
            "world_model_locations": len((world_state or {}).get("locations", [])),
            "world_model_nodes": len(((world_state or {}).get("cluster") or {}).get("nodes", [])),
        }

        expanded = os.path.expanduser(digest_path)
        os.makedirs(os.path.dirname(expanded), exist_ok=True)
        with open(expanded, "w", encoding="utf-8") as handle:
            json.dump(digest, handle, indent=2)
        return digest
