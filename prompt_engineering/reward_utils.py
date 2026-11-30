"""PocketRL-inspired reward validation, Dr. GRPO group-centering, and drift capping."""

from __future__ import annotations

import math
from typing import Any, Callable, Mapping, Sequence


def group_advantages(rewards: Sequence[float], normalize: bool = False) -> list[float]:
    """Compute group-centered relative advantages (Dr. GRPO by default).

    Args:
        rewards: Scalar rewards for a group of candidate completions/mutations.
        normalize: If True, divide by group standard deviation (GRPO).
            Defaults to False (Dr. GRPO), avoiding difficulty-bias distortion.

    Returns:
        List of centered advantage floats, one per reward.
    """
    if not rewards:
        return []
    values = [float(r) for r in rewards]
    if not all(math.isfinite(v) for v in values):
        raise ValueError("All rewards must be finite numbers")

    mean = math.fsum(values) / len(values)
    centered = [v - mean for v in values]
    if not normalize:
        return centered

    variance = math.fsum(v * v for v in centered) / len(centered)
    deviation = math.sqrt(variance)
    return [v / (deviation + 1e-4) for v in centered]


def score_batch(
    reward_fn: Callable[..., Sequence[float]],
    rows: Sequence[Mapping[str, Any]],
    completions: Sequence[str],
) -> list[float]:
    """Evaluate completions with a unified finite-score reward contract.

    Args:
        reward_fn: Callable accepting ``(prompts, completions, **columns)``.
        rows: Input metadata rows, each containing at least ``"prompt"``.
        completions: Candidate outputs aligned 1:1 with ``rows``.

    Returns:
        Validated list of finite float scores, one per row.
    """
    if len(rows) != len(completions):
        raise ValueError("Reward inputs have different batch sizes")
    if not rows:
        return []

    keys = set().union(*(row.keys() for row in rows)) - {"prompt"}
    if keys & {"prompts", "completions"}:
        raise ValueError("prompts and completions are reserved reward arguments")

    prompts = [row["prompt"] for row in rows]
    columns = {key: [row.get(key) for row in rows] for key in sorted(keys)}
    raw_scores = reward_fn(prompts, list(completions), **columns)
    scores = [float(value) for value in raw_scores]

    if len(scores) != len(rows) or not all(map(math.isfinite, scores)):
        raise ValueError("Reward must return one finite score per completion")
    return scores


def capped_drift_weight(log_ratio: float, max_weight: float = 2.0) -> float:
    """Compute a capped importance-sampling weight for off-policy trace replay.

    Prevents stale memory/reflection traces from dominating prompt evolution
    or offline distillation updates.
    """
    if not math.isfinite(log_ratio):
        raise ValueError("log_ratio must be finite")
    if max_weight <= 0 or not math.isfinite(max_weight):
        raise ValueError("max_weight must be positive and finite")
    clamped_log = max(-20.0, min(20.0, float(log_ratio)))
    return min(math.exp(clamped_log), float(max_weight))
