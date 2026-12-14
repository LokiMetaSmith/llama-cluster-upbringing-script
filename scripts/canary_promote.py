#!/usr/bin/env python3
"""Tiered canary verifier and automatic Nomad rollback gate.

Implements the Hierarchy of Stability from AGENTS.md:
- Tier B (Level 0/1 substrate, bootstrap, AGENTS.md, hooks, oracle/safety scripts):
  strictly requires `--human-approved` before any rollout.
- Tier A (Level 2/3 app, tools, prompts, tests, docs):
  runs `./scripts/test_nomad_deploy.sh` when `--apply` is given, and
  automatically invokes `nomad job revert <job> <previous_version>` on failure
  using dedicated Nomad CLI TLS credentials (`cli.cert.pem` / `cli.key.pem`).
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

TIER_B_EXACT = {
    "bootstrap.sh",
    "AGENTS.md",
    "scripts/oracle_gate.py",
    "scripts/safe_outputs_executor.py",
    "scripts/canary_promote.py",
}

TIER_B_PREFIXES = (
    "ansible/roles/nomad/",
    "ansible/roles/consul/",
    "ansible/roles/tailscale/",
    "ansible/roles/ipfs/",
    ".githooks/",
)


def classify_tier(files: List[str]) -> Dict[str, Any]:
    """Classify changed files into Tier A (canary-eligible) or Tier B (human-approved)."""
    tier_b_files: List[str] = []
    for raw in files:
        norm = raw.replace("\\", "/").lstrip("./")
        if norm in TIER_B_EXACT or norm.startswith(TIER_B_PREFIXES):
            tier_b_files.append(norm)

    is_tier_b = len(tier_b_files) > 0
    return {
        "tier": "B" if is_tier_b else "A",
        "requires_human_approval": is_tier_b,
        "tier_b_files": sorted(set(tier_b_files)),
    }


def get_nomad_cli_env() -> Dict[str, str]:
    """Return environment configured with dedicated Nomad CLI TLS certs (never daemon certs)."""
    env = os.environ.copy()
    tls_dir = env.get("NOMAD_TLS_DIR", "/etc/nomad.d/tls")
    env.setdefault("NOMAD_ADDR", "https://100.64.0.1:4646")
    env.setdefault("NOMAD_CACERT", os.path.join(tls_dir, "ca.pem"))
    env.setdefault("NOMAD_CLIENT_CERT", os.path.join(tls_dir, "cli.cert.pem"))
    env.setdefault("NOMAD_CLIENT_KEY", os.path.join(tls_dir, "cli.key.pem"))
    return env


def get_nomad_job_version(job_name: str, env: Dict[str, str]) -> Optional[int]:
    """Query Nomad for the current integer Version of `job_name`."""
    nomad_bin = shutil.which("nomad") or "/usr/local/bin/nomad"
    res = subprocess.run(
        [nomad_bin, "job", "status", "-json", job_name],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return None
    try:
        data = json.loads(res.stdout)
        if isinstance(data, dict) and isinstance(data.get("Version"), int):
            return int(data["Version"])
    except json.JSONDecodeError:
        return None
    return None


def revert_nomad_job(job_name: str, target_version: int, env: Dict[str, str]) -> bool:
    """Revert `job_name` to `target_version` via Nomad CLI."""
    nomad_bin = shutil.which("nomad") or "/usr/local/bin/nomad"
    res = subprocess.run(
        [nomad_bin, "job", "revert", job_name, str(target_version)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode == 0


def run_canary(
    files: List[str],
    job_name: str = "pipecat-app",
    apply: bool = False,
    human_approved: bool = False,
    deploy_script: Optional[str] = None,
    repo_root: str = REPO_ROOT,
) -> Dict[str, Any]:
    """Enforce tier gating and optionally run canary deploy with automatic rollback."""
    tier_info = classify_tier(files)
    tier = str(tier_info["tier"])

    if tier == "B" and not human_approved:
        if not apply:
            return {
                "passed": True,
                "status": "dry_run_tier_b_requires_approval",
                "previous_version": None,
                **tier_info,
            }
        return {
            "passed": False,
            "status": "blocked_tier_b",
            "previous_version": None,
            **tier_info,
        }

    env = get_nomad_cli_env()
    previous_version = get_nomad_job_version(job_name, env)

    if not apply:
        return {
            "passed": True,
            "status": "dry_run",
            "previous_version": previous_version,
            **tier_info,
        }

    script = deploy_script or os.path.join(repo_root, "scripts", "test_nomad_deploy.sh")
    deploy_res = subprocess.run(
        [script],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if deploy_res.returncode == 0:
        return {
            "passed": True,
            "status": "promoted",
            "previous_version": previous_version,
            **tier_info,
        }

    reverted = False
    if previous_version is not None:
        reverted = revert_nomad_job(job_name, previous_version, env)

    return {
        "passed": False,
        "status": "rolled_back" if reverted else "rollback_failed",
        "reverted": reverted,
        "previous_version": previous_version,
        "deploy_returncode": deploy_res.returncode,
        "deploy_tail": (deploy_res.stdout + "\n" + deploy_res.stderr).strip().splitlines()[-20:],
        **tier_info,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Tiered canary deployer with automatic Nomad rollback.")
    parser.add_argument("--files", nargs="*", default=[], help="Changed file paths to classify.")
    parser.add_argument("--job-name", default="pipecat-app", help="Nomad job name (default: pipecat-app).")
    parser.add_argument("--dry-run", action="store_true", help="Classify tier and inspect version without deploying.")
    parser.add_argument("--apply", action="store_true", help="Run canary deployment script and rollback on failure.")
    parser.add_argument("--human-approved", action="store_true", help="Confirm explicit human approval for Tier B changes.")
    parser.add_argument("--json", action="store_true", help="Emit JSON result to stdout.")

    args = parser.parse_args(argv)
    do_apply = bool(args.apply and not args.dry_run)

    result = run_canary(
        files=args.files,
        job_name=args.job_name,
        apply=do_apply,
        human_approved=args.human_approved,
        repo_root=REPO_ROOT,
    )

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"Canary gate: tier={result['tier']} status={result['status']} passed={result['passed']}")

    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
