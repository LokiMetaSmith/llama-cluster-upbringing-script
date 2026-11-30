#!/usr/bin/env python3
"""Curate verified memory and reflection records into offline training datasets.

Supports two output formats matching docs/analysis/POCKETRL_EVALUATION.md:
  - ``sft``:  JSONL ``{"prompt", "completion", "source", "schema_hash", "weight"}``
              for QLoRA SFT/DPO distillation of ``pmm_memory.db`` episodes.
  - ``rlvr``: JSONL ``{"prompt", "answer", "expected_outcome", "source", "schema_hash"}``
              for verifiable RLVR (e.g., PocketRL) on reflection/test-case records.

Enforces anti-poisoning (verified-only + error-pattern rejection), schema-drift
filtering/weighting, and deterministic train/eval holdout splitting.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Iterable, Sequence

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from prompt_engineering.reward_utils import capped_drift_weight  # noqa: E402

POISON_MARKERS = (
    "Traceback (most recent call last)",
    "ConsulServiceDiscoveryNode",
    "All connection attempts failed",
    "Workflow ended without a final response",
)

VERIFIED_STATUSES = {"verified", "passed", "success", "promoted"}


def is_clean_text(text: str) -> bool:
    """Return True if text is non-empty and free of known failure/crash markers."""
    if not text or not text.strip():
        return False
    return not any(marker in text for marker in POISON_MARKERS)


def _record_is_verified(record: dict[str, Any]) -> bool:
    if record.get("verified") is True or record.get("verified") == 1:
        return True
    if record.get("exit_code") == 0:
        return True
    status = str(record.get("status", "")).lower()
    return status in VERIFIED_STATUSES


def _compute_schema_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def extract_memory_records(
    db_path: Path,
    current_schema_hash: str | None = None,
    stale_log_ratio: float = -1.0,
) -> list[dict[str, Any]]:
    """Extract verified prompt/completion pairs from a pmm_memory SQLite database."""
    if not db_path.exists():
        return []

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    records: list[dict[str, Any]] = []
    try:
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "events" in tables:
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(events)").fetchall()
            }
            rows = conn.execute("SELECT * FROM events ORDER BY id ASC").fetchall()
            pending_user: str | None = None
            for row in rows:
                row_dict = dict(row)
                kind = str(row_dict.get("kind", ""))
                content = str(row_dict.get("content", ""))
                if not is_clean_text(content):
                    pending_user = None
                    continue
                if kind == "user_message":
                    pending_user = content
                elif kind == "assistant_message" and pending_user:
                    # Only include assistant replies explicitly marked verified if column exists
                    if "verified" in cols and not _record_is_verified(row_dict):
                        pending_user = None
                        continue
                    schema_hash = str(
                        row_dict.get("schema_hash")
                        or _compute_schema_hash("events_v1")
                    )
                    if current_schema_hash and schema_hash != current_schema_hash:
                        weight = capped_drift_weight(stale_log_ratio, max_weight=2.0)
                    else:
                        weight = 1.0
                    records.append(
                        {
                            "prompt": pending_user,
                            "completion": content,
                            "source": "pmm_memory.events",
                            "schema_hash": schema_hash,
                            "weight": weight,
                        }
                    )
                    pending_user = None
    finally:
        conn.close()

    return records


def extract_reflection_records(
    reflection_dir: Path,
    current_schema_hash: str | None = None,
) -> list[dict[str, Any]]:
    """Extract verifiable reflection test cases from YAML/JSON files."""
    if not reflection_dir.exists():
        return []

    records: list[dict[str, Any]] = []
    for path in sorted(reflection_dir.rglob("*")):
        if path.suffix not in {".yaml", ".yml", ".json"}:
            continue
        try:
            raw = path.read_text(encoding="utf-8")
            loaded = json.loads(raw) if path.suffix == ".json" else yaml.safe_load(raw)
        except Exception:
            continue

        items = loaded if isinstance(loaded, list) else [loaded]
        for item in items:
            if not isinstance(item, dict):
                continue
            steps = item.get("steps") or []
            for step in steps:
                if not isinstance(step, dict):
                    continue
                if "verified" in step and not _record_is_verified(step):
                    continue
                params = step.get("parameters") or {}
                expected = step.get("expected_outcome")
                if not expected:
                    continue
                prompt_payload = json.dumps(params, sort_keys=True)
                if not is_clean_text(prompt_payload):
                    continue
                schema_hash = str(
                    step.get("schema_hash") or _compute_schema_hash("reflection_v1")
                )
                if current_schema_hash and schema_hash != current_schema_hash:
                    continue
                records.append(
                    {
                        "prompt": prompt_payload,
                        "expected_outcome": expected,
                        "answer": json.dumps(expected, sort_keys=True),
                        "source": f"reflection:{path.name}",
                        "schema_hash": schema_hash,
                    }
                )
    return records


def split_train_eval(
    records: Iterable[dict[str, Any]],
    holdout_ratio: float = 0.1,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Deterministically split curated records into train and eval sets."""
    if not 0.0 <= holdout_ratio < 1.0:
        raise ValueError("holdout_ratio must be in [0.0, 1.0)")
    train: list[dict[str, Any]] = []
    eval_set: list[dict[str, Any]] = []
    for item in records:
        key = json.dumps(item, sort_keys=True)
        bucket = int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
        if holdout_ratio > 0.0 and bucket < holdout_ratio:
            eval_set.append(item)
        else:
            train.append(item)
    return train, eval_set


def write_jsonl(path: Path, rows: Sequence[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export verified memory/reflection corpus for offline training."
    )
    parser.add_argument("--db-path", type=Path, default=Path("/opt/pipecatapp/pmm_memory.db"))
    parser.add_argument("--reflection-dir", type=Path, default=REPO_ROOT / "reflection")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--format", choices=("sft", "rlvr"), default="sft")
    parser.add_argument("--holdout-ratio", type=float, default=0.1)
    parser.add_argument("--current-schema-hash", type=str, default=None)
    args = parser.parse_args(argv)

    if args.format == "sft":
        rows = extract_memory_records(
            args.db_path, current_schema_hash=args.current_schema_hash
        )
    else:
        rows = extract_reflection_records(
            args.reflection_dir, current_schema_hash=args.current_schema_hash
        )

    train_rows, eval_rows = split_train_eval(rows, holdout_ratio=args.holdout_ratio)
    write_jsonl(args.output_dir / "train.jsonl", train_rows)
    write_jsonl(args.output_dir / "eval.jsonl", eval_rows)
    print(
        json.dumps(
            {
                "format": args.format,
                "total": len(rows),
                "train": len(train_rows),
                "eval": len(eval_rows),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
