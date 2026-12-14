import os
import sys
from unittest.mock import MagicMock, patch

import requests

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../scripts")))

import run_smol_recovery


def test_find_pi_binary_prefers_local_node_modules(tmp_path):
    local_bin = tmp_path / "node_modules" / ".bin" / "pi"
    local_bin.parent.mkdir(parents=True)
    local_bin.write_text("#!/bin/sh\nexit 0\n")
    local_bin.chmod(0o755)

    with patch("run_smol_recovery.shutil.which", return_value="/usr/bin/pi"):
        assert run_smol_recovery.find_pi_binary(str(tmp_path)) == str(local_bin)


def test_find_pi_binary_falls_back_to_path(tmp_path):
    with patch("run_smol_recovery.shutil.which", return_value="/usr/bin/pi"):
        assert run_smol_recovery.find_pi_binary(str(tmp_path)) == "/usr/bin/pi"


def test_ensure_recovery_branch_branches_off_main(tmp_path):
    with patch("run_smol_recovery.subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout="main\n"),
            MagicMock(returncode=0, stdout=""),
        ]
        branch = run_smol_recovery.ensure_recovery_branch(str(tmp_path))
        assert branch is not None
        assert branch.startswith("recovery/bootstrap-")
        assert mock_run.call_args_list[1][0][0][:3] == ["git", "checkout", "-b"]


def test_ensure_recovery_branch_keeps_existing_feature_branch(tmp_path):
    with patch("run_smol_recovery.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="feat/my-fix\n")
        branch = run_smol_recovery.ensure_recovery_branch(str(tmp_path))
        assert branch == "feat/my-fix"
        assert mock_run.call_count == 1


def test_main_dispatches_to_pi_with_model_and_api_key(monkeypatch):
    monkeypatch.delenv("AGENT_API_BASE", raising=False)
    monkeypatch.setenv("AGENT_MODEL", "anthropic/claude-sonnet")
    monkeypatch.setenv("AGENT_API_KEY", "sk-test")
    monkeypatch.delenv("RECOVERY_BACKEND", raising=False)

    with patch("run_smol_recovery.find_pi_binary", return_value="/usr/bin/pi"), \
         patch("run_smol_recovery.ensure_recovery_branch", return_value="recovery/bootstrap-123"), \
         patch("run_smol_recovery.subprocess.run", return_value=MagicMock(returncode=0)) as mock_run:
        rc = run_smol_recovery.main(["fix the failure"])
        assert rc == 0
        assert mock_run.call_args[0][0] == [
            "/usr/bin/pi",
            "--print",
            "--no-session",
            "--no-extensions",
            "--no-mcp",
            "--model",
            "anthropic/claude-sonnet",
            "--api-key",
            "sk-test",
            "--",
            "fix the failure",
        ]


def test_main_dispatches_to_pi_without_optional_flags(monkeypatch):
    monkeypatch.delenv("AGENT_API_BASE", raising=False)
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    monkeypatch.delenv("AGENT_API_KEY", raising=False)
    monkeypatch.delenv("RECOVERY_BACKEND", raising=False)

    with patch("run_smol_recovery.find_pi_binary", return_value="/usr/bin/pi"), \
         patch("run_smol_recovery.ensure_recovery_branch", return_value="recovery/bootstrap-123"), \
         patch("run_smol_recovery.subprocess.run", return_value=MagicMock(returncode=0)) as mock_run:
        rc = run_smol_recovery.main(["fix the failure"])
        assert rc == 0
        assert mock_run.call_args[0][0] == [
            "/usr/bin/pi",
            "--print",
            "--no-session",
            "--no-extensions",
            "--no-mcp",
            "--",
            "fix the failure",
        ]


def test_main_backend_pi_missing_returns_1(monkeypatch):
    monkeypatch.delenv("AGENT_API_BASE", raising=False)
    monkeypatch.setenv("RECOVERY_BACKEND", "pi")

    with patch("run_smol_recovery.find_pi_binary", return_value=None):
        assert run_smol_recovery.main(["fix the failure"]) == 1


def test_main_dispatches_to_openai_compat_diagnosis(monkeypatch, capsys):
    monkeypatch.setenv("AGENT_API_BASE", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("AGENT_MODEL", "qwen3:14b")
    monkeypatch.setenv("AGENT_API_KEY", "sk-dummy")
    monkeypatch.delenv("RECOVERY_BACKEND", raising=False)

    mock_resp = MagicMock()
    mock_resp.json.return_value = {"choices": [{"message": {"content": "Root cause: permissions"}}]}
    mock_resp.raise_for_status.return_value = None

    with patch("run_smol_recovery.find_pi_binary", return_value="/usr/bin/pi"), \
         patch("run_smol_recovery.requests.post", return_value=mock_resp) as mock_post:
        rc = run_smol_recovery.main(["analyze failure"])
        assert rc == 2
        assert mock_post.call_args[0][0] == "http://127.0.0.1:11434/v1/chat/completions"
        assert "verify" not in mock_post.call_args[1]
        captured = capsys.readouterr()
        assert "Root cause: permissions" in captured.out


def test_main_openai_compat_network_error_returns_1(monkeypatch):
    monkeypatch.setenv("AGENT_API_BASE", "http://127.0.0.1:11434/v1")
    monkeypatch.delenv("RECOVERY_BACKEND", raising=False)

    with patch("run_smol_recovery.find_pi_binary", return_value=None), \
         patch("run_smol_recovery.requests.post", side_effect=requests.RequestException("conn refused")):
        assert run_smol_recovery.main(["analyze failure"]) == 1


def test_main_no_backend_returns_1(monkeypatch):
    monkeypatch.delenv("AGENT_API_BASE", raising=False)
    monkeypatch.delenv("RECOVERY_BACKEND", raising=False)

    with patch("run_smol_recovery.find_pi_binary", return_value=None):
        assert run_smol_recovery.main(["analyze failure"]) == 1
