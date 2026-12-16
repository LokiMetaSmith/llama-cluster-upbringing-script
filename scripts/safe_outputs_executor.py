#!/usr/bin/env python3
"""Privileged Safe-Outputs executor for untrusted agent intent manifests.

Validates intent manifests against `safe_outputs_schema.json`, enforces quota
and branch-protection invariants, scans manifest content and patches for leaked
secrets, TLS/SSL bypasses, or Nomad daemon-cert references, and (when `--apply`
is passed) executes approved intents against Forgejo and `memory_service`.
"""

import argparse
from datetime import datetime, timezone
import json
import os
import re
import shutil
import sys
from typing import Any, Dict, List, Optional, Tuple

import requests

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SCHEMA_PATH = os.path.join(
    REPO_ROOT, "ansible", "roles", "lightweight_auth_proxy", "files", "safe_outputs_schema.json"
)

ALLOWED_STAGES = {"research", "plan", "implement"}
ALLOWED_ACTIONS = {"create_issue", "comment_issue", "open_pull_request", "add_label", "promote_memory"}
PROTECTED_BRANCHES = {"main", "master", "production"}

SESSION_ID_RE = re.compile(r"^[a-f0-9]{16}$")
REPO_SLUG_RE = re.compile(r"^[a-zA-Z0-9._-]+/[a-zA-Z0-9._-]+$")
AGENT_BRANCH_RE = re.compile(r"^agent/[a-zA-Z0-9._-]+$")

SECURITY_SCAN_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("github_token", re.compile(r"\bgh[po]_[A-Za-z0-9]{20,}\b")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("validate_certs_bypass", re.compile(r"validate_certs\s*:\s*(no|false)\b", re.IGNORECASE)),
    ("verify_false_bypass", re.compile(r"verify\s*=\s*False\b")),
    ("node_tls_bypass", re.compile(r"NODE_TLS_REJECT_UNAUTHORIZED\s*=\s*0\b")),
    ("curl_insecure_bypass", re.compile(r"\bcurl\b[^\n]*(?:\s-k\b|\s--insecure\b)")),
    ("nomad_daemon_cert", re.compile(r"NOMAD_CLIENT_(?:CERT|KEY).*/(?:cert|key)\.pem")),
]


def scan_text_for_violations(text: str, label: str) -> List[str]:
    """Scan text or patch diffs for leaked secrets, TLS bypasses, or Nomad daemon certs."""
    if not text:
        return []
    violations: List[str] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for name, pattern in SECURITY_SCAN_PATTERNS:
            if pattern.search(line):
                violations.append(f"{label}:{line_no} [{name}]")
    return violations


def validate_manifest(manifest: Any, schema_path: str = SCHEMA_PATH) -> List[str]:
    """Validate an intent manifest against schema, quota caps, and branch protection."""
    if not isinstance(manifest, dict):
        return ["Manifest must be a JSON object."]

    errors: List[str] = []

    if os.path.isfile(schema_path):
        try:
            import jsonschema  # type: ignore

            with open(schema_path, "r", encoding="utf-8") as handle:
                schema = json.load(handle)
            jsonschema.validate(instance=manifest, schema=schema)
        except ImportError:
            pass
        except Exception as exc:
            errors.append(f"Schema validation failed: {exc}")

    if manifest.get("schema_version") != "1.0":
        errors.append("schema_version must be '1.0'.")

    session_id = manifest.get("session_id")
    if not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
        errors.append("session_id must be a 16-char lowercase hex string.")

    repo_slug = manifest.get("repo_slug")
    if not isinstance(repo_slug, str) or not REPO_SLUG_RE.match(repo_slug):
        errors.append("repo_slug must match '<owner>/<repo>'.")

    issue_number = manifest.get("issue_number")
    if not isinstance(issue_number, int) or isinstance(issue_number, bool) or issue_number < 1:
        errors.append("issue_number must be an integer >= 1.")

    stage = manifest.get("stage")
    if stage not in ALLOWED_STAGES:
        errors.append(f"stage must be one of {sorted(ALLOWED_STAGES)}.")

    limits = manifest.get("limits", {})
    if not isinstance(limits, dict):
        errors.append("limits must be an object.")
        limits = {}

    raw_max_issues = limits.get("max_issues", 3)
    raw_max_prs = limits.get("max_prs", 1)
    if not isinstance(raw_max_issues, int) or raw_max_issues < 0 or raw_max_issues > 3:
        errors.append("limits.max_issues must be between 0 and 3.")
    if not isinstance(raw_max_prs, int) or raw_max_prs < 0 or raw_max_prs > 1:
        errors.append("limits.max_prs must be between 0 and 1.")
    max_issues = min(int(raw_max_issues) if isinstance(raw_max_issues, int) else 3, 3)
    max_prs = min(int(raw_max_prs) if isinstance(raw_max_prs, int) else 1, 1)

    intents = manifest.get("intents")
    if not isinstance(intents, list) or not (1 <= len(intents) <= 10):
        errors.append("intents must be a non-empty list with at most 10 items.")
        return errors

    issue_count = 0
    pr_count = 0
    for idx, intent in enumerate(intents):
        if not isinstance(intent, dict):
            errors.append(f"intents[{idx}] must be an object.")
            continue
        action = intent.get("action")
        if action not in ALLOWED_ACTIONS:
            errors.append(f"intents[{idx}] has disallowed action '{action}'.")
            continue

        if action == "create_issue":
            issue_count += 1
            if not isinstance(intent.get("title"), str) or not intent["title"].strip():
                errors.append(f"intents[{idx}].title must be a non-empty string.")
            if not isinstance(intent.get("body"), str) or not intent["body"].strip():
                errors.append(f"intents[{idx}].body must be a non-empty string.")
        elif action == "open_pull_request":
            pr_count += 1
            src = intent.get("source_branch", "")
            dst = intent.get("target_branch", "")
            if not isinstance(src, str) or src in PROTECTED_BRANCHES or not AGENT_BRANCH_RE.match(src):
                errors.append(f"intents[{idx}].source_branch '{src}' must match '^agent/[a-zA-Z0-9._-]+$'.")
            if dst != "main":
                errors.append(f"intents[{idx}].target_branch '{dst}' must be 'main'.")
        elif action == "comment_issue":
            if not isinstance(intent.get("issue_number"), int) or intent["issue_number"] < 1:
                errors.append(f"intents[{idx}].issue_number must be >= 1.")
            if not isinstance(intent.get("body"), str) or not intent["body"].strip():
                errors.append(f"intents[{idx}].body must be a non-empty string.")
        elif action == "add_label":
            labels = intent.get("labels")
            if not isinstance(labels, list) or not (1 <= len(labels) <= 5):
                errors.append(f"intents[{idx}].labels must contain 1..5 items.")
        elif action == "promote_memory":
            if intent.get("target") not in {"memory_service", "agents_md", "docs"}:
                errors.append(f"intents[{idx}].target is invalid.")
            if not isinstance(intent.get("content"), str) or not intent["content"].strip():
                errors.append(f"intents[{idx}].content must be a non-empty string.")

    if issue_count > max_issues:
        errors.append(f"create_issue count ({issue_count}) exceeds cap ({max_issues}).")
    if pr_count > max_prs:
        errors.append(f"open_pull_request count ({pr_count}) exceeds cap ({max_prs}).")

    return errors


def _collect_manifest_scan_violations(manifest: Dict[str, Any], patch_text: str) -> List[str]:
    violations = scan_text_for_violations(patch_text, "patch")
    for idx, intent in enumerate(manifest.get("intents", [])):
        if not isinstance(intent, dict):
            continue
        for field in ("title", "body", "content"):
            val = intent.get(field)
            if isinstance(val, str):
                violations.extend(scan_text_for_violations(val, f"intents[{idx}].{field}"))
    return violations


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


def _resolve_forgejo_label_ids(
    base_forgejo: str,
    repo_slug: str,
    headers: Dict[str, str],
    labels: List[Any],
    timeout: int,
) -> List[int]:
    """Resolve string or integer Forgejo label references to repository label IDs."""
    if not labels:
        return []
    if all(isinstance(lbl, int) and not isinstance(lbl, bool) for lbl in labels):
        return [int(lbl) for lbl in labels]

    name_to_id: Dict[str, int] = {}
    if base_forgejo and repo_slug:
        try:
            resp = requests.get(
                f"{base_forgejo}/api/v1/repos/{repo_slug}/labels",
                headers=headers,
                timeout=timeout,
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict) and isinstance(item.get("id"), int):
                            name = str(item.get("name") or "").strip().lower()
                            if name:
                                name_to_id[name] = int(item["id"])
        except (requests.RequestException, ValueError):
            name_to_id = {}

    resolved: List[int] = []
    for raw in labels:
        if isinstance(raw, int) and not isinstance(raw, bool):
            resolved.append(raw)
        elif isinstance(raw, str):
            lid = name_to_id.get(raw.strip().lower())
            if lid is not None:
                resolved.append(lid)
    return resolved


def _dispatch_intent(
    intent: Dict[str, Any],
    manifest: Dict[str, Any],
    forgejo_url: str,
    forgejo_token: str,
    memory_service_url: str,
    timeout: int,
    memory_service_healthy: Optional[bool] = None,
    forgejo_healthy: Optional[bool] = None,
) -> Dict[str, Any]:
    action = str(intent["action"])
    repo_slug = str(manifest["repo_slug"])
    base_forgejo = forgejo_url.rstrip("/")
    headers = {
        "Authorization": f"token {forgejo_token}",
        "Content-Type": "application/json",
    }

    if action in {"open_pull_request", "create_issue", "comment_issue", "add_label"}:
        if forgejo_healthy is False:
            return {"action": action, "status": "deferred_service_unhealthy"}
        if not base_forgejo or not forgejo_token:
            raise RuntimeError(f"FORGEJO_URL and FORGEJO_TOKEN are required for action '{action}'.")

    if action == "open_pull_request":
        url = f"{base_forgejo}/api/v1/repos/{repo_slug}/pulls"
        payload: Dict[str, Any] = {
            "title": intent["title"],
            "body": intent["body"],
            "head": intent["source_branch"],
            "base": intent["target_branch"],
        }
        resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
        if resp.status_code == 409:
            return {"action": action, "status": "already_exists"}
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        return {"action": action, "status": "ok", "html_url": data.get("html_url")}

    if action == "create_issue":
        url = f"{base_forgejo}/api/v1/repos/{repo_slug}/issues"
        payload = {"title": intent["title"], "body": intent["body"]}
        if intent.get("labels"):
            label_ids = _resolve_forgejo_label_ids(
                base_forgejo, repo_slug, headers, list(intent["labels"]), timeout
            )
            if label_ids:
                payload["labels"] = label_ids
        resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        return {"action": action, "status": "ok", "html_url": data.get("html_url")}

    if action == "comment_issue":
        issue_num = intent["issue_number"]
        url = f"{base_forgejo}/api/v1/repos/{repo_slug}/issues/{issue_num}/comments"
        resp = requests.post(url, headers=headers, json={"body": intent["body"]}, timeout=timeout)
        resp.raise_for_status()
        return {"action": action, "status": "ok", "issue_number": issue_num}

    if action == "add_label":
        issue_num = intent["issue_number"]
        label_ids = _resolve_forgejo_label_ids(
            base_forgejo, repo_slug, headers, list(intent["labels"]), timeout
        )
        if not label_ids:
            return {"action": action, "status": "no_matching_labels", "issue_number": issue_num}
        url = f"{base_forgejo}/api/v1/repos/{repo_slug}/issues/{issue_num}/labels"
        resp = requests.post(url, headers=headers, json={"labels": label_ids}, timeout=timeout)
        resp.raise_for_status()
        return {"action": action, "status": "ok", "issue_number": issue_num}

    # promote_memory
    if intent.get("target") == "memory_service":
        if memory_service_healthy is False:
            return {
                "action": "promote_memory",
                "target": "memory_service",
                "status": "deferred_service_unhealthy",
            }
        if not memory_service_url:
            raise RuntimeError("MEMORY_SERVICE_URL is required to promote memory to memory_service.")
        url = f"{memory_service_url.rstrip('/')}/events"
        payload = {
            "kind": "self_improve_memory",
            "content": intent["content"],
            "meta": {
                "session_id": manifest["session_id"],
                "issue_number": manifest["issue_number"],
                "repo_slug": repo_slug,
                "stage": manifest["stage"],
            },
        }
        resp = requests.post(url, json=payload, timeout=timeout)
        resp.raise_for_status()
        return {"action": action, "target": "memory_service", "status": "ok"}

    return {"action": action, "target": intent.get("target"), "status": "recorded_only"}


def execute_manifest(
    manifest: Dict[str, Any],
    apply: bool = False,
    forgejo_url: str = "",
    forgejo_token: str = "",
    memory_service_url: str = "",
    patch_text: str = "",
    timeout: int = 30,
    schema_path: str = SCHEMA_PATH,
    memory_service_healthy: Optional[bool] = None,
    forgejo_healthy: Optional[bool] = None,
) -> Dict[str, Any]:
    """Validate, security-scan, and optionally execute an intent manifest."""
    violations = validate_manifest(manifest, schema_path=schema_path)
    if not violations:
        violations.extend(_collect_manifest_scan_violations(manifest, patch_text))

    if violations:
        return {
            "passed": False,
            "dry_run": not apply,
            "violations": violations,
            "executed": [],
        }

    if not apply:
        return {
            "passed": True,
            "dry_run": True,
            "violations": [],
            "executed": [],
        }

    executed: List[Dict[str, Any]] = []
    for intent in manifest.get("intents", []):
        try:
            result = _dispatch_intent(
                intent,
                manifest,
                forgejo_url=forgejo_url,
                forgejo_token=forgejo_token,
                memory_service_url=memory_service_url,
                timeout=timeout,
                memory_service_healthy=memory_service_healthy,
                forgejo_healthy=forgejo_healthy,
            )
            executed.append(result)
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            return {
                "passed": False,
                "dry_run": False,
                "violations": [f"Execution error on '{intent.get('action')}': {exc}"],
                "executed": executed,
            }

    return {
        "passed": True,
        "dry_run": False,
        "violations": [],
        "executed": executed,
    }


def _resolve_patch_text(manifest_path: str, manifest: Dict[str, Any], explicit_patch: Optional[str]) -> str:
    candidate = explicit_patch
    if candidate is None and isinstance(manifest.get("session_id"), str):
        sibling = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(manifest_path))),
            "patches",
            f"{manifest['session_id']}.patch",
        )
        if os.path.isfile(sibling):
            candidate = sibling
    if candidate and os.path.isfile(candidate):
        with open(candidate, "r", encoding="utf-8", errors="ignore") as handle:
            return handle.read()
    return ""


def sweep_intents_dir(
    intents_dir: str,
    apply: bool = False,
    forgejo_url: str = "",
    forgejo_token: str = "",
    memory_service_url: str = "",
    schema_path: str = SCHEMA_PATH,
) -> Dict[str, Any]:
    """Validate/execute all pending `*.json` intent manifests in `intents_dir`."""
    if not os.path.isdir(intents_dir):
        return {
            "passed": True,
            "swept_count": 0,
            "processed": 0,
            "rejected": 0,
            "results": [],
        }

    processed_dir = os.path.join(intents_dir, "processed")
    rejected_dir = os.path.join(intents_dir, "rejected")
    os.makedirs(processed_dir, exist_ok=True)
    os.makedirs(rejected_dir, exist_ok=True)
    audit_path = os.path.join(intents_dir, "audit.jsonl")

    manifest_files = sorted(
        name
        for name in os.listdir(intents_dir)
        if name.endswith(".json") and os.path.isfile(os.path.join(intents_dir, name))
    )

    results: List[Dict[str, Any]] = []
    processed_count = 0
    rejected_count = 0

    memory_service_healthy: Optional[bool] = None
    forgejo_healthy: Optional[bool] = None
    runtime_cfg_path = os.path.join(
        os.path.dirname(os.path.abspath(intents_dir.rstrip(os.sep))),
        "runtime_config.json",
    )
    if os.path.exists(runtime_cfg_path):
        try:
            with open(runtime_cfg_path, "r", encoding="utf-8") as handle:
                cfg = json.load(handle)
            caps = cfg.get("capabilities") if isinstance(cfg, dict) else None
            if isinstance(caps, dict):
                if isinstance(caps.get("memory_service_healthy"), bool):
                    memory_service_healthy = caps["memory_service_healthy"]
                if isinstance(caps.get("forgejo_healthy"), bool):
                    forgejo_healthy = caps["forgejo_healthy"]
        except (OSError, json.JSONDecodeError, ValueError):
            pass

    for name in manifest_files:
        fpath = os.path.join(intents_dir, name)
        try:
            with open(fpath, "r", encoding="utf-8") as handle:
                manifest = json.load(handle)
            patch_text = _resolve_patch_text(fpath, manifest if isinstance(manifest, dict) else {}, None)
            outcome = execute_manifest(
                manifest,
                apply=apply,
                forgejo_url=forgejo_url,
                forgejo_token=forgejo_token,
                memory_service_url=memory_service_url,
                patch_text=patch_text,
                schema_path=schema_path,
                memory_service_healthy=memory_service_healthy,
                forgejo_healthy=forgejo_healthy,
            )
        except (OSError, json.JSONDecodeError) as exc:
            outcome = {
                "passed": False,
                "dry_run": not apply,
                "violations": [f"Failed to read manifest: {exc}"],
                "executed": [],
            }

        dest_dir = processed_dir if outcome["passed"] else rejected_dir
        if outcome["passed"]:
            processed_count += 1
        else:
            rejected_count += 1
        shutil.move(fpath, os.path.join(dest_dir, name))

        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "file": name,
            **outcome,
        }
        results.append(entry)
        with open(audit_path, "a", encoding="utf-8") as audit_handle:
            audit_handle.write(json.dumps(entry) + "\n")

    return {
        "passed": rejected_count == 0,
        "swept_count": len(results),
        "processed": processed_count,
        "rejected": rejected_count,
        "results": results,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Validate and optionally execute a Safe-Outputs manifest.")
    parser.add_argument("manifest_path", nargs="?", default=None, help="Path to Safe-Outputs intent manifest JSON file.")
    parser.add_argument("--sweep-dir", default=None, help="Sweep all pending *.json manifests in a directory.")
    parser.add_argument("--patch", default=None, help="Optional associated unified diff patch file to scan.")
    parser.add_argument("--apply", action="store_true", help="Execute intents against Forgejo / memory_service.")
    parser.add_argument(
        "--forgejo-url",
        default=os.environ.get("FORGEJO_URL", ""),
        help="Forgejo base URL (defaults to FORGEJO_URL env var).",
    )
    parser.add_argument(
        "--memory-service-url",
        default=os.environ.get("MEMORY_SERVICE_URL", ""),
        help="Memory service base URL (defaults to MEMORY_SERVICE_URL env var).",
    )
    parser.add_argument("--json", action="store_true", help="Print JSON result to stdout.")

    args = parser.parse_args(argv)
    forgejo_token = _resolve_forgejo_token()

    if args.sweep_dir:
        sweep_result = sweep_intents_dir(
            args.sweep_dir,
            apply=args.apply,
            forgejo_url=args.forgejo_url,
            forgejo_token=forgejo_token,
            memory_service_url=args.memory_service_url,
        )
        if args.json:
            print(json.dumps(sweep_result, indent=2))
        else:
            status = "PASSED" if sweep_result["passed"] else "FAILED"
            print(
                f"Safe-Outputs sweep {status}: swept={sweep_result['swept_count']}, "
                f"processed={sweep_result['processed']}, rejected={sweep_result['rejected']}"
            )
        return 0 if sweep_result["passed"] else 1

    if not args.manifest_path:
        parser.error("either manifest_path or --sweep-dir is required")

    try:
        with open(args.manifest_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        err_result: Dict[str, Any] = {"passed": False, "violations": [f"Failed to read manifest: {exc}"], "executed": []}
        if args.json:
            print(json.dumps(err_result, indent=2))
        else:
            print(err_result["violations"][0], file=sys.stderr)
        return 1

    patch_text = _resolve_patch_text(args.manifest_path, manifest if isinstance(manifest, dict) else {}, args.patch)
    result = execute_manifest(
        manifest,
        apply=args.apply,
        forgejo_url=args.forgejo_url,
        forgejo_token=forgejo_token,
        memory_service_url=args.memory_service_url,
        patch_text=patch_text,
    )

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        status = "PASSED" if result["passed"] else "FAILED"
        print(f"Safe-Outputs {status}: violations={len(result['violations'])}, executed={len(result['executed'])}")
        for violation in result["violations"]:
            print(f"  - {violation}", file=sys.stderr)

    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
