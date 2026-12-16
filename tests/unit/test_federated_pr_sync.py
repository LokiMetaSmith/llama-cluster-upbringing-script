import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../scripts")))

import federated_pr_sync

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))


def test_resolve_forgejo_token_priority_and_file(tmp_path):
    tok_file = tmp_path / "forgejo_token"
    tok_file.write_text("file-tok-123\n", encoding="utf-8")

    with patch.dict(os.environ, {"FORGEJO_TOKEN_FILE": str(tok_file)}, clear=True):
        assert federated_pr_sync.resolve_forgejo_token() == "file-tok-123"

    with patch.dict(
        os.environ,
        {"FORGEJO_API_TOKEN": "api-tok-222", "FORGEJO_TOKEN_FILE": str(tok_file)},
        clear=True,
    ):
        assert federated_pr_sync.resolve_forgejo_token() == "api-tok-222"

    with patch.dict(
        os.environ,
        {"FORGEJO_TOKEN": "tok-111", "FORGEJO_API_TOKEN": "api-tok-222"},
        clear=True,
    ):
        assert federated_pr_sync.resolve_forgejo_token() == "tok-111"


def test_discover_peers_classifies_github_radicle_and_forgejo(tmp_path):
    remote_out = (
        "origin\tgit@github.com:LokiMetaSmith/llama-cluster-upbringing-script.git (fetch)\n"
        "origin\tgit@github.com:LokiMetaSmith/llama-cluster-upbringing-script.git (push)\n"
        "rad\trad://z3gqcJUoA1n9HaHKufZs5FCSGazv5 (fetch)\n"
        "rad\trad://z3gqcJUoA1n9HaHKufZs5FCSGazv5 (push)\n"
    )
    with patch.object(
        federated_pr_sync.subprocess,
        "run",
        return_value=MagicMock(returncode=0, stdout=remote_out, stderr=""),
    ):
        peers = federated_pr_sync.discover_peers(
            repo_root=str(tmp_path),
            forgejo_url="http://100.64.0.1:3002",
            repo_slug="LokiMetaSmith/llama-cluster-upbringing-script",
        )

    by_name = {p["name"]: p for p in peers}
    assert by_name["origin"]["kind"] == "github"
    assert by_name["rad"]["kind"] == "radicle"
    assert by_name["rad"]["trust_policy"] == "selective_oracle_gated"
    assert by_name["forgejo"]["kind"] == "forgejo"
    assert by_name["forgejo"]["url"] == "http://100.64.0.1:3002/LokiMetaSmith/llama-cluster-upbringing-script.git"


def test_list_forgejo_prs_normalizes_and_uses_strict_tls():
    mock_resp = MagicMock()
    mock_resp.json.return_value = [
        {
            "number": 4,
            "state": "open",
            "title": "Fix systemd unit",
            "head": {"ref": "agent/repo-issue-4-implement"},
            "base": {"ref": "main"},
            "user": {"login": "LokiMetaSmith"},
            "updated_at": "2026-12-16T10:00:00Z",
            "html_url": "http://100.64.0.1:3002/o/r/pulls/4",
        }
    ]
    with patch.object(federated_pr_sync.requests, "get", return_value=mock_resp) as mock_get:
        prs = federated_pr_sync.list_forgejo_prs(
            "http://100.64.0.1:3002",
            "LokiMetaSmith/llama-cluster-upbringing-script",
            token="tok-abc",
            state="open",
        )

    assert len(prs) == 1
    assert prs[0]["number"] == 4
    assert prs[0]["head_branch"] == "agent/repo-issue-4-implement"
    assert prs[0]["author"] == "LokiMetaSmith"
    assert "verify" not in mock_get.call_args.kwargs
    assert mock_get.call_args.kwargs["headers"]["Authorization"] == "token tok-abc"


def test_sync_mirror_uses_env_header_and_supports_dry_run(tmp_path):
    responses = [
        MagicMock(returncode=0, stdout="", stderr=""),
        MagicMock(returncode=0, stdout="deadbeef1234\n", stderr=""),
        MagicMock(returncode=0, stdout="", stderr="Everything up-to-date\n"),
    ]
    with patch.object(federated_pr_sync.subprocess, "run", side_effect=responses) as mock_run:
        res = federated_pr_sync.sync_mirror(
            repo_root=str(tmp_path),
            source_remote="origin",
            source_branch="main",
            target_url="http://100.64.0.1:3002",
            repo_slug="LokiMetaSmith/llama-cluster-upbringing-script",
            target_branch="main",
            token="secret-fj-token",
            dry_run=False,
        )

    assert res["ok"] is True
    assert res["commit"] == "deadbeef1234"
    push_call = mock_run.call_args_list[2]
    assert push_call.args[0] == [
        "git",
        "push",
        "http://100.64.0.1:3002/LokiMetaSmith/llama-cluster-upbringing-script.git",
        "FETCH_HEAD:refs/heads/main",
    ]
    assert "secret-fj-token" not in " ".join(push_call.args[0])
    assert push_call.kwargs["env"]["GIT_CONFIG_COUNT"] == "2"
    assert push_call.kwargs["env"]["GIT_CONFIG_KEY_1"] == "http.extraHeader"


def test_pull_forgejo_pr_guards_protected_branch_and_verifies(tmp_path):
    with pytest.raises(ValueError, match="protected"):
        federated_pr_sync.pull_forgejo_pr(
            repo_root=str(tmp_path),
            forgejo_url="http://100.64.0.1:3002",
            repo_slug="o/r",
            pr_number=7,
            token="tok",
            local_branch="main",
        )

    with (
        patch.object(
            federated_pr_sync.subprocess,
            "run",
            side_effect=[
                MagicMock(returncode=0, stdout="", stderr=""),
                MagicMock(returncode=0, stdout="cafebabe\n", stderr=""),
            ],
        ),
        patch.object(federated_pr_sync, "verify_ref_with_oracle", return_value={"passed": True}),
    ):
        res = federated_pr_sync.pull_forgejo_pr(
            repo_root=str(tmp_path),
            forgejo_url="http://100.64.0.1:3002",
            repo_slug="o/r",
            pr_number=7,
            token="tok",
            verify=True,
        )

    assert res["ok"] is True
    assert res["local_branch"] == "peer/forgejo-pr-7"
    assert res["decision"] == "accept_candidate"


def test_push_pr_upstream_enforces_branch_protection_and_oracle(tmp_path):
    blocked_branch = federated_pr_sync.push_pr_upstream(
        repo_root=str(tmp_path),
        ref="HEAD",
        target_remote="origin",
        target_branch="main",
    )
    assert blocked_branch["ok"] is False
    assert blocked_branch["decision"] == "blocked_protected_branch"

    with (
        patch.object(
            federated_pr_sync.subprocess,
            "run",
            return_value=MagicMock(returncode=0, stdout="abc123\n", stderr=""),
        ) as mock_run,
        patch.object(federated_pr_sync, "verify_ref_with_oracle", return_value={"passed": False}),
    ):
        blocked_oracle = federated_pr_sync.push_pr_upstream(
            repo_root=str(tmp_path),
            ref="peer/forgejo-pr-4",
            target_remote="origin",
            target_branch="agent/repo-issue-4-implement",
            verify=True,
        )
    assert blocked_oracle["ok"] is False
    assert blocked_oracle["decision"] == "blocked_oracle_failed"
    assert mock_run.call_count == 1  # only git rev-parse; push never ran

    sub_responses = [
        MagicMock(returncode=0, stdout="abc123def\n", stderr=""),  # rev-parse
        MagicMock(returncode=0, stdout="git@github.com:LokiMetaSmith/llama-cluster-upbringing-script.git\n", stderr=""),
        MagicMock(returncode=0, stdout="", stderr=""),  # git push
        MagicMock(returncode=0, stdout="https://github.com/LokiMetaSmith/llama-cluster-upbringing-script/pull/99\n", stderr=""),
    ]
    with (
        patch.object(federated_pr_sync.subprocess, "run", side_effect=sub_responses) as mock_run,
        patch.object(federated_pr_sync, "verify_ref_with_oracle", return_value={"passed": True}),
        patch.object(federated_pr_sync.shutil, "which", return_value="/usr/bin/gh"),
    ):
        ok_res = federated_pr_sync.push_pr_upstream(
            repo_root=str(tmp_path),
            ref="peer/forgejo-pr-4",
            target_remote="origin",
            target_branch="agent/repo-issue-4-implement",
            verify=True,
            open_github_pr=True,
            title="Fix systemd unit",
        )
    assert ok_res["ok"] is True
    assert ok_res["pr_url"].endswith("/pull/99")
    assert ok_res["compare_url"] == (
        "https://github.com/LokiMetaSmith/llama-cluster-upbringing-script/compare/"
        "main...agent/repo-issue-4-implement?expand=1"
    )
    assert mock_run.call_args_list[2].args[0] == [
        "git",
        "push",
        "origin",
        "abc123def:refs/heads/agent/repo-issue-4-implement",
    ]


def test_federated_radicle_architecture_documented():
    rfc = open(os.path.join(REPO_ROOT, "docs", "AGENT_FACTORY_RFC.md"), "r", encoding="utf-8").read()
    agents_md = open(os.path.join(REPO_ROOT, "AGENTS.md"), "r", encoding="utf-8").read()
    docs_readme = open(os.path.join(REPO_ROOT, "docs", "README.md"), "r", encoding="utf-8").read()

    assert "Radicle" in rfc
    assert "selective" in rfc.lower()
    assert "scripts/federated_pr_sync.py" in rfc
    assert "Radicle" in agents_md
    assert "scripts/federated_pr_sync.py" in agents_md
    assert "AGENT_FACTORY_RFC.md" in docs_readme
