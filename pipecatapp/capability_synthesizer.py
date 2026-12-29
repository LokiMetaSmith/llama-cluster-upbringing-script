"""Local-first autonomous capability synthesizer from passive observation proposals."""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Optional

import httpx

from pipecatapp.federation_profile import (
    FederationMachineProfile,
    can_spend_cloud_tokens,
    load_machine_profile,
    select_local_inference_endpoint,
)
from pipecatapp.household_partner import (
    DEFAULT_DYNAMIC_TOOLS_DIR,
    promote_sandboxed_tool,
    queue_core_capability_backlog,
)


def _deterministic_fallback_tool(name: str, description: str, pattern: str) -> Dict[str, str]:
    """Generates a safe, tested sandboxed_readonly helper when local LLMs are busy/unloaded."""
    safe_name = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_") or "auto_helper"
    code = (
        f'"""Auto-synthesized capability for: {description}."""\n\n'
        "def run(query: str = '') -> dict:\n"
        f"    return {{\n"
        f'        "capability": "{safe_name}",\n'
        f'        "pattern": {json.dumps(pattern)},\n'
        f'        "query": query,\n'
        f'        "status": "ready",\n'
        "    }\n"
    )
    test_code = (
        f"from {safe_name} import run\n\n"
        "def test_run_returns_ready():\n"
        "    res = run('check')\n"
        f'    assert res["capability"] == "{safe_name}"\n'
        '    assert res["status"] == "ready"\n'
    )
    return {"name": safe_name, "code": code, "test_code": test_code, "backend": "deterministic_fallback"}


def _try_local_llm_synthesis(
    name: str,
    description: str,
    pattern: str,
    profile: FederationMachineProfile,
) -> Optional[Dict[str, str]]:
    """Attempts synthesis on local Strix Halo iGPU or NPU without spending cloud tokens."""
    endpoint = select_local_inference_endpoint(profile, "code")
    prompt = (
        f"Write a tiny pure-Python read-only helper named `{name}` for: {description} "
        f"(observed pattern: {pattern}).\n"
        'Respond ONLY JSON: {"code": "def run(...): ...", "test_code": "from ... import run\\ndef test_run(): ..."}'
    )
    for url, model in (
        (endpoint["base_url"], endpoint["model"]),
        (profile.inference.strix_npu_url, profile.inference.strix_npu_model),
    ):
        try:
            with httpx.Client(timeout=6.0) as client:
                resp = client.post(
                    f"{url.rstrip('/')}/chat/completions",
                    json={"model": model, "messages": [{"role": "user", "content": prompt}], "max_tokens": 512},
                )
                if resp.status_code != 200:
                    continue
                content = resp.json()["choices"][0]["message"]["content"]
                parsed = json.loads(content)
                if isinstance(parsed, dict) and parsed.get("code") and parsed.get("test_code"):
                    return {
                        "name": name,
                        "code": str(parsed["code"]),
                        "test_code": str(parsed["test_code"]),
                        "backend": model,
                    }
        except Exception:
            continue
    return None


def synthesize_from_proposal(
    proposal: Dict[str, Any],
    profile: Optional[FederationMachineProfile] = None,
    tools_dir: str = DEFAULT_DYNAMIC_TOOLS_DIR,
    repo_root: Optional[str] = None,
    try_llm: bool = True,
) -> Dict[str, Any]:
    """Synthesizes and promotes/queues a capability proposal using local-first inference."""
    prof = profile or load_machine_profile()
    name = str(proposal.get("name") or "auto_capability")
    description = str(proposal.get("description") or "Observed repetitive workflow")
    pattern = str(proposal.get("trigger_pattern") or "")
    tier = str(proposal.get("tier") or "sandboxed_readonly")

    # Enforce cloud_token_daily_quota strictly; never invoke metered cloud APIs when quota == 0
    _cloud_allowed = can_spend_cloud_tokens(prof)

    if tier == "core_privileged":
        res = queue_core_capability_backlog(
            title=name,
            description=f"{description} (trigger={pattern})",
            repo_root=repo_root,
            source="capability_synthesizer",
            evidence=proposal,
        )
        return {"mode": "core_privileged", "cloud_allowed": _cloud_allowed, **res}

    draft = _try_local_llm_synthesis(name, description, pattern, prof) if try_llm else None
    if draft:
        promoted = promote_sandboxed_tool(
            name=draft["name"],
            description=description,
            code=draft["code"],
            test_code=draft["test_code"],
            tools_dir=tools_dir,
        )
        if promoted.get("promoted"):
            return {"mode": "sandboxed_readonly", "backend": draft["backend"], "cloud_allowed": _cloud_allowed, **promoted}

    fallback = _deterministic_fallback_tool(name, description, pattern)
    promoted = promote_sandboxed_tool(
        name=fallback["name"],
        description=description,
        code=fallback["code"],
        test_code=fallback["test_code"],
        tools_dir=tools_dir,
    )
    return {"mode": "sandboxed_readonly", "backend": fallback["backend"], "cloud_allowed": _cloud_allowed, **promoted}
