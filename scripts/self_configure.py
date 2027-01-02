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
import re
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request

HARD_MAX_DAILY_RUNS = 10
HARD_MIN_DAILY_RUNS = 1
HARD_MAX_STRONG_PROBES = 6

SUCCESS_STATUSES = frozenset({"completed", "verified", "pr_opened", "healthy_noop", "redeployed_healthy"})
NEUTRAL_STATUSES = frozenset({"rate_limited", "dry_run", "no_changes", "wip_limit_reached", "deferred_no_capable_model"})
ORACLE_UNCHECKED_STATUSES = frozenset({"no_changes", "pi_failed", "rate_limited", "healthy_noop", "wip_limit_reached", "deferred_no_capable_model"})

DEFAULT_ENDPOINTS_SPEC = (
    "strix-halo-compact=http://192.168.1.229:8090/v1,"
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


def _llama_server_origin(base_url: str) -> str:
    clean = base_url.strip().rstrip("/")
    if clean.endswith("/v1"):
        return clean[:-3]
    return clean


def probe_model_slot_busy(
    base_url: str,
    model_id: str,
    timeout: int = 2,
) -> Optional[bool]:
    """Return True if all llama.cpp slots for ``model_id`` are busy, False if idle, None if unknown."""
    if not base_url or not model_id:
        return None
    origin = _llama_server_origin(base_url)
    query = urllib.parse.quote(model_id, safe="")
    status, payload = _http_get_json(f"{origin}/slots?model={query}", timeout=timeout)
    if status != 200 or not isinstance(payload, list) or not payload:
        return None
    slot_dicts = [entry for entry in payload if isinstance(entry, dict)]
    if not slot_dicts:
        return None
    if any(entry.get("is_processing") is False for entry in slot_dicts):
        return False
    if all(entry.get("is_processing") is True for entry in slot_dicts):
        return True
    return None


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
    """Rank model entries: 0=loaded, 1=sleeping, 2=status omitted, 3=unloaded/other."""
    status = entry.get("status")
    if status is None:
        return 2
    if isinstance(status, dict):
        val = str(status.get("value", "")).lower()
    else:
        val = str(status).lower()
    if val == "loaded":
        return 0
    if val == "sleeping":
        return 1
    if not val:
        return 2
    return 3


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
            prio = _extract_model_priority({})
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
        status = str(rec.get("status") or "").strip().lower()
        if status in SUCCESS_STATUSES:
            break
        if status in NEUTRAL_STATUSES:
            continue
        consecutive_failures += 1

    oracle_checked = 0
    oracle_passed = 0
    for rec in recent:
        status = str(rec.get("status") or "").strip().lower()
        if status in ORACLE_UNCHECKED_STATUSES:
            continue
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
        status = str(rec.get("status") or "").strip().lower()
        if status in SUCCESS_STATUSES or status in {"rate_limited", "dry_run", "deferred_no_capable_model"}:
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


_FAST_MID_MODEL_RE = re.compile(r"(?<![0-9.])(?:4b|e2b|7b|8b)(?![a-z0-9])")
_TINY_NON_TOOL_MODEL_RE = re.compile(r"(?<![a-z0-9.])(?:0\.8b|1\.2b|1\.5b|1b|2b)(?![a-z0-9])")


def _is_fast_mid_model(model_id: str) -> bool:
    return bool(_FAST_MID_MODEL_RE.search(model_id.lower()))


def _is_tiny_non_tool_model(model_id: str) -> bool:
    return bool(_TINY_NON_TOOL_MODEL_RE.search(model_id.lower()))


def _is_non_coding_utility_model(model_id: str) -> bool:
    lower = model_id.lower()
    return any(tok in lower for tok in ("bge-", "embed", "rerank", "whisper", "0.8b"))


def _coding_model_rank(model_id: str) -> Tuple[int, int, str]:
    """Rank candidate coding models by family suitability and quantization speed."""
    lower = model_id.lower()
    if any(tok in lower for tok in ("devstral", "coder", "codestral")):
        family_rank = 0
    elif any(tok in lower for tok in ("qwen4", "qwen3.6", "qwen3.5", "qwen3", "deepseek")):
        family_rank = 1
    elif any(tok in lower for tok in ("gemma-4", "gemma4")):
        family_rank = 2
    else:
        family_rank = 3

    if any(tok in lower for tok in ("q4_k", "iq4")):
        quant_rank = 0
    elif any(tok in lower for tok in ("q6", "q5")):
        quant_rank = 1
    elif "q8" in lower:
        quant_rank = 2
    elif any(tok in lower for tok in ("bf16", "f16")):
        quant_rank = 3
    else:
        quant_rank = 1

    return family_rank, quant_rank, lower


def _rank_strong_candidates(
    providers: Dict[str, Dict[str, Any]],
    primary_strong: Optional[str],
    max_candidates: int = 5,
) -> List[str]:
    """Return ordered strong candidates, keeping fast 4B/E2B GPU fallbacks before CPU 1.2B."""
    try:
        cap = max(1, min(HARD_MAX_STRONG_PROBES, int(max_candidates)))
    except (TypeError, ValueError):
        cap = 5

    ordered: List[str] = []
    seen = set()
    if primary_strong and "/" in primary_strong:
        ordered.append(primary_strong)
        seen.add(primary_strong)

    if "strix-halo-compact" in providers and providers["strix-halo-compact"].get("models"):
        provider_items = [("strix-halo-compact", providers["strix-halo-compact"])]
    elif "strix-halo" in providers and providers["strix-halo"].get("models"):
        provider_items = [("strix-halo", providers["strix-halo"])]
    else:
        provider_items = [
            (pname, pcfg)
            for pname, pcfg in providers.items()
            if pname != "cluster-local"
        ]

    large_secondary: List[Tuple[Tuple[int, int, str], int, str]] = []
    fast_mid_secondary: List[Tuple[Tuple[int, int, str], int, str]] = []
    idx_counter = 0
    for pname, pcfg in provider_items:
        for entry in pcfg.get("models", []):
            mid = str(entry.get("id") or "").strip()
            if not mid or _is_non_coding_utility_model(mid):
                continue
            qname = f"{pname}/{mid}"
            if qname in seen:
                continue
            seen.add(qname)
            row = (_coding_model_rank(mid), idx_counter, qname)
            if _is_fast_mid_model(mid):
                fast_mid_secondary.append(row)
            else:
                large_secondary.append(row)
            idx_counter += 1

    large_secondary.sort(key=lambda item: (item[0], item[1]))
    fast_mid_secondary.sort(key=lambda item: (item[0], item[1]))

    reserved_fast = min(2, len(fast_mid_secondary)) if cap >= 4 else 0
    large_slots = max(0, cap - len(ordered) - reserved_fast)
    for _, _, qname in large_secondary[:large_slots]:
        ordered.append(qname)
    for _, _, qname in fast_mid_secondary:
        if len(ordered) >= cap:
            break
        ordered.append(qname)
    for _, _, qname in large_secondary[large_slots:]:
        if len(ordered) >= cap:
            break
        ordered.append(qname)

    return ordered[:cap]


def _pick_models(
    providers: Dict[str, Dict[str, Any]],
) -> Tuple[Optional[str], Optional[str]]:
    """Select ``(small_model, strong_model)`` qualified names from discovered providers."""
    small_model: Optional[str] = None
    strong_model: Optional[str] = None

    if "cluster-local" in providers and providers["cluster-local"]["models"]:
        small_model = f"cluster-local/{providers['cluster-local']['models'][0]['id']}"

    if "strix-halo-compact" in providers and providers["strix-halo-compact"]["models"]:
        strong_model = f"strix-halo-compact/{providers['strix-halo-compact']['models'][0]['id']}"
    elif "strix-halo" in providers and providers["strix-halo"]["models"]:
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
    max_strong_probes: int = 5,
    auto_redeploy: Optional[bool] = None,
    max_open_prs: Optional[int] = None,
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

    probed_strong_models: List[Dict[str, str]] = []
    selected_model = policy["selected_model"]
    if (
        selected_model == strong_model
        and strong_model
        and small_model
        and strong_model != small_model
        and "/" in strong_model
    ):
        candidates = _rank_strong_candidates(
            providers,
            strong_model,
            max_candidates=max_strong_probes,
        )
        matched_strong: Optional[str] = None
        for cand in candidates:
            provider_name, model_id = cand.split("/", 1)
            base_url = str(providers.get(provider_name, {}).get("baseUrl") or "")
            if not base_url:
                continue
            slot_busy = probe_model_slot_busy(
                base_url,
                model_id,
                timeout=min(timeout, 2),
            )
            if slot_busy is True:
                probed_strong_models.append({"model": cand, "status": "busy"})
                continue
            probe_timeout = max(timeout, 25) if _is_fast_mid_model(model_id) else max(timeout, 20)
            ok = probe_chat_completion(
                base_url,
                model_id,
                api_key=api_key,
                timeout=probe_timeout,
            )
            if ok:
                probed_strong_models.append({"model": cand, "status": "ok"})
                matched_strong = cand
                break
            probed_strong_models.append({"model": cand, "status": "unresponsive"})

        if matched_strong is not None:
            capabilities["strong_model_responsive"] = True
            policy["selected_model"] = matched_strong
            if matched_strong != strong_model:
                policy["selection_reason"] = "fallback_secondary_strong_model"
        elif probed_strong_models:
            capabilities["strong_model_responsive"] = False
            policy["selected_model"] = small_model
            policy["selection_reason"] = "fallback_small_strong_unresponsive"

    pi_models_updated = False
    if providers:
        _write_json_atomic(pi_models_path, {"providers": providers}, mode=0o600)
        pi_models_updated = True

    resolved_auto_redeploy = (
        auto_redeploy
        if auto_redeploy is not None
        else os.environ.get("SELF_IMPROVE_AUTO_REDEPLOY", "false").strip().lower()
        in ("1", "true", "yes")
    )
    try:
        resolved_max_open_prs = max(
            1,
            min(
                10,
                int(
                    max_open_prs
                    if max_open_prs is not None
                    else os.environ.get("SELF_IMPROVE_MAX_OPEN_PRS", "3")
                ),
            ),
        )
    except (TypeError, ValueError):
        resolved_max_open_prs = 3

    runtime_config: Dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "discovered_providers": sorted(providers.keys()),
        "discovered_models": discovered_models,
        "small_model": small_model,
        "strong_model": strong_model,
        "selected_model": policy["selected_model"],
        "selection_reason": policy["selection_reason"],
        "tool_capable": bool(
            policy["selected_model"]
            and not _is_tiny_non_tool_model(str(policy["selected_model"]))
            and policy["selection_reason"] != "fallback_small_strong_unresponsive"
        ),
        "probed_strong_models": probed_strong_models,
        "effective_max_daily_runs": policy["effective_max_daily_runs"],
        "auto_redeploy": resolved_auto_redeploy,
        "max_open_prs": resolved_max_open_prs,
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
    parser.add_argument(
        "--max-strong-probes",
        type=int,
        default=int(os.environ.get("SELF_CONFIGURE_MAX_STRONG_PROBES", "5")),
        help="Maximum candidate strong models to probe before falling back.",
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
            forgejo_token=_resolve_forgejo_token(),
            base_max_daily_runs=args.max_daily_runs,
            api_key=os.environ.get("AGENT_API_KEY", "").strip() or "dummy",
            timeout=args.timeout,
            history_file=args.history_file.strip() or None,
            prefer_strong=args.prefer_strong,
            max_strong_probes=args.max_strong_probes,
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
