import json
import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../scripts")))

import safe_outputs_executor


def _valid_manifest():
    return {
        "schema_version": "1.0",
        "session_id": "0123456789abcdef",
        "repo_slug": "LokiMetaSmith/llama-cluster-upbringing-script",
        "issue_number": 12,
        "stage": "implement",
        "limits": {"max_issues": 3, "max_prs": 1},
        "intents": [
            {
                "action": "open_pull_request",
                "title": "Fix health check",
                "body": "Fixes health endpoint",
                "source_branch": "agent/repo-issue-12-implement",
                "target_branch": "main",
            },
            {
                "action": "promote_memory",
                "target": "memory_service",
                "content": "Verified fix on branch agent/repo-issue-12-implement",
            },
        ],
    }


def test_valid_manifest_passes_dry_run():
    res = safe_outputs_executor.execute_manifest(_valid_manifest(), apply=False)
    assert res["passed"] is True
    assert res["dry_run"] is True
    assert res["violations"] == []


def test_rejects_protected_source_branch_and_non_main_target():
    m1 = _valid_manifest()
    m1["intents"][0]["source_branch"] = "main"
    assert safe_outputs_executor.validate_manifest(m1)

    m2 = _valid_manifest()
    m2["intents"][0]["target_branch"] = "develop"
    assert safe_outputs_executor.validate_manifest(m2)


def test_rejects_quota_cap_overflow_and_unknown_action():
    m1 = _valid_manifest()
    m1["intents"].append(dict(m1["intents"][0]))
    assert safe_outputs_executor.validate_manifest(m1)

    m2 = _valid_manifest()
    m2["intents"] = [
        {"action": "create_issue", "title": f"I{i}", "body": "b"} for i in range(4)
    ]
    assert safe_outputs_executor.validate_manifest(m2)

    m3 = _valid_manifest()
    m3["intents"] = [{"action": "delete_repo"}]
    assert safe_outputs_executor.validate_manifest(m3)


def test_rejects_secret_tls_bypass_and_daemon_cert_in_body_or_patch():
    m = _valid_manifest()
    res_key = safe_outputs_executor.execute_manifest(
        m,
        patch_text="+-----BEGIN OPENSSH PRIVATE KEY-----\n+secret\n",
    )
    assert res_key["passed"] is False

    res_tls = safe_outputs_executor.execute_manifest(
        m,
        patch_text="+requests.get(url, verify=False)\n",
    )
    assert res_tls["passed"] is False

    m_body = _valid_manifest()
    m_body["intents"][0]["body"] = "NOMAD_CLIENT_KEY: /etc/nomad.d/tls/key.pem"
    res_nomad = safe_outputs_executor.execute_manifest(m_body)
    assert res_nomad["passed"] is False


def test_apply_dispatches_forgejo_pr_and_memory_event_with_strict_tls(tmp_path):
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(json.dumps(_valid_manifest()), encoding="utf-8")

    mock_pr_resp = MagicMock()
    mock_pr_resp.content = b'{"html_url": "http://100.64.0.1:3002/o/r/pulls/3"}'
    mock_pr_resp.json.return_value = {"html_url": "http://100.64.0.1:3002/o/r/pulls/3"}

    mock_mem_resp = MagicMock()
    mock_mem_resp.content = b'{"status": "success"}'
    mock_mem_resp.json.return_value = {"status": "success"}

    with patch.dict(os.environ, {"FORGEJO_TOKEN": "tok-123"}), \
         patch("safe_outputs_executor.requests.post", side_effect=[mock_pr_resp, mock_mem_resp]) as mock_post:
        rc = safe_outputs_executor.main([
            str(manifest_file),
            "--apply",
            "--forgejo-url", "http://100.64.0.1:3002",
            "--memory-service-url", "http://100.64.0.1:8000",
            "--json",
        ])
        assert rc == 0
        assert mock_post.call_count == 2
        assert mock_post.call_args_list[0].args[0] == "http://100.64.0.1:3002/api/v1/repos/LokiMetaSmith/llama-cluster-upbringing-script/pulls"
        assert mock_post.call_args_list[1].args[0] == "http://100.64.0.1:8000/events"
        for call in mock_post.call_args_list:
            assert "verify" not in call.kwargs
