"""Unit tests for PocketRL-inspired reward utilities, Dr. GRPO selection, and corpus curation."""

from __future__ import annotations

import json
import math
import sqlite3
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from prompt_engineering.reward_utils import (  # noqa: E402
    capped_drift_weight,
    group_advantages,
    score_batch,
)
from scripts.export_training_corpus import (  # noqa: E402
    extract_memory_records,
    extract_reflection_records,
    main as export_main,
    split_train_eval,
)


def test_group_advantages_dr_grpo_and_normalized() -> None:
    adv = group_advantages([1.0, 2.0, 3.0], normalize=False)
    assert adv == pytest.approx([-1.0, 0.0, 1.0])
    assert sum(adv) == pytest.approx(0.0)

    norm_adv = group_advantages([1.0, 2.0, 3.0], normalize=True)
    assert norm_adv[0] < 0.0 < norm_adv[2]
    assert sum(norm_adv) == pytest.approx(0.0)

    with pytest.raises(ValueError):
        group_advantages([1.0, float("nan")])


def test_score_batch_contract_validation() -> None:
    rows = [
        {"prompt": "2+2?", "answer": "4"},
        {"prompt": "3+3?", "answer": "6"},
    ]
    completions = ["4", "5"]

    def exact_match(prompts, completions, answer):
        return [float(c == a) for c, a in zip(completions, answer)]

    assert score_batch(exact_match, rows, completions) == [1.0, 0.0]

    with pytest.raises(ValueError, match="different batch sizes"):
        score_batch(exact_match, rows, ["4"])

    with pytest.raises(ValueError, match="finite"):
        score_batch(lambda p, c, **kw: [1.0, float("inf")], rows, completions)

    with pytest.raises(ValueError, match="reserved"):
        score_batch(exact_match, [{"prompt": "x", "prompts": "bad"}], ["y"])


def test_capped_drift_weight() -> None:
    assert capped_drift_weight(0.0, max_weight=2.0) == pytest.approx(1.0)
    assert capped_drift_weight(5.0, max_weight=2.0) == pytest.approx(2.0)
    assert capped_drift_weight(-1.0, max_weight=2.0) == pytest.approx(math.exp(-1.0))


def test_extract_memory_records_filters_poison_and_unverified(tmp_path: Path) -> None:
    db_path = tmp_path / "pmm_memory.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE events (id INTEGER PRIMARY KEY, kind TEXT, content TEXT, verified INTEGER, schema_hash TEXT)"
    )
    conn.executemany(
        "INSERT INTO events (kind, content, verified, schema_hash) VALUES (?, ?, ?, ?)",
        [
            ("user_message", "Check cluster health", 1, "abc123"),
            ("assistant_message", "All Nomad allocations are healthy.", 1, "abc123"),
            ("user_message", "Unverified prompt", 1, "abc123"),
            ("assistant_message", "Unverified reply", 0, "abc123"),
            ("user_message", "Broken query", 1, "abc123"),
            ("assistant_message", "Traceback (most recent call last): ValueError", 1, "abc123"),
        ],
    )
    conn.commit()
    conn.close()

    rows = extract_memory_records(db_path, current_schema_hash="new999")
    assert len(rows) == 1
    assert rows[0]["prompt"] == "Check cluster health"
    assert rows[0]["completion"] == "All Nomad allocations are healthy."
    assert rows[0]["weight"] < 1.0  # down-weighted due to schema drift


def test_extract_reflection_records_and_cli_export(tmp_path: Path) -> None:
    refl_dir = tmp_path / "reflection"
    refl_dir.mkdir()
    test_case = [
        {
            "test_name": "test_failure_reproduction_job1",
            "steps": [
                {
                    "type": "run_script",
                    "name": "reflection/reflect.py",
                    "verified": True,
                    "schema_hash": "refl_v1",
                    "parameters": {"diagnostic_data": {"job_id": "job1"}},
                    "expected_outcome": {"action_not_equals": "error"},
                },
                {
                    "type": "run_script",
                    "name": "reflection/reflect.py",
                    "verified": False,
                    "schema_hash": "refl_v1",
                    "parameters": {"diagnostic_data": {"job_id": "bad"}},
                    "expected_outcome": {"action_not_equals": "error"},
                },
            ],
        }
    ]
    (refl_dir / "case.yaml").write_text(yaml.safe_dump(test_case), encoding="utf-8")

    out_dir = tmp_path / "out"
    rc = export_main(
        [
            "--reflection-dir",
            str(refl_dir),
            "--output-dir",
            str(out_dir),
            "--format",
            "rlvr",
            "--holdout-ratio",
            "0.0",
            "--current-schema-hash",
            "refl_v1",
        ]
    )
    assert rc == 0
    lines = (out_dir / "train.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    exported = json.loads(lines[0])
    assert exported["expected_outcome"] == {"action_not_equals": "error"}
    assert exported["schema_hash"] == "refl_v1"

    train, eval_set = split_train_eval(
        [{"id": i} for i in range(20)], holdout_ratio=0.2
    )
    assert len(train) + len(eval_set) == 20
    assert len(eval_set) > 0
