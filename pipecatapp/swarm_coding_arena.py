"""Parallel Multi-Model Swarm Coding Arena (100% local Strix Halo / cluster models, 0 cloud tokens)."""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from pipecatapp.federation_profile import (
    FederationMachineProfile,
    can_spend_cloud_tokens,
    load_machine_profile,
)

DEFAULT_ARENA_HISTORY_PATH = os.path.expanduser("~/.config/pipecat-companion/arena_runs.jsonl")
_DIFF_BLOCK_RE = re.compile(r"```(?:diff|patch)?\s*\n(.*?)```", re.DOTALL)


def extract_unified_diff(text: str) -> str:
    """Extracts a unified diff from raw model output or fenced code blocks."""
    m = _DIFF_BLOCK_RE.search(text or "")
    candidate = m.group(1) if m else (text or "")
    lines = candidate.splitlines()
    for idx, line in enumerate(lines):
        if line.startswith("--- ") or line.startswith("diff --git "):
            return "\n".join(lines[idx:]).strip() + "\n"
    return candidate.strip() + ("\n" if candidate.strip() else "")


class SwarmCodingArena:
    """Races multiple local LLM models in isolated git worktrees against pytest + compileall."""

    def __init__(self, profile: Optional[FederationMachineProfile] = None):
        self.profile = profile or load_machine_profile()

    def discover_arena_models(self) -> List[Dict[str, str]]:
        """Returns up to 2 distinct local coding models from Strix Halo iGPU/NPU."""
        igpu_url = self.profile.inference.strix_igpu_url.rstrip("/")
        npu_url = self.profile.inference.strix_npu_url.rstrip("/")
        preferred = [
            "Qwen4-35B-A3B-UD-Q4_K_XL",
            "mistralai_Devstral-Small-2-24B-Instruct-2512-Q4_K_M",
            "HauhauCS/Qwen3.6-35B-A3B-Uncensored-HauhauCS-Aggressive:Q4_K_M",
        ]
        selected: List[Dict[str, str]] = []
        try:
            with httpx.Client(timeout=3.0) as client:
                r = client.get(f"{igpu_url}/models")
                if r.status_code == 200:
                    avail = [m.get("id") for m in (r.json().get("data") or []) if m.get("id")]
                    for p in preferred:
                        if p in avail and len(selected) < 2:
                            selected.append({"base_url": igpu_url, "model": p})
                    for a in avail:
                        if not any(s["model"] == a for s in selected) and len(selected) < 2:
                            selected.append({"base_url": igpu_url, "model": a})
        except Exception:
            pass

        if len(selected) < 2:
            selected.append({"base_url": npu_url, "model": self.profile.inference.strix_npu_model})
        if len(selected) < 2:
            selected.insert(0, {"base_url": igpu_url, "model": self.profile.inference.strix_igpu_model})
        return selected[:2]

    def generate_candidate_patch(
        self,
        model_spec: Dict[str, str],
        task_prompt: str,
        files_context: str = "",
    ) -> Dict[str, Any]:
        """Requests a unified diff from a local model endpoint."""
        prompt = (
            f"Task:\n{task_prompt}\n\n"
            f"Context:\n{files_context[:6000]}\n\n"
            "Return ONLY a valid unified git diff (`--- a/...` and `+++ b/...`)."
        )
        t0 = time.monotonic()
        try:
            with httpx.Client(timeout=120.0) as client:
                resp = client.post(
                    f"{model_spec['base_url'].rstrip('/')}/chat/completions",
                    json={
                        "model": model_spec["model"],
                        "messages": [{"role": "user", "content": prompt}],
                        "max_tokens": 1500,
                    },
                )
                resp.raise_for_status()
                raw = resp.json()["choices"][0]["message"]["content"]
            diff_text = extract_unified_diff(raw)
            return {
                "model": model_spec["model"],
                "diff": diff_text,
                "gen_ms": round((time.monotonic() - t0) * 1000, 1),
                "error": None,
            }
        except Exception as exc:
            return {
                "model": model_spec["model"],
                "diff": "",
                "gen_ms": round((time.monotonic() - t0) * 1000, 1),
                "error": str(exc),
            }

    def evaluate_candidate_in_worktree(
        self,
        candidate: Dict[str, Any],
        repo_root: str,
        pytest_target: str,
    ) -> Dict[str, Any]:
        """Applies candidate diff inside an isolated temporary git worktree and runs pytest."""
        diff_text = candidate.get("diff") or ""
        if not diff_text.strip() or candidate.get("error"):
            return {**candidate, "passed": False, "diff_lines": 0, "eval_ms": 0.0, "reason": candidate.get("error") or "empty_diff"}

        wt_dir = f"/tmp/arena-wt-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        t0 = time.monotonic()
        git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        try:
            subprocess.run(
                ["git", "-C", repo_root, "worktree", "add", "--detach", wt_dir, "HEAD"],
                check=True,
                capture_output=True,
                text=True,
                env=git_env,
            )
            chk = subprocess.run(["git", "-C", wt_dir, "apply", "--check", "-"], input=diff_text, capture_output=True, text=True, env=git_env)
            if chk.returncode != 0:
                return {**candidate, "passed": False, "diff_lines": len(diff_text.splitlines()), "eval_ms": round((time.monotonic() - t0) * 1000, 1), "reason": f"apply_check_failed: {chk.stderr[:300]}"}
            subprocess.run(["git", "-C", wt_dir, "apply", "-"], input=diff_text, check=True, capture_output=True, text=True, env=git_env)

            py_bin = os.path.join(repo_root, ".venv", "bin", "python")
            if not os.path.isfile(py_bin):
                py_bin = sys.executable
            py_env = {k: v for k, v in git_env.items() if k != "PYTEST_CURRENT_TEST"}
            py_env["PYTHONPATH"] = os.pathsep.join(
                [wt_dir, os.path.join(wt_dir, "pipecatapp"), os.path.join(wt_dir, "pipecatapp", "tools")]
            )
            comp = subprocess.run([py_bin, "-m", "compileall", "-q", "pipecatapp"], cwd=wt_dir, env=py_env, capture_output=True, text=True)
            if comp.returncode != 0:
                return {**candidate, "passed": False, "diff_lines": len(diff_text.splitlines()), "eval_ms": round((time.monotonic() - t0) * 1000, 1), "reason": "compileall_failed"}

            pt = subprocess.run([py_bin, "-m", "pytest", "-q", pytest_target], cwd=wt_dir, env=py_env, capture_output=True, text=True, timeout=90)
            return {
                **candidate,
                "passed": pt.returncode == 0,
                "diff_lines": len(diff_text.splitlines()),
                "eval_ms": round((time.monotonic() - t0) * 1000, 1),
                "pytest_excerpt": (pt.stdout + "\n" + pt.stderr)[-800:],
                "reason": "passed" if pt.returncode == 0 else "pytest_failed",
            }
        finally:
            subprocess.run(["git", "-C", repo_root, "worktree", "remove", "--force", wt_dir], capture_output=True, text=True, env=git_env)

    def run_arena(
        self,
        task_prompt: str,
        target_files: Optional[List[str]] = None,
        pytest_target: str = "tests/unit/test_world_model.py",
        repo_root: Optional[str] = None,
        models: Optional[List[Dict[str, str]]] = None,
        history_path: str = DEFAULT_ARENA_HISTORY_PATH,
    ) -> Dict[str, Any]:
        """Runs parallel model patch generation + worktree evaluation and picks the best passing diff."""
        root = os.path.abspath(repo_root or os.path.join(os.path.dirname(__file__), ".."))
        _cloud_allowed = can_spend_cloud_tokens(self.profile)
        arena_models = models or self.discover_arena_models()

        ctx_parts: List[str] = []
        for rel in (target_files or [])[:4]:
            fpath = os.path.join(root, rel)
            if os.path.isfile(fpath):
                with open(fpath, "r", encoding="utf-8", errors="ignore") as fh:
                    ctx_parts.append(f"=== {rel} ===\n{fh.read(4000)}")
        files_ctx = "\n\n".join(ctx_parts)

        def _race(mspec: Dict[str, str]) -> Dict[str, Any]:
            cand = self.generate_candidate_patch(mspec, task_prompt, files_ctx)
            return self.evaluate_candidate_in_worktree(cand, root, pytest_target)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(arena_models))) as pool:
            evaluated = list(pool.map(_race, arena_models))

        passing = [c for c in evaluated if c.get("passed")]
        passing.sort(key=lambda c: (int(c.get("diff_lines") or 9999), float(c.get("eval_ms") or 99999.0)))
        winner = passing[0] if passing else None

        result = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "task_prompt": task_prompt,
            "pytest_target": pytest_target,
            "cloud_tokens_used": 0,
            "cloud_allowed": _cloud_allowed,
            "winner": winner,
            "candidates": evaluated,
        }
        exp_hist = os.path.expanduser(history_path)
        os.makedirs(os.path.dirname(exp_hist), exist_ok=True)
        with open(exp_hist, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({k: v for k, v in result.items() if k != "candidates"} | {"candidate_count": len(evaluated)}) + "\n")
        return result
