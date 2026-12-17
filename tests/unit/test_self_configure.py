"""Unit tests for scripts/self_configure.py and Safe-Outputs health deferral."""

from datetime import datetime, timedelta, timezone
import json
import os
import stat
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../scripts")))

import safe_outputs_executor
import self_configure


def test_parse_endpoints_spec():
    spec = " strix-halo = http://192.168.1.229:8080/v1/ , broken-entry , cluster-local=http://100.64.0.1:8091/v1 "
    assert self_configure.parse_endpoints_spec(spec) == [
        ("strix-halo", "http://192.168.1.229:8080/v1"),
        ("cluster-local", "http://100.64.0.1:8091/v1"),
    ]


def test_probe_openai_models_orders_loaded_first():
    payload = {
        "object": "list",
        "data": [
            {"id": "unloaded-a", "status": {"value": "unloaded"}},
            {"id": "loaded-b", "status": {"value": "loaded"}},
            {"id": "implicit-c"},
        ],
        "models": ["smol-fallback", "loaded-b"],
    }
    with patch.object(self_configure, "_http_get_json", return_value=(200, payload)):
        models = self_configure.probe_openai_models("http://192.168.1.229:8080/v1")

    assert models == ["loaded-b", "implicit-c", "smol-fallback", "unloaded-a"]


def test_compute_adaptive_policy_clamps_circuit_breaker_and_cooldown(tmp_path):
    history_path = tmp_path / "self_improve_history.jsonl"
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
    records = [
        # Old failure (> 24h ago) should NOT trigger 24h cooldown
        {
            "timestamp": (now - timedelta(hours=30)).isoformat(),
            "status": "failed",
            "candidate": {"target": "old-job"},
            "oracle_passed": True,
        },
        # Three consecutive recent failures, including two on nomad_job 'memory-service'
        {
            "timestamp": (now - timedelta(hours=4)).isoformat(),
            "status": "failed",
            "candidate": {"target": "memory-service"},
            "oracle_passed": False,
        },
        {
            "timestamp": (now - timedelta(hours=2)).isoformat(),
            "status": "failed",
            "candidate": {"target": "memory-service"},
            "oracle_passed": False,
        },
        {
            "timestamp": (now - timedelta(hours=1)).isoformat(),
            "status": "oracle_failed",
            "candidate": {"target": "other-svc"},
            "oracle_passed": False,
        },
        {
            "timestamp": (now - timedelta(minutes=30)).isoformat(),
            "status": "failed",
            "candidate": {"target": "third-svc"},
            "oracle_passed": False,
        },
    ]
    history_path.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
    )

    policy = self_configure.compute_adaptive_policy(
        str(history_path),
        base_max_daily_runs=99,  # Must be clamped down to <= 10, then circuit-breaker <= 2
        small_model="cluster-local/LFM2.5-1.2B",
        strong_model="strix-halo/Qwen4-35B-A3B-UD-Q4_K_XL",
        now=now,
    )

    assert policy["circuit_breaker_active"] is True
    assert policy["effective_max_daily_runs"] == 2
    assert policy["cooldown_targets"] == ["memory-service"]
    assert policy["selected_model"] == "strix-halo/Qwen4-35B-A3B-UD-Q4_K_XL"
    assert policy["selection_reason"] == "escalated_due_to_recent_failures"


def test_compute_adaptive_policy_healthy_uses_small_model(tmp_path):
    history_path = tmp_path / "self_improve_history.jsonl"
    history_path.write_text(
        json.dumps(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "status": "completed",
                "candidate": {"target": "nomad-job"},
                "oracle_passed": True,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    policy = self_configure.compute_adaptive_policy(
        str(history_path),
        base_max_daily_runs=8,
        small_model="cluster-local/LFM2.5-1.2B",
        strong_model="strix-halo/Qwen4-35B-A3B-UD-Q4_K_XL",
    )

    assert policy["circuit_breaker_active"] is False
    assert policy["effective_max_daily_runs"] == 8
    assert policy["cooldown_targets"] == []
    assert policy["selected_model"] == "cluster-local/LFM2.5-1.2B"


def test_run_self_configure_writes_atomic_files_with_permissions(tmp_path):
    base_dir = tmp_path / "agent-factory"
    pi_models = tmp_path / "home" / ".pi" / "agent" / "models.json"

    def fake_get(url, headers=None, timeout=3):
        if "8080/v1/models" in url:
            return 200, {"data": [{"id": "Qwen4-35B-A3B-UD-Q4_K_XL", "status": {"value": "loaded"}}]}
        if "8091/v1/models" in url:
            return 200, {"models": ["LFM2.5-1.2B"]}
        return None, None

    def fake_ok(url, headers=None, timeout=3):
        return "/health" in url

    with (
        patch.object(self_configure, "_http_get_json", side_effect=fake_get),
        patch.object(self_configure, "_http_check_ok", side_effect=fake_ok),
    ):
        cfg = self_configure.run_self_configure(
            worktree_base_dir=str(base_dir),
            pi_models_path=str(pi_models),
            endpoints_spec="strix-halo=http://192.168.1.229:8080/v1,cluster-local=http://100.64.0.1:8091/v1",
            memory_service_url="http://127.0.0.1:8000",
            forgejo_url="http://127.0.0.1:3002",
        )

    runtime_file = base_dir / "runtime_config.json"
    assert runtime_file.exists()
    assert pi_models.exists()
    assert stat.S_IMODE(runtime_file.stat().st_mode) == 0o640
    assert stat.S_IMODE(pi_models.stat().st_mode) == 0o600
    assert cfg["pi_models_updated"] is True
    assert cfg["capabilities"] == {
        "memory_service_healthy": True,
        "forgejo_healthy": False,
    }
    models_data = json.loads(pi_models.read_text(encoding="utf-8"))
    assert "strix-halo" in models_data["providers"]
    assert "cluster-local" in models_data["providers"]


def test_run_self_configure_preserves_models_json_when_no_providers(tmp_path):
    base_dir = tmp_path / "agent-factory"
    pi_models = tmp_path / "models.json"
    original_content = '{"providers": {"existing": {}}}\n'
    pi_models.write_text(original_content, encoding="utf-8")

    with (
        patch.object(self_configure, "_http_get_json", return_value=(None, None)),
        patch.object(self_configure, "_http_check_ok", return_value=False),
    ):
        cfg = self_configure.run_self_configure(
            worktree_base_dir=str(base_dir),
            pi_models_path=str(pi_models),
        )

    assert cfg["pi_models_updated"] is False
    assert cfg["discovered_providers"] == []
    assert pi_models.read_text(encoding="utf-8") == original_content


def test_main_always_exits_zero_on_unexpected_exception():
    with patch.object(self_configure, "run_self_configure", side_effect=RuntimeError("boom")):
        rc = self_configure.main([])
    assert rc == 0


def test_safe_outputs_defers_promote_memory_when_service_unhealthy(tmp_path):
    base_dir = tmp_path / "agent-factory"
    intents_dir = base_dir / "intents"
    intents_dir.mkdir(parents=True)
    (base_dir / "runtime_config.json").write_text(
        json.dumps({"capabilities": {"memory_service_healthy": False}}),
        encoding="utf-8",
    )
    manifest = {
        "schema_version": "1.0",
        "session_id": "0123456789abcdef",
        "repo_slug": "LokiMetaSmith/llama-cluster-upbringing-script",
        "issue_number": 12,
        "stage": "research",
        "limits": {"max_issues": 3, "max_prs": 1},
        "intents": [
            {
                "action": "promote_memory",
                "target": "memory_service",
                "content": "Weekly reflection summary body",
            }
        ],
    }
    (intents_dir / "meta.json").write_text(json.dumps(manifest), encoding="utf-8")

    res = safe_outputs_executor.sweep_intents_dir(
        str(intents_dir),
        apply=True,
        memory_service_url="http://127.0.0.1:8000",
    )

    assert res["passed"] is True
    assert res["processed"] == 1
    assert res["rejected"] == 0
    assert res["results"][0]["executed"] == [
        {
            "action": "promote_memory",
            "target": "memory_service",
            "status": "deferred_service_unhealthy",
        }
    ]


def test_compute_adaptive_policy_prefer_strong_when_healthy(tmp_path):
    history_path = tmp_path / "self_improve_history.jsonl"
    history_path.write_text("", encoding="utf-8")

    policy_strong = self_configure.compute_adaptive_policy(
        str(history_path),
        small_model="cluster-local/LFM2.5-1.2B",
        strong_model="strix-halo/Qwen4-35B-A3B-UD-Q4_K_XL",
        prefer_strong=True,
    )
    assert policy_strong["selected_model"] == "strix-halo/Qwen4-35B-A3B-UD-Q4_K_XL"
    assert policy_strong["selection_reason"] == "preferred_strong_model"

    policy_fallback = self_configure.compute_adaptive_policy(
        str(history_path),
        small_model="cluster-local/LFM2.5-1.2B",
        strong_model=None,
        prefer_strong=True,
    )
    assert policy_fallback["selected_model"] == "cluster-local/LFM2.5-1.2B"
    assert policy_fallback["selection_reason"] == "default_small_model"


def test_discover_service_capabilities_requires_forgejo_api_version():
    def fake_ok(url, headers=None, timeout=3):
        return "/api/v1/version" not in url

    with patch.object(self_configure, "_http_check_ok", side_effect=fake_ok):
        caps = self_configure.discover_service_capabilities(
            memory_service_url="http://127.0.0.1:8000",
            forgejo_url="http://127.0.0.1:3002",
        )
    assert caps["memory_service_healthy"] is True
    assert caps["forgejo_healthy"] is False


def test_run_self_configure_probes_strong_model_and_falls_back_when_unresponsive(tmp_path):
    def fake_get(url, headers=None, timeout=3):
        if "8080/v1/models" in url:
            return 200, {"data": [{"id": "Qwen4-35B-A3B-UD-Q4_K_XL", "status": {"value": "loaded"}}]}
        if "8091/v1/models" in url:
            return 200, {"models": ["LFM2.5-1.2B"]}
        return None, None

    endpoints = "strix-halo=http://192.168.1.229:8080/v1,cluster-local=http://100.64.0.1:8091/v1"
    with (
        patch.object(self_configure, "_http_get_json", side_effect=fake_get),
        patch.object(self_configure, "_http_check_ok", return_value=True),
        patch.object(self_configure, "probe_chat_completion", return_value=False),
    ):
        cfg_fallback = self_configure.run_self_configure(
            worktree_base_dir=str(tmp_path / "af1"),
            pi_models_path=str(tmp_path / "m1.json"),
            endpoints_spec=endpoints,
            prefer_strong=True,
        )
    assert cfg_fallback["capabilities"]["strong_model_responsive"] is False
    assert cfg_fallback["selected_model"] == "cluster-local/LFM2.5-1.2B"
    assert cfg_fallback["selection_reason"] == "fallback_small_strong_unresponsive"

    with (
        patch.object(self_configure, "_http_get_json", side_effect=fake_get),
        patch.object(self_configure, "_http_check_ok", return_value=True),
        patch.object(self_configure, "probe_chat_completion", return_value=True),
    ):
        cfg_ok = self_configure.run_self_configure(
            worktree_base_dir=str(tmp_path / "af2"),
            pi_models_path=str(tmp_path / "m2.json"),
            endpoints_spec=endpoints,
            prefer_strong=True,
        )
    assert cfg_ok["capabilities"]["strong_model_responsive"] is True
    assert cfg_ok["selected_model"] == "strix-halo/Qwen4-35B-A3B-UD-Q4_K_XL"
    assert cfg_ok["selection_reason"] == "preferred_strong_model"


def test_probe_model_slot_busy_and_multimodel_fallback(tmp_path):
    endpoints = "strix-halo=http://192.168.1.229:8080/v1,cluster-local=http://100.64.0.1:8091/v1"

    def fake_get(url, headers=None, timeout=3):
        if "8080/v1/models" in url:
            return 200, {
                "data": [
                    {"id": "Qwen4-35B-A3B-UD-Q4_K_XL", "status": {"value": "loaded"}},
                    {"id": "unsloth/Qwen3.6-27B-MTP-GGUF:BF16", "status": {"value": "unloaded"}},
                    {"id": "mistralai_Devstral-Small-2-24B-Instruct-2512-Q4_K_M", "status": {"value": "unloaded"}},
                    {"id": "unsloth/Qwen3.5-4B-GGUF:Q4_K_XL", "status": {"value": "unloaded"}},
                ]
            }
        if "8091/v1/models" in url:
            return 200, {"models": ["LFM2.5-1.2B"]}
        if "/slots?model=Qwen4-35B-A3B-UD-Q4_K_XL" in url:
            return 200, [{"id": 0, "is_processing": True}]
        if "/slots?model=mistralai_Devstral-Small-2-24B-Instruct-2512-Q4_K_M" in url:
            return 200, [{"id": 0, "is_processing": False}]
        return None, None

    with patch.object(self_configure, "_http_get_json", side_effect=fake_get):
        assert self_configure.probe_model_slot_busy("http://192.168.1.229:8080/v1", "Qwen4-35B-A3B-UD-Q4_K_XL") is True
        assert (
            self_configure.probe_model_slot_busy(
                "http://192.168.1.229:8080/v1",
                "mistralai_Devstral-Small-2-24B-Instruct-2512-Q4_K_M",
            )
            is False
        )
        assert self_configure.probe_model_slot_busy("http://192.168.1.229:8080/v1", "unknown-model") is None

    probed_completions = []

    def fake_probe_completion(base_url, model_id, api_key="dummy", timeout=8):
        probed_completions.append(model_id)
        return model_id == "mistralai_Devstral-Small-2-24B-Instruct-2512-Q4_K_M"

    with (
        patch.object(self_configure, "_http_get_json", side_effect=fake_get),
        patch.object(self_configure, "_http_check_ok", return_value=True),
        patch.object(self_configure, "probe_chat_completion", side_effect=fake_probe_completion),
    ):
        cfg = self_configure.run_self_configure(
            worktree_base_dir=str(tmp_path / "af_multi"),
            pi_models_path=str(tmp_path / "models_multi.json"),
            endpoints_spec=endpoints,
            prefer_strong=True,
        )

    assert cfg["capabilities"]["strong_model_responsive"] is True
    assert cfg["selected_model"] == "strix-halo/mistralai_Devstral-Small-2-24B-Instruct-2512-Q4_K_M"
    assert cfg["selection_reason"] == "fallback_secondary_strong_model"
    assert probed_completions == ["mistralai_Devstral-Small-2-24B-Instruct-2512-Q4_K_M"]
    assert cfg["probed_strong_models"] == [
        {"model": "strix-halo/Qwen4-35B-A3B-UD-Q4_K_XL", "status": "busy"},
        {"model": "strix-halo/mistralai_Devstral-Small-2-24B-Instruct-2512-Q4_K_M", "status": "ok"},
    ]


def test_resolve_forgejo_token_priority_and_file(tmp_path):
    tok_file = tmp_path / "forgejo_token"
    tok_file.write_text("file-tok-999\n", encoding="utf-8")

    with patch.dict(os.environ, {"FORGEJO_TOKEN_FILE": str(tok_file)}, clear=True):
        assert self_configure._resolve_forgejo_token() == "file-tok-999"

    with patch.dict(
        os.environ,
        {"FORGEJO_API_TOKEN": "api-tok-222", "FORGEJO_TOKEN_FILE": str(tok_file)},
        clear=True,
    ):
        assert self_configure._resolve_forgejo_token() == "api-tok-222"

    with patch.dict(
        os.environ,
        {"FORGEJO_TOKEN": "tok-111", "FORGEJO_API_TOKEN": "api-tok-222"},
        clear=True,
    ):
        assert self_configure._resolve_forgejo_token() == "tok-111"


def test_compute_adaptive_policy_ignores_no_changes_and_rate_limited_for_breaker(tmp_path):
    history_path = tmp_path / "self_improve_history.jsonl"
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    records = [
        {
            "timestamp": (now - timedelta(hours=5)).isoformat(),
            "status": "oracle_failed",
            "candidate": {"target": "old-fail"},
            "oracle_passed": False,
        },
        {
            "timestamp": (now - timedelta(hours=4)).isoformat(),
            "status": "verified",
            "candidate": {"target": "old-fail"},
            "oracle_passed": True,
        },
        {
            "timestamp": (now - timedelta(hours=3)).isoformat(),
            "status": "no_changes",
            "candidate": {"target": "grafana"},
            "oracle_passed": False,
        },
        {
            "timestamp": (now - timedelta(hours=2)).isoformat(),
            "status": "no_changes",
            "candidate": {"target": "grafana"},
            "oracle_passed": False,
        },
        {
            "timestamp": (now - timedelta(hours=1)).isoformat(),
            "status": "no_changes",
            "candidate": {"target": "moe-gateway"},
            "oracle_passed": None,
        },
        {
            "timestamp": (now - timedelta(minutes=30)).isoformat(),
            "status": "rate_limited",
        },
        {
            "timestamp": (now - timedelta(minutes=15)).isoformat(),
            "status": "rate_limited",
        },
    ]
    history_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    policy = self_configure.compute_adaptive_policy(
        str(history_path),
        base_max_daily_runs=10,
        small_model="cluster-local/LFM2.5-1.2B",
        strong_model="strix-halo/Qwen4-35B-A3B-UD-Q4_K_XL",
        now=now,
    )
    assert policy["circuit_breaker_active"] is False
    assert policy["consecutive_failures"] == 0
    assert policy["oracle_checked"] == 2
    assert policy["oracle_pass_rate"] == 0.5
    assert policy["effective_max_daily_runs"] == 10
    assert policy["cooldown_targets"] == ["grafana"]


def test_rank_strong_candidates_includes_fast_4b_gpu_fallback_and_skips_bge():
    providers = {
        "strix-halo": {
            "baseUrl": "http://192.168.1.229:8080/v1",
            "models": [
                {"id": "Qwen4-35B-A3B-UD-Q4_K_XL"},
                {"id": "mistralai_Devstral-Small-2-24B-Instruct-2512-Q4_K_M"},
                {"id": "HauhauCS/Qwen3.6-35B-A3B-Uncensored-HauhauCS-Aggressive:Q4_K_M"},
                {"id": "Swift-1.5-Heretic-IQ4_XS"},
                {"id": "unsloth/bge-small-en-v1.5-GGUF:F16"},
                {"id": "unsloth/Qwen3.5-0.8B-GGUF:BF16"},
                {"id": "unsloth/Qwen3.5-4B-GGUF:Q4_K_XL"},
                {"id": "unsloth/gemma-4-E2B-it-GGUF:Q4_K_XL"},
            ],
        },
        "cluster-local": {
            "baseUrl": "http://100.64.0.1:8091/v1",
            "models": [{"id": "LFM2.5-1.2B"}],
        },
    }
    ranked = self_configure._rank_strong_candidates(
        providers,
        "strix-halo/Qwen4-35B-A3B-UD-Q4_K_XL",
        max_candidates=5,
    )
    assert len(ranked) == 5
    assert not any("bge-" in m or "0.8B" in m for m in ranked)
    assert "strix-halo/unsloth/Qwen3.5-4B-GGUF:Q4_K_XL" in ranked
    assert "strix-halo/unsloth/gemma-4-E2B-it-GGUF:Q4_K_XL" in ranked


def test_sleeping_ranks_before_unloaded_and_tool_capable_gating(tmp_path):
    assert self_configure._extract_model_priority({"status": {"value": "loaded"}}) == 0
    assert self_configure._extract_model_priority({"status": {"value": "sleeping"}}) == 1
    assert self_configure._extract_model_priority({}) == 2
    assert self_configure._extract_model_priority({"status": {"value": "unloaded"}}) == 3

    assert self_configure._is_tiny_non_tool_model("cluster-local/LFM2.5-1.2B") is True
    assert self_configure._is_tiny_non_tool_model("strix-halo/unsloth/gemma-4-E2B-it-GGUF:Q4_K_XL") is False
    assert self_configure._is_tiny_non_tool_model("strix-halo/unsloth/Qwen3.5-4B-GGUF:Q4_K_XL") is False

    providers = {
        "strix-halo": {
            "baseUrl": "http://192.168.1.229:8080/v1",
            "apiKey": "dummy",
            "api": "openai-completions",
            "models": [{"id": "Qwen4-35B-A3B-UD-Q4_K_XL"}],
        },
        "cluster-local": {
            "baseUrl": "http://100.64.0.1:8091/v1",
            "apiKey": "dummy",
            "api": "openai-completions",
            "models": [{"id": "LFM2.5-1.2B"}],
        },
    }
    discovered = ["strix-halo/Qwen4-35B-A3B-UD-Q4_K_XL", "cluster-local/LFM2.5-1.2B"]

    with (
        patch.object(self_configure, "discover_llm_providers", return_value=(providers, discovered)),
        patch.object(self_configure, "discover_service_capabilities", return_value={"memory_service_healthy": True, "forgejo_healthy": True}),
        patch.object(self_configure, "probe_model_slot_busy", return_value=False),
        patch.object(self_configure, "probe_chat_completion", return_value=False),
    ):
        cfg = self_configure.run_self_configure(
            worktree_base_dir=str(tmp_path / "af"),
            pi_models_path=str(tmp_path / "models.json"),
            prefer_strong=True,
        )

    assert cfg["selection_reason"] == "fallback_small_strong_unresponsive"
    assert cfg["selected_model"] == "cluster-local/LFM2.5-1.2B"
    assert cfg["tool_capable"] is False
