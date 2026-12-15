#!/usr/bin/env python3
"""Periodic meta-reflection loop for the self-improving cluster.

Analyzes `.self_improve_history.jsonl` trajectories, optionally runs a
strictly read-only Pi reflection (`--tools read`), and emits a schema-valid
Safe-Outputs manifest proposing `AGENTS.md` / `oracle_gate.py` guardrail
updates for recurring failures (never auto-editing or pushing directly).
"""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_HISTORY_FILE = os.path.join(REPO_ROOT, ".self_improve_history.jsonl")
DEFAULT_INTENTS_DIR = os.path.join(REPO_ROOT, ".agent-factory", "intents")
DEFAULT_REPO_SLUG = "LokiMetaSmith/llama-cluster-upbringing-script"


def _find_pi(repo_root: str = REPO_ROOT) -> Optional[str]:
    local_bin = os.path.join(repo_root, "node_modules", ".bin", "pi")
    if os.path.isfile(local_bin) and os.access(local_bin, os.X_OK):
        return local_bin
    return shutil.which("pi")


def load_trajectories(history_path: str, limit: int = 50) -> List[Dict[str, Any]]:
    """Read up to the last `limit` valid JSONL trajectory records."""
    if not os.path.isfile(history_path):
        return []
    records: List[Dict[str, Any]] = []
    try:
        with open(history_path, "r", encoding="utf-8") as handle:
            for raw in handle:
                line = raw.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    if isinstance(data, dict):
                        records.append(data)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return records[-limit:] if limit > 0 else records


def summarize_trajectories(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute quantitative fitness and recurring failure metrics from trajectories."""
    status_counts: Counter[str] = Counter()
    recurring_targets: Counter[str] = Counter()
    recurring_reasons: Counter[str] = Counter()
    durations: List[float] = []
    oracle_checked = 0
    oracle_passed = 0

    for rec in records:
        status = str(rec.get("status", "unknown"))
        status_counts[status] += 1

        dur = rec.get("duration_s")
        if isinstance(dur, (int, float)):
            durations.append(float(dur))

        if "oracle_passed" in rec:
            oracle_checked += 1
            if rec.get("oracle_passed") is True:
                oracle_passed += 1

        if status in {"oracle_failed", "pi_failed", "no_changes", "dry_run_oracle_failed"}:
            cand = rec.get("candidate")
            if isinstance(cand, dict) and cand.get("target"):
                recurring_targets[str(cand["target"])] += 1
            reason = rec.get("oracle_reason")
            if reason:
                recurring_reasons[str(reason)] += 1

    pass_rate = round(oracle_passed / oracle_checked, 4) if oracle_checked > 0 else 1.0
    avg_duration = round(sum(durations) / len(durations), 3) if durations else 0.0

    return {
        "total_runs": len(records),
        "status_counts": dict(status_counts),
        "oracle_checked": oracle_checked,
        "oracle_passed": oracle_passed,
        "oracle_pass_rate": pass_rate,
        "avg_duration_s": avg_duration,
        "recurring_targets": dict(recurring_targets.most_common(10)),
        "recurring_reasons": dict(recurring_reasons.most_common(10)),
    }


def run_readonly_pi_reflection(
    summary: Dict[str, Any],
    repo_root: str = REPO_ROOT,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout: int = 300,
) -> Optional[str]:
    """Run Pi in strictly read-only mode (`--tools read`) to propose guardrail updates."""
    pi_bin = _find_pi(repo_root)
    if not pi_bin:
        return None

    prompt = (
        "Analyze the following self-improvement loop trajectory summary and read AGENTS.md "
        "and scripts/oracle_gate.py if helpful.\n"
        f"Summary JSON:\n{json.dumps(summary, indent=2)}\n\n"
        "Propose concise, concrete improvements:\n"
        "1. Any new invariant or pitfall to document in AGENTS.md.\n"
        "2. Any deterministic check to add to scripts/oracle_gate.py.\n"
        "Do NOT attempt to edit files; output recommendations only."
    )

    cmd = [pi_bin, "--print", "--no-session", "--no-extensions", "--no-mcp", "--tools", "read"]
    if model:
        cmd.extend(["--model", model])
    if api_key:
        cmd.extend(["--api-key", api_key])
    cmd.extend(["--", prompt])

    try:
        res = subprocess.run(cmd, cwd=repo_root, capture_output=True, text=True, timeout=timeout, check=False)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except (subprocess.SubprocessError, OSError):
        return None
    return None


def build_reflection_manifest(
    summary: Dict[str, Any],
    analysis_text: str,
    repo_slug: str = DEFAULT_REPO_SLUG,
    issue_threshold: int = 2,
    date_str: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a schema-valid Safe-Outputs manifest for meta-reflection findings."""
    day = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    session_id = hashlib.sha256(f"{repo_slug}:meta-reflect:{day}".encode("utf-8")).hexdigest()[:16]

    memory_content = (
        f"Meta-reflection ({day}): total_runs={summary['total_runs']}, "
        f"oracle_pass_rate={summary['oracle_pass_rate']}, "
        f"recurring_targets={json.dumps(summary['recurring_targets'])}, "
        f"recurring_reasons={json.dumps(summary['recurring_reasons'])}.\n\n"
        f"{analysis_text or 'No LLM reflection text generated.'}"
    )[:16384]

    intents: List[Dict[str, Any]] = [
        {
            "action": "promote_memory",
            "target": "memory_service",
            "content": memory_content,
        }
    ]

    hot_targets = [
        (k, v) for k, v in summary.get("recurring_targets", {}).items() if isinstance(v, int) and v >= issue_threshold
    ]
    hot_reasons = [
        (k, v) for k, v in summary.get("recurring_reasons", {}).items() if isinstance(v, int) and v >= issue_threshold
    ]

    if hot_targets or hot_reasons:
        title = f"[Meta-Reflection] Recurring self-improve failures detected ({day})"[:256]
        body = (
            "### Meta-Reflection Quantitative Summary\n"
            f"- Total runs analyzed: `{summary['total_runs']}`\n"
            f"- Oracle pass rate: `{summary['oracle_pass_rate']}`\n"
            f"- Recurring targets (>= {issue_threshold}): `{json.dumps(dict(hot_targets))}`\n"
            f"- Recurring oracle reasons (>= {issue_threshold}): `{json.dumps(dict(hot_reasons))}`\n\n"
            "### Proposed Guardrails (`AGENTS.md` / `scripts/oracle_gate.py`)\n"
            f"{analysis_text or 'Review recurring failures above and add a deterministic oracle gate or AGENTS.md rule.'}"
        )[:32768]
        intents.append(
            {
                "action": "create_issue",
                "title": title,
                "body": body,
                "labels": ["meta-reflection", "status/review", "stage/plan"],
            }
        )

    return {
        "schema_version": "1.0",
        "session_id": session_id,
        "repo_slug": repo_slug,
        "issue_number": 1,
        "stage": "research",
        "limits": {
            "max_issues": 3,
            "max_prs": 1,
        },
        "intents": intents,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Periodic meta-reflection on self-improvement trajectories.")
    parser.add_argument("--history-file", default=DEFAULT_HISTORY_FILE, help="Path to trajectory JSONL file.")
    parser.add_argument("--output-dir", default=DEFAULT_INTENTS_DIR, help="Directory to write intent manifests.")
    parser.add_argument("--repo-slug", default=DEFAULT_REPO_SLUG, help="Repository owner/name slug.")
    parser.add_argument("--limit", type=int, default=50, help="Number of recent trajectories to inspect.")
    parser.add_argument("--issue-threshold", type=int, default=2, help="Failure count threshold to open a review issue.")
    parser.add_argument("--dry-run", action="store_true", help="Skip Pi invocation and use quantitative summary only.")
    parser.add_argument("--json", action="store_true", help="Print JSON result to stdout.")

    args = parser.parse_args(argv)
    records = load_trajectories(args.history_file, limit=args.limit)
    summary = summarize_trajectories(records)

    runtime_cfg: Dict[str, Any] = {}
    runtime_cfg_path = os.path.join(
        os.path.dirname(os.path.abspath(args.output_dir.rstrip(os.sep))),
        "runtime_config.json",
    )
    if os.path.exists(runtime_cfg_path):
        try:
            with open(runtime_cfg_path, "r", encoding="utf-8") as handle:
                parsed_cfg = json.load(handle)
                if isinstance(parsed_cfg, dict):
                    runtime_cfg = parsed_cfg
        except (OSError, json.JSONDecodeError, ValueError):
            runtime_cfg = {}

    analysis_text = ""
    if not args.dry_run and records:
        env_model = os.environ.get("AGENT_MODEL", "").strip()
        if env_model and env_model.lower() != "auto":
            model: Optional[str] = env_model
        else:
            model = str(runtime_cfg.get("selected_model") or "").strip() or None
        api_key = os.environ.get("AGENT_API_KEY", "").strip() or None
        analysis_text = run_readonly_pi_reflection(summary, REPO_ROOT, model=model, api_key=api_key) or ""

    manifest = build_reflection_manifest(
        summary,
        analysis_text,
        repo_slug=args.repo_slug,
        issue_threshold=args.issue_threshold,
    )

    os.makedirs(args.output_dir, exist_ok=True)
    manifest_path = os.path.join(args.output_dir, f"meta-reflect-{manifest['session_id']}.json")
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2)

    result = {
        "passed": True,
        "summary": summary,
        "manifest_path": manifest_path,
        "intent_count": len(manifest["intents"]),
    }

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"Meta-reflection complete: runs={summary['total_runs']}, "
            f"pass_rate={summary['oracle_pass_rate']}, manifest={manifest_path}"
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
