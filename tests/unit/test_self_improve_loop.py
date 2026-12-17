from datetime import datetime, timedelta, timezone
import json
import os
import re
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../scripts")))

import self_improve_loop

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def test_count_recent_runs_filters_noop_and_old(tmp_path):
    history = tmp_path / "history.jsonl"
    now = datetime.now(timezone.utc)
    entries = [
        {"timestamp": now.isoformat(), "status": "verified"},
        {"timestamp": now.isoformat(), "status": "oracle_failed"},
        {"timestamp": now.isoformat(), "status": "healthy_noop"},
        {"timestamp": now.isoformat(), "status": "dry_run"},
        {"timestamp": now.isoformat(), "status": "rate_limited"},
        {"timestamp": (now - timedelta(hours=30)).isoformat(), "status": "verified"},
    ]
    history.write_text("\n".join(json.dumps(e) for e in entries) + "\nnot-json\n", encoding="utf-8")

    assert self_improve_loop.count_recent_runs(str(history), hours=24) == 2


def test_select_candidate_priorities_and_healthy():
    healthy_probe = {
        "nomad_jobs": [{"id": "pipecat-app", "status": "running", "healthy": True}],
        "systemd_services": [{"name": "nomad", "status": "healthy"}],
        "consul_checks": [{"service": "pipecat", "healthy": True}],
    }
    assert self_improve_loop.select_candidate(healthy_probe) is None

    unhealthy_probe = {
        "nomad_jobs": [
            {"id": "dead-job", "status": "dead", "healthy": False},
            {"id": "beszel-hub", "status": "pending", "healthy": False},
        ],
        "systemd_services": [],
        "consul_checks": [],
    }
    cand = self_improve_loop.select_candidate(unhealthy_probe)
    assert cand is not None
    assert cand["kind"] == "nomad_job"
    assert cand["target"] == "beszel-hub"

    explicit = self_improve_loop.select_candidate(healthy_probe, explicit_task="Add unit test")
    assert explicit is not None
    assert explicit["kind"] == "explicit_task"


def test_verify_worktree_rejects_oracle_tampering(tmp_path):
    res = self_improve_loop.verify_worktree(
        str(tmp_path),
        ["scripts/oracle_gate.py", "pipecatapp/app.py"],
        skip_tests=True,
    )
    assert res["passed"] is False
    assert res["reason"] == "protected_oracle_modified"
    assert res["tampered_files"] == ["scripts/oracle_gate.py"]


def test_build_safe_outputs_manifest_matches_schema():
    schema_path = os.path.join(
        REPO_ROOT, "ansible", "roles", "lightweight_auth_proxy", "files", "safe_outputs_schema.json"
    )
    with open(schema_path, "r", encoding="utf-8") as handle:
        schema = json.load(handle)

    session = {
        "session_id": "0123456789abcdef",
        "repo": "LokiMetaSmith/llama-cluster-upbringing-script",
        "issue_number": 42,
        "stage": "implement",
        "branch": "agent/LokiMetaSmith-llama-cluster-upbringing-script-issue-42-implement",
    }
    candidate = {"kind": "nomad_job", "target": "beszel-hub", "title": "Fix beszel-hub placement"}
    oracle_report = {"passed": True}

    manifest = self_improve_loop.build_safe_outputs_manifest(
        session, candidate, oracle_report, ["ansible/jobs/beszel.nomad"]
    )
    assert manifest["schema_version"] == "1.0"
    assert re.match(r"^[a-f0-9]{16}$", manifest["session_id"])
    assert manifest["limits"] == {"max_issues": 3, "max_prs": 1}
    assert manifest["intents"][0]["action"] == "open_pull_request"
    assert manifest["intents"][0]["source_branch"].startswith("agent/")
    assert manifest["intents"][0]["target_branch"] == "main"

    try:
        import jsonschema  # type: ignore

        jsonschema.validate(instance=manifest, schema=schema)
    except ImportError:
        pass


def test_open_forgejo_pr_enforces_agent_branch_and_strict_tls():
    assert (
        self_improve_loop.open_forgejo_pr(
            "http://100.64.0.1:3002", "tok", "owner/repo", "t", "b", "main", "main"
        )
        is None
    )

    mock_resp = MagicMock(status_code=201)
    mock_resp.json.return_value = {"html_url": "http://100.64.0.1:3002/owner/repo/pulls/7"}
    with patch("self_improve_loop.requests.post", return_value=mock_resp) as mock_post:
        url = self_improve_loop.open_forgejo_pr(
            "http://100.64.0.1:3002",
            "secret-tok",
            "owner/repo",
            "Fix job",
            "Body",
            "agent/repo-issue-1-implement",
            "main",
        )
        assert url == "http://100.64.0.1:3002/owner/repo/pulls/7"
        assert mock_post.call_args[1]["headers"]["Authorization"] == "token secret-tok"
        assert "verify" not in mock_post.call_args[1]


def test_main_dry_run_records_trajectory(tmp_path, capsys):
    wt_dir = tmp_path / "wt"
    wt_dir.mkdir()
    history = tmp_path / "history.jsonl"
    session = {
        "session_id": "abcdef0123456789",
        "repo": "LokiMetaSmith/llama-cluster-upbringing-script",
        "issue_number": 5,
        "stage": "implement",
        "branch": "agent/repo-issue-5-implement",
        "worktree_path": str(wt_dir),
    }

    with patch("self_improve_loop.create_worktree", return_value=session), \
         patch("self_improve_loop.verify_worktree", return_value={"passed": True}), \
         patch("self_improve_loop.cleanup_worktree") as mock_cleanup:
        rc = self_improve_loop.main([
            "--task", "Check cluster",
            "--issue", "5",
            "--worktree-base-dir", str(tmp_path / "af"),
            "--history-file", str(history),
            "--dry-run",
            "--skip-tests",
            "--json",
        ])
        assert rc == 0
        mock_cleanup.assert_called_once()

    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "dry_run"
    assert out["oracle_passed"] is True
    assert len(history.read_text(encoding="utf-8").strip().splitlines()) == 1


def test_main_oracle_failed_returns_1_without_intents(tmp_path):
    wt_dir = tmp_path / "wt"
    wt_dir.mkdir()
    af_dir = tmp_path / "af"
    history = tmp_path / "history.jsonl"
    session = {
        "session_id": "1111222233334444",
        "repo": "LokiMetaSmith/llama-cluster-upbringing-script",
        "issue_number": 9,
        "stage": "implement",
        "branch": "agent/repo-issue-9-implement",
        "worktree_path": str(wt_dir),
    }

    with patch("self_improve_loop.create_worktree", return_value=session), \
         patch("self_improve_loop.run_pi_in_worktree", return_value=0), \
         patch("self_improve_loop.get_worktree_changed_files", return_value=["scripts/oracle_gate.py"]), \
         patch("self_improve_loop.cleanup_worktree"):
        rc = self_improve_loop.main([
            "--task", "Mutate",
            "--issue", "9",
            "--worktree-base-dir", str(af_dir),
            "--history-file", str(history),
            "--skip-tests",
        ])
        assert rc == 1
        assert not (af_dir / "intents" / "1111222233334444.json").exists()


def test_nomad_template_tls_and_periodic_invariants():
    tpl_path = os.path.join(REPO_ROOT, "ansible", "jobs", "self-improve-loop.nomad.j2")
    assert os.path.isfile(tpl_path)
    content = open(tpl_path, "r", encoding="utf-8").read()
    assert "periodic {" in content
    assert "prohibit_overlap = true" in content
    assert "cli.cert.pem" in content
    assert "cli.key.pem" in content
    assert "/cert.pem" not in content
    assert "/key.pem" not in content


def test_load_recent_reflection_lessons_and_prompt_injection(tmp_path):
    intents_dir = tmp_path / "intents"
    processed_dir = intents_dir / "processed"
    processed_dir.mkdir(parents=True)

    (intents_dir / "meta-reflect-1111111111111111.json").write_text(
        json.dumps({
            "intents": [
                {"action": "promote_memory", "target": "memory_service", "content": "Lesson from local intents"}
            ]
        }),
        encoding="utf-8",
    )
    (processed_dir / "meta-reflect-2222222222222222.json").write_text(
        json.dumps({
            "intents": [
                {"action": "promote_memory", "target": "memory_service", "content": "Lesson from processed dir"}
            ]
        }),
        encoding="utf-8",
    )

    mock_mem_resp = MagicMock(status_code=200)
    mock_mem_resp.json.return_value = [{"content": "Lesson from memory_service"}]
    with patch("self_improve_loop.requests.get", return_value=mock_mem_resp) as mock_get:
        lessons = self_improve_loop.load_recent_reflection_lessons(
            str(intents_dir),
            memory_service_url="http://100.64.0.1:8000",
            max_lessons=3,
        )
        assert "Lesson from local intents" in lessons
        assert "Lesson from processed dir" in lessons
        assert "Lesson from memory_service" in lessons
        assert "verify" not in mock_get.call_args.kwargs

    prompt = self_improve_loop.build_pi_prompt(
        {"kind": "nomad_job", "target": "beszel-hub", "title": "Fix job", "details": "{}"},
        "agent/repo-issue-1-implement",
        lessons=lessons,
    )
    assert "Recent Meta-Reflection Lessons:" in prompt
    assert "Lesson from memory_service" in prompt


def test_select_candidate_skips_cooldown_targets():
    probe_data = {
        "nomad_jobs": [
            {"id": "flaky-job", "status": "failed", "healthy": False},
            {"id": "healthy-actionable", "status": "pending", "healthy": False},
        ],
        "systemd_services": [],
        "consul_checks": [],
    }
    candidate = self_improve_loop.select_candidate(
        probe_data,
        cooldown_targets={"flaky-job"},
    )
    assert candidate is not None
    assert candidate["kind"] == "nomad_job"
    assert candidate["target"] == "healthy-actionable"


def test_load_runtime_config_and_tighter_rate_cap(tmp_path):
    base_dir = tmp_path / "agent-factory"
    base_dir.mkdir()
    history = tmp_path / "history.jsonl"
    from datetime import datetime, timezone

    now_iso = datetime.now(timezone.utc).isoformat()
    history.write_text(
        "\n".join(json.dumps({"timestamp": now_iso, "status": "completed"}) for _ in range(2))
        + "\n",
        encoding="utf-8",
    )
    (base_dir / "runtime_config.json").write_text(
        json.dumps({"effective_max_daily_runs": 2, "selected_model": "strix-halo/Qwen4"}),
        encoding="utf-8",
    )

    rc = self_improve_loop.main(
        [
            "--worktree-base-dir",
            str(base_dir),
            "--history-file",
            str(history),
            "--max-daily-runs",
            "10",
            "--json",
        ]
    )
    assert rc == 0
    lines = [json.loads(line) for line in history.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines[-1]["status"] == "rate_limited"


def test_select_candidate_prioritizes_topology_failures_and_builds_prompt():
    topology_failures = [
        {
            "id": "noisy-on-cooldown",
            "status": "pending",
            "source": "nomad",
            "restarts": 9999,
            "when": "2026-12-15T18:00:00+00:00",
            "how": "restarting",
        },
        {
            "id": "consul-only",
            "status": "unhealthy",
            "source": "consul",
            "restarts": 0,
            "when": None,
            "how": "connection refused",
        },
        {
            "id": "tool-server",
            "status": "pending",
            "source": "nomad",
            "task": "tool-server-core-task",
            "exit_code": 1,
            "restarts": 510,
            "when": "2026-12-15T18:05:00+00:00",
            "how": "ModuleNotFoundError: No module named 'aiohttp'",
        },
    ]
    candidate = self_improve_loop.select_candidate(
        probe_data={},
        cooldown_targets={"noisy-on-cooldown"},
        topology_failures=topology_failures,
    )
    assert candidate is not None
    assert candidate["kind"] == "service_failure"
    assert candidate["target"] == "tool-server"
    assert candidate["diagnostics"]["exit_code"] == 1

    candidate["diagnostics"]["logs_excerpt"] = "Traceback... No module named 'aiohttp'"
    prompt = self_improve_loop.build_pi_prompt(candidate, "agent/fix-tool-server")
    assert "Failure Diagnostics:" in prompt
    assert "tool-server-core-task" in prompt
    assert "Recent Task Logs:" in prompt
    assert "No module named 'aiohttp'" in prompt


def test_fetch_topology_failures_handles_http_200_and_error():
    from unittest.mock import MagicMock, patch

    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {"failures": [{"id": "forgejo-http", "status": "unhealthy"}]}
    with patch.object(self_improve_loop.requests, "get", return_value=ok_resp):
        assert self_improve_loop.fetch_topology_failures("http://127.0.0.1:8007") == [
            {"id": "forgejo-http", "status": "unhealthy"}
        ]
    assert self_improve_loop.fetch_topology_failures("") == []


def test_fetch_nomad_task_logs_skips_unknown_task_alloc():
    from unittest.mock import MagicMock, patch

    status_out = (
        "27b622aa  c812  tool-server-rea   0  run  running\n"
        "672be175  c812  tool-server-core  0  run  pending\n"
    )
    responses = [
        MagicMock(returncode=0, stdout=status_out, stderr=""),
        MagicMock(returncode=1, stdout="", stderr='Unexpected response code: 400 (unknown task name "tool-server-core-task")'),
        MagicMock(returncode=1, stdout="", stderr='Unexpected response code: 400 (unknown task name "tool-server-core-task")'),
        MagicMock(returncode=0, stdout="", stderr="ModuleNotFoundError: No module named 'aiohttp'"),
    ]
    with (
        patch.object(self_improve_loop.shutil, "which", return_value="/usr/local/bin/nomad"),
        patch.object(self_improve_loop.os.path, "exists", return_value=True),
        patch.object(self_improve_loop.subprocess, "run", side_effect=responses),
    ):
        logs = self_improve_loop.fetch_nomad_task_logs("tool-server", task_name="tool-server-core-task")
    assert "No module named 'aiohttp'" in logs


def test_run_pi_in_worktree_returns_124_on_timeout(tmp_path):
    from unittest.mock import patch

    with (
        patch.object(self_improve_loop, "_find_pi", return_value="/usr/bin/pi"),
        patch.object(
            self_improve_loop.subprocess,
            "run",
            side_effect=self_improve_loop.subprocess.TimeoutExpired(cmd="pi", timeout=5),
        ),
    ):
        rc = self_improve_loop.run_pi_in_worktree(str(tmp_path), "hello", timeout=5)
    assert rc == 124


def test_push_branch_to_forgejo_uses_env_header_and_guards_branch(tmp_path):
    from unittest.mock import MagicMock, patch

    assert (
        self_improve_loop.push_branch_to_forgejo(
            str(tmp_path), "http://100.64.0.1:3002", "secret-tok", "owner/repo", "main"
        )
        is False
    )

    with patch.object(
        self_improve_loop.subprocess,
        "run",
        return_value=MagicMock(returncode=0, stdout="", stderr=""),
    ) as mock_run:
        ok = self_improve_loop.push_branch_to_forgejo(
            str(tmp_path),
            "http://100.64.0.1:3002/",
            "secret-tok",
            "LokiMetaSmith/llama-cluster-upbringing-script",
            "agent/repo-issue-5-implement",
        )
    assert ok is True
    cmd = mock_run.call_args.args[0]
    assert cmd == [
        "git",
        "push",
        "http://100.64.0.1:3002/LokiMetaSmith/llama-cluster-upbringing-script.git",
        "HEAD:refs/heads/agent/repo-issue-5-implement",
    ]
    assert "secret-tok" not in " ".join(cmd)
    env = mock_run.call_args.kwargs["env"]
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_CONFIG_KEY_1"] == "http.extraHeader"
    assert env["GIT_CONFIG_VALUE_1"].startswith("Authorization: Basic ")


def test_main_open_pr_pushes_and_omits_duplicate_pr_intent(tmp_path):
    from unittest.mock import patch

    wt_dir = tmp_path / "wt"
    wt_dir.mkdir()
    af_dir = tmp_path / "af"
    history = tmp_path / "history.jsonl"
    tok_file = tmp_path / "forgejo_token"
    tok_file.write_text("tok-from-file\n", encoding="utf-8")
    session = {
        "session_id": "aaaa1111bbbb2222",
        "repo": "LokiMetaSmith/llama-cluster-upbringing-script",
        "issue_number": 5,
        "stage": "implement",
        "branch": "agent/repo-issue-5-implement",
        "worktree_path": str(wt_dir),
    }

    with (
        patch.dict(
            os.environ,
            {
                "FORGEJO_URL": "http://100.64.0.1:3002",
                "FORGEJO_TOKEN_FILE": str(tok_file),
            },
            clear=False,
        ),
        patch("self_improve_loop.create_worktree", return_value=session),
        patch("self_improve_loop.run_pi_in_worktree", return_value=0),
        patch("self_improve_loop.get_worktree_changed_files", return_value=["README.md"]),
        patch("self_improve_loop.verify_worktree", return_value={"passed": True}),
        patch("self_improve_loop._commit_worktree_changes", return_value=True),
        patch("self_improve_loop.push_branch_to_forgejo", return_value=True) as mock_push,
        patch(
            "self_improve_loop.open_forgejo_pr",
            return_value="http://100.64.0.1:3002/LokiMetaSmith/llama-cluster-upbringing-script/pulls/7",
        ) as mock_pr,
        patch("self_improve_loop.cleanup_worktree"),
    ):
        rc = self_improve_loop.main(
            [
                "--task",
                "Fix doc",
                "--issue",
                "5",
                "--worktree-base-dir",
                str(af_dir),
                "--history-file",
                str(history),
                "--open-pr",
            ]
        )

    assert rc == 0
    assert mock_push.call_count == 1
    assert mock_pr.call_count == 1
    assert mock_push.call_args.args[2] == "tok-from-file"

    manifest = json.loads((af_dir / "intents" / "aaaa1111bbbb2222.json").read_text(encoding="utf-8"))
    actions = [item["action"] for item in manifest["intents"]]
    assert actions == ["promote_memory"]
    assert "pulls/7" in manifest["intents"][0]["content"]

    traj = json.loads(history.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert traj["status"] == "pr_opened"
    assert traj["pr_url"].endswith("/pulls/7")


def test_main_no_changes_records_oracle_passed_none(tmp_path):
    from unittest.mock import patch

    wt_dir = tmp_path / "wt"
    wt_dir.mkdir()
    af_dir = tmp_path / "af"
    history = tmp_path / "history.jsonl"
    session = {
        "session_id": "bbbb2222cccc3333",
        "repo": "LokiMetaSmith/llama-cluster-upbringing-script",
        "issue_number": 6,
        "stage": "implement",
        "branch": "agent/repo-issue-6-implement",
        "worktree_path": str(wt_dir),
    }

    with (
        patch("self_improve_loop.create_worktree", return_value=session),
        patch("self_improve_loop.run_pi_in_worktree", return_value=0),
        patch("self_improve_loop.get_worktree_changed_files", return_value=[]),
        patch("self_improve_loop.cleanup_worktree"),
    ):
        rc = self_improve_loop.main(
            [
                "--task",
                "Inspect grafana",
                "--issue",
                "6",
                "--worktree-base-dir",
                str(af_dir),
                "--history-file",
                str(history),
            ]
        )

    assert rc == 0
    traj = json.loads(history.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert traj["status"] == "no_changes"
    assert traj["oracle_passed"] is None


def test_select_candidate_skips_hull_dead_and_coalesces_templated_service():
    failures = [
        {"id": "self-improve-loop", "source": "nomad", "status": "pending", "how": "pending placement", "restarts": 0},
        {"id": "radicle", "source": "nomad", "status": "failed", "how": "Nomad job is dead", "restarts": 0},
        {"id": "world-model-api", "source": "consul", "status": "warning", "how": "[alive] check warning", "restarts": 0},
        {"id": "opengist-http", "source": "consul", "status": "unhealthy", "how": "dial tcp 100.64.0.1:6157: connection refused", "restarts": 0},
        {"id": "opengist-ssh", "source": "consul", "status": "unhealthy", "how": "dial tcp 100.64.0.1:2222: connection refused", "restarts": 0},
    ]
    cand = self_improve_loop.select_candidate(probe_data={}, topology_failures=failures)
    assert cand is not None
    assert cand["target"] == "opengist"
    assert set(cand["consul_services"]) == {"opengist-http", "opengist-ssh"}
    assert "ansible/roles/opengist/templates/opengist.nomad.j2" in cand["template_files"]

    prompt = self_improve_loop.build_pi_prompt(cand, "agent/fix-opengist")
    assert "Target Template Files" in prompt
    assert "ansible/roles/opengist/templates/opengist.nomad.j2" in prompt


def test_run_pi_in_worktree_passes_offline_no_context_flags_and_captures_output(tmp_path):
    from unittest.mock import patch

    sink = []
    secret_env = {
        "FORGEJO_TOKEN": "secret-tok",
        "FORGEJO_TOKEN_FILE": "/var/lib/agent-factory/forgejo_token",
        "FORGEJO_API_TOKEN": "secret-api",
        "NOMAD_CLIENT_CERT": "/etc/nomad.d/tls/cli.cert.pem",
        "NOMAD_CLIENT_KEY": "/etc/nomad.d/tls/cli.key.pem",
        "NOMAD_TOKEN": "nomad-tok",
        "GITHUB_TOKEN": "gh-tok",
        "GH_TOKEN": "gh-tok2",
    }
    with (
        patch.dict(os.environ, secret_env),
        patch.object(self_improve_loop, "_find_pi", return_value="/usr/bin/pi"),
        patch.object(
            self_improve_loop.subprocess,
            "run",
            return_value=MagicMock(returncode=0, stdout="Inspected opengist.nomad.j2", stderr=""),
        ) as mock_run,
    ):
        rc = self_improve_loop.run_pi_in_worktree(str(tmp_path), "fix bug", output_sink=sink)
    assert rc == 0
    cmd = mock_run.call_args.args[0]
    assert "--no-context-files" in cmd
    assert "--offline" in cmd
    assert sink == ["Inspected opengist.nomad.j2"]
    passed_env = mock_run.call_args.kwargs["env"]
    for key in secret_env:
        assert key not in passed_env


def test_main_pauses_at_open_pr_wip_limit(tmp_path, capsys):
    from unittest.mock import patch

    af_dir = tmp_path / "af"
    history = tmp_path / "history.jsonl"
    open_prs = [
        {"head": {"ref": "agent/a"}, "title": "PR 1"},
        {"head": {"ref": "agent/b"}, "title": "PR 2"},
        {"head": {"ref": "agent/c"}, "title": "PR 3"},
    ]
    with (
        patch.dict(os.environ, {"FORGEJO_URL": "http://100.64.0.1:3002", "FORGEJO_TOKEN": "tok"}),
        patch("self_improve_loop.fetch_open_agent_prs", return_value=open_prs),
    ):
        rc = self_improve_loop.main(
            [
                "--worktree-base-dir",
                str(af_dir),
                "--history-file",
                str(history),
                "--max-open-prs",
                "3",
                "--json",
            ]
        )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "wip_limit_reached"
    assert out["open_agent_prs"] == 3


def test_main_defers_when_runtime_config_lacks_tool_capable_model(tmp_path, capsys):
    af_dir = tmp_path / "af"
    af_dir.mkdir(parents=True)
    history = tmp_path / "history.jsonl"
    (af_dir / "runtime_config.json").write_text(
        json.dumps(
            {
                "selected_model": "cluster-local/LFM2.5-1.2B",
                "selection_reason": "fallback_small_strong_unresponsive",
                "tool_capable": False,
                "cooldown_targets": [],
            }
        ),
        encoding="utf-8",
    )

    fake_candidate = {
        "target": "statsping",
        "title": "Fix statsping",
        "diagnostics": {},
        "template_files": ["ansible/roles/monitoring/templates/statsping.nomad.j2"],
    }
    fake_session = {
        "session_id": "s-defer-1",
        "branch": "agent/issue-1-implement",
        "worktree_path": str(tmp_path),
    }

    with (
        patch.dict(os.environ, {"AGENT_MODEL": "auto"}, clear=False),
        patch("self_improve_loop.select_candidate", return_value=fake_candidate),
        patch("self_improve_loop.create_worktree", return_value=fake_session),
        patch("self_improve_loop.cleanup_worktree"),
        patch("self_improve_loop.run_pi_in_worktree") as mock_pi,
    ):
        rc = self_improve_loop.main(
            [
                "--worktree-base-dir",
                str(af_dir),
                "--history-file",
                str(history),
                "--json",
            ]
        )

    assert rc == 0
    mock_pi.assert_not_called()
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "deferred_no_capable_model"
    assert self_improve_loop.count_recent_runs(str(history)) == 0
