"""Guarded Level 2/3 Nomad service redeploy, coherence gate, and auto-rollback helpers."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
import ssl
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx
import jinja2
from jinja2.sandbox import SandboxedEnvironment
import yaml

_SESSION_ID_RE = re.compile(r"^[a-f0-9]{16}$")

PROTECTED_HULL_SERVICES = frozenset(
    {
        "consul",
        "nomad",
        "tls",
        "tailscale",
        "headscale",
        "ipfs",
        "traefik",
        "pipecat-app",
        "pipecatapp",
        "self-improve-loop",
        "meta-reflect",
        "forgejo",
        "forgejo-http",
        "forgejo-ssh",
        "memory-service",
        "lightweight-auth-proxy",
    }
)

PROTECTED_HULL_PATH_PREFIXES: Tuple[str, ...] = (
    "ansible/roles/nomad/",
    "ansible/roles/consul/",
    "ansible/roles/tailscale/",
    "ansible/roles/ipfs/",
    "ansible/roles/traefik/",
    "ansible/roles/pipecatapp/",
    "ansible/roles/self_improve/",
    "ansible/roles/lightweight_auth_proxy/",
    "ansible/roles/forgejo/",
    "group_vars/",
    ".githooks/",
)

PROTECTED_HULL_EXACT_PATHS = frozenset(
    {
        "scripts/oracle_gate.py",
        "bootstrap.sh",
        "requirements.txt",
        "pyproject.toml",
        "package.json",
        "ansible/jobs/self-improve-loop.nomad.j2",
        "ansible/jobs/meta-reflect.nomad.j2",
    }
)

FORBIDDEN_DEPENDENCY_MARKERS: Tuple[str, ...] = (
    "requirements",
    "pyproject.toml",
    "package.json",
    "package-lock.json",
    "dockerfile",
)

_SECURITY_DIFF_VIOLATIONS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("validate_certs_bypass", re.compile(r"validate_certs\s*:\s*(no|false)\b", re.IGNORECASE)),
    ("verify_false_bypass", re.compile(r"verify\s*=\s*False\b")),
    ("curl_insecure_bypass", re.compile(r"\bcurl\b[^\n]*(?:\s-k\b|\s--insecure\b)")),
    ("nomad_daemon_cert", re.compile(r"NOMAD_CLIENT_(?:CERT|KEY).*/(?:cert|key)\.pem")),
)

_CONSUL_SUBSERVICE_JOB_MAP: Dict[str, str] = {
    "opengist-http": "opengist",
    "opengist-ssh": "opengist",
    "minio-console": "minio",
    "radicle-node": "radicle",
    "radicle-http": "radicle",
    "paperless": "paperless-app",
    "paperless-db": "paperless-db",
    "paperless-redis": "paperless-redis",
    "tml-interaction-moshi": "tml-interaction-small",
    "tml-interaction-llama": "tml-interaction-small",
}


def validate_session_id(session_id: str) -> str:
    """Validate and return a 16-char lowercase hex session ID."""
    clean = (session_id or "").strip().lower()
    if not _SESSION_ID_RE.match(clean):
        raise ValueError("Invalid session_id: must be 16 lowercase hex characters.")
    return clean


def normalize_service_job_id(target: str) -> str:
    """Map a Consul sub-service or alias name to its parent Nomad job ID."""
    clean = (target or "").strip().lower()
    if not clean:
        return ""
    if clean in _CONSUL_SUBSERVICE_JOB_MAP:
        return _CONSUL_SUBSERVICE_JOB_MAP[clean]
    for suffix in ("-http", "-ssh", "-api", "-console", "-web", "-ui", "-alive"):
        if clean.endswith(suffix) and len(clean) > len(suffix) + 1:
            return clean[: -len(suffix)]
    return clean


def _is_protected_path(rel_path: str) -> bool:
    norm = (rel_path or "").strip().replace("\\", "/").lstrip("./")
    if not norm:
        return True
    if norm in PROTECTED_HULL_EXACT_PATHS:
        return True
    return any(norm.startswith(prefix) for prefix in PROTECTED_HULL_PATH_PREFIXES)


def _is_nomad_template_path(rel_path: str) -> bool:
    norm = (rel_path or "").strip().replace("\\", "/").lstrip("./")
    return norm.endswith(".nomad.j2") and (
        norm.startswith("ansible/jobs/") or norm.startswith("ansible/roles/")
    )


def find_service_templates(target: str, repo_root: str) -> List[str]:
    """Find non-protected Level 2/3 `.nomad.j2` template paths matching `target`."""
    raw = (target or "").strip().lower()
    norm = normalize_service_job_id(raw)
    stems = {s for s in (raw, norm) if s}
    if not stems or not repo_root or not os.path.isdir(repo_root):
        return []

    matches: List[str] = []
    search_roots = [
        os.path.join(repo_root, "ansible", "roles"),
        os.path.join(repo_root, "ansible", "jobs"),
    ]
    for root in search_roots:
        if not os.path.isdir(root):
            continue
        for dirpath, _, filenames in os.walk(root):
            for fname in sorted(filenames):
                if not fname.endswith(".nomad.j2"):
                    continue
                full = os.path.join(dirpath, fname)
                rel = os.path.relpath(full, repo_root).replace("\\", "/")
                if _is_protected_path(rel):
                    continue
                stem = fname[:-9].lower()
                parent_role = os.path.basename(os.path.dirname(os.path.dirname(full))).lower()
                if stem in stems or parent_role in stems:
                    matches.append(rel)

    return sorted(set(matches))


def is_service_redeploy_allowed(
    service_id: str,
    changed_files: List[str],
) -> Tuple[bool, List[str]]:
    """Return `(allowed, reasons)` enforcing the Level 0/1 Hull denylist and template allowlist."""
    reasons: List[str] = []
    raw_svc = (service_id or "").strip().lower()
    norm_svc = normalize_service_job_id(raw_svc)
    if not raw_svc:
        reasons.append("Empty service_id is not allowed.")
    if raw_svc in PROTECTED_HULL_SERVICES or norm_svc in PROTECTED_HULL_SERVICES:
        reasons.append(f"Protected hull service '{raw_svc}' cannot be auto-redeployed.")

    if not changed_files:
        reasons.append("No changed files provided.")
    else:
        for path in changed_files:
            if _is_protected_path(path):
                reasons.append(f"Protected hull path touched: {path}")
        if not any(_is_nomad_template_path(p) and not _is_protected_path(p) for p in changed_files):
            reasons.append("No Level 2/3 .nomad.j2 service template found in changed files.")

    return len(reasons) == 0, reasons


def count_diff_changed_lines(diff_text: str) -> int:
    """Count added/removed content lines in a unified diff."""
    count = 0
    for line in (diff_text or "").splitlines():
        if line.startswith(("+++", "---", "@@", "diff ", "index ")):
            continue
        if line.startswith("+") or line.startswith("-"):
            count += 1
    return count


def evaluate_coherence_gate(
    service_id: str,
    changed_files: List[str],
    diff_text: str,
    oracle_passed: bool,
    max_files: int = 2,
    max_changed_lines: int = 30,
) -> Dict[str, Any]:
    """Check whether a verified change qualifies as a small, contract-preserving repair."""
    reasons: List[str] = []
    if not oracle_passed:
        reasons.append("Oracle gate did not pass.")

    allowlisted, hull_reasons = is_service_redeploy_allowed(service_id, changed_files)
    reasons.extend(hull_reasons)

    if len(changed_files) > max_files:
        reasons.append(f"Changed file count ({len(changed_files)}) exceeds cap ({max_files}).")

    for path in changed_files:
        lower = path.lower()
        if any(marker in lower for marker in FORBIDDEN_DEPENDENCY_MARKERS):
            reasons.append(f"Dependency/build manifest edit requires PR review: {path}")

    changed_lines = count_diff_changed_lines(diff_text)
    if changed_lines == 0:
        reasons.append("Patch diff has 0 changed lines.")
    elif changed_lines > max_changed_lines:
        reasons.append(f"Diff changed lines ({changed_lines}) exceeds cap ({max_changed_lines}).")

    for line in (diff_text or "").splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        added_line = line[1:]
        for label, pattern in _SECURITY_DIFF_VIOLATIONS:
            if pattern.search(added_line):
                reasons.append(f"Forbidden pattern in diff [{label}]")

    return {
        "qualified": len(reasons) == 0,
        "allowlisted": allowlisted,
        "files_changed": len(changed_files),
        "changed_lines": changed_lines,
        "reasons": reasons,
    }


def resolve_nomad_cli_tls() -> Tuple[str, Optional[str], Optional[Tuple[str, str]]]:
    """Resolve Nomad endpoint URL and CLI mTLS credentials (never daemon cert.pem/key.pem)."""
    ca_path = os.getenv("NOMAD_CACERT", "").strip() or "/etc/nomad.d/tls/ca.pem"
    cert_path = os.getenv("NOMAD_CLIENT_CERT", "").strip()
    key_path = os.getenv("NOMAD_CLIENT_KEY", "").strip()
    if not cert_path or not key_path or cert_path.endswith("/cert.pem") or key_path.endswith("/key.pem"):
        cert_path = "/etc/nomad.d/tls/cli.cert.pem"
        key_path = "/etc/nomad.d/tls/cli.key.pem"

    tls_ready = all(
        os.path.isfile(p) and os.access(p, os.R_OK)
        for p in (ca_path, cert_path, key_path)
    )
    env_addr = os.getenv("NOMAD_ADDR", "").strip().rstrip("/")
    if env_addr:
        base_url = env_addr
    else:
        cluster_ip = os.getenv("NOMAD_HOST", os.getenv("CLUSTER_IP", "100.64.0.1")).strip() or "100.64.0.1"
        scheme = "https" if tls_ready else "http"
        base_url = f"{scheme}://{cluster_ip}:4646"

    if base_url.startswith("https://") and tls_ready:
        return base_url, ca_path, (cert_path, key_path)
    return base_url, None, None


def nomad_request_json(
    method: str,
    path: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 10.0,
) -> Tuple[int, Any]:
    """Execute a synchronous Nomad HTTP API request with strict CLI mTLS verification."""
    base_url, ca_path, client_cert = resolve_nomad_cli_tls()
    url = f"{base_url}{path}"
    verify_arg: Any = True
    cert_arg: Any = None
    if ca_path and client_cert:
        ssl_ctx = ssl.create_default_context(cafile=ca_path)
        ssl_ctx.load_cert_chain(certfile=client_cert[0], keyfile=client_cert[1])
        verify_arg = ssl_ctx
    with httpx.Client(verify=verify_arg, cert=cert_arg, timeout=timeout) as client:
        resp = client.request(method, url, json=payload)
        try:
            body = resp.json()
        except ValueError:
            body = resp.text
        return resp.status_code, body


def _load_yaml_dict(path: str) -> Dict[str, Any]:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, yaml.YAMLError):
        return {}


def render_nomad_template(
    template_rel_path: str,
    repo_root: str,
    extra_vars: Optional[Dict[str, Any]] = None,
) -> str:
    """Render an Ansible `.nomad.j2` template using `group_vars/all.yaml` and safe defaults."""
    norm = template_rel_path.strip().replace("\\", "/").lstrip("./")
    abs_template = os.path.realpath(os.path.join(repo_root, norm))
    abs_root = os.path.realpath(repo_root)
    if not abs_template.startswith(abs_root + os.sep) or not os.path.isfile(abs_template):
        raise FileNotFoundError(f"Template not found inside repo_root: {template_rel_path}")

    context: Dict[str, Any] = {
        "cluster_ip": os.getenv("CLUSTER_IP", "100.64.0.1").strip() or "100.64.0.1",
        "nomad_datacenters": ["dc1"],
        "nomad_volumes_dir": "/opt/nomad/volumes",
        "nomad_namespace": "default",
        "target_user": os.getenv("USER", "pipecatapp") or "pipecatapp",
        "cluster_domain": "local.mesh",
    }
    group_vars = _load_yaml_dict(os.path.join(repo_root, "group_vars", "all.yaml"))
    context.update(group_vars)

    parts = norm.split("/")
    if len(parts) >= 4 and parts[0] == "ansible" and parts[1] == "roles":
        role_defaults = _load_yaml_dict(
            os.path.join(repo_root, "ansible", "roles", parts[2], "defaults", "main.yaml")
        )
        context.update(role_defaults)

    if extra_vars:
        context.update(extra_vars)

    with open(abs_template, "r", encoding="utf-8") as handle:
        src = handle.read()

    env = SandboxedEnvironment(autoescape=False, undefined=jinja2.ChainableUndefined)
    env.filters["to_json"] = lambda val: json.dumps(val)
    env.filters["bool"] = (
        lambda val: val
        if isinstance(val, bool)
        else (val.strip().lower() in ("yes", "true", "on", "1") if isinstance(val, str) else bool(val))
    )
    return env.from_string(src).render(**context)


def parse_nomad_hcl(rendered_hcl: str, timeout: float = 10.0) -> Tuple[bool, Any]:
    """Validate and convert rendered HCL to a Nomad Job JSON object via `/v1/jobs/parse`."""
    try:
        code, body = nomad_request_json(
            "POST",
            "/v1/jobs/parse",
            payload={"JobHCL": rendered_hcl, "Canonicalize": True},
            timeout=timeout,
        )
        if code == 200 and isinstance(body, dict) and body.get("ID"):
            return True, body
        return False, f"HTTP {code}: {body}"
    except Exception as exc:
        return False, str(exc)


def check_consul_service_healthy(
    consul_service: str,
    consul_url: str,
    timeout: float = 3.0,
) -> Tuple[bool, str]:
    """Query Consul health checks for `consul_service` and return `(healthy, detail)`."""
    url = f"{consul_url.rstrip('/')}/v1/health/checks/{consul_service}"
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(url)
            if resp.status_code != 200:
                return False, f"HTTP {resp.status_code}"
            checks = resp.json()
            if not isinstance(checks, list) or not checks:
                return False, "no registered checks"
            failing = [
                f"{c.get('Name')}:{c.get('Status')}"
                for c in checks
                if isinstance(c, dict) and c.get("Status") != "passing"
            ]
            if failing:
                return False, ", ".join(failing)
            return True, "passing"
    except Exception as exc:
        return False, str(exc)


def _atomic_write_json(path: str, payload: Dict[str, Any], mode: int = 0o640) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".redeploy_", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def save_redeploy_plan(worktree_base_dir: str, plan: Dict[str, Any]) -> str:
    """Persist a verified redeploy plan under `<worktree_base_dir>/redeploy/<session_id>.json`."""
    sid = validate_session_id(str(plan.get("session_id") or ""))
    out_path = os.path.join(worktree_base_dir, "redeploy", f"{sid}.json")
    _atomic_write_json(out_path, plan)
    return out_path


def load_redeploy_plan(worktree_base_dir: str, session_id: str) -> Optional[Dict[str, Any]]:
    """Load a persisted redeploy plan by validated session ID."""
    sid = validate_session_id(session_id)
    fpath = os.path.join(worktree_base_dir, "redeploy", f"{sid}.json")
    if not os.path.isfile(fpath):
        return None
    try:
        with open(fpath, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _load_redeploy_outcomes(worktree_base_dir: str) -> Dict[str, Dict[str, Any]]:
    hist_path = os.path.join(worktree_base_dir, "intents", "redeploy_history.jsonl")
    outcomes: Dict[str, Dict[str, Any]] = {}
    if not os.path.isfile(hist_path):
        return outcomes
    try:
        with open(hist_path, "r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    item = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict) and item.get("session_id"):
                    outcomes[str(item["session_id"])] = item
    except OSError:
        return {}
    return outcomes


def list_redeploy_plans(worktree_base_dir: str, limit: int = 25) -> List[Dict[str, Any]]:
    """List saved Level 2/3 redeploy plans ordered newest first with latest apply status."""
    redeploy_dir = os.path.join(worktree_base_dir, "redeploy")
    if not os.path.isdir(redeploy_dir):
        return []
    outcomes = _load_redeploy_outcomes(worktree_base_dir)
    items: List[Dict[str, Any]] = []
    try:
        fnames = sorted(
            (n for n in os.listdir(redeploy_dir) if n.endswith(".json") and os.path.isfile(os.path.join(redeploy_dir, n))),
            key=lambda n: os.path.getmtime(os.path.join(redeploy_dir, n)),
            reverse=True,
        )[:limit]
    except OSError:
        return []

    for fname in fnames:
        try:
            with open(os.path.join(redeploy_dir, fname), "r", encoding="utf-8") as handle:
                plan = json.load(handle)
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(plan, dict):
            continue
        sid = str(plan.get("session_id") or fname[:-5])
        compact = {
            "session_id": sid,
            "service": plan.get("service"),
            "template_path": plan.get("template_path"),
            "changed_files": plan.get("changed_files", []),
            "coherence_check": plan.get("coherence_check", {}),
            "consul_services": plan.get("consul_services", []),
            "pr_url": plan.get("pr_url"),
            "created_at": plan.get("created_at"),
            "has_parsed_job": isinstance(plan.get("parsed_job"), dict),
            "last_outcome": outcomes.get(sid),
        }
        items.append(compact)
    return items


def execute_reversible_redeploy(
    plan: Dict[str, Any],
    consul_url: Optional[str] = None,
    health_timeout_s: int = 45,
    poll_interval_s: float = 3.0,
    snapshot_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Snapshot existing Nomad job, submit verified fix, verify Consul health, or auto-rollback."""
    ts = datetime.now(timezone.utc).isoformat()
    session_id = str(plan.get("session_id") or "manual")
    service = str(plan.get("service") or "").strip()
    changed_files = [str(p) for p in (plan.get("changed_files") or []) if str(p).strip()]

    allowed, hull_reasons = is_service_redeploy_allowed(service, changed_files)
    if not allowed:
        return {
            "timestamp": ts,
            "session_id": session_id,
            "service": service,
            "status": "blocked",
            "rolled_back": False,
            "reason": "; ".join(hull_reasons),
        }

    coherence = plan.get("coherence_check") or {}
    if not isinstance(coherence, dict) or not coherence.get("qualified"):
        reasons = coherence.get("reasons") if isinstance(coherence, dict) else None
        return {
            "timestamp": ts,
            "session_id": session_id,
            "service": service,
            "status": "blocked",
            "rolled_back": False,
            "reason": "; ".join(reasons) if reasons else "Failed coherence gate; manual PR review required.",
        }

    parsed_job = plan.get("parsed_job")
    if not isinstance(parsed_job, dict) or not parsed_job.get("ID"):
        return {
            "timestamp": ts,
            "session_id": session_id,
            "service": service,
            "status": "error",
            "rolled_back": False,
            "reason": "Redeploy plan does not contain a parsed Nomad job spec.",
        }

    job_id = str(parsed_job["ID"])
    if job_id.lower() in PROTECTED_HULL_SERVICES:
        return {
            "timestamp": ts,
            "session_id": session_id,
            "service": job_id,
            "status": "blocked",
            "rolled_back": False,
            "reason": f"Parsed job ID '{job_id}' is a protected hull service.",
        }

    # 1. Snapshot current running/dead job spec for reversible rollback
    prev_code, prev_body = nomad_request_json("GET", f"/v1/job/{job_id}")
    previous_job: Optional[Dict[str, Any]] = prev_body if prev_code == 200 and isinstance(prev_body, dict) else None
    snapshot_saved = False
    if previous_job is not None and snapshot_dir:
        try:
            os.makedirs(snapshot_dir, exist_ok=True)
            snap_path = os.path.join(snapshot_dir, f"snapshot-{job_id}-{session_id}.json")
            _atomic_write_json(snap_path, previous_job)
            snapshot_saved = True
        except OSError:
            snapshot_saved = False

    # 2. Submit updated job
    sub_code, sub_body = nomad_request_json("POST", "/v1/jobs", payload={"Job": parsed_job})
    if sub_code not in (200, 201):
        return {
            "timestamp": ts,
            "session_id": session_id,
            "service": job_id,
            "status": "submit_failed",
            "rolled_back": False,
            "snapshot_saved": snapshot_saved,
            "reason": f"Nomad job submit returned HTTP {sub_code}: {sub_body}",
        }

    eval_id = sub_body.get("EvalID") if isinstance(sub_body, dict) else None

    # 3. Poll Consul checks (plus Nomad running alloc sanity) up to health_timeout_s
    resolved_consul = (consul_url or os.getenv("CONSUL_URL", "") or "").strip()
    if not resolved_consul:
        cluster_ip = os.getenv("CONSUL_HOST", os.getenv("CLUSTER_IP", "100.64.0.1")).strip() or "100.64.0.1"
        resolved_consul = f"http://{cluster_ip}:8500"

    targets = [str(s).strip() for s in (plan.get("consul_services") or [job_id]) if str(s).strip()]
    deadline = time.monotonic() + max(1, int(health_timeout_s))
    last_health: Dict[str, str] = {}
    all_healthy = False

    while time.monotonic() < deadline:
        statuses: Dict[str, str] = {}
        ok_all = True
        for svc_name in targets:
            healthy, detail = check_consul_service_healthy(svc_name, resolved_consul)
            statuses[svc_name] = detail
            if not healthy:
                ok_all = False
        last_health = statuses
        if ok_all and statuses:
            all_healthy = True
            break
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(poll_interval_s, remaining))

    if all_healthy:
        return {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": session_id,
            "service": job_id,
            "status": "redeployed_healthy",
            "rolled_back": False,
            "snapshot_saved": snapshot_saved,
            "eval_id": eval_id,
            "health": last_health,
        }

    # 4. Bounded timeout elapsed without Consul passing -> auto-rollback if snapshot exists
    rollback_ok = False
    rollback_detail = "No prior job snapshot existed."
    if previous_job is not None:
        rb_code, rb_body = nomad_request_json("POST", "/v1/jobs", payload={"Job": previous_job})
        rollback_ok = rb_code in (200, 201)
        rollback_detail = f"HTTP {rb_code}" if rollback_ok else f"HTTP {rb_code}: {rb_body}"

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "session_id": session_id,
        "service": job_id,
        "status": "rolled_back" if rollback_ok else "rollback_failed",
        "rolled_back": rollback_ok,
        "rollback_detail": rollback_detail,
        "snapshot_saved": snapshot_saved,
        "eval_id": eval_id,
        "health": last_health,
        "reason": f"Service health did not recover within {health_timeout_s}s ({last_health}).",
    }
