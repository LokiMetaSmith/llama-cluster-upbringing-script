"""Shared model-routing helpers (pure stdlib, no network).

Single source of truth for:
  * local-first tier -> model resolution (cloud only when no local endpoint
    is configured, never a dead default like ``gpt-3.5-turbo``),
  * data-driven expert intelligence scoring (an ``intel`` field on the
    expert config, falling back to model-family heuristics -- not
    hardcoded expert names that match no real deployment),
  * strict expert selection (tier filter is honoured, experts without a
    ``base_url`` are never selected, and ``None`` is returned instead of
    picking the ``default`` pseudo-expert when nothing matches),
  * VRAM penalty where *unknown* telemetry is neutral, not a penalty.
"""

import os

# Local-first tier -> model. When LOCAL_LLM_BASE_URL is set, every tier
# resolves to the local llama-server model (LOCAL_LLM_MODEL, default
# LFM2.5-1.2B) instead of a paid cloud model. Cloud tiers are only used
# when no local endpoint is configured.
LOCAL_MODEL = os.environ.get("LOCAL_LLM_MODEL", "LFM2.5-1.2B")

CLOUD_MODEL_TIERS = {
    "planner": "anthropic/claude-3.7-sonnet:thinking",
    "executor": "anthropic/claude-3.7-sonnet",
    "fast": "meta-llama/llama-3.3-70b-instruct",
    "opusplan": "anthropic/claude-3.7-sonnet:thinking",
    "best": "anthropic/claude-3.7-sonnet:thinking",
    "fable": "anthropic/claude-3.7-sonnet:thinking",
    "opus": "anthropic/claude-3.7-sonnet:thinking",
    "reasoning": "anthropic/claude-3.7-sonnet:thinking",
    "sonnet": "anthropic/claude-3.7-sonnet",
    "standard": "anthropic/claude-3.7-sonnet",
    "haiku": "meta-llama/llama-3.3-70b-instruct",
    "default": "anthropic/claude-3.7-sonnet",
    "high-reasoning": "anthropic/claude-3.7-sonnet:thinking",
    "fast-worker": "meta-llama/llama-3.3-70b-instruct",
    "cheap-fallback": "anthropic/claude-3.7-sonnet",
}

# Backwards-compatible alias (llm_clients historically exposed this).
MODEL_TIERS = CLOUD_MODEL_TIERS


def local_llm_base_url() -> str | None:
    """Configured local OpenAI-compatible endpoint, if any."""
    return os.environ.get("LOCAL_LLM_BASE_URL") or None


def resolve_tier_model(tier: str | None, local_model: str = LOCAL_MODEL) -> str:
    """Resolve a tier name to a concrete model id, local-first.

    Unknown tiers fall back to the ``default`` tier instead of a dead
    model id. When a local endpoint is configured the local model wins
    for every tier; callers that need frontier capability can opt into
    cloud by unsetting ``LOCAL_LLM_BASE_URL``.
    """
    if local_llm_base_url():
        return local_model
    return CLOUD_MODEL_TIERS.get(tier or "default", CLOUD_MODEL_TIERS["default"])


# Model-family intelligence priors, keyed by substring of the expert's
# ``model`` (falling back to its name). Order matters: most specific first.
_INTEL_FAMILIES = (
    ("claude", 0.95),
    ("gpt-5", 0.95),
    ("gpt-4o", 0.9),
    ("deepseek", 0.9),
    ("qwen3", 0.85),
    ("qwen", 0.8),
    ("llama-3", 0.8),
    ("llama", 0.75),
    ("gpt-oss", 0.8),
    ("gpt-4", 0.9),
    ("ternary", 0.8),
    ("1bit", 0.75),
    ("bonsai", 0.75),
    ("flash", 0.4),
    ("mini", 0.4),
    ("haiku", 0.4),
    ("lfm", 0.55),
    ("phi", 0.5),
)


def intel_score(expert_name: str, meta: dict | None = None) -> float:
    """Intelligence prior for an expert.

    An explicit ``intel`` value in the expert config wins; otherwise a
    model-family heuristic on ``model`` (then name) is used, defaulting
    to 0.5. Never keyed on hardcoded expert names.
    """
    meta = meta or {}
    if isinstance(meta.get("intel"), (int, float)):
        return max(0.0, min(1.0, float(meta["intel"])))
    haystack = f"{meta.get('model', '')} {expert_name}".lower()
    for needle, score in _INTEL_FAMILIES:
        if needle in haystack:
            return score
    return 0.5


def vram_multiplier(vram_free: int | float | None) -> float:
    """Penalty for a node running low on VRAM.

    Unknown telemetry (``None`` or 0, e.g. no gpu-telemetry service)
    is neutral -- penalising it made healthy Consul-discovered experts
    effectively unroutable.
    """
    if not vram_free:
        return 1.0
    if vram_free < 4000:
        return 0.2
    if vram_free < 8000:
        return 0.7
    if vram_free > 12000:
        return 1.2
    return 1.0


def resolve_expert(
    experts: dict,
    scores: dict,
    tier_filter: str | None = None,
) -> str | None:
    """Pick the highest-scored routable expert, or ``None``.

    Candidates must have a ``base_url`` (they are actually callable) and,
    when ``tier_filter`` is given, a matching ``tier``. The ``default``
    pseudo-expert is never a candidate. Returns ``None`` when nothing
    matches so the caller can fall back to the local default instead of
    forwarding to a non-existent expert.
    """
    candidates = {}
    for name, score in scores.items():
        if name == "default":
            continue
        meta = experts.get(name)
        if not meta or not meta.get("base_url"):
            continue
        if tier_filter and meta.get("tier") and meta["tier"] != tier_filter:
            continue
        candidates[name] = score
    if not candidates:
        return None
    return max(candidates, key=candidates.get)
