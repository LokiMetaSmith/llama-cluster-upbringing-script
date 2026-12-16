"""Real MTaC (Model Training as Code) job discovery, telemetry, and live cluster evaluation."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple
import uuid

import httpx

logger = logging.getLogger(__name__)

_JOB_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{2,128}$")

EVAL_BENCHMARK_CASES: List[Dict[str, str]] = [
    {
        "task": "arithmetic_gsm",
        "prompt": "Compute (17 * 14) + 38. Reply with only the integer.",
        "kind": "contains",
        "expected": "276",
    },
    {
        "task": "json_schema",
        "prompt": 'Return valid JSON with keys "status" set to "ok" and "port" set to 8007. Reply with JSON only.',
        "kind": "json_ok_8007",
        "expected": '{"status":"ok","port":8007}',
    },
    {
        "task": "python_bugfix",
        "prompt": "In Python, what built-in module should replace undefined 'logger.info' when only 'import logging' is imported? Reply with one word.",
        "kind": "contains_ci",
        "expected": "logging",
    },
    {
        "task": "cluster_ports",
        "prompt": "What default HTTP port does HashiCorp Consul listen on? Reply with only the port number.",
        "kind": "contains",
        "expected": "8500",
    },
    {
        "task": "exact_format",
        "prompt": "Reply with the exact uppercase token: READY_OK",
        "kind": "contains",
        "expected": "READY_OK",
    },
]


def get_primary_mtac_dir() -> str:
    """Return the primary writable directory used to persist MTaC metrics."""
    configured = os.getenv("MTAC_DATA_DIR", "").strip()
    return configured or "/opt/pipecatapp/mtac_data"


def get_mtac_search_dirs() -> List[str]:
    """Return deduplicated MTaC storage directories in search priority order."""
    primary = get_primary_mtac_dir()
    dirs = [primary]
    legacy_dir = "/opt/nomad/data/mtac"
    if legacy_dir not in dirs:
        dirs.append(legacy_dir)
    return dirs


def validate_mtac_job_id(job_id: str) -> str:
    """Validate and return a safe MTaC job identifier."""
    candidate = (job_id or "").strip()
    if ".." in candidate or "/" in candidate or "\\" in candidate or not _JOB_ID_RE.match(candidate):
        raise ValueError("Invalid job ID")
    return candidate


def _extract_timestamp(entries: List[Dict[str, Any]], mtime: float) -> str:
    for item in reversed(entries):
        ts = item.get("timestamp")
        if isinstance(ts, str) and ts.strip():
            return ts.strip()
    return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()


def _summarize_telemetry(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    stage = "sft"
    model: Optional[str] = None
    provider: Optional[str] = None
    endpoint: Optional[str] = None
    final_loss: Optional[float] = None
    accuracy: Optional[float] = None
    latencies: List[float] = []
    eval_summary: Optional[Dict[str, Any]] = None
    has_error = False

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("model"), str):
            model = entry["model"]
        if isinstance(entry.get("provider"), str):
            provider = entry["provider"]
        if isinstance(entry.get("endpoint"), str):
            endpoint = entry["endpoint"]
        if entry.get("error"):
            has_error = True
        loss_val = entry.get("loss")
        if isinstance(loss_val, (int, float)):
            final_loss = float(loss_val)
        lat_val = entry.get("latency_ms")
        if isinstance(lat_val, (int, float)):
            latencies.append(float(lat_val))
        acc_val = entry.get("cumulative_accuracy")
        if isinstance(acc_val, (int, float)):
            accuracy = float(acc_val)
        if entry.get("stage") in ("eval", "eval_step"):
            stage = "eval"
        if entry.get("stage") == "eval":
            results = entry.get("results")
            if isinstance(results, dict):
                eval_summary = results
                if isinstance(results.get("accuracy"), (int, float)):
                    accuracy = float(results["accuracy"])
                if isinstance(results.get("avg_latency_ms"), (int, float)):
                    latencies = [float(results["avg_latency_ms"])]

    avg_latency_ms = round(sum(latencies) / len(latencies), 1) if latencies else None
    return {
        "stage": stage,
        "model": model,
        "provider": provider,
        "endpoint": endpoint,
        "entries": len(entries),
        "final_loss": round(final_loss, 4) if final_loss is not None else None,
        "accuracy": round(accuracy, 4) if accuracy is not None else None,
        "avg_latency_ms": avg_latency_ms,
        "has_error": has_error,
        "eval_results": eval_summary,
    }


def _parse_metrics_file(metrics_file: str) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    with open(metrics_file, "r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                entries.append(parsed)
    return entries


def read_mtac_telemetry(job_id: str) -> Optional[Dict[str, Any]]:
    """Read and summarize `metrics.jsonl` for a specific MTaC job."""
    safe_id = validate_mtac_job_id(job_id)
    for base_dir in get_mtac_search_dirs():
        metrics_file = os.path.join(base_dir, safe_id, "metrics.jsonl")
        if os.path.isfile(metrics_file):
            entries = _parse_metrics_file(metrics_file)
            return {
                "job_id": safe_id,
                "metrics_file": metrics_file,
                "telemetry": entries,
                "summary": _summarize_telemetry(entries),
            }
    return None


def list_mtac_jobs(nomad_jobs: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Discover recorded disk telemetry runs and active/past MTaC Nomad jobs."""
    jobs_by_id: Dict[str, Dict[str, Any]] = {}

    for base_dir in get_mtac_search_dirs():
        if not os.path.isdir(base_dir):
            continue
        try:
            subdirs = sorted(os.listdir(base_dir))
        except OSError:
            continue
        for entry_name in subdirs:
            try:
                safe_id = validate_mtac_job_id(entry_name)
            except ValueError:
                continue
            metrics_file = os.path.join(base_dir, safe_id, "metrics.jsonl")
            if not os.path.isfile(metrics_file) or safe_id in jobs_by_id:
                continue
            try:
                mtime = os.path.getmtime(metrics_file)
                entries = _parse_metrics_file(metrics_file)
            except OSError:
                continue
            summary = _summarize_telemetry(entries)
            status = "failed" if summary["has_error"] and summary["entries"] == 1 else "completed"
            jobs_by_id[safe_id] = {
                "job_id": safe_id,
                "stage": summary["stage"],
                "model": summary["model"],
                "provider": summary["provider"],
                "endpoint": summary["endpoint"],
                "status": status,
                "entries": summary["entries"],
                "final_loss": summary["final_loss"],
                "accuracy": summary["accuracy"],
                "avg_latency_ms": summary["avg_latency_ms"],
                "updated_at": _extract_timestamp(entries, mtime),
                "source": "disk",
                "nomad_status": None,
            }

    for njob in nomad_jobs or []:
        if not isinstance(njob, dict):
            continue
        jid = str(njob.get("ID") or "").strip()
        if not jid.startswith("mtac-"):
            continue
        nomad_status = str(njob.get("Status") or "unknown")
        if jid in jobs_by_id:
            jobs_by_id[jid]["nomad_status"] = nomad_status
            if nomad_status == "running":
                jobs_by_id[jid]["status"] = "running"
            continue
        stage = "eval" if "-eval-" in jid else ("rl" if "-rl-" in jid else "sft")
        submit_ns = njob.get("SubmitTime")
        updated_at = (
            datetime.fromtimestamp(float(submit_ns) / 1e9, tz=timezone.utc).isoformat()
            if isinstance(submit_ns, (int, float)) and submit_ns > 0
            else datetime.now(timezone.utc).isoformat()
        )
        jobs_by_id[jid] = {
            "job_id": jid,
            "stage": stage,
            "model": None,
            "provider": "nomad",
            "endpoint": None,
            "status": nomad_status,
            "entries": 0,
            "final_loss": None,
            "accuracy": None,
            "avg_latency_ms": None,
            "updated_at": updated_at,
            "source": "nomad",
            "nomad_status": nomad_status,
        }

    return sorted(jobs_by_id.values(), key=lambda j: str(j.get("updated_at") or ""), reverse=True)


def get_configured_eval_endpoints() -> List[Dict[str, str]]:
    """Return the server-side SSRF-safe allowlist of OpenAI-compatible eval endpoints."""
    raw = os.getenv("MTAC_EVAL_ENDPOINTS", "").strip()
    endpoints: List[Dict[str, str]] = []
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict) and item.get("base_url"):
                        url = str(item["base_url"]).strip().rstrip("/")
                        if url.startswith(("http://", "https://")):
                            endpoints.append(
                                {
                                    "provider": str(item.get("provider") or url),
                                    "base_url": url,
                                }
                            )
                if endpoints:
                    return endpoints
        except json.JSONDecodeError:
            for part in raw.split(","):
                part = part.strip().rstrip("/")
                if part.startswith(("http://", "https://")):
                    endpoints.append({"provider": part, "base_url": part})
            if endpoints:
                return endpoints

    cluster_ip = os.getenv("CLUSTER_IP", "100.64.0.1").strip() or "100.64.0.1"
    return [
        {"provider": "cluster-local", "base_url": f"http://{cluster_ip}:8091/v1"},
        {"provider": "strix-halo", "base_url": "http://192.168.1.229:8080/v1"},
    ]


def _parse_models_payload(payload: Any) -> List[str]:
    if not isinstance(payload, dict):
        return []
    models: List[str] = []
    if isinstance(payload.get("data"), list):
        for item in payload["data"]:
            if isinstance(item, dict) and item.get("id"):
                models.append(str(item["id"]))
    elif isinstance(payload.get("models"), list):
        for item in payload["models"]:
            if isinstance(item, dict):
                mid = item.get("id") or item.get("model") or item.get("name")
                if mid:
                    models.append(str(mid))
    return models


async def discover_live_eval_targets(timeout: float = 2.0) -> List[Dict[str, Any]]:
    """Probe allowlisted cluster LLM endpoints and return live selectable model targets."""
    endpoints = get_configured_eval_endpoints()
    targets: List[Dict[str, Any]] = []

    async with httpx.AsyncClient(timeout=timeout) as client:
        for ep in endpoints:
            base_url = ep["base_url"]
            provider = ep["provider"]
            try:
                resp = await client.get(f"{base_url}/models")
                if resp.status_code != 200:
                    continue
                for model_id in _parse_models_payload(resp.json()):
                    targets.append(
                        {
                            "provider": provider,
                            "base_url": base_url,
                            "model": model_id,
                        }
                    )
                    if len(targets) >= 30:
                        return targets
            except Exception as exc:
                logger.debug(f"Live MTaC target discovery skipped {base_url}: {exc}")
                continue
    return targets


def _resolve_allowlisted_endpoint(
    provider: Optional[str], base_url: Optional[str]
) -> Tuple[str, str]:
    endpoints = get_configured_eval_endpoints()
    normalized_url = (base_url or "").strip().rstrip("/") or None
    normalized_provider = (provider or "").strip() or None

    for ep in endpoints:
        if normalized_url and ep["base_url"].rstrip("/") == normalized_url:
            if not normalized_provider or ep["provider"] == normalized_provider:
                return ep["provider"], ep["base_url"]
        elif normalized_provider and not normalized_url and ep["provider"] == normalized_provider:
            return ep["provider"], ep["base_url"]

    raise ValueError(
        "Requested eval endpoint is not in the configured cluster allowlist."
    )


def _evaluate_case_answer(case: Dict[str, str], answer_text: str) -> bool:
    kind = case["kind"]
    expected = case["expected"]
    text = (answer_text or "").strip()

    if kind == "contains":
        return expected in text
    if kind == "contains_ci":
        return expected.lower() in text.lower()
    if kind == "json_ok_8007":
        match = re.search(r"\{[^{}]*\}", text, flags=re.DOTALL)
        if not match:
            return False
        try:
            obj = json.loads(match.group(0))
            return isinstance(obj, dict) and obj.get("status") == "ok" and int(obj.get("port", -1)) == 8007
        except (ValueError, TypeError):
            return False
    return False


async def run_live_model_eval(
    model: Optional[str] = None,
    provider: Optional[str] = None,
    base_url: Optional[str] = None,
    timeout: float = 30.0,
) -> Dict[str, Any]:
    """Run a live deterministic 5-prompt cluster benchmark against a real LLM endpoint."""
    resolved_model = (model or "").strip()
    if base_url or provider:
        resolved_provider, resolved_base_url = _resolve_allowlisted_endpoint(provider, base_url)
    else:
        targets = await discover_live_eval_targets(timeout=3.0)
        if not targets:
            raise RuntimeError("No live cluster LLM eval targets are currently reachable.")
        resolved_provider = str(targets[0]["provider"])
        resolved_base_url = str(targets[0]["base_url"])
        if not resolved_model:
            resolved_model = str(targets[0]["model"])

    if not resolved_model:
        targets = await discover_live_eval_targets(timeout=3.0)
        matching = [t for t in targets if t["base_url"].rstrip("/") == resolved_base_url.rstrip("/")]
        if not matching:
            raise RuntimeError(f"No live models reported by {resolved_base_url}.")
        resolved_model = str(matching[0]["model"])

    job_id = (
        f"mtac-eval-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-"
        f"{uuid.uuid4().hex[:6]}"
    )
    job_dir = os.path.join(get_primary_mtac_dir(), job_id)
    os.makedirs(job_dir, exist_ok=True)
    metrics_file = os.path.join(job_dir, "metrics.jsonl")

    entries: List[Dict[str, Any]] = []
    passed_count = 0
    latencies: List[float] = []
    tps_values: List[float] = []
    per_task: Dict[str, Dict[str, Any]] = {}

    async with httpx.AsyncClient(timeout=timeout) as client:
        for idx, case in enumerate(EVAL_BENCHMARK_CASES, start=1):
            t0 = time.monotonic()
            answer_text = ""
            error_msg: Optional[str] = None
            completion_tokens = 0
            try:
                resp = await client.post(
                    f"{resolved_base_url}/chat/completions",
                    json={
                        "model": resolved_model,
                        "messages": [{"role": "user", "content": case["prompt"]}],
                        "temperature": 0.0,
                        "max_tokens": 96,
                    },
                )
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                if resp.status_code != 200:
                    error_msg = f"HTTP {resp.status_code}: {resp.text[:160]}"
                    passed = False
                else:
                    body = resp.json()
                    choices = body.get("choices") or []
                    if choices and isinstance(choices[0], dict):
                        msg = choices[0].get("message") or {}
                        answer_text = str(msg.get("content") or choices[0].get("text") or "")
                    usage = body.get("usage") or {}
                    completion_tokens = int(usage.get("completion_tokens") or 0)
                    passed = _evaluate_case_answer(case, answer_text)
            except Exception as exc:
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                error_msg = str(exc)
                passed = False

            if passed:
                passed_count += 1
            latencies.append(elapsed_ms)
            tps = round(completion_tokens / (elapsed_ms / 1000.0), 1) if completion_tokens > 0 and elapsed_ms > 0 else None
            if tps is not None:
                tps_values.append(tps)

            cum_acc = round(passed_count / idx, 4)
            step_entry: Dict[str, Any] = {
                "step": idx,
                "stage": "eval_step",
                "task": case["task"],
                "model": resolved_model,
                "provider": resolved_provider,
                "passed": passed,
                "score": 1.0 if passed else 0.0,
                "cumulative_accuracy": cum_acc,
                "loss": round(1.0 - cum_acc, 4),
                "latency_ms": round(elapsed_ms, 1),
                "completion_tokens": completion_tokens,
                "tokens_per_sec": tps,
                "response_preview": answer_text.strip()[:120],
                "error": error_msg,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            entries.append(step_entry)
            per_task[case["task"]] = {
                "passed": passed,
                "latency_ms": step_entry["latency_ms"],
                "response_preview": step_entry["response_preview"],
                "error": error_msg,
            }
            with open(metrics_file, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(step_entry) + "\n")

    total_cases = len(EVAL_BENCHMARK_CASES)
    final_accuracy = round(passed_count / total_cases, 4) if total_cases else 0.0
    avg_latency_ms = round(sum(latencies) / len(latencies), 1) if latencies else None
    avg_tps = round(sum(tps_values) / len(tps_values), 1) if tps_values else None

    summary_entry: Dict[str, Any] = {
        "stage": "eval",
        "task": "cluster_live_benchmark",
        "model": resolved_model,
        "provider": resolved_provider,
        "endpoint": resolved_base_url,
        "results": {
            "accuracy": final_accuracy,
            "passed": passed_count,
            "total": total_cases,
            "avg_latency_ms": avg_latency_ms,
            "avg_tokens_per_sec": avg_tps,
            "per_task": per_task,
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    entries.append(summary_entry)
    with open(metrics_file, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(summary_entry) + "\n")

    return {
        "job_id": job_id,
        "status": "completed",
        "metrics_file": metrics_file,
        "telemetry": entries,
        "summary": _summarize_telemetry(entries),
    }
