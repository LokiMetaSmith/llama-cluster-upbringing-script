import json
import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../scripts")))

import oracle_gate

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def test_check_nomad_tls_invariant_passes_on_clean_tree(tmp_path):
    pb_dir = tmp_path / "playbooks"
    pb_dir.mkdir()
    (pb_dir / "site.yaml").write_text("environment: '{{ nomad_cli_env }}'\n", encoding="utf-8")

    result = oracle_gate.check_nomad_tls_invariant(str(tmp_path))
    assert result["passed"] is True
    assert result["violations"] == []


def test_check_nomad_tls_invariant_fails_on_daemon_cert(tmp_path):
    ans_dir = tmp_path / "ansible" / "tasks"
    ans_dir.mkdir(parents=True)
    (ans_dir / "bad.yaml").write_text(
        "  environment:\n    NOMAD_CLIENT_KEY: /etc/nomad.d/tls/key.pem\n",
        encoding="utf-8",
    )

    result = oracle_gate.check_nomad_tls_invariant(str(tmp_path))
    assert result["passed"] is False
    assert len(result["violations"]) == 1
    assert "ansible/tasks/bad.yaml:2" in result["violations"][0]


def test_check_tls_bypass_diff_flags_forbidden_patterns():
    added = {
        "ansible/tasks/foo.yaml": ["  validate_certs: no"],
        "scripts/client.py": ["requests.get(url, verify=False)"],
        "scripts/node.sh": ["NODE_TLS_REJECT_UNAUTHORIZED=0 node app.js"],
        "scripts/probe.sh": ["curl -k https://10.0.0.1:4646"],
        "tests/unit/test_something.py": ["requests.get(url, verify=False)"],
        "docs/notes.md": ["curl -k https://example.com"],
    }

    result = oracle_gate.check_tls_bypass_diff(added)
    assert result["passed"] is False
    assert len(result["violations"]) == 4
    joined = "\n".join(result["violations"])
    assert "tests/unit/test_something.py" not in joined
    assert "docs/notes.md" not in joined


def test_parse_pytest_summary():
    sample = "======= 815 passed, 6 skipped, 2 xfailed, 4 warnings in 60.12s ======="
    counts = oracle_gate.parse_pytest_summary(sample)
    assert counts == {
        "passed_count": 815,
        "failed_count": 0,
        "error_count": 0,
        "skipped_count": 6,
        "xfailed_count": 2,
    }

    fail_sample = "======= 3 failed, 10 passed, 2 errors in 4.10s ======="
    fail_counts = oracle_gate.parse_pytest_summary(fail_sample)
    assert fail_counts["failed_count"] == 3
    assert fail_counts["passed_count"] == 10
    assert fail_counts["error_count"] == 2


def test_check_diff_static_ratchet_empty_list(tmp_path):
    result = oracle_gate.check_diff_static_ratchet([], str(tmp_path))
    assert result["passed"] is True
    assert result["files_checked"] == []


def test_check_diff_static_ratchet_invokes_tools(tmp_path):
    sh_file = tmp_path / "scripts" / "demo.sh"
    py_file = tmp_path / "scripts" / "demo.py"
    sh_file.parent.mkdir(parents=True)
    sh_file.write_text("#!/bin/bash\necho ok\n", encoding="utf-8")
    py_file.write_text("x = 1\n", encoding="utf-8")

    with patch("oracle_gate.find_venv_tool", side_effect=lambda name, _: f"/usr/bin/{name}"), \
         patch("oracle_gate.subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")) as mock_run:
        result = oracle_gate.check_diff_static_ratchet(
            ["scripts/demo.sh", "scripts/demo.py"],
            str(tmp_path),
        )
        assert result["passed"] is True
        assert result["files_checked"] == ["scripts/demo.py", "scripts/demo.sh"]
        invoked_bins = [call.args[0][0] for call in mock_run.call_args_list]
        assert invoked_bins == ["bash", "/usr/bin/shellcheck", "/usr/bin/mypy", "/usr/bin/vulture"]


def test_main_json_and_record(tmp_path, capsys):
    record_file = tmp_path / "history.jsonl"
    fake_report = {
        "timestamp": "2026-12-14T00:00:00+00:00",
        "base_ref": "HEAD",
        "passed": True,
        "total_duration_s": 0.42,
        "checks": {
            "nomad_tls_invariant": {"passed": True, "duration_s": 0.1, "violations": []},
        },
    }

    with patch("oracle_gate.run_oracle", return_value=fake_report):
        rc = oracle_gate.main(["--json", "--record", str(record_file)])
        assert rc == 0

    stdout_data = json.loads(capsys.readouterr().out)
    assert stdout_data["passed"] is True
    recorded_lines = record_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(recorded_lines) == 1
    assert json.loads(recorded_lines[0])["total_duration_s"] == 0.42


def test_main_returns_1_on_failure():
    fake_report = {
        "timestamp": "2026-12-14T00:00:00+00:00",
        "base_ref": "HEAD",
        "passed": False,
        "total_duration_s": 0.25,
        "checks": {
            "nomad_tls_invariant": {"passed": False, "duration_s": 0.1, "violations": ["bad:1"]},
        },
    }

    with patch("oracle_gate.run_oracle", return_value=fake_report):
        assert oracle_gate.main(["--skip-tests"]) == 1


def test_agent_fast_check_oracle_flag_and_syntax():
    script_path = os.path.join(REPO_ROOT, "scripts", "agent_fast_check.sh")
    syntax_res = subprocess.run(["bash", "-n", script_path], capture_output=True, text=True)
    assert syntax_res.returncode == 0, syntax_res.stderr

    help_res = subprocess.run(["bash", script_path, "--help"], capture_output=True, text=True)
    assert help_res.returncode == 0, help_res.stderr
    assert "--oracle" in help_res.stdout


def test_main_repo_root_targets_worktree(tmp_path, capsys):
    ans_dir = tmp_path / "ansible" / "tasks"
    ans_dir.mkdir(parents=True)
    (ans_dir / "bad.yaml").write_text(
        "NOMAD_CLIENT_KEY: /etc/nomad.d/tls/key.pem\n",
        encoding="utf-8",
    )

    rc = oracle_gate.main(["--repo-root", str(tmp_path), "--skip-tests", "--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["passed"] is False
    assert out["checks"]["nomad_tls_invariant"]["passed"] is False
