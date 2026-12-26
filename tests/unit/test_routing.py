import importlib.machinery
import importlib.util
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipecatapp import routing  # noqa: E402


def test_resolve_tier_model_cloud_when_no_local(monkeypatch):
    monkeypatch.delenv("LOCAL_LLM_BASE_URL", raising=False)
    assert routing.resolve_tier_model("planner") == "anthropic/claude-3.7-sonnet:thinking"
    assert routing.resolve_tier_model("unknown-tier") == routing.CLOUD_MODEL_TIERS["default"]
    assert routing.resolve_tier_model(None) == routing.CLOUD_MODEL_TIERS["default"]


def test_resolve_tier_model_local_first(monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_BASE_URL", "http://100.64.0.1:8091/v1")
    assert routing.resolve_tier_model("planner") == "LFM2.5-1.2B"
    assert routing.resolve_tier_model("fast") == "LFM2.5-1.2B"


def test_intel_score_explicit_field_wins():
    assert routing.intel_score("anything", {"intel": 0.33}) == 0.33
    assert routing.intel_score("anything", {"intel": 1.7}) == 1.0


def test_intel_score_family_heuristic_not_name_hardcoded():
    assert routing.intel_score("external_llama_cpp", {"model": "Qwen3-30B-A3B"}) == 0.85
    assert routing.intel_score("local", {"model": "gpt-oss-20B"}) == 0.8
    assert routing.intel_score("local", {"model": "LFM2.5-1.2B"}) == 0.55
    assert routing.intel_score("mystery", {"model": "unknown-1B"}) == 0.5


def test_vram_multiplier_unknown_is_neutral():
    assert routing.vram_multiplier(None) == 1.0
    assert routing.vram_multiplier(0) == 1.0
    assert routing.vram_multiplier(2000) == 0.2
    assert routing.vram_multiplier(6000) == 0.7
    assert routing.vram_multiplier(16000) == 1.2


def test_resolve_expert_requires_base_url_and_strict_tier():
    experts = {
        "local": {"model": "LFM2.5-1.2B", "tier": "trivial", "base_url": "http://x:8091/v1"},
        "cloud": {"model": "gpt-4-turbo", "tier": "complex"},  # no base_url
        "big": {"model": "Qwen3-30B", "tier": "complex", "base_url": "http://y/v1"},
    }
    scores = {"local": 0.9, "cloud": 0.99, "big": 0.8, "default": 1.0}
    assert routing.resolve_expert(experts, scores, "trivial") == "local"
    assert routing.resolve_expert(experts, scores, "complex") == "big"
    # Tier with no routable expert -> None, never "default".
    assert routing.resolve_expert(experts, scores, "nonexistent") is None


def _load_gateway():
    path = (
        Path(__file__).resolve().parents[2]
        / "ansible/roles/moe_gateway/files/gateway.py"
    )
    loader = importlib.machinery.SourceFileLoader("moe_gateway", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture()
def gateway(tmp_path, monkeypatch):
    monkeypatch.setenv("GATEWAY_DB_DIR", str(tmp_path))
    mod = _load_gateway()
    # Point the module at the temp DB and clear the score cache.
    monkeypatch.setattr(mod, "DB_PATH", str(tmp_path / "gateway_metrics.db"))
    mod._SCORES_CACHE["expires"] = 0.0
    mod.init_db()
    return mod


def test_gateway_intel_and_vram_match_shared_semantics(gateway):
    assert gateway.intel_score("external_llama_cpp", {"model": "Qwen3-30B"}) == 0.85
    assert gateway.intel_score("x", {"intel": 0.2}) == 0.2
    assert gateway.vram_multiplier(0) == 1.0
    assert gateway.vram_multiplier(None) == 1.0


def test_gateway_select_best_expert_strict_and_routable(gateway, monkeypatch):
    experts = {
        "local": {"model": "LFM2.5-1.2B", "tier": "trivial", "base_url": "http://x/v1"},
        "cloud": {"model": "gpt-4-turbo", "tier": "complex"},
    }
    monkeypatch.setattr(gateway, "get_all_experts", lambda: experts)
    monkeypatch.setattr(gateway, "get_expert_scores", lambda *a, **k: {"local": 0.9, "cloud": 0.99})
    assert gateway.select_best_expert("trivial") == "local"
    assert gateway.select_best_expert("complex") is None  # no base_url
    assert gateway.fallback_expert(experts) == "local"
