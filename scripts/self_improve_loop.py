#!/usr/bin/env python3
"""Human-in-the-loop Pi self-improvement orchestrator.

Pipeline:
1. Observe cluster health via `scripts/troubleshoot.py probe --json` (or `--task`).
2. Isolate into a deterministic ephemeral worktree via `scripts/agent_worktree.sh`.
3. Mutate inside the isolated worktree with `pi --print --no-session`.
4. Verify against the host's immutable `scripts/oracle_gate.py --repo-root <wt>`
   plus an anti-wireheading guard blocking edits to `scripts/oracle_gate.py`
   and `.githooks/pre-commit`.
5. Emit a Safe-Outputs intent manifest (`safe_outputs_schema.json`) + patch file,
   and optionally push the `agent/*` branch and open a Forgejo PR (never `main`).
"""

import argparse
import base64
from datetime import datetime, timedelta, timezone
import json
import os
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

import requests

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from pipecatapp.service_redeploy import (  # noqa: E402
    PROTECTED_HULL_SERVICES,
    evaluate_coherence_gate,
    execute_reversible_redeploy,
    find_service_templates,
    normalize_service_job_id,
    parse_nomad_hcl,
    render_nomad_template,
    save_redeploy_plan,
)

DEFAULT_STATE_DIR = os.path.join(REPO_ROOT, ".agent-factory")
DEFAULT_HISTORY_FILE = os.path.join(REPO_ROOT, ".self_improve_history.jsonl")
DEFAULT_REPO_SLUG = "LokiMetaSmith/llama-cluster-upbringing-script"
PROTECTED_ORACLE_PATHS = {"scripts/oracle_gate.py", ".githooks/pre-commit"}


def _find_python(repo_root: str = REPO_ROOT) -> str:
    candidate = os.path.join(repo_root, ".venv", "bin", "python")
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return sys.executable


def _find_pi(repo_root: str = REPO_ROOT) -> Optional[str]:
    local_bin = os.path.join(repo_root, "node_modules", ".bin", "pi")
    if os.path.isfile(local_bin) and os.access(local_bin, os.X_OK):
        return local_bin
    return shutil.which("pi")


def count_recent_runs(history_path: str, hours: int = 24) -> int:
    """Count non-noop, non-dry-run loop runs recorded within the last `hours` hours."""
    if not os.path.isfile(history_path):
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    count = 0
    try:
        with open(history_path, "r", encoding="utf-8") as handle:
            for raw in handle:
                line = raw.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                status = entry.get("status", "")
                if status in ("healthy_noop", "dry_run", "rate_limited", "wip_limit_reached", "deferred_no_capable_model"):
                    continue
                ts_raw = entry.get("timestamp")
                if not isinstance(ts_raw, str):
                    continue
                try:
                    ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                if ts >= cutoff:
                    count += 1
    except OSError:
        return 0
    return count


def append_trajectory(history_path: str, record: Dict[str, Any]) -> None:
    """Append a structured trajectory record to the JSONL history file."""
    parent = os.path.dirname(os.path.abspath(history_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(history_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def observe_cluster(repo_root: str = REPO_ROOT) -> Dict[str, Any]:
    """Run `scripts/troubleshoot.py probe --json` and return parsed probe output."""
    python_exe = _find_python(repo_root)
    probe_script = os.path.join(repo_root, "scripts", "troubleshoot.py")
    res = subprocess.run(
        [python_exe, probe_script, "probe", "--json"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return {"error": (res.stderr or res.stdout).strip() or f"probe exited {res.returncode}"}
    try:
        data = json.loads(res.stdout)
        if isinstance(data, dict):
            return data
        return {"error": "probe did not return a JSON object"}
    except json.JSONDecodeError as exc:
        return {"error": f"invalid probe JSON: {exc}"}


def fetch_topology_failures(api_url: str, timeout: int = 5) -> List[Dict[str, Any]]:
    """Fetch structured cluster service failure diagnostics from /api/cluster/topology."""
    clean_url = (api_url or "").strip().rstrip("/")
    if not clean_url:
        return []
    headers: Dict[str, str] = {}
    api_key = os.environ.get("PIPECAT_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        resp = requests.get(f"{clean_url}/api/cluster/topology", headers=headers, timeout=timeout)
        if resp.status_code != 200:
            return []
        data = resp.json()
        failures = data.get("failures") if isinstance(data, dict) else None
        return [f for f in failures if isinstance(f, dict)] if isinstance(failures, list) else []
    except (requests.RequestException, ValueError):
        return []


def fetch_nomad_task_logs(
    job_id: str,
    task_name: Optional[str] = None,
    max_chars: int = 1800,
    timeout: int = 5,
) -> str:
    """Fetch recent Nomad allocation stderr/stdout logs using inherited CLI TLS env."""
    clean_job = (job_id or "").strip()
    if not clean_job or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._/-" for ch in clean_job):
        return ""
    nomad_bin = shutil.which("nomad") or "/usr/local/bin/nomad"
    if not os.path.exists(nomad_bin):
        return ""
    try:
        status_res = subprocess.run(
            [nomad_bin, "job", "status", clean_job],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if status_res.returncode != 0:
            return ""
        candidates: List[tuple[int, str]] = []
        seen_allocs = set()
        for raw in status_res.stdout.splitlines():
            parts = raw.strip().split()
            if parts and len(parts[0]) == 8 and all(c in "0123456789abcdefABCDEF" for c in parts[0]):
                aid = parts[0]
                if aid in seen_allocs:
                    continue
                seen_allocs.add(aid)
                row_lower = raw.lower()
                prio = 0 if ("failed" in row_lower or "pending" in row_lower) else 1
                candidates.append((prio, aid))
        if not candidates:
            return ""
        candidates.sort(key=lambda item: item[0])

        base_cmd = [nomad_bin, "alloc", "logs"]
        clean_task = (task_name or "").strip()
        valid_task = bool(
            clean_task
            and all(c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for c in clean_task)
        )
        for _, alloc_id in candidates[:6]:
            for flag in (["-stderr"], []):
                cmd = list(base_cmd) + flag + [alloc_id]
                if valid_task:
                    cmd.append(clean_task)
                log_res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
                output = (log_res.stdout or log_res.stderr or "").strip()
                if not output or "unknown task name" in output.lower():
                    continue
                return output[-max_chars:]
    except (subprocess.SubprocessError, OSError):
        return ""
    return ""


def load_runtime_config(worktree_base_dir: str) -> Dict[str, Any]:
    """Load prestart-generated runtime_config.json if present and valid."""
    cfg_path = os.path.join(worktree_base_dir, "runtime_config.json")
    if not os.path.exists(cfg_path):
        return {}
    try:
        with open(cfg_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def load_capability_backlog(repo_root: str = REPO_ROOT) -> List[Dict[str, Any]]:
    """Loads pending capability-expansion items from `.agent-factory/capability_backlog.jsonl`."""
    backlog_path = os.path.join(repo_root, ".agent-factory", "capability_backlog.jsonl")
    if not os.path.isfile(backlog_path):
        return []
    items: List[Dict[str, Any]] = []
    try:
        with open(backlog_path, "r", encoding="utf-8") as handle:
            for raw in handle:
                line = raw.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    if isinstance(entry, dict) and entry.get("status", "pending") == "pending":
                        items.append(entry)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return items


def update_capability_backlog_status(repo_root: str, cap_id: str, new_status: str) -> bool:
    """Updates status of a capability_backlog.jsonl entry atomically."""
    backlog_path = os.path.join(repo_root, ".agent-factory", "capability_backlog.jsonl")
    if not os.path.isfile(backlog_path):
        return False
    updated = False
    lines_out: List[str] = []
    with open(backlog_path, "r", encoding="utf-8") as handle:
        for raw in handle:
            s = raw.strip()
            if not s:
                continue
            try:
                entry = json.loads(s)
                if isinstance(entry, dict) and str(entry.get("id") or entry.get("title") or "") == cap_id:
                    entry["status"] = new_status
                    updated = True
                lines_out.append(json.dumps(entry))
            except json.JSONDecodeError:
                lines_out.append(s)
    if updated:
        tmp = f"{backlog_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines_out) + ("\n" if lines_out else ""))
        os.replace(tmp, backlog_path)
    return updated


def select_candidate(
    probe_data: Dict[str, Any],
    explicit_task: Optional[str] = None,
    include_dead: bool = False,
    cooldown_targets: Optional[set[str]] = None,
    topology_failures: Optional[List[Dict[str, Any]]] = None,
    repo_root: str = REPO_ROOT,
    open_pr_targets: Optional[set[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Select the highest-priority actionable candidate, skipping hull and noisy dead targets."""
    if explicit_task and explicit_task.strip():
        text = explicit_task.strip()
        tpls = find_service_templates(text.split()[0], repo_root) if repo_root else []
        return {
            "kind": "explicit_task",
            "target": "manual",
            "title": text[:120],
            "details": text,
            "template_files": tpls,
        }

    cooldown = {t.strip().lower() for t in (cooldown_targets or set()) if str(t).strip()}
    open_targets = {t.strip().lower() for t in (open_pr_targets or set()) if str(t).strip()}
    blocked_targets = cooldown | open_targets

    if topology_failures:
        grouped: Dict[str, Dict[str, Any]] = {}
        for item in topology_failures:
            if not isinstance(item, dict):
                continue
            raw_id = str(item.get("id") or "").strip()
            if not raw_id:
                continue
            norm_id = normalize_service_job_id(raw_id)
            if (
                raw_id.lower() in PROTECTED_HULL_SERVICES
                or norm_id.lower() in PROTECTED_HULL_SERVICES
                or raw_id.lower() in blocked_targets
                or norm_id.lower() in blocked_targets
            ):
                continue

            restarts_val = item.get("restarts")
            restarts = int(restarts_val) if isinstance(restarts_val, (int, float)) else 0
            how_str = str(item.get("how") or f"status={item.get('status') or 'failed'}")
            source_str = str(item.get("source") or "unknown").lower()
            exit_code = item.get("exit_code")
            has_crash = restarts > 0 or exit_code is not None
            is_zero_alloc_dead = (
                "nomad job is dead" in how_str.lower()
                and restarts == 0
                and exit_code is None
            )

            template_files = find_service_templates(norm_id, repo_root) if repo_root else []
            if not template_files and raw_id.lower() != norm_id.lower() and repo_root:
                template_files = find_service_templates(raw_id, repo_root)

            if not include_dead:
                if is_zero_alloc_dead and not has_crash:
                    continue
                if source_str == "consul" and not template_files:
                    continue

            grp = grouped.get(norm_id)
            if grp is None:
                grouped[norm_id] = {
                    "target": norm_id,
                    "raw_ids": [raw_id],
                    "consul_services": [raw_id] if source_str == "consul" else [],
                    "status": str(item.get("status") or "failed"),
                    "hows": [f"{raw_id}: {how_str}"],
                    "source": source_str,
                    "task": item.get("task"),
                    "exit_code": exit_code,
                    "restarts": restarts,
                    "when": item.get("when"),
                    "template_files": template_files,
                    "has_crash": has_crash,
                }
            else:
                if raw_id not in grp["raw_ids"]:
                    grp["raw_ids"].append(raw_id)
                if source_str == "consul" and raw_id not in grp["consul_services"]:
                    grp["consul_services"].append(raw_id)
                grp["hows"].append(f"{raw_id}: {how_str}")
                if source_str == "nomad":
                    grp["source"] = "nomad"
                if item.get("task") and not grp["task"]:
                    grp["task"] = item.get("task")
                if exit_code is not None and grp["exit_code"] is None:
                    grp["exit_code"] = exit_code
                grp["restarts"] = max(grp["restarts"], restarts)
                grp["has_crash"] = grp["has_crash"] or has_crash
                if not grp["template_files"] and template_files:
                    grp["template_files"] = template_files

        eligible = list(grouped.values())
        if eligible:
            eligible.sort(
                key=lambda g: (
                    1 if g["template_files"] else 0,
                    1 if g["source"] == "nomad" else 0,
                    1 if g["has_crash"] else 0,
                    int(g["restarts"]),
                    str(g.get("when") or ""),
                ),
                reverse=True,
            )
            top = eligible[0]
            target_id = str(top["target"])
            status_str = str(top["status"])
            combined_how = "; ".join(top["hows"][:4])
            related_conn_refused = [
                tpl
                for other in eligible[1:]
                if "connection refused" in " ".join(other["hows"]).lower()
                for tpl in other["template_files"]
                if tpl not in top["template_files"]
            ]
            return {
                "kind": "service_failure",
                "target": target_id,
                "title": f"Fix failing cluster service '{target_id}' (status={status_str})",
                "details": combined_how,
                "template_files": list(top["template_files"]),
                "consul_services": list(top["consul_services"]) or list(top["raw_ids"]),
                "related_templates": sorted(set(related_conn_refused))[:6],
                "diagnostics": {
                    "when": top.get("when"),
                    "how": combined_how,
                    "source": top.get("source"),
                    "task": top.get("task"),
                    "exit_code": top.get("exit_code"),
                    "restarts": int(top.get("restarts") or 0),
                },
            }

    if "error" in probe_data:
        if "troubleshoot_probe" not in blocked_targets:
            return {
                "kind": "probe_error",
                "target": "troubleshoot_probe",
                "title": "Cluster health probe failed",
                "details": str(probe_data["error"]),
            }
        return None

    nomad_jobs = probe_data.get("nomad_jobs", [])
    for status_filter in ({"pending", "failed"}, {"dead"} if include_dead else set()):
        if not status_filter:
            continue
        for job in nomad_jobs:
            if not isinstance(job, dict):
                continue
            status = str(job.get("status", "")).lower()
            if job.get("healthy") is False and status in status_filter:
                job_id = str(job.get("id", "unknown"))
                if job_id.lower() in PROTECTED_HULL_SERVICES or job_id.lower() in blocked_targets:
                    continue
                return {
                    "kind": "nomad_job",
                    "target": job_id,
                    "title": f"Investigate unhealthy Nomad job '{job_id}' (status={status})",
                    "details": json.dumps(job),
                    "template_files": find_service_templates(job_id, repo_root) if repo_root else [],
                }

    for svc in probe_data.get("systemd_services", []):
        if isinstance(svc, dict) and svc.get("status") != "healthy":
            name = str(svc.get("name") or svc.get("service") or "unknown")
            if name.lower() in PROTECTED_HULL_SERVICES or name.lower() in blocked_targets:
                continue
            return {
                "kind": "systemd_service",
                "target": name,
                "title": f"Investigate unhealthy systemd service '{name}'",
                "details": json.dumps(svc),
            }

    for chk in probe_data.get("consul_checks", []):
        if isinstance(chk, dict) and chk.get("healthy") is False:
            name = str(chk.get("service") or chk.get("name") or chk.get("check_id") or "unknown")
            norm_name = normalize_service_job_id(name)
            if (
                name.lower() in PROTECTED_HULL_SERVICES
                or norm_name.lower() in PROTECTED_HULL_SERVICES
                or name.lower() in blocked_targets
                or norm_name.lower() in blocked_targets
            ):
                continue
            tpls = find_service_templates(norm_name, repo_root) if repo_root else []
            if not include_dead and not tpls:
                continue
            return {
                "kind": "consul_check",
                "target": norm_name,
                "title": f"Investigate failing Consul check '{name}'",
                "details": json.dumps(chk),
                "template_files": tpls,
            }

    if repo_root:
        for item in load_capability_backlog(repo_root):
            cap_id = str(item.get("id") or item.get("title") or "capability").strip()
            if cap_id.lower() in blocked_targets:
                continue
            return {
                "kind": "capability_expansion",
                "target": cap_id,
                "title": f"Expand capability: {item.get('title', cap_id)[:100]}",
                "details": str(item.get("description") or ""),
                "template_files": [],
                "backlog_item": item,
            }

    return None


def create_worktree(
    repo_slug: str,
    repo_url: str,
    issue_number: int,
    stage: str,
    worktree_base_dir: str,
    repo_root: str = REPO_ROOT,
) -> Dict[str, Any]:
    """Create an isolated ephemeral worktree via `scripts/agent_worktree.sh`."""
    script_path = os.path.join(repo_root, "scripts", "agent_worktree.sh")
    env = os.environ.copy()
    env["WORKTREE_BASE_DIR"] = worktree_base_dir
    env.setdefault("AGENT_BASE_BRANCH", "main")

    res = subprocess.run(
        [
            script_path,
            "create",
            "--repo",
            repo_slug,
            "--repo-url",
            repo_url,
            "--issue",
            str(issue_number),
            "--stage",
            stage,
        ],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"agent_worktree.sh create failed: {(res.stderr or res.stdout).strip()}")

    wt_path = res.stdout.strip().splitlines()[-1]
    session_file = os.path.join(wt_path, ".agent_session.json")
    with open(session_file, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise RuntimeError(f"Invalid session metadata in {session_file}")
    return data


def cleanup_worktree(
    repo_slug: str,
    issue_number: int,
    stage: str,
    worktree_base_dir: str,
    repo_root: str = REPO_ROOT,
) -> None:
    """Clean up the isolated worktree via `scripts/agent_worktree.sh` (best effort)."""
    script_path = os.path.join(repo_root, "scripts", "agent_worktree.sh")
    env = os.environ.copy()
    env["WORKTREE_BASE_DIR"] = worktree_base_dir
    subprocess.run(
        [
            script_path,
            "cleanup",
            "--repo",
            repo_slug,
            "--issue",
            str(issue_number),
            "--stage",
            stage,
        ],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def load_recent_reflection_lessons(
    intents_dir: str,
    memory_service_url: str = "",
    max_lessons: int = 3,
    timeout: int = 5,
) -> List[str]:
    """Load recent meta-reflection lessons from local manifests and memory_service."""
    lessons: List[str] = []
    seen = set()

    candidates: List[tuple[float, str]] = []
    for search_dir in (intents_dir, os.path.join(intents_dir, "processed")):
        if not os.path.isdir(search_dir):
            continue
        try:
            for name in os.listdir(search_dir):
                if name.startswith("meta-reflect-") and name.endswith(".json"):
                    fpath = os.path.join(search_dir, name)
                    if os.path.isfile(fpath):
                        candidates.append((os.path.getmtime(fpath), fpath))
        except OSError:
            continue

    candidates.sort(key=lambda item: item[0], reverse=True)
    for _, fpath in candidates:
        if len(lessons) >= max_lessons:
            break
        try:
            with open(fpath, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        for intent in data.get("intents", []):
            if isinstance(intent, dict) and intent.get("action") == "promote_memory":
                content = str(intent.get("content", "")).strip()[:600]
                if content and content not in seen:
                    seen.add(content)
                    lessons.append(content)
                    if len(lessons) >= max_lessons:
                        break

    if len(lessons) < max_lessons and memory_service_url:
        try:
            url = f"{memory_service_url.rstrip('/')}/events"
            resp = requests.get(
                url,
                params={"kind": "self_improve_memory", "limit": str(max_lessons)},
                timeout=timeout,
            )
            if resp.status_code == 200:
                events = resp.json()
                if isinstance(events, list):
                    for ev in events:
                        if not isinstance(ev, dict):
                            continue
                        content = str(ev.get("content", "")).strip()[:600]
                        if content and content not in seen:
                            seen.add(content)
                            lessons.append(content)
                            if len(lessons) >= max_lessons:
                                break
        except (requests.RequestException, ValueError):
            pass

    return lessons[:max_lessons]


def build_pi_prompt(
    candidate: Dict[str, Any],
    branch: str,
    lessons: Optional[List[str]] = None,
) -> str:
    """Construct a scoped, invariant-aware prompt for Pi inside the isolated worktree."""
    prompt = (
        f"You are working on isolated branch '{branch}' to resolve an observed issue.\n"
        f"Candidate: {candidate.get('title', 'unknown')}\n"
        f"Kind: {candidate.get('kind', 'unknown')} | Target: {candidate.get('target', 'unknown')}\n"
        f"Details: {candidate.get('details', '')}\n\n"
        "Constraints:\n"
        "1. Strictly follow AGENTS.md invariants: NEVER disable TLS/SSL validation "
        "and NEVER add 'become: true' to work around Nomad TLS cert permissions.\n"
        "2. NEVER modify scripts/oracle_gate.py, .githooks/pre-commit, group_vars/all.yaml, "
        "or Level 0/1 substrate (consul/nomad/tailscale/ipfs/traefik/pipecatapp/self-improve-loop).\n"
        "3. Use your read/edit tools to inspect and repair the target template/code cleanly "
        "(prefer minimal contract-preserving fixes <= 2 files and <= 30 lines).\n"
        "4. Under Nomad containerd-driver, services in bridge mode cannot be reached on node IP unless "
        "`host_network = true` (or `network { mode = \"host\" }`) or Nomad/Consul checks match bound ports.\n"
        "5. Do NOT run git push or switch branches; leave your verified edits on this branch."
    )
    template_files = candidate.get("template_files")
    if isinstance(template_files, list) and template_files:
        prompt += "\n\nTarget Template Files (inspect and edit as needed):\n" + "\n".join(
            f"- {tf}" for tf in template_files[:5]
        )
    related = candidate.get("related_templates")
    if isinstance(related, list) and related:
        prompt += "\n\nSibling Failing Templates (for shared root-cause context):\n" + "\n".join(
            f"- {tf}" for tf in related[:5]
        )
    if lessons:
        bullet_lines = "\n".join(f"- {lesson}" for lesson in lessons)
        prompt += f"\n\nRecent Meta-Reflection Lessons:\n{bullet_lines}"
    diag = candidate.get("diagnostics")
    if isinstance(diag, dict) and diag:
        diag_lines = [
            f"- Source: {diag.get('source') or 'unknown'} | When: {diag.get('when') or 'live check'}",
            f"- Task: {diag.get('task') or 'n/a'} | Exit Code: {diag.get('exit_code')} | Restarts: {diag.get('restarts', 0)}",
            f"- Failure Cause (How): {diag.get('how') or candidate.get('details', '')}",
        ]
        prompt += "\n\nFailure Diagnostics:\n" + "\n".join(diag_lines)
        logs_excerpt = str(diag.get("logs_excerpt") or "").strip()
        if logs_excerpt:
            prompt += f"\n\nRecent Task Logs:\n```\n{logs_excerpt}\n```"
    return prompt


def run_pi_in_worktree(
    worktree_path: str,
    prompt: str,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout: int = 600,
    repo_root: str = REPO_ROOT,
    output_sink: Optional[List[str]] = None,
) -> int:
    """Execute Pi coding agent headlessly inside `worktree_path` without AGENTS/network hang."""
    pi_bin = _find_pi(repo_root)
    if not pi_bin:
        raise FileNotFoundError("Pi CLI ('pi') not found in PATH or node_modules/.bin.")

    cmd = [
        pi_bin,
        "--print",
        "--no-session",
        "--no-extensions",
        "--no-mcp",
        "--no-context-files",
        "--offline",
    ]
    if model:
        cmd.extend(["--model", model])
    if api_key:
        cmd.extend(["--api-key", api_key])
    cmd.extend(["--", prompt])

    env = os.environ.copy()
    # Privilege separation: keep write tokens/Nomad CLI certs in the orchestrator & safe-outputs sidecar,
    # never inside the untrusted LLM subprocess environment.
    secret_prefixes = (
        "FORGEJO_TOKEN",
        "FORGEJO_API_TOKEN",
        "NOMAD_CLIENT_",
        "NOMAD_TOKEN",
        "GITHUB_TOKEN",
        "GH_TOKEN",
    )
    for var_name in list(env.keys()):
        if any(var_name.startswith(prefix) for prefix in secret_prefixes):
            env.pop(var_name, None)

    if os.getuid() != 0 and (not env.get("HOME") or env.get("HOME") == "/root"):
        try:
            import pwd

            env["HOME"] = pwd.getpwuid(os.getuid()).pw_dir
        except (KeyError, ImportError):
            pass

    try:
        res = subprocess.run(
            cmd,
            cwd=worktree_path,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        msg = f"Pi execution timed out after {timeout}s"
        print(msg, file=sys.stderr)
        if output_sink is not None:
            output_sink.append(msg)
        return 124

    combined = "\n".join(part.strip() for part in (res.stdout, res.stderr) if part and part.strip())
    if res.stdout:
        print(res.stdout, file=sys.stderr)
    if res.stderr:
        print(res.stderr, file=sys.stderr)
    if output_sink is not None and combined:
        output_sink.append(combined[-1500:])
    return res.returncode


def get_worktree_changed_files(worktree_path: str) -> List[str]:
    """Return modified, committed-vs-main, and untracked files in `worktree_path`."""
    seen = set()
    files: List[str] = []
    cmds = [
        ["git", "diff", "--name-only", "main"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    ]
    for cmd in cmds:
        res = subprocess.run(cmd, cwd=worktree_path, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            continue
        for raw in res.stdout.splitlines():
            rel = raw.strip()
            if not rel or rel == ".agent_session.json" or rel in seen:
                continue
            seen.add(rel)
            files.append(rel)
    return sorted(files)


def verify_worktree(
    worktree_path: str,
    changed_files: List[str],
    skip_tests: bool = False,
    allow_oracle_edit: bool = False,
    repo_root: str = REPO_ROOT,
) -> Dict[str, Any]:
    """Verify `worktree_path` using the host's immutable `scripts/oracle_gate.py`."""
    if not allow_oracle_edit:
        tampered = sorted(f for f in changed_files if f in PROTECTED_ORACLE_PATHS)
        if tampered:
            return {
                "passed": False,
                "reason": "protected_oracle_modified",
                "tampered_files": tampered,
            }

    python_exe = _find_python(repo_root)
    oracle_script = os.path.join(repo_root, "scripts", "oracle_gate.py")
    cmd = [python_exe, oracle_script, "--repo-root", worktree_path, "--base", "main", "--json"]
    if skip_tests:
        cmd.append("--skip-tests")

    res = subprocess.run(cmd, cwd=repo_root, capture_output=True, text=True, check=False)
    try:
        report = json.loads(res.stdout)
        if isinstance(report, dict):
            return report
    except json.JSONDecodeError:
        pass
    return {
        "passed": False,
        "returncode": res.returncode,
        "stderr": (res.stderr or res.stdout).strip(),
    }


def _commit_worktree_changes(worktree_path: str, message: str) -> bool:
    subprocess.run(["git", "add", "-A"], cwd=worktree_path, check=False, capture_output=True)
    subprocess.run(["git", "reset", "-q", "--", ".agent_session.json"], cwd=worktree_path, check=False, capture_output=True)
    diff_cached = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=worktree_path, check=False)
    if diff_cached.returncode == 0:
        return False
    commit_res = subprocess.run(
        ["git", "commit", "-m", message],
        cwd=worktree_path,
        capture_output=True,
        text=True,
        check=False,
    )
    return commit_res.returncode == 0


def build_safe_outputs_manifest(
    session: Dict[str, Any],
    candidate: Dict[str, Any],
    oracle_report: Dict[str, Any],
    files_changed: List[str],
    include_pr_intent: bool = True,
    pr_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a Safe-Outputs intent manifest conforming to safe_outputs_schema.json."""
    title = str(candidate.get("title", "Automated self-improvement fix"))[:256]
    summary = (
        f"Automated Pi self-improvement candidate: {title}\n\n"
        f"- Session ID: `{session['session_id']}`\n"
        f"- Changed files ({len(files_changed)}): {', '.join(files_changed[:20])}\n"
        f"- Oracle passed: `{oracle_report.get('passed', False)}`"
    )[:65536]
    pr_suffix = f" PR: {pr_url}" if pr_url else ""
    memory_note = (
        f"Pi loop verified fix for {candidate.get('kind', 'issue')} "
        f"({candidate.get('target', 'unknown')}) on branch {session['branch']}.{pr_suffix}"
    )[:16384]

    intents: List[Dict[str, Any]] = []
    if include_pr_intent:
        intents.append(
            {
                "action": "open_pull_request",
                "title": title,
                "body": summary,
                "source_branch": str(session["branch"]),
                "target_branch": "main",
            }
        )
    intents.append(
        {
            "action": "promote_memory",
            "target": "memory_service",
            "content": memory_note,
        }
    )

    return {
        "schema_version": "1.0",
        "session_id": str(session["session_id"]),
        "repo_slug": str(session["repo"]),
        "issue_number": int(session["issue_number"]),
        "stage": str(session["stage"]),
        "limits": {
            "max_issues": 3,
            "max_prs": 1,
        },
        "intents": intents,
    }


def _export_artifacts(
    worktree_base_dir: str,
    worktree_path: str,
    manifest: Dict[str, Any],
) -> Dict[str, str]:
    session_id = manifest["session_id"]
    intents_dir = os.path.join(worktree_base_dir, "intents")
    patches_dir = os.path.join(worktree_base_dir, "patches")
    os.makedirs(intents_dir, exist_ok=True)
    os.makedirs(patches_dir, exist_ok=True)

    intent_path = os.path.join(intents_dir, f"{session_id}.json")
    with open(intent_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2)

    patch_res = subprocess.run(
        ["git", "diff", "main...HEAD"],
        cwd=worktree_path,
        capture_output=True,
        text=True,
        check=False,
    )
    patch_path = os.path.join(patches_dir, f"{session_id}.patch")
    with open(patch_path, "w", encoding="utf-8") as handle:
        handle.write(patch_res.stdout or "")

    return {"intent_path": intent_path, "patch_path": patch_path}


def _resolve_forgejo_token() -> str:
    """Resolve Forgejo API token from env vars or FORGEJO_TOKEN_FILE."""
    for var_name in ("FORGEJO_TOKEN", "FORGEJO_API_TOKEN"):
        val = os.environ.get(var_name, "").strip()
        if val:
            return val
    token_file = os.environ.get("FORGEJO_TOKEN_FILE", "").strip()
    if token_file and os.path.isfile(token_file):
        try:
            with open(token_file, "r", encoding="utf-8") as handle:
                for line in handle:
                    cleaned = line.strip()
                    if cleaned:
                        return cleaned
        except OSError:
            return ""
    return ""


def push_branch_to_forgejo(
    worktree_path: str,
    forgejo_url: str,
    token: str,
    repo_slug: str,
    branch: str,
    timeout: int = 60,
) -> bool:
    """Push an ``agent/*`` worktree branch to Forgejo over HTTP without exposing tokens in URLs or logs."""
    clean_url = forgejo_url.strip().rstrip("/")
    clean_slug = repo_slug.strip().strip("/")
    clean_token = token.strip()
    if (
        not branch.startswith("agent/")
        or not (clean_url.startswith("http://") or clean_url.startswith("https://"))
        or not clean_token
        or not clean_slug
    ):
        return False

    target_url = f"{clean_url}/{clean_slug}.git"
    basic_b64 = base64.b64encode(f"x-access-token:{clean_token}".encode("utf-8")).decode("ascii")
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": "http.extraHeader",
        "GIT_CONFIG_VALUE_1": f"Authorization: Basic {basic_b64}",
    }
    try:
        res = subprocess.run(
            ["git", "push", target_url, f"HEAD:refs/heads/{branch}"],
            cwd=worktree_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return res.returncode == 0
    except (subprocess.SubprocessError, OSError):
        return False


def fetch_open_agent_prs(
    forgejo_url: str,
    token: str,
    repo_slug: str,
    timeout: int = 10,
) -> List[Dict[str, Any]]:
    """List currently open Forgejo pull requests whose head branch starts with `agent/`."""
    clean_url = (forgejo_url or "").strip().rstrip("/")
    clean_slug = (repo_slug or "").strip().strip("/")
    clean_token = (token or "").strip()
    if not clean_url or not clean_slug or not clean_token:
        return []
    url = f"{clean_url}/api/v1/repos/{clean_slug}/pulls"
    try:
        resp = requests.get(
            url,
            headers={"Authorization": f"token {clean_token}"},
            params={"state": "open", "limit": "50"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        if not isinstance(data, list):
            return []
        return [
            pr
            for pr in data
            if isinstance(pr, dict)
            and str(((pr.get("head") or {}).get("ref") or "")).startswith("agent/")
        ]
    except (requests.RequestException, ValueError):
        return []


def _extract_pr_targets(open_prs: List[Dict[str, Any]]) -> set[str]:
    targets: set[str] = set()
    for pr in open_prs:
        title = str(pr.get("title") or "")
        for part in title.split("'"):
            part_clean = part.strip().lower()
            if part_clean and " " not in part_clean:
                targets.add(normalize_service_job_id(part_clean))
        body = str(pr.get("body") or "")
        for line in body.splitlines():
            if line.lower().startswith("- target:"):
                val = line.split(":", 1)[1].strip().strip("`").lower()
                if val:
                    targets.add(normalize_service_job_id(val))
    return targets


def _build_and_save_redeploy_plan(
    worktree_base_dir: str,
    wt_path: str,
    session_id: str,
    candidate: Dict[str, Any],
    changed_files: List[str],
    patch_text: str,
    oracle_passed: bool,
    pr_url: Optional[str],
) -> Optional[Dict[str, Any]]:
    target = normalize_service_job_id(str(candidate.get("target") or ""))
    coherence = evaluate_coherence_gate(target, changed_files, patch_text, oracle_passed=oracle_passed)
    tpl_candidates = [
        p
        for p in changed_files
        if p.endswith(".nomad.j2") and (p.startswith("ansible/roles/") or p.startswith("ansible/jobs/"))
    ]
    if not tpl_candidates or not coherence.get("allowlisted"):
        return None
    template_path = tpl_candidates[0]
    parsed_job: Optional[Dict[str, Any]] = None
    parse_error: Optional[str] = None
    try:
        rendered_hcl = render_nomad_template(template_path, wt_path)
        ok_parse, parsed_or_err = parse_nomad_hcl(rendered_hcl)
        if ok_parse and isinstance(parsed_or_err, dict):
            parsed_job = parsed_or_err
        else:
            parse_error = str(parsed_or_err)
    except Exception as exc:
        parse_error = str(exc)

    plan: Dict[str, Any] = {
        "session_id": session_id,
        "service": str((parsed_job or {}).get("ID") or target),
        "template_path": template_path,
        "changed_files": changed_files,
        "coherence_check": coherence,
        "consul_services": list(candidate.get("consul_services") or [target]),
        "pr_url": pr_url,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "parsed_job": parsed_job,
        "parse_error": parse_error,
    }
    plan["plan_path"] = save_redeploy_plan(worktree_base_dir, plan)
    return plan


def open_forgejo_pr(
    forgejo_url: str,
    token: str,
    repo_slug: str,
    title: str,
    body: str,
    source_branch: str,
    target_branch: str = "main",
    timeout: int = 30,
) -> Optional[str]:
    """Open a pull request against Forgejo using strict TLS verification."""
    if not source_branch.startswith("agent/") or target_branch != "main":
        return None
    url = f"{forgejo_url.rstrip('/')}/api/v1/repos/{repo_slug}/pulls"
    headers = {
        "Authorization": f"token {token}",
        "Content-Type": "application/json",
    }
    payload = {
        "title": title,
        "body": body,
        "head": source_branch,
        "base": target_branch,
    }
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
        if resp.status_code in (200, 201):
            data = resp.json()
            if isinstance(data, dict):
                pr_url = data.get("html_url")
                return str(pr_url) if pr_url else None
    except (requests.RequestException, ValueError):
        return None
    return None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Human-in-the-loop Pi self-improvement orchestrator.")
    parser.add_argument("--task", default=None, help="Explicit improvement task (skips probe selection).")
    parser.add_argument("--issue", type=int, default=1, help="Issue number used for deterministic worktree naming.")
    parser.add_argument("--repo-slug", default=DEFAULT_REPO_SLUG, help="Repository owner/name slug.")
    parser.add_argument("--repo-url", default=REPO_ROOT, help="Git clone URL or local repo path.")
    parser.add_argument(
        "--worktree-base-dir",
        default=os.environ.get("WORKTREE_BASE_DIR", DEFAULT_STATE_DIR),
        help="Base directory for bare mirrors, worktrees, intents, and patches.",
    )
    parser.add_argument("--history-file", default=DEFAULT_HISTORY_FILE, help="Path to JSONL trajectory log.")
    parser.add_argument(
        "--max-daily-runs",
        type=int,
        default=int(os.environ.get("AGENT_FACTORY_MAX_DAILY_RUNS", "10")),
        help="Maximum non-noop runs allowed per 24h.",
    )
    parser.add_argument(
        "--max-open-prs",
        type=int,
        default=int(os.environ.get("SELF_IMPROVE_MAX_OPEN_PRS", "3")),
        help="Pause creating new automated PRs if at least this many open agent/* PRs exist.",
    )
    parser.add_argument(
        "--auto-redeploy",
        action="store_true",
        default=os.environ.get("SELF_IMPROVE_AUTO_REDEPLOY", "false").strip().lower()
        in ("1", "true", "yes"),
        help="Auto-submit reversible Level 2/3 Nomad service fixes when coherence & oracle pass.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Observe, isolate, and verify baseline without invoking Pi.")
    parser.add_argument("--skip-tests", action="store_true", help="Forward --skip-tests to oracle_gate.py.")
    parser.add_argument("--open-pr", action="store_true", help="Push agent/* branch and open Forgejo PR when verified.")
    parser.add_argument("--keep-worktree", action="store_true", help="Keep the isolated worktree after completion.")
    parser.add_argument("--allow-oracle-edit", action="store_true", help="Allow edits to protected oracle files.")
    parser.add_argument("--json", action="store_true", help="Print trajectory JSON record to stdout.")

    args = parser.parse_args(argv)
    start = time.monotonic()
    timestamp = datetime.now(timezone.utc).isoformat()
    runtime_cfg = load_runtime_config(args.worktree_base_dir)

    effective_cap = args.max_daily_runs
    raw_runtime_cap = runtime_cfg.get("effective_max_daily_runs")
    if isinstance(raw_runtime_cap, int) and not isinstance(raw_runtime_cap, bool) and raw_runtime_cap >= 1:
        effective_cap = min(args.max_daily_runs, raw_runtime_cap)

    if not args.dry_run and count_recent_runs(args.history_file) >= effective_cap:
        record: Dict[str, Any] = {
            "timestamp": timestamp,
            "status": "rate_limited",
            "duration_s": round(time.monotonic() - start, 3),
        }
        append_trajectory(args.history_file, record)
        if args.json:
            print(json.dumps(record, indent=2))
        return 0

    forgejo_url_pre = os.environ.get("FORGEJO_URL", "").strip()
    forgejo_token_pre = _resolve_forgejo_token()
    open_agent_prs = (
        fetch_open_agent_prs(forgejo_url_pre, forgejo_token_pre, args.repo_slug)
        if not args.dry_run and not args.task and forgejo_url_pre and forgejo_token_pre
        else []
    )
    raw_open_pr_cap = runtime_cfg.get("max_open_prs")
    effective_open_pr_cap = (
        int(raw_open_pr_cap)
        if isinstance(raw_open_pr_cap, int) and not isinstance(raw_open_pr_cap, bool) and raw_open_pr_cap >= 1
        else int(args.max_open_prs)
    )
    if not args.dry_run and not args.task and len(open_agent_prs) >= effective_open_pr_cap:
        record = {
            "timestamp": timestamp,
            "status": "wip_limit_reached",
            "open_agent_prs": len(open_agent_prs),
            "max_open_prs": effective_open_pr_cap,
            "duration_s": round(time.monotonic() - start, 3),
        }
        append_trajectory(args.history_file, record)
        if args.json:
            print(json.dumps(record, indent=2))
        return 0

    raw_cooldown = runtime_cfg.get("cooldown_targets", [])
    cooldown_targets = (
        {str(t).strip() for t in raw_cooldown if str(t).strip()}
        if isinstance(raw_cooldown, list)
        else set()
    )
    open_pr_targets = _extract_pr_targets(open_agent_prs)
    topology_failures: List[Dict[str, Any]] = (
        []
        if args.task
        else fetch_topology_failures(os.environ.get("PIPECAT_API_URL", "").strip())
    )
    probe_data: Dict[str, Any] = {} if (args.task or topology_failures) else observe_cluster(REPO_ROOT)
    candidate = select_candidate(
        probe_data,
        explicit_task=args.task,
        cooldown_targets=cooldown_targets,
        topology_failures=topology_failures,
        repo_root=REPO_ROOT,
        open_pr_targets=open_pr_targets,
    )
    if candidate is None:
        record = {
            "timestamp": timestamp,
            "status": "healthy_noop",
            "duration_s": round(time.monotonic() - start, 3),
        }
        append_trajectory(args.history_file, record)
        if args.json:
            print(json.dumps(record, indent=2))
        return 0

    session: Optional[Dict[str, Any]] = None
    exit_code = 0
    try:
        session = create_worktree(
            repo_slug=args.repo_slug,
            repo_url=args.repo_url,
            issue_number=args.issue,
            stage="implement",
            worktree_base_dir=args.worktree_base_dir,
            repo_root=REPO_ROOT,
        )
        wt_path = str(session["worktree_path"])

        if args.dry_run:
            oracle_report = verify_worktree(
                wt_path,
                [],
                skip_tests=args.skip_tests,
                allow_oracle_edit=args.allow_oracle_edit,
                repo_root=REPO_ROOT,
            )
            status = "dry_run" if oracle_report.get("passed") else "dry_run_oracle_failed"
            exit_code = 0 if oracle_report.get("passed") else 1
            record = {
                "timestamp": timestamp,
                "status": status,
                "session_id": session["session_id"],
                "branch": session["branch"],
                "candidate": candidate,
                "oracle_passed": bool(oracle_report.get("passed")),
                "duration_s": round(time.monotonic() - start, 3),
            }
        else:
            diag = candidate.get("diagnostics")
            if isinstance(diag, dict) and diag.get("source") == "nomad":
                excerpt = fetch_nomad_task_logs(
                    str(candidate.get("target") or ""),
                    task_name=diag.get("task"),
                )
                if excerpt:
                    diag["logs_excerpt"] = excerpt
            lessons = load_recent_reflection_lessons(
                os.path.join(args.worktree_base_dir, "intents"),
                memory_service_url=os.environ.get("MEMORY_SERVICE_URL", "").strip(),
            )
            prompt = build_pi_prompt(candidate, str(session["branch"]), lessons=lessons)
            env_model = os.environ.get("AGENT_MODEL", "").strip()
            env_override = bool(env_model and env_model.lower() != "auto")
            if env_override:
                model: Optional[str] = env_model
            else:
                model = str(runtime_cfg.get("selected_model") or "").strip() or None

            defer_non_tool_model = not env_override and (
                runtime_cfg.get("tool_capable") is False
                or runtime_cfg.get("selection_reason") == "fallback_small_strong_unresponsive"
            )
            if defer_non_tool_model:
                pi_rc = 0
                pi_excerpt = ""
                changed_files = []
            else:
                api_key = os.environ.get("AGENT_API_KEY", "").strip() or None
                pi_logs: List[str] = []
                pi_rc = run_pi_in_worktree(
                    wt_path,
                    prompt,
                    model=model,
                    api_key=api_key,
                    repo_root=REPO_ROOT,
                    output_sink=pi_logs,
                )
                pi_excerpt = pi_logs[-1] if pi_logs else ""
                changed_files = get_worktree_changed_files(wt_path)

            if defer_non_tool_model:
                exit_code = 0
                record = {
                    "timestamp": timestamp,
                    "status": "deferred_no_capable_model",
                    "session_id": session["session_id"],
                    "branch": session["branch"],
                    "candidate": candidate,
                    "selected_model": model,
                    "reason": (
                        "No tool-capable GPU model responded; skipping tiny CPU fallback "
                        "to avoid hallucinated edits"
                    ),
                    "oracle_passed": None,
                    "duration_s": round(time.monotonic() - start, 3),
                }
            elif not changed_files:
                exit_code = 0 if pi_rc == 0 else 1
                record = {
                    "timestamp": timestamp,
                    "status": "no_changes" if pi_rc == 0 else "pi_failed",
                    "session_id": session["session_id"],
                    "branch": session["branch"],
                    "candidate": candidate,
                    "pi_returncode": pi_rc,
                    "pi_output_excerpt": pi_excerpt,
                    "files_changed": [],
                    "oracle_passed": None,
                    "duration_s": round(time.monotonic() - start, 3),
                }
            else:
                oracle_report = verify_worktree(
                    wt_path,
                    changed_files,
                    skip_tests=args.skip_tests,
                    allow_oracle_edit=args.allow_oracle_edit,
                    repo_root=REPO_ROOT,
                )
                if not oracle_report.get("passed"):
                    exit_code = 1
                    record = {
                        "timestamp": timestamp,
                        "status": "oracle_failed",
                        "session_id": session["session_id"],
                        "branch": session["branch"],
                        "candidate": candidate,
                        "pi_returncode": pi_rc,
                        "pi_output_excerpt": pi_excerpt,
                        "files_changed": changed_files,
                        "oracle_passed": False,
                        "oracle_reason": oracle_report.get("reason", "gate_failed"),
                        "duration_s": round(time.monotonic() - start, 3),
                    }
                else:
                    _commit_worktree_changes(wt_path, f"fix(self-improve): {candidate['title'][:72]}")

                    pr_url: Optional[str] = None
                    forgejo_url = os.environ.get("FORGEJO_URL", "").strip()
                    forgejo_token = _resolve_forgejo_token()
                    if args.open_pr and forgejo_url and forgejo_token:
                        pushed = push_branch_to_forgejo(
                            wt_path,
                            forgejo_url,
                            forgejo_token,
                            args.repo_slug,
                            str(session["branch"]),
                        )
                        if pushed:
                            summary_body = (
                                f"Automated Pi self-improvement candidate: {str(candidate.get('title', 'Automated self-improvement fix'))[:256]}\n\n"
                                f"- Session ID: `{session['session_id']}`\n"
                                f"- Target: `{candidate.get('target', 'unknown')}`\n"
                                f"- Changed files ({len(changed_files)}): {', '.join(changed_files[:20])}\n"
                                f"- Oracle passed: `{oracle_report.get('passed', False)}`"
                            )[:65536]
                            pr_url = open_forgejo_pr(
                                forgejo_url,
                                forgejo_token,
                                args.repo_slug,
                                str(candidate.get("title", "Automated self-improvement fix"))[:256],
                                summary_body,
                                str(session["branch"]),
                                "main",
                            )

                    manifest = build_safe_outputs_manifest(
                        session,
                        candidate,
                        oracle_report,
                        changed_files,
                        include_pr_intent=(pr_url is None),
                        pr_url=pr_url,
                    )
                    artifacts = _export_artifacts(args.worktree_base_dir, wt_path, manifest)

                    patch_text = ""
                    if artifacts.get("patch_path") and os.path.isfile(artifacts["patch_path"]):
                        with open(artifacts["patch_path"], "r", encoding="utf-8", errors="replace") as pf:
                            patch_text = pf.read()

                    redeploy_plan = _build_and_save_redeploy_plan(
                        worktree_base_dir=args.worktree_base_dir,
                        wt_path=wt_path,
                        session_id=str(session["session_id"]),
                        candidate=candidate,
                        changed_files=changed_files,
                        patch_text=patch_text,
                        oracle_passed=True,
                        pr_url=pr_url,
                    )
                    auto_redeploy_enabled = (
                        bool(runtime_cfg.get("auto_redeploy", False)) or args.auto_redeploy
                    )
                    redeploy_outcome: Optional[Dict[str, Any]] = None
                    if (
                        auto_redeploy_enabled
                        and redeploy_plan is not None
                        and redeploy_plan.get("coherence_check", {}).get("qualified")
                        and isinstance(redeploy_plan.get("parsed_job"), dict)
                    ):
                        redeploy_outcome = execute_reversible_redeploy(
                            redeploy_plan,
                            snapshot_dir=os.path.join(args.worktree_base_dir, "intents"),
                        )

                    record = {
                        "timestamp": timestamp,
                        "status": (
                            redeploy_outcome["status"]
                            if redeploy_outcome and redeploy_outcome.get("status") == "redeployed_healthy"
                            else ("pr_opened" if pr_url else "verified")
                        ),
                        "session_id": session["session_id"],
                        "branch": session["branch"],
                        "candidate": candidate,
                        "pi_output_excerpt": pi_excerpt,
                        "files_changed": changed_files,
                        "oracle_passed": True,
                        "pr_url": pr_url,
                        "coherence_check": (redeploy_plan or {}).get("coherence_check"),
                        "redeploy_plan_path": (redeploy_plan or {}).get("plan_path"),
                        "redeploy_outcome": redeploy_outcome,
                        **artifacts,
                        "duration_s": round(time.monotonic() - start, 3),
                    }
                    if candidate.get("kind") == "capability_expansion":
                        update_capability_backlog_status(REPO_ROOT, str(candidate.get("target") or ""), "completed")
    finally:
        if session is not None and not args.keep_worktree:
            cleanup_worktree(
                repo_slug=args.repo_slug,
                issue_number=args.issue,
                stage="implement",
                worktree_base_dir=args.worktree_base_dir,
                repo_root=REPO_ROOT,
            )

    append_trajectory(args.history_file, record)
    if args.json:
        print(json.dumps(record, indent=2))
    else:
        print(f"Self-improve loop finished: status={record['status']} duration={record['duration_s']}s")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
