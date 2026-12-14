#!/usr/bin/env python3
"""Opt-in host-capable recovery runner invoked by bootstrap.sh on failure.

Supports two backends without requiring Deno or a read-only Pyodide sandbox:
1. Local Pi coding agent (`pi --print --no-session` on a local `recovery/bootstrap-*` branch, never pushing)
2. OpenAI-compatible chat completions diagnosis via `AGENT_API_BASE` (returns exit
   code 2 so bootstrap.sh prints the diagnosis without auto-resuming).
"""

from datetime import datetime, timezone
import os
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional

import requests

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PROTECTED_BRANCHES = {"main", "master", "HEAD"}


def find_pi_binary(repo_root: str = REPO_ROOT) -> Optional[str]:
    """Return path to local node_modules pi binary or one on PATH."""
    local_bin = os.path.join(repo_root, "node_modules", ".bin", "pi")
    if os.path.isfile(local_bin) and os.access(local_bin, os.X_OK):
        return local_bin
    return shutil.which("pi")


def ensure_recovery_branch(repo_root: str = REPO_ROOT) -> Optional[str]:
    """Ensure git HEAD is on a local recovery branch rather than main/master/detached."""
    head_res = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if head_res.returncode != 0:
        return None

    branch = head_res.stdout.strip()
    if branch in PROTECTED_BRANCHES:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        recovery_branch = f"recovery/bootstrap-{timestamp}"
        checkout_res = subprocess.run(
            ["git", "checkout", "-b", recovery_branch],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if checkout_res.returncode != 0:
            return None
        return recovery_branch

    return branch


def run_pi_recovery(
    pi_bin: str,
    prompt: str,
    repo_root: str = REPO_ROOT,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
) -> int:
    """Run Pi coding agent headlessly against the repo on a local recovery branch."""
    active_branch = ensure_recovery_branch(repo_root)
    if active_branch:
        print(f"Operating on local git branch: {active_branch}")
    else:
        print("Warning: could not verify/create a recovery git branch; proceeding in repo workspace.")

    cmd = [pi_bin, "--print", "--no-session", "--no-extensions", "--no-mcp"]
    if model:
        cmd.extend(["--model", model])
    if api_key:
        cmd.extend(["--api-key", api_key])
    cmd.extend(["--", prompt])

    result = subprocess.run(cmd, cwd=repo_root, check=False)
    return result.returncode


def run_openai_compat_diagnosis(
    api_base: str,
    model: str,
    api_key: str,
    prompt: str,
    timeout: int = 120,
) -> int:
    """Query an OpenAI-compatible endpoint for root-cause diagnosis and patch steps.

    Returns exit code 2 (diagnosis-only) so bootstrap.sh does not auto-resume
    without operator review.
    """
    url = f"{api_base.rstrip('/')}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    payload: Dict[str, Any] = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a cluster infrastructure debugging assistant. "
                    "Provide a concise root-cause analysis and concrete patch steps. "
                    "Strictly obey AGENTS.md: never recommend disabling TLS/SSL verification "
                    "and never recommend adding 'become: true' to work around Nomad TLS cert permissions."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.1,
    }

    try:
        response = requests.post(url, headers=headers, json=payload, timeout=timeout)
        response.raise_for_status()
        data = response.json()
        content = data["choices"][0]["message"]["content"]
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as exc:
        print(f"Error querying recovery LLM endpoint ({url}): {exc}")
        return 1

    print("=== AI Recovery Diagnosis ===")
    print(content)
    return 2


def main(argv: Optional[List[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print("Usage: python run_smol_recovery.py <prompt>")
        return 1

    prompt = args[0]
    api_base = os.environ.get("AGENT_API_BASE", "").strip()
    model = os.environ.get("AGENT_MODEL", "").strip()
    raw_api_key = os.environ.get("AGENT_API_KEY", "").strip()
    backend = os.environ.get("RECOVERY_BACKEND", "").strip().lower()

    pi_bin = find_pi_binary(REPO_ROOT)

    if backend == "pi" or (not api_base and pi_bin):
        if not pi_bin:
            print(
                "Error: RECOVERY_BACKEND=pi requested, but 'pi' executable was not found. "
                "Install via: npm install -g --ignore-scripts @earendil-works/pi-coding-agent"
            )
            return 1
        return run_pi_recovery(pi_bin, prompt, REPO_ROOT, model or None, raw_api_key or None)

    if api_base:
        return run_openai_compat_diagnosis(
            api_base,
            model or "local-model",
            raw_api_key or "sk-no-key-required",
            prompt,
        )

    print(
        "Error: No recovery backend configured. Install Pi "
        "(npm install -g --ignore-scripts @earendil-works/pi-coding-agent) or "
        "set AGENT_API_BASE (--agent-api-base <url>)."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
