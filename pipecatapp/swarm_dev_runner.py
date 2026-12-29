"""Distributed Swarm Dev Runner for parallel context fan-out and isolated remote pytest."""

from __future__ import annotations

import concurrent.futures
import os
import subprocess
import time
from typing import Any, Dict, List, Optional

import httpx


def run_remote_pytest(
    ssh_target: str = "root@192.168.1.216",
    remote_repo_dir: str = "/opt/pipecatapp",
    pytest_args: str = "tests/unit/test_world_model.py",
    patch_text: str = "",
) -> Dict[str, Any]:
    """Runs pytest in an isolated temporary git worktree on a cluster node and cleans up."""
    wt_dir = f"/tmp/swarm-dev-wt-{os.getpid()}-{int(time.time())}"
    try:
        subprocess.run(
            ["ssh", "-o", "BatchMode=yes", ssh_target, f"git -C '{remote_repo_dir}' worktree add --detach '{wt_dir}' HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
        )
        if patch_text.strip():
            subprocess.run(
                ["ssh", "-o", "BatchMode=yes", ssh_target, f"git -C '{wt_dir}' apply -"],
                input=patch_text,
                check=True,
                capture_output=True,
                text=True,
                timeout=20,
            )
        res = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", ssh_target, f"cd '{wt_dir}' && .venv/bin/pytest -q {pytest_args}"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        return {
            "returncode": res.returncode,
            "passed": res.returncode == 0,
            "stdout": res.stdout[-2000:],
            "stderr": res.stderr[-1000:],
        }
    finally:
        subprocess.run(
            ["ssh", "-o", "BatchMode=yes", ssh_target, f"git -C '{remote_repo_dir}' worktree remove --force '{wt_dir}' 2>/dev/null || rm -rf '{wt_dir}'"],
            capture_output=True,
            text=True,
            timeout=15,
        )


def _execute_single_check(check: Dict[str, Any], cluster_api_url: str) -> Dict[str, Any]:
    ctype = str(check.get("type") or "docs_search")
    base = cluster_api_url.rstrip("/")
    t0 = time.monotonic()
    try:
        if ctype == "docs_search":
            with httpx.Client(timeout=6.0) as client:
                r = client.post(f"{base}/api/docs/search", json={"query": check.get("query", "cluster"), "top_k": 3})
                return {"type": ctype, "ok": r.status_code == 200, "data": r.json(), "ms": round((time.monotonic() - t0) * 1000, 1)}
        if ctype == "world_model":
            with httpx.Client(timeout=6.0) as client:
                r = client.get(f"{base}/api/world-model/state?refresh=false")
                return {"type": ctype, "ok": r.status_code == 200, "data": r.json().get("summary", ""), "ms": round((time.monotonic() - t0) * 1000, 1)}
        if ctype == "cluster_topology":
            with httpx.Client(timeout=6.0) as client:
                r = client.get(f"{base}/api/cluster/topology")
                return {"type": ctype, "ok": r.status_code == 200, "data": r.json().get("summary", {}), "ms": round((time.monotonic() - t0) * 1000, 1)}
        if ctype == "remote_pytest":
            res = run_remote_pytest(
                ssh_target=str(check.get("ssh_target") or "root@192.168.1.216"),
                remote_repo_dir=str(check.get("remote_repo_dir") or "/opt/pipecatapp"),
                pytest_args=str(check.get("pytest_args") or "tests/unit/test_world_model.py"),
                patch_text=str(check.get("patch_text") or ""),
            )
            return {"type": ctype, "ok": res["passed"], "data": res, "ms": round((time.monotonic() - t0) * 1000, 1)}
        return {"type": ctype, "ok": False, "error": f"Unknown check type: {ctype}", "ms": round((time.monotonic() - t0) * 1000, 1)}
    except Exception as exc:
        return {"type": ctype, "ok": False, "error": str(exc), "ms": round((time.monotonic() - t0) * 1000, 1)}


def fanout_parallel_checks(
    checks: List[Dict[str, Any]],
    cluster_api_url: str = "http://192.168.1.216:8007",
    max_workers: int = 4,
) -> Dict[str, Any]:
    """Executes independent cluster/dev checks concurrently."""
    t0 = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(checks) or 1))) as pool:
        results = list(pool.map(lambda c: _execute_single_check(c, cluster_api_url), checks))
    return {
        "results": results,
        "all_ok": all(r.get("ok") for r in results),
        "total_duration_ms": round((time.monotonic() - t0) * 1000, 1),
    }
