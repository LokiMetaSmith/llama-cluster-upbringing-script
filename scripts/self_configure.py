#!/usr/bin/env python3
"""Runtime self-configuration for the self-improving Pi agent loop.

Probes live cluster LLM endpoints and supporting services, computes a bounded
adaptive policy from recent trajectory history, and atomically writes:
- ``<worktree_base_dir>/runtime_config.json`` (mode ``0640``)
- ``~/.pi/agent/models.json`` (mode ``0600``, only when >=1 provider responds)

Safety invariants (hard daily cap 1..10, oracle gates, Safe-Outputs limits)
are enforced monotonically downward and never relaxed. Always exits 0.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request

HARD_MAX_DAILY_RUNS = 10
HARD_MIN_DAILY_RUNS = 1

DEFAULT_ENDPOINTS_SPEC = (
    "strix-halo=http://192.168.1.229:8080/v1,"
    "cluster-local=http://100.64.0.1:8091/v1"
)
DEFAULT_WORKTREE_BASE_DIR = "/var/lib/agent-factory"
DEFAULT_PI_MODELS_PATH = os.path.expanduser("~/.pi/agent/models.json")


def _http_get_json(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 3,
) -> Tuple[Optional[int], Any]:
    """Fetch JSON over HTTP/HTTPS with strict default TLS verification."""
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = getattr(resp, "status", 200)
            if not raw.strip():
                return status, None
            return status, json.loads(raw)
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (urllib.error.URLError, json.JSONDecodeError, OSError, ValueError):
        return None, None


def _http_check_ok(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 3,
) -> bool:
    """Return True if HTTP GET completes with a 2xx status code."""
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            return 200 <= status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def probe_chat_completion(
    base_url: str,
    model_id: str,
    api_key: str = "dummy",
    timeout: int = 8,
) -> bool:
    """Probe ``<base_url>/chat/completions`` with a 1-token request using strict TLS."""
    if not base_url or not model_id:
        return False
    url = f"{base_url.strip().rstrip('/')}/chat/completions"
    body = json.dumps(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key or 'dummy'}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            return status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def parse_endpoints_spec(spec: str) -> List[Tuple[str, str]]:
    """Parse ``name=base_url,...`` specification into ``(name, normalized_url)`` pairs."""
    pairs: List[Tuple[str, str]] = []
    if not spec or not spec.strip():
        return pairs
    for raw_item in spec.split(","):
        item = raw_item.strip()
        if not item or "=" not in item:
            continue
        name, url = item.split("=", 1)
        clean_name = name.strip()
        clean_url = url.strip().rstrip("/")
        if clean_name and clean_url:
            pairs.append((clean_name, clean_url))
    return pairs


def _extract_model_priority(entry: Dict[str, Any]) -> int:
    """Rank model entries: 0=loaded, 1=status omitted, 2=unloaded/other."""
    status = entry.get("status")
    if status is None:
        return 1
    if isinstance(status, dict):
        val = str(status.get("value", "")).lower()
    else:
        val = str(status).lower()
    if val == "loaded":
        return 0
    if not val:
        return 1
    return 2


def probe_openai_models(base_url: str, timeout: int = 3) -> List[str]:
    """Query ``<base_url>/models`` and return model IDs ordered by readiness."""
    models_url = f"{base_url.rstrip('/')}/models"
    status, payload = _http_get_json(models_url, timeout=timeout)
    if status is None or status >= 400 or not isinstance(payload, dict):
        return []

    ranked: List[Tuple[int, int, str]] = []
    seen = set()
    data_list = payload.get("data")
    if isinstance(data_list, list):
        for idx, item in enumerate(data_list):
            if isinstance(item, dict):
                mid = str(item.get("id", "")).strip()
                if mid and mid not in seen:
                    seen.add(mid)
                    ranked.append((_extract_model_priority(item), idx, mid))
            elif isinstance(item, str):
                mid = item.strip()
                if mid and mid not in seen:
                    seen.add(mid)
                    ranked.append((1, idx, mid))

    models_list = payload.get("models")
    if isinstance(models_list, list):
        offset = len(ranked)
        for idx, item in enumerate(models_list):
            mid = ""
            prio = 1
            if isinstance(item, str):
                mid = item.strip()
            elif isinstance(item, dict):
                mid = str(item.get("id") or item.get("name") or "").strip()
                prio = _extract_model_priority(item)
            if mid and mid not in seen:
                seen.add(mid)
                ranked.append((prio, offset + idx, mid))

    ranked.sort(key=lambda t: (t[0], t[1]))
    return [mid for _, _, mid in ranked]


def discover_llm_providers(
    endpoints_spec: str,
    timeout: int = 3,
    api_key: str = "dummy",
) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """Probe all configured OpenAI-compatible endpoints.

    Returns ``(providers_dict, discovered_qualified_models)`` where qualified
    model identifiers use ``"<provider>/<model_id>"``.
    """
    providers: Dict[str, Dict[str, Any]] = {}
    discovered_models: List[str] = []

    for name, base_url in parse_endpoints_spec(endpoints_spec):
        model_ids = probe_openai_models(base_url, timeout=timeout)
        if not model_ids:
            continue
        models_entries = [
            {
                "id": mid,
                "name": mid,
                "reasoning": False,
                "input": ["text"],
                "contextWindow": 32768 if name != "cluster-local" else 16384,
                "maxTokens": 4096 if name != "cluster-local" else 2048,
            }
            for mid in model_ids
        ]
        providers[name] = {
            "baseUrl": base_url,
            "apiKey": api_key or "dummy",
            "api": "openai-completions",
            "models": models_entries,
        }
        for mid in model_ids:
            discovered_models.append(f"{name}/{mid}")

    return providers, discovered_models


def discover_service_capabilities(
    memory_service_url: str,
    forgejo_url: str,
    forgejo_token: str = "",
    timeout: int = 3,
) -> Dict[str, bool]:
    """Probe backing service health (memory-service, forgejo) with strict TLS."""
    mem_healthy = False
    if memory_service_url and memory_service_url.strip():
        mem_healthy = _http_check_ok(
            f"{memory_service_url.strip().rstrip('/')}/health",
            timeout=timeout,
        )

    forgejo_healthy = False
    if forgejo_url and forgejo_url.strip():
        headers: Dict[str, str] = {}
        if forgejo_token:
            headers["Authorization"] = f"token {forgejo_token}"
        clean_forgejo = forgejo_url.strip().rstrip("/")
        forgejo_healthy = _http_check_ok(
            f"{clean_forgejo}/api/v1/version",
            headers=headers,
            timeout=timeout,
        )

    return {
        "memory_service_healthy": mem_healthy,
        "forgejo_healthy": forgejo_healthy,
    }


def _parse_iso_timestamp(value: Any) -> Optional[datetime]:
    """Parse ISO-8601 timestamp string into timezone-aware UTC datetime."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_adaptive_policy(
    history_path: str,
    base_max_daily_runs: int = HARD_MAX_DAILY_RUNS,
    small_model: Optional[str] = None,
    strong_model: Optional[str] = None,
    now: Optional[datetime] = None,
    prefer_strong: bool = False,
) -> Dict[str, Any]:
    """Compute bounded execution policy from recent trajectory records."""
    try:
        clamped_base = int(base_max_daily_runs)
    except (TypeError, ValueError):
        clamped_base = HARD_MAX_DAILY_RUNS
    clamped_base = max(HARD_MIN_DAILY_RUNS, min(HARD_MAX_DAILY_RUNS, clamped_base))

    records: List[Dict[str, Any]] = []
    if history_path and os.path.exists(history_path):
        try:
            with open(history_path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict):
                        records.append(parsed)
        except OSError:
            records = []

    recent = records[-20:]
    consecutive_failures = 0
    for rec in reversed(recent):
        if rec.get("status") == "completed":
            break
        consecutive_failures += 1

    oracle_checked = 0
    oracle_passed = 0
    for rec in recent:
        if "oracle_passed" in rec and rec["oracle_passed"] is not None:
            oracle_checked += 1
            if rec["oracle_passed"] is True:
                oracle_passed += 1

    oracle_pass_rate: Optional[float] = None
    if oracle_checked > 0:
        oracle_pass_rate = oracle_passed / oracle_checked

    reference_now = now or datetime.now(timezone.utc)
    cutoff_24h = reference_now - timedelta(hours=24)
    target_failures: Dict[str, int] = {}
    for rec in records:
        if rec.get("status") == "completed":
            continue
        ts = _parse_iso_timestamp(rec.get("timestamp"))
        if ts is None or ts < cutoff_24h:
            continue
        candidate = rec.get("candidate")
        target = ""
        if isinstance(candidate, dict):
            target = str(candidate.get("target") or "").strip()
        if not target:
            target = str(rec.get("target") or "").strip()
        if target:
            target_failures[target] = target_failures.get(target, 0) + 1

    cooldown_targets = sorted(
        tgt for tgt, count in target_failures.items() if count >= 2
    )

    circuit_breaker_active = consecutive_failures >= 3 or (
        oracle_checked >= 4
        and oracle_pass_rate is not None
        and oracle_pass_rate < 0.3
    )

    if circuit_breaker_active:
        effective_max_daily_runs = min(clamped_base, 2)
    else:
        effective_max_daily_runs = clamped_base
    effective_max_daily_runs = max(
        HARD_MIN_DAILY_RUNS,
        min(HARD_MAX_DAILY_RUNS, effective_max_daily_runs),
    )

    selected_model = small_model or strong_model
    selection_reason = "default_small_model" if small_model else "fallback_strong_model"
    if not selected_model:
        selection_reason = "no_discovered_model"
    elif (consecutive_failures >= 2 or bool(cooldown_targets)) and strong_model:
        selected_model = strong_model
        selection_reason = "escalated_due_to_recent_failures"
    elif prefer_strong and strong_model:
        selected_model = strong_model
        selection_reason = "preferred_strong_model"

    return {
        "effective_max_daily_runs": effective_max_daily_runs,
        "circuit_breaker_active": circuit_breaker_active,
        "consecutive_failures": consecutive_failures,
        "oracle_checked": oracle_checked,
        "oracle_pass_rate": round(oracle_pass_rate, 3)
        if oracle_pass_rate is not None
        else None,
        "cooldown_targets": cooldown_targets,
        "selected_model": selected_model,
        "selection_reason": selection_reason,
    }


def _pick_models(
    providers: Dict[str, Dict[str, Any]],
) -> Tuple[Optional[str], Optional[str]]:
    """Select ``(small_model, strong_model)`` qualified names from discovered providers."""
    small_model: Optional[str] = None
    strong_model: Optional[str] = None

    if "cluster-local" in providers and providers["cluster-local"]["models"]:
        small_model = f"cluster-local/{providers['cluster-local']['models'][0]['id']}"

    if "strix-halo" in providers and providers["strix-halo"]["models"]:
        strong_model = f"strix-halo/{providers['strix-halo']['models'][0]['id']}"

    all_models: List[str] = []
    for pname, pcfg in providers.items():
        for entry in pcfg.get("models", []):
            all_models.append(f"{pname}/{entry['id']}")

    if small_model is None and all_models:
        small_model = all_models[0]
    if strong_model is None and all_models:
        strong_model = all_models[-1]

    return small_model, strong_model


def _write_json_atomic(path: str, payload: Dict[str, Any], mode: int) -> None:
    """Atomically write JSON file and apply POSIX permissions."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".selfcfg_", suffix=".tmp", dir=parent)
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


def run_self_configure(
    worktree_base_dir: str = DEFAULT_WORKTREE_BASE_DIR,
    pi_models_path: str = DEFAULT_PI_MODELS_PATH,
    endpoints_spec: str = DEFAULT_ENDPOINTS_SPEC,
    memory_service_url: str = "",
    forgejo_url: str = "",
    forgejo_token: str = "",
    base_max_daily_runs: int = HARD_MAX_DAILY_RUNS,
    api_key: str = "dummy",
    timeout: int = 3,
    history_file: Optional[str] = None,
    prefer_strong: bool = False,
) -> Dict[str, Any]:
    """Run live discovery, compute bounded policy, and persist runtime configs."""
    history_path = history_file or os.path.join(
        worktree_base_dir, "self_improve_history.jsonl"
    )
    providers, discovered_models = discover_llm_providers(
        endpoints_spec=endpoints_spec,
        timeout=timeout,
        api_key=api_key,
    )
    capabilities = discover_service_capabilities(
        memory_service_url=memory_service_url,
        forgejo_url=forgejo_url,
        forgejo_token=forgejo_token,
        timeout=timeout,
    )
    small_model, strong_model = _pick_models(providers)
    policy = compute_adaptive_policy(
        history_path=history_path,
        base_max_daily_runs=base_max_daily_runs,
        small_model=small_model,
        strong_model=strong_model,
        prefer_strong=prefer_strong,
    )

    selected_model = policy["selected_model"]
    if (
        selected_model == strong_model
        and strong_model
        and small_model
        and strong_model != small_model
        and "/" in strong_model
    ):
        provider_name, model_id = strong_model.split("/", 1)
        base_url = str(providers.get(provider_name, {}).get("baseUrl") or "")
        if base_url:
            strong_ok = probe_chat_completion(
                base_url,
                model_id,
                api_key=api_key,
                timeout=max(timeout, 8),
            )
            capabilities["strong_model_responsive"] = strong_ok
            if not strong_ok:
                policy["selected_model"] = small_model
                policy["selection_reason"] = "fallback_small_strong_unresponsive"

    pi_models_updated = False
    if providers:
        _write_json_atomic(pi_models_path, {"providers": providers}, mode=0o600)
        pi_models_updated = True

    runtime_config: Dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "discovered_providers": sorted(providers.keys()),
        "discovered_models": discovered_models,
        "small_model": small_model,
        "strong_model": strong_model,
        "selected_model": policy["selected_model"],
        "selection_reason": policy["selection_reason"],
        "effective_max_daily_runs": policy["effective_max_daily_runs"],
        "circuit_breaker_active": policy["circuit_breaker_active"],
        "consecutive_failures": policy["consecutive_failures"],
        "oracle_checked": policy["oracle_checked"],
        "oracle_pass_rate": policy["oracle_pass_rate"],
        "cooldown_targets": policy["cooldown_targets"],
        "capabilities": capabilities,
        "pi_models_updated": pi_models_updated,
        "pi_models_path": pi_models_path,
    }

    runtime_config_path = os.path.join(worktree_base_dir, "runtime_config.json")
    _write_json_atomic(runtime_config_path, runtime_config, mode=0o640)
    return runtime_config


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Discover live cluster endpoints and write runtime_config.json."
    )
    parser.add_argument(
        "--worktree-base-dir",
        default=os.environ.get("WORKTREE_BASE_DIR", DEFAULT_WORKTREE_BASE_DIR),
    )
    parser.add_argument(
        "--pi-models-path",
        default=os.environ.get("PI_MODELS_PATH", DEFAULT_PI_MODELS_PATH),
    )
    parser.add_argument(
        "--endpoints",
        default=os.environ.get("SELF_CONFIGURE_ENDPOINTS", DEFAULT_ENDPOINTS_SPEC),
    )
    parser.add_argument(
        "--memory-service-url",
        default=os.environ.get("MEMORY_SERVICE_URL", ""),
    )
    parser.add_argument(
        "--forgejo-url",
        default=os.environ.get("FORGEJO_URL", ""),
    )
    parser.add_argument(
        "--max-daily-runs",
        type=int,
        default=int(
            os.environ.get("AGENT_FACTORY_MAX_DAILY_RUNS", HARD_MAX_DAILY_RUNS)
        ),
    )
    parser.add_argument(
        "--history-file",
        default=os.environ.get("SELF_IMPROVE_HISTORY_FILE", ""),
    )
    parser.add_argument("--timeout", type=int, default=3)
    parser.add_argument(
        "--prefer-strong",
        action="store_true",
        default=os.environ.get("SELF_IMPROVE_PREFER_STRONG", "").strip().lower()
        in ("1", "true", "yes"),
        help="Prefer the discovered strong coding model when healthy.",
    )
    parser.add_argument("--json", action="store_true", help="Print runtime_config JSON.")

    args = parser.parse_args(argv)
    try:
        config = run_self_configure(
            worktree_base_dir=args.worktree_base_dir,
            pi_models_path=args.pi_models_path,
            endpoints_spec=args.endpoints,
            memory_service_url=args.memory_service_url,
            forgejo_url=args.forgejo_url,
            forgejo_token=os.environ.get("FORGEJO_API_TOKEN", "").strip(),
            base_max_daily_runs=args.max_daily_runs,
            api_key=os.environ.get("AGENT_API_KEY", "").strip() or "dummy",
            timeout=args.timeout,
            history_file=args.history_file.strip() or None,
            prefer_strong=args.prefer_strong,
        )
        if args.json:
            print(json.dumps(config, indent=2))
    except Exception as exc:
        print(
            json.dumps({"status": "degraded", "error": str(exc)}),
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
