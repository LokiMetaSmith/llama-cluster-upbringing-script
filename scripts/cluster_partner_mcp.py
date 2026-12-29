#!/home/loki/Projects/llama-cluster-upbringing-script/.venv/bin/python
"""Cluster Partner MCP Server for ~/.pi and Antigravity.

Exposes HouseholdVault, AmbientObserver ('Learn by Watching'), Two-Speed
Capability Self-Expansion, Federation Profile controls, and Cluster Dev
context/worktree offloading over stdio MCP.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from typing import Any, Dict, Optional

import httpx
try:
    from mcp.server.fastmcp import FastMCP as MCPServer
except ImportError:
    try:
        from mcp.server.mcpserver import MCPServer  # type: ignore[no-redef]
    except ImportError:
        class MCPServer:  # type: ignore[no-redef]
            def __init__(self, _name: str):
                pass
            def tool(self):
                return lambda fn: fn
            def run(self):
                raise RuntimeError("mcp package is not installed")

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from pipecatapp.ambient_observer import AmbientObserver  # noqa: E402
from pipecatapp.federation_profile import (  # noqa: E402
    get_active_surgical_lease,
    grant_surgical_lease,
    load_machine_profile,
    revoke_surgical_lease,
)
from pipecatapp.household_partner import (  # noqa: E402
    DEFAULT_DYNAMIC_TOOLS_DIR,
    HouseholdPartnerLoop,
    disable_dynamic_capability,
    list_dynamic_capabilities,
    promote_sandboxed_tool,
    queue_core_capability_backlog,
)
from pipecatapp.household_vault import HouseholdVault, sync_profile_folders  # noqa: E402

mcp = MCPServer("cluster-partner")


@mcp.tool()
def partner_session_digest(include_observation: bool = True) -> str:
    """Returns the current Household & Dev Partner digest (focus state, active repos, tool proposals, vault summary, and inference quota)."""
    prof = load_machine_profile()
    world_state: Dict[str, Any] = {}
    try:
        with httpx.Client(timeout=2.5) as client:
            resp = client.get(f"{prof.cluster_api_url.rstrip('/')}/api/world-model/state?refresh=false")
            if resp.status_code == 200:
                world_state = resp.json().get("state") or {}
    except Exception:
        pass
    digest = HouseholdPartnerLoop(profile=prof).build_digest(
        world_state=world_state,
        include_observation=include_observation,
    )
    return json.dumps(digest, indent=2)


@mcp.tool()
def vault_catalog_and_views(
    action: str = "summary",
    query: str = "",
    directory: str = "",
    dry_run: bool = True,
) -> str:
    """Manages the single-copy CAS HouseholdVault and Multi-View POSIX trees.
    Actions: summary | query | scan | materialize_views | sync_profile.
    """
    prof = load_machine_profile()
    vault = HouseholdVault()
    try:
        if action == "summary":
            return json.dumps(vault.get_summary(), indent=2)
        if action == "query":
            return json.dumps(vault.query(search_text=query), indent=2)
        if action == "search_content":
            return json.dumps(vault.search_content(query=query), indent=2)
        if action == "route_paperless":
            return json.dumps(vault.route_paperless_candidates(ssh_target=prof.cluster_ssh_target, dry_run=dry_run), indent=2)
        if action == "scan" and directory:
            res = vault.scan_directory(directory, copy_to_cas=not dry_run)
            views = vault.materialize_views()
            return json.dumps({"scan": res, "views": views}, indent=2)
        if action == "materialize_views":
            return json.dumps(vault.materialize_views(), indent=2)
        if action == "sync_profile":
            return json.dumps(sync_profile_folders(profile=prof, vault=vault, dry_run=dry_run), indent=2)
        return json.dumps({"error": f"Unknown action or missing directory: {action}"})
    finally:
        vault.close()


@mcp.tool()
def watch_and_learn_scan(queue_core_proposals: bool = False) -> str:
    """Runs a passive secret-redacted observation cycle across git diffs, agent transcripts, shell workflows, and filesystem activity."""
    obs = AmbientObserver().run_observation_cycle()
    if queue_core_proposals:
        for prop in obs.get("tool_proposals", []):
            if prop.get("tier") == "core_privileged":
                queue_core_capability_backlog(
                    title=prop["name"],
                    description=prop["description"],
                    repo_root=REPO_ROOT,
                    evidence=prop,
                )
    return json.dumps(obs, indent=2)


@mcp.tool()
def promote_synthesized_capability(
    name: str,
    description: str,
    code: str,
    test_code: str,
    tier: str = "sandboxed_readonly",
) -> str:
    """Two-speed capability self-expansion gate:
    - sandboxed_readonly: runs AST safety audit + pytest and auto-activates immediately.
    - core_privileged: queues into .agent-factory/capability_backlog.jsonl for Forgejo PR review.
    """
    if tier == "core_privileged":
        res = queue_core_capability_backlog(
            title=name,
            description=f"{description}\n\nProposed implementation snippet provided via MCP.",
            repo_root=REPO_ROOT,
            evidence={"tier": tier},
        )
        return json.dumps(res, indent=2)
    return json.dumps(promote_sandboxed_tool(name=name, description=description, code=code, test_code=test_code), indent=2)


@mcp.tool()
def run_dynamic_capability(name: str, args_json: str = "{}") -> str:
    """Executes an enabled sandboxed dynamic capability by name with JSON kwargs."""
    safe_name = "".join(c if (c.isalnum() or c == "_") else "_" for c in name.strip()).strip("_")
    caps = {c["name"]: c for c in list_dynamic_capabilities()}
    meta = caps.get(safe_name)
    if not meta or not meta.get("enabled"):
        return json.dumps({"error": f"Dynamic capability '{safe_name}' not found or disabled"})
    tool_path = meta.get("tool_path") or os.path.join(DEFAULT_DYNAMIC_TOOLS_DIR, f"{safe_name}.py")
    spec = importlib.util.spec_from_file_location(f"dyn_{safe_name}", tool_path)
    if spec is None or spec.loader is None:
        return json.dumps({"error": f"Could not load {tool_path}"})
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fn = getattr(mod, "run", None) or getattr(mod, safe_name, None)
    if not callable(fn):
        return json.dumps({"error": f"No callable 'run' or '{safe_name}' in {tool_path}"})
    kwargs = json.loads(args_json or "{}")
    return json.dumps({"result": fn(**kwargs)}, default=str)


@mcp.tool()
def disable_dynamic_capability_tool(name: str) -> str:
    """Reversibly disables an auto-promoted sandboxed dynamic capability."""
    return json.dumps(disable_dynamic_capability(name), indent=2)


@mcp.tool()
def swarm_offload_dev_task(task_type: str = "docs_search", query_or_command: str = "") -> str:
    """Offloads context lookup, parallel checks, or isolated pytest to the Pipecat swarm cluster.
    task_type: docs_search | cluster_topology | world_model | parallel_fanout | remote_pytest.
    """
    prof = load_machine_profile()
    base = prof.cluster_api_url.rstrip("/")
    try:
        if task_type == "parallel_fanout":
            from pipecatapp.swarm_dev_runner import fanout_parallel_checks

            checks = json.loads(query_or_command or '[{"type":"world_model"},{"type":"cluster_topology"}]')
            return json.dumps(fanout_parallel_checks(checks, cluster_api_url=base), indent=2)
        if task_type == "remote_pytest":
            from pipecatapp.swarm_dev_runner import run_remote_pytest

            return json.dumps(
                run_remote_pytest(ssh_target=prof.cluster_ssh_target, pytest_args=query_or_command or "tests/unit/test_world_model.py"),
                indent=2,
            )
        with httpx.Client(timeout=8.0) as client:
            if task_type == "docs_search":
                resp = client.post(f"{base}/api/docs/search", json={"query": query_or_command or "cluster services", "top_k": 5})
                return resp.text
            if task_type == "cluster_topology":
                return client.get(f"{base}/api/cluster/topology").text
            if task_type == "world_model":
                return client.get(f"{base}/api/world-model/state").text
            return json.dumps({"error": f"Unsupported task_type: {task_type}"})
    except Exception as exc:
        return json.dumps({"error": str(exc)})


@mcp.tool()
def federation_profile_control(action: str = "status", ttl_minutes: int = 30, issue: str = "") -> str:
    """Inspects machine federation profile or grants/revokes a time-bounded surgical_assisted repair lease."""
    prof = load_machine_profile()
    if action == "status":
        lease = get_active_surgical_lease(prof)
        return json.dumps(
            {
                "machine_id": prof.machine_id,
                "tier": prof.tier.value,
                "gardener_autonomy": prof.gardener_autonomy.value,
                "cloud_token_daily_quota": prof.inference.cloud_token_daily_quota,
                "active_surgical_lease": lease.model_dump() if lease else None,
            },
            indent=2,
        )
    if action == "grant_lease":
        lease = grant_surgical_lease(prof, issue=issue or "mcp-requested", ttl_minutes=ttl_minutes)
        return json.dumps(lease.model_dump(), indent=2)
    if action == "revoke_lease":
        return json.dumps({"revoked": revoke_surgical_lease(prof)}, indent=2)
    return json.dumps({"error": f"Unknown action: {action}"})


@mcp.tool()
def synthesize_capability_from_observations(max_proposals: int = 2, try_llm: bool = True) -> str:
    """Runs AmbientObserver and synthesizes/promotes or queues top tool proposals using local-first Strix Halo inference."""
    from pipecatapp.capability_synthesizer import synthesize_from_proposal

    obs = AmbientObserver().run_observation_cycle()
    results = []
    for prop in (obs.get("tool_proposals") or [])[:max_proposals]:
        results.append(synthesize_from_proposal(prop, repo_root=REPO_ROOT, try_llm=try_llm))
    return json.dumps({"proposals_seen": len(obs.get("tool_proposals") or []), "results": results}, indent=2)


@mcp.tool()
def swarm_coding_arena(
    task_prompt: str,
    target_files_csv: str = "",
    pytest_target: str = "tests/unit/test_world_model.py",
) -> str:
    """Races 2 local Strix Halo coding models in isolated git worktrees against pytest (0 cloud tokens)."""
    from pipecatapp.swarm_coding_arena import SwarmCodingArena

    files = [f.strip() for f in target_files_csv.split(",") if f.strip()]
    res = SwarmCodingArena().run_arena(
        task_prompt=task_prompt,
        target_files=files,
        pytest_target=pytest_target,
        repo_root=REPO_ROOT,
    )
    return json.dumps(res, indent=2)


if __name__ == "__main__":
    mcp.run()
