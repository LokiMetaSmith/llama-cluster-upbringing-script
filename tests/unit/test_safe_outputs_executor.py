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


def test_sweep_intents_dir_moves_and_audits(tmp_path):
    intents_dir = tmp_path / "intents"
    intents_dir.mkdir()

    # Empty dir returns passed=True, swept=0
    empty_res = safe_outputs_executor.sweep_intents_dir(str(intents_dir), apply=False)
    assert empty_res["passed"] is True
    assert empty_res["swept_count"] == 0

    (intents_dir / "01-good.json").write_text(json.dumps(_valid_manifest()), encoding="utf-8")
    bad_manifest = _valid_manifest()
    bad_manifest["intents"][0]["source_branch"] = "main"
    (intents_dir / "02-bad.json").write_text(json.dumps(bad_manifest), encoding="utf-8")

    res = safe_outputs_executor.sweep_intents_dir(str(intents_dir), apply=False)
    assert res["passed"] is False
    assert res["swept_count"] == 2
    assert res["processed"] == 1
    assert res["rejected"] == 1
    assert (intents_dir / "processed" / "01-good.json").is_file()
    assert (intents_dir / "rejected" / "02-bad.json").is_file()

    audit_lines = (intents_dir / "audit.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(audit_lines) == 2
    assert json.loads(audit_lines[0])["passed"] is True
    assert json.loads(audit_lines[1])["passed"] is False


def test_apply_token_file_and_409_pr_idempotent(tmp_path):
    tok_file = tmp_path / "forgejo_token"
    tok_file.write_text("file-token-xyz\n", encoding="utf-8")
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(json.dumps(_valid_manifest()), encoding="utf-8")

    conflict_resp = MagicMock()
    conflict_resp.status_code = 409
    mem_resp = MagicMock()
    mem_resp.status_code = 200
    mem_resp.content = b'{"status": "success"}'

    with (
        patch.dict(os.environ, {"FORGEJO_TOKEN_FILE": str(tok_file)}, clear=False),
        patch("safe_outputs_executor.requests.post", side_effect=[conflict_resp, mem_resp]) as mock_post,
    ):
        os.environ.pop("FORGEJO_TOKEN", None)
        os.environ.pop("FORGEJO_API_TOKEN", None)
        rc = safe_outputs_executor.main([
            str(manifest_file),
            "--apply",
            "--forgejo-url", "http://100.64.0.1:3002",
            "--memory-service-url", "http://100.64.0.1:8000",
        ])
    assert rc == 0
    assert mock_post.call_args_list[0].kwargs["headers"]["Authorization"] == "token file-token-xyz"


def test_create_issue_resolves_string_labels_and_defers_when_forgejo_unhealthy(tmp_path):
    manifest = {
        "schema_version": "1.0",
        "session_id": "0123456789abcdef",
        "repo_slug": "LokiMetaSmith/llama-cluster-upbringing-script",
        "issue_number": 1,
        "stage": "research",
        "limits": {"max_issues": 3, "max_prs": 1},
        "intents": [
            {
                "action": "create_issue",
                "title": "Meta reflection finding",
                "body": "Summary body",
                "labels": ["meta-reflection", "status/review", "nonexistent"],
            }
        ],
    }

    labels_resp = MagicMock()
    labels_resp.status_code = 200
    labels_resp.json.return_value = [
        {"id": 11, "name": "meta-reflection"},
        {"id": 22, "name": "status/review"},
    ]
    issue_resp = MagicMock()
    issue_resp.status_code = 201
    issue_resp.content = b'{"html_url": "http://100.64.0.1:3002/o/r/issues/9"}'
    issue_resp.json.return_value = {"html_url": "http://100.64.0.1:3002/o/r/issues/9"}

    with (
        patch("safe_outputs_executor.requests.get", return_value=labels_resp),
        patch("safe_outputs_executor.requests.post", return_value=issue_resp) as mock_post,
    ):
        res = safe_outputs_executor.execute_manifest(
            manifest,
            apply=True,
            forgejo_url="http://100.64.0.1:3002",
            forgejo_token="tok-123",
            forgejo_healthy=True,
        )
    assert res["passed"] is True
    assert mock_post.call_args.kwargs["json"]["labels"] == [11, 22]

    intents_dir = tmp_path / "intents"
    intents_dir.mkdir()
    (tmp_path / "runtime_config.json").write_text(
        json.dumps({"capabilities": {"forgejo_healthy": False, "memory_service_healthy": True}}),
        encoding="utf-8",
    )
    (intents_dir / "issue.json").write_text(json.dumps(manifest), encoding="utf-8")
    sweep_res = safe_outputs_executor.sweep_intents_dir(
        str(intents_dir),
        apply=True,
        forgejo_url="http://100.64.0.1:3002",
        forgejo_token="tok-123",
    )
    assert sweep_res["passed"] is True
    assert sweep_res["results"][0]["executed"] == [
        {"action": "create_issue", "status": "deferred_service_unhealthy"}
    ]
