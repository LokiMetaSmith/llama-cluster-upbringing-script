import json
import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../scripts")))

import meta_reflect
import safe_outputs_executor

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def test_summarize_trajectories():
    records = [
        {"status": "verified", "oracle_passed": True, "duration_s": 10.0},
        {
            "status": "oracle_failed",
            "oracle_passed": False,
            "oracle_reason": "protected_oracle_modified",
            "candidate": {"target": "beszel-hub"},
            "duration_s": 20.0,
        },
        {
            "status": "oracle_failed",
            "oracle_passed": False,
            "oracle_reason": "protected_oracle_modified",
            "candidate": {"target": "beszel-hub"},
            "duration_s": 30.0,
        },
    ]
    summary = meta_reflect.summarize_trajectories(records)
    assert summary["total_runs"] == 3
    assert summary["oracle_checked"] == 3
    assert summary["oracle_passed"] == 1
    assert summary["oracle_pass_rate"] == 0.3333
    assert summary["avg_duration_s"] == 20.0
    assert summary["recurring_targets"] == {"beszel-hub": 2}
    assert summary["recurring_reasons"] == {"protected_oracle_modified": 2}


def test_build_reflection_manifest_emits_schema_valid_issue_on_threshold():
    summary = {
        "total_runs": 4,
        "oracle_pass_rate": 0.5,
        "recurring_targets": {"beszel-hub": 2},
        "recurring_reasons": {"gate_failed": 2},
    }
    manifest = meta_reflect.build_reflection_manifest(
        summary,
        "Recommend adding explicit check.",
        issue_threshold=2,
        date_str="2026-12-14",
    )
    assert safe_outputs_executor.validate_manifest(manifest) == []
    actions = [item["action"] for item in manifest["intents"]]
    assert actions == ["promote_memory", "create_issue"]


def test_run_readonly_pi_reflection_uses_read_tool_only():
    with patch("meta_reflect._find_pi", return_value="/usr/bin/pi"), \
         patch("meta_reflect.subprocess.run", return_value=MagicMock(returncode=0, stdout="Propose rule X")) as mock_run:
        out = meta_reflect.run_readonly_pi_reflection({"total_runs": 1})
        assert out == "Propose rule X"
        cmd = mock_run.call_args.args[0]
        assert cmd[:7] == ["/usr/bin/pi", "--print", "--no-session", "--no-extensions", "--no-mcp", "--tools", "read"]


def test_main_dry_run_writes_valid_manifest(tmp_path, capsys):
    history = tmp_path / "history.jsonl"
    history.write_text(
        json.dumps({"status": "verified", "oracle_passed": True, "duration_s": 2.0}) + "\n",
        encoding="utf-8",
    )
    intents_dir = tmp_path / "intents"
    rc = meta_reflect.main([
        "--history-file", str(history),
        "--output-dir", str(intents_dir),
        "--dry-run",
        "--json",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["passed"] is True
    manifest = json.loads(open(out["manifest_path"], "r", encoding="utf-8").read())
    assert safe_outputs_executor.validate_manifest(manifest) == []


def test_meta_reflect_nomad_template_invariants():
    tpl_path = os.path.join(REPO_ROOT, "ansible", "jobs", "meta-reflect.nomad.j2")
    assert os.path.isfile(tpl_path)
    content = open(tpl_path, "r", encoding="utf-8").read()
    assert "crons" in content
    assert "prohibit_overlap = true" in content
    assert "cli.cert.pem" in content
    assert "cli.key.pem" in content
    assert "/cert.pem" not in content
    assert "/key.pem" not in content
