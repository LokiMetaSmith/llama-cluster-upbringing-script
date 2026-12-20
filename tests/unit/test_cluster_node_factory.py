"""Unit tests for ClusterNodeFactory, failure reporting, and monitoring endpoints."""

from datetime import datetime, timedelta, timezone
import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
import pytest

from pipecatapp.cluster_node_factory import (
    ClusterNodeFactory,
    build_self_improve_status,
    extract_consul_failure,
    extract_nomad_failure,
)
import pipecatapp.web_server as web_server


@pytest.fixture(autouse=True)
def _reset_rate_limiters():
    web_server.strict_limiter.requests.clear()
    web_server.standard_limiter.requests.clear()
    web_server.monitor_poll_limiter.requests.clear()
    yield
    web_server.strict_limiter.requests.clear()
    web_server.standard_limiter.requests.clear()
    web_server.monitor_poll_limiter.requests.clear()


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
NS_TIME = 1_765_786_207_000_000_000  # 2025-12-15T08:10:07Z


def test_extract_nomad_failure_oom_and_healthy_cases():
    oom_alloc = {
        "ID": "99a90077-1111-2222-3333-444455556666",
        "JobID": "beszel-hub",
        "ClientStatus": "failed",
        "ModifyTime": NS_TIME,
        "TaskStates": {
            "beszel": {
                "State": "dead",
                "Failed": True,
                "Restarts": 3,
                "Events": [
                    {
                        "Type": "Terminated",
                        "Time": NS_TIME,
                        "DisplayMessage": "OOM Killed",
                        "Details": {"exit_code": "137", "oom_killed": "true"},
                    }
                ],
            }
        },
    }
    failure = extract_nomad_failure(oom_alloc)
    assert failure is not None
    assert failure["source"] == "nomad"
    assert failure["task"] == "beszel"
    assert failure["exit_code"] == 137
    assert failure["restarts"] == 3
    assert failure["when"] is not None
    assert "oom_killed=true" in failure["how"]
    assert "OOM Killed" in failure["how"]

    healthy_running = {
        "ID": "d66321c8-0000",
        "JobID": "pipecatapp",
        "ClientStatus": "running",
        "TaskStates": {"pipecat-app": {"State": "running", "Failed": False, "Restarts": 0, "Events": []}},
    }
    assert extract_nomad_failure(healthy_running) is None

    healthy_complete = {
        "ID": "d66321c8-1111",
        "JobID": "meta-reflect/periodic-123",
        "ClientStatus": "complete",
        "TaskStates": {
            "meta-reflect": {
                "State": "dead",
                "Failed": False,
                "Restarts": 0,
                "Events": [{"Type": "Terminated", "Details": {"exit_code": "0"}}],
            }
        },
    }
    assert extract_nomad_failure(healthy_complete) is None

    recovered_after_restart = {
        "ID": "8bb4fd08-1111",
        "JobID": "pipecat-app",
        "ClientStatus": "running",
        "TaskStates": {
            "pipecat-app": {
                "State": "running",
                "Failed": False,
                "Restarts": 1,
                "Events": [
                    {"Type": "Terminated", "Time": NS_TIME, "Details": {"exit_code": "137"}},
                    {"Type": "Started", "Time": NS_TIME + 1_000_000_000},
                ],
            }
        },
    }
    assert extract_nomad_failure(recovered_after_restart) is None

    actively_restarting = {
        "ID": "8bb4fd08-2222",
        "JobID": "pipecat-app",
        "ClientStatus": "running",
        "TaskStates": {
            "pipecat-app": {
                "State": "running",
                "Failed": False,
                "Restarts": 1,
                "Events": [
                    {"Type": "Terminated", "Time": NS_TIME, "Details": {"exit_code": "137"}},
                    {"Type": "Restarting", "Time": NS_TIME + 1_000_000_000, "DisplayMessage": "Task restarting in 17s"},
                ],
            }
        },
    }
    restarting_fail = extract_nomad_failure(actively_restarting)
    assert restarting_fail is not None
    assert restarting_fail["restarts"] == 1

    chronic_crash_looper = {
        "ID": "c80f0d5a-3333",
        "JobID": "memory-graph",
        "ClientStatus": "running",
        "TaskStates": {
            "server": {
                "State": "running",
                "Failed": False,
                "Restarts": 10,
                "Events": [
                    {"Type": "Terminated", "Time": NS_TIME, "Details": {"exit_code": "1"}},
                    {"Type": "Started", "Time": NS_TIME + 1_000_000_000},
                ],
            }
        },
    }
    chronic_fail = extract_nomad_failure(chronic_crash_looper)
    assert chronic_fail is not None
    assert chronic_fail["restarts"] == 10

    stably_running_with_clean_prestart = {
        "ID": "29b1c98a-1760",
        "JobID": "pipecat-app",
        "ClientStatus": "running",
        "TaskStates": {
            "load-image": {
                "State": "dead",
                "Failed": False,
                "Restarts": 1,
                "Events": [
                    {"Type": "Terminated", "Time": NS_TIME, "Details": {"exit_code": "0"}},
                ],
            },
            "pipecat-app": {
                "State": "running",
                "Failed": False,
                "Restarts": 38,
                "StartedAt": (datetime.now(timezone.utc) - timedelta(seconds=90)).strftime("%Y-%m-%dT%H:%M:%S.690736547Z"),
                "Events": [
                    {"Type": "Started", "Time": NS_TIME},
                ],
            },
        },
    }
    assert extract_nomad_failure(stably_running_with_clean_prestart) is None


def test_extract_consul_failure_reports_critical_output():
    checks = [
        {"Name": "passing-check", "Status": "passing", "Output": "OK"},
        {
            "CheckID": "service:forgejo-http",
            "Name": "Forgejo HTTP",
            "Status": "critical",
            "Output": "Get http://100.64.0.1:3002/api/healthz: connection refused",
        },
    ]
    fail = extract_consul_failure(checks)
    assert fail is not None
    assert fail["source"] == "consul"
    assert fail["check_status"] == "critical"
    assert "connection refused" in fail["how"]
    assert extract_consul_failure([checks[0]]) is None


def test_extract_consul_failure_ignores_zombie_stopped_instance_when_live_passes():
    checks = [
        {
            "ServiceID": "_nomad-task-old-alloc-homebox",
            "ServiceName": "homebox",
            "CheckID": "_nomad-check-old",
            "Status": "critical",
            "Output": "connection refused",
        },
        {
            "ServiceID": "_nomad-task-new-alloc-homebox",
            "ServiceName": "homebox",
            "CheckID": "serfHealth",
            "Status": "passing",
            "Output": "Agent alive",
        },
        {
            "ServiceID": "_nomad-task-new-alloc-homebox",
            "ServiceName": "homebox",
            "CheckID": "_nomad-check-new",
            "Status": "passing",
            "Output": "HTTP GET 200 OK",
        },
    ]
    assert extract_consul_failure(checks) is None


def test_build_self_improve_status_reads_files_and_nomad(tmp_path):
    base_dir = tmp_path / "agent-factory"
    intents_dir = base_dir / "intents"
    (intents_dir / "processed").mkdir(parents=True)
    (intents_dir / "rejected").mkdir(parents=True)

    (base_dir / "runtime_config.json").write_text(
        json.dumps(
            {
                "selected_model": "strix-halo/Qwen4-35B-A3B-UD-Q4_K_XL",
                "discovered_providers": ["cluster-local", "strix-halo"],
                "effective_max_daily_runs": 10,
                "circuit_breaker_active": False,
                "cooldown_targets": ["beszel-hub"],
            }
        ),
        encoding="utf-8",
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    (base_dir / "self_improve_history.jsonl").write_text(
        json.dumps({"timestamp": now_iso, "status": "completed", "oracle_passed": True, "duration_s": 5.2}) + "\n",
        encoding="utf-8",
    )
    (intents_dir / "audit.jsonl").write_text(
        json.dumps({"timestamp": now_iso, "file": "meta-reflect-1.json", "passed": True, "dry_run": True}) + "\n",
        encoding="utf-8",
    )
    (intents_dir / "pending-1.json").write_text("{}", encoding="utf-8")

    nomad_jobs = [{"ID": "meta-reflect", "Status": "running", "Type": "batch", "Periodic": True}]
    nomad_allocs = [
        {
            "ID": "d66321c8-abcd",
            "JobID": "meta-reflect/periodic-1797322204",
            "ClientStatus": "complete",
            "ModifyTime": NS_TIME,
            "TaskStates": {
                "self-configure": {"State": "dead", "Failed": False, "Restarts": 0, "Events": [{"Details": {"exit_code": "0"}}]},
                "meta-reflect": {"State": "dead", "Failed": False, "Restarts": 0, "Events": [{"Details": {"exit_code": "0"}}]},
            },
        }
    ]

    status = build_self_improve_status(
        worktree_base_dir=str(base_dir),
        nomad_jobs=nomad_jobs,
        nomad_allocs=nomad_allocs,
    )
    assert status["configured"] is True
    assert status["history"]["total_runs"] == 1
    assert status["history"]["runs_last_24h"] == 1
    assert status["safe_outputs"]["pending_intents"] == 1
    assert len(status["safe_outputs"]["recent_audits"]) == 1
    assert status["loops"]["meta-reflect"]["latest_alloc_id"] == "d66321c8"
    assert status["loops"]["meta-reflect"]["tasks"]["self-configure"]["exit_code"] == 0


def test_cluster_node_factory_binds_roles_and_reports_failures():
    consul_services = {
        "consul": [],
        "nomad": [],
        "pipecat-app": [],
        "smol-agent-server": [],
        "memory-service": [],
        "tool-server-core": [],
        "forgejo-http": [],
        "beszel-hub": [],
    }
    consul_checks = [
        {"ServiceName": "pipecat-app", "Name": "alive", "Status": "passing", "Output": "HTTP 200 OK"},
        {"ServiceName": "forgejo-http", "Name": "forgejo", "Status": "critical", "Output": "dial tcp 100.64.0.1:3002: refused"},
    ]
    nomad_jobs = [
        {"ID": "pipecatapp", "Status": "running", "Type": "service"},
        {"ID": "beszel-hub", "Status": "running", "Type": "service"},
        {"ID": "self-improve-loop", "Status": "running", "Type": "batch", "Periodic": True},
    ]
    nomad_allocs = [
        {
            "ID": "c1c3e4b3-0000",
            "JobID": "beszel-hub",
            "ClientStatus": "failed",
            "ModifyTime": NS_TIME,
            "TaskStates": {
                "hub": {"State": "dead", "Failed": True, "Restarts": 2, "Events": [{"Type": "Terminated", "Time": NS_TIME, "DisplayMessage": "Address in use", "Details": {"exit_code": "1"}}]}
            },
        }
    ]
    si_status = {
        "runtime_config": {
            "discovered_providers": ["cluster-local", "strix-halo"],
            "selected_model": "strix-halo/Qwen4-35B-A3B-UD-Q4_K_XL",
        },
        "loops": {
            "self-improve-loop": {"registered": True, "job_status": "running", "latest_alloc_status": "complete", "failure": None},
            "meta-reflect": {"registered": False},
        },
    }

    topology = ClusterNodeFactory().build_topology(
        consul_services=consul_services,
        consul_checks=consul_checks,
        nomad_jobs=nomad_jobs,
        nomad_allocs=nomad_allocs,
        web_uis=[{"name": "Grafana", "url": "http://100.64.0.1:3000"}],
        self_improve_status=si_status,
    )

    assert topology["role_bindings"]["pipecat_app"] == "pipecat-app"
    assert topology["role_bindings"]["agent_factory"] == "self-improve-loop"
    assert topology["role_bindings"]["vllm"] == "llm-strix-halo"
    assert topology["role_bindings"]["tool_code"] == "tool-server-core"
    assert topology["role_bindings"]["tool_git"] == "forgejo-http"

    failure_ids = [f["id"] for f in topology["failures"]]
    assert "beszel-hub" in failure_ids
    assert "forgejo-http" in failure_ids
    beszel_failure = next(f for f in topology["failures"] if f["id"] == "beszel-hub")
    assert beszel_failure["status"] == "failed"
    assert beszel_failure["when"] is not None
    assert "Address in use" in beszel_failure["how"]
    assert any(e["from"] == "self-improve-loop" and e["to"] == "llm-strix-halo" for e in topology["edges"])


def test_api_cluster_topology_metrics_and_self_improve(tmp_path):
    base_dir = tmp_path / "agent-factory"
    base_dir.mkdir()
    (base_dir / "runtime_config.json").write_text(
        json.dumps({"selected_model": "strix-halo/Qwen4", "discovered_providers": ["strix-halo"], "effective_max_daily_runs": 10}),
        encoding="utf-8",
    )

    # Clear short-lived in-memory caches before test
    web_server.metrics_cache.cache = None
    web_server.topology_cache.cache = None
    web_server.self_improve_cache.cache = None
    web_server.service_cache_all.cache = []

    async def fake_consul_get(url, timeout=2.0):
        resp = MagicMock()
        resp.status_code = 200
        if "/v1/catalog/services" in url:
            resp.json.return_value = {"consul": [], "pipecat-app": [], "beszel-hub": []}
        elif "/v1/health/state/any" in url:
            resp.json.return_value = [
                {"ServiceName": "pipecat-app", "Status": "passing", "Output": "OK"},
                {"ServiceName": "beszel-hub", "Status": "critical", "Output": "port 8090 down"},
            ]
        elif "/v1/jobs" in url:
            resp.json.return_value = [{"ID": "beszel-hub", "Status": "running", "Type": "service"}]
        elif "/v1/allocations" in url:
            resp.json.return_value = [
                {
                    "ID": "badalloc1",
                    "JobID": "beszel-hub",
                    "ClientStatus": "failed",
                    "ModifyTime": NS_TIME,
                    "ClientDescription": "Tasks crashed",
                    "TaskStates": {},
                }
            ]
        else:
            resp.status_code = 404
            resp.json.return_value = {}
        return resp

    client = TestClient(web_server.app)
    with (
        patch.dict(os.environ, {"WORKTREE_BASE_DIR": str(base_dir)}),
        patch.object(web_server, "_resolve_nomad_tls_config", return_value=("http://127.0.0.1:4646", None, None)),
        patch.object(web_server.service_discovery_client, "get", side_effect=fake_consul_get),
        patch.object(web_server, "_fetch_prometheus_task_metrics", new=AsyncMock(return_value={})),
        patch.object(web_server, "_read_ps_rows", new=AsyncMock(return_value=[])),
    ):
        si_res = client.get("/api/self-improve/status")
        assert si_res.status_code == 200
        assert si_res.json()["runtime_config"]["selected_model"] == "strix-halo/Qwen4"

        topo_res = client.get("/api/cluster/topology")
        assert topo_res.status_code == 200
        topo_data = topo_res.json()
        assert topo_data["summary"]["failed"] >= 1
        assert any(f["id"] == "beszel-hub" and "Tasks crashed" in f["how"] for f in topo_data["failures"])

        metrics_res = client.get("/api/cluster/metrics")
        assert metrics_res.status_code == 200
        beszel_metric = next(n for n in metrics_res.json() if n["id"] == "beszel-hub")
        assert beszel_metric["status"] == "failed"
        assert beszel_metric["healthy"] is False


def test_trigger_self_improve_rbac_and_nomad_force():
    client = TestClient(web_server.app)

    denied = client.post(
        "/api/self-improve/trigger/self-improve-loop",
        headers={"X-User-Role": "viewer"},
    )
    assert denied.status_code == 403

    bad_job = client.post(
        "/api/self-improve/trigger/other-job",
        headers={"X-User-Role": "admin"},
    )
    assert bad_job.status_code == 400

    with patch.object(
        web_server,
        "_nomad_api_post",
        new=AsyncMock(return_value=(200, {"EvalID": "eval-123", "EvalCreateIndex": 42})),
    ):
        ok_res = client.post(
            "/api/self-improve/trigger/self-improve-loop",
            headers={"X-User-Role": "admin"},
        )
    assert ok_res.status_code == 200
    body = ok_res.json()
    assert body["status"] == "triggered"
    assert body["eval_id"] == "eval-123"


def test_intents_review_approve_reject_and_path_traversal(tmp_path):
    base_dir = tmp_path / "agent-factory"
    intents_dir = base_dir / "intents"
    patches_dir = base_dir / "patches"
    intents_dir.mkdir(parents=True)
    patches_dir.mkdir(parents=True)

    valid_manifest = {
        "schema_version": "1.0",
        "session_id": "0123456789abcdef",
        "repo_slug": "LokiMetaSmith/llama-cluster-upbringing-script",
        "issue_number": 9,
        "stage": "implement",
        "limits": {"max_issues": 3, "max_prs": 1},
        "intents": [
            {
                "action": "promote_memory",
                "target": "memory_service",
                "content": "Verified service health fix.",
            }
        ],
    }
    (intents_dir / "m1.json").write_text(json.dumps(valid_manifest), encoding="utf-8")
    (intents_dir / "m2.json").write_text(json.dumps(valid_manifest), encoding="utf-8")
    (patches_dir / "0123456789abcdef.patch").write_text("diff --git a/x b/x\n", encoding="utf-8")

    client = TestClient(web_server.app)
    with patch.dict(os.environ, {"WORKTREE_BASE_DIR": str(base_dir)}):
        list_res = client.get("/api/self-improve/intents")
        assert list_res.status_code == 200
        listed = list_res.json()["intents"]
        assert len(listed) == 2
        assert "diff --git" in listed[0]["patch_diff"]

        bad_path = client.post(
            "/api/self-improve/intents/..bad.json/decision",
            json={"action": "reject"},
            headers={"X-User-Role": "admin"},
        )
        assert bad_path.status_code == 400

        rej_res = client.post(
            "/api/self-improve/intents/m1.json/decision",
            json={"action": "reject"},
            headers={"X-User-Role": "admin"},
        )
        assert rej_res.status_code == 200
        assert (intents_dir / "rejected" / "m1.json").exists()

        app_res = client.post(
            "/api/self-improve/intents/m2.json/decision",
            json={"action": "approve", "apply": False},
            headers={"X-User-Role": "admin"},
        )
        assert app_res.status_code == 200
        assert app_res.json()["passed"] is True
        assert (intents_dir / "processed" / "m2.json").exists()
        assert (intents_dir / "audit.jsonl").exists()


def test_prometheus_metrics_expose_self_improve_and_cluster_gauges():
    web_server._update_monitoring_gauges(
        {
            "history": {"runs_last_24h": 3, "oracle_pass_rate": 0.75, "status_counts": {"verified": 3}},
            "runtime_config": {"circuit_breaker_active": False, "cooldown_targets": ["beszel-hub"]},
        },
        topology={"summary": {"healthy": 10, "degraded": 1, "failed": 2, "pending": 1, "total": 14}},
    )
    client = TestClient(web_server.app)
    res = client.get("/metrics")
    assert res.status_code == 200
    assert "self_improve_runs_24h 3.0" in res.text
    assert 'cluster_services_by_state{state="failed"} 2.0' in res.text


def test_monitoring_pages_and_nomad_template_wiring():
    monitor_html = open(os.path.join(REPO_ROOT, "pipecatapp", "static", "monitor.html"), encoding="utf-8").read()
    assert "/api/self-improve/status" in monitor_html
    assert "/api/self-improve/trigger/" in monitor_html
    assert "/api/self-improve/intents" in monitor_html
    assert "/api/cluster/topology" in monitor_html
    assert "Fallback sample docs" not in monitor_html
    assert "cdnjs.cloudflare.com" not in monitor_html
    assert "https://cdn.jsdelivr.net/npm/cytoscape@3.28.1/dist/cytoscape.min.js" in monitor_html
    assert "hasRenderedSelfImprove" in monitor_html
    assert "/api/self-improve/redeploy" in monitor_html
    assert "triggerServiceRedeploy" in monitor_html

    workflow_js = open(os.path.join(REPO_ROOT, "pipecatapp", "static", "js", "workflow.js"), encoding="utf-8").read()
    assert "window.cy = cy" in workflow_js
    assert "if (!activeResponse.ok)" in workflow_js
    assert "name: 'preset'" in workflow_js

    cluster_html = open(os.path.join(REPO_ROOT, "pipecatapp", "static", "cluster.html"), encoding="utf-8").read()
    assert "class ClusterNodeFactory" in cluster_html
    assert "/api/cluster/topology" in cluster_html
    assert "failures-panel" in cluster_html

    cluster_viz_html = open(os.path.join(REPO_ROOT, "pipecatapp", "static", "cluster_viz.html"), encoding="utf-8").read()
    assert "/api/cluster/topology" in cluster_viz_html
    assert "loops" in cluster_viz_html

    apps_html = open(os.path.join(REPO_ROOT, "pipecatapp", "static", "apps.html"), encoding="utf-8").read()
    assert "fallbackInstalled" not in apps_html
    assert "fallbackCatalog" not in apps_html

    nomad_tpl = open(os.path.join(REPO_ROOT, "ansible", "roles", "pipecatapp", "templates", "pipecatapp.nomad.j2"), encoding="utf-8").read()
    assert "cli.cert.pem" in nomad_tpl
    assert "cli.key.pem" in nomad_tpl
    assert "WORKTREE_BASE_DIR" in nomad_tpl
    assert "agent_factory_worktree_base_dir" in nomad_tpl
    assert "readonly = true" in nomad_tpl
    assert "group_add" in nomad_tpl
    assert "/intents" in nomad_tpl
    assert "start_browser.sh" in nomad_tpl
    assert "/cert.pem" not in nomad_tpl
    assert "/key.pem" not in nomad_tpl

    forgejo_tpl = open(os.path.join(REPO_ROOT, "ansible", "roles", "forgejo", "templates", "forgejo.nomad.j2"), encoding="utf-8").read()
    assert "host_network = true" in forgejo_tpl

    homebox_tpl = open(os.path.join(REPO_ROOT, "ansible", "roles", "homebox", "templates", "homebox.nomad.j2"), encoding="utf-8").read()
    assert "host_network = true" in homebox_tpl
    assert "HBOX_AUTH_API_KEY_PEPPER" in homebox_tpl

    last30_tpl = open(os.path.join(REPO_ROOT, "ansible", "roles", "last30days_service", "templates", "last30days.nomad.j2"), encoding="utf-8").read()
    assert "to     = 8008" in last30_tpl
    assert 'ports = ["http"]' in last30_tpl

    tool_df = open(os.path.join(REPO_ROOT, "ansible", "roles", "tool_server", "files", "Dockerfile.core"), encoding="utf-8").read()
    assert "aiohttp" in tool_df

    browser_sh = open(os.path.join(REPO_ROOT, "pipecatapp", "start_browser.sh"), encoding="utf-8").read()
    assert "9223" in browser_sh
    assert "9222" in browser_sh

    for loop_tpl_name in ("self-improve-loop.nomad.j2", "meta-reflect.nomad.j2"):
        loop_tpl = open(os.path.join(REPO_ROOT, "ansible", "jobs", loop_tpl_name), encoding="utf-8").read()
        assert 'HOME                         = "/home/' in loop_tpl or 'HOME               = "/home/' in loop_tpl

    mem_df = open(os.path.join(REPO_ROOT, "docker", "memory_service", "Dockerfile"), encoding="utf-8").read()
    assert "httpx" in mem_df


def test_alertmanager_webhook_logs_without_name_error():
    client = TestClient(web_server.app)
    res = client.post("/webhook", json={"status": "firing", "alerts": []})
    assert res.status_code == 200
    assert res.json() == {"status": "success", "message": "Alert received"}


def test_build_self_improve_status_falls_back_to_history_and_audit_when_allocs_gc(tmp_path):
    af_dir = tmp_path / "agent-factory"
    intents_dir = af_dir / "intents"
    intents_dir.mkdir(parents=True)
    now = datetime.now(timezone.utc)

    history = [
        {
            "timestamp": now.isoformat(),
            "status": "deferred_no_capable_model",
            "session_id": "abcd1234-skip",
        },
        {
            "timestamp": now.isoformat(),
            "status": "no_changes",
            "session_id": "ef567890-real",
            "pi_returncode": 0,
        },
    ]
    (af_dir / "self_improve_history.jsonl").write_text(
        "\n".join(json.dumps(r) for r in history) + "\n", encoding="utf-8"
    )
    (intents_dir / "audit.jsonl").write_text(
        json.dumps(
            {
                "timestamp": now.isoformat(),
                "file": "meta-reflect-001.json",
                "passed": True,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    snapshot = build_self_improve_status(
        worktree_base_dir=str(af_dir),
        nomad_jobs=[
            {"ID": "self-improve-loop", "Status": "running"},
            {"ID": "meta-reflect", "Status": "running"},
        ],
        nomad_allocs=[],
    )
    # deferred_no_capable_model must be excluded from runs_last_24h
    assert snapshot["history"]["runs_last_24h"] == 1

    si_loop = snapshot["loops"]["self-improve-loop"]
    assert si_loop["latest_alloc_id"] == "ef567890"
    assert si_loop["latest_alloc_status"] == "no_changes"
    assert si_loop["tasks"]["pi-loop"]["state"] == "complete"

    mr_loop = snapshot["loops"]["meta-reflect"]
    assert mr_loop["latest_alloc_id"] == "audit"
    assert mr_loop["latest_alloc_status"] == "complete"
    assert mr_loop["tasks"]["meta-reflect"]["exit_code"] == 0


def test_containerd_nomad_templates_enable_host_network():
    templates = [
        "ansible/roles/monitoring/templates/statsping.nomad.j2",
        "ansible/roles/opengist/templates/opengist.nomad.j2",
        "ansible/roles/celld/templates/minio.nomad.j2",
        "ansible/roles/paperless/templates/paperless-db.nomad.j2",
        "ansible/roles/paperless/templates/paperless-redis.nomad.j2",
        "ansible/roles/paperless/templates/paperless-app.nomad.j2",
        "ansible/roles/vector/templates/vector.nomad.j2",
    ]
    for rel_path in templates:
        content = open(os.path.join(REPO_ROOT, rel_path), encoding="utf-8").read()
        assert "host_network = true" in content, f"Missing host_network = true in {rel_path}"
        assert 'mode = "host"' in content, f"Missing mode = \"host\" in {rel_path}"
    vector_content = open(os.path.join(REPO_ROOT, "ansible/roles/vector/templates/vector.nomad.j2"), encoding="utf-8").read()
    assert 'range service \\"security-agent\\"' not in vector_content
    assert "range service `security-agent`" in vector_content
    assert "mounts = [" in vector_content
    assert "\n        mount {" not in vector_content
    assert "timberio/vector:0.38.0-alpine" in vector_content
    assert "/opt/nomad/data/alloc" not in vector_content

    minio_content = open(os.path.join(REPO_ROOT, "ansible/roles/celld/templates/minio.nomad.j2"), encoding="utf-8").read()
    assert "MC_HOST_myminio" in minio_content
    assert 'command      = "/bin/sh"' not in minio_content
    assert "contains(msg, \"error\")" in vector_content
    assert "{{ if service `security-agent` }}" in vector_content

    sec_agent = open(os.path.join(REPO_ROOT, "ansible/roles/security_agent/templates/security_agent.nomad.j2"), encoding="utf-8").read()
    assert 'ports      = ["tcp"]' in sec_agent

    opengrav = open(os.path.join(REPO_ROOT, "ansible/roles/opengravity/templates/opengravity.nomad.j2"), encoding="utf-8").read()
    assert 'ports      = ["http"]' in opengrav

    world_model = open(os.path.join(REPO_ROOT, "ansible/roles/world_model_service/templates/world_model.nomad.j2"), encoding="utf-8").read()
    assert 'group_add    = ["988"]' in world_model
    assert 'type     = "http"' in world_model

    for rel_path in (
        "ansible/roles/celld/templates/celld.nomad.j2",
        "ansible/roles/e2a/templates/e2a.nomad.j2",
        "ansible/roles/traceway/templates/traceway.nomad.j2",
    ):
        txt = open(os.path.join(REPO_ROOT, rel_path), encoding="utf-8").read()
        assert "host_network = true" in txt, f"Missing host_network = true in {rel_path}"
        assert 'mode = "host"' in txt, f"Missing mode = \"host\" in {rel_path}"

    mtls_yaml = open(os.path.join(REPO_ROOT, "ansible/roles/mqtt/tasks/mtls.yaml"), encoding="utf-8").read()
    assert "mode: '0640'" in mtls_yaml

    celld_tpl = open(os.path.join(REPO_ROOT, "ansible/roles/celld/templates/celld.nomad.j2"), encoding="utf-8").read()
    assert "--internal-listen" in celld_tpl

    traceway_tpl = open(os.path.join(REPO_ROOT, "ansible/roles/traceway/templates/traceway.nomad.j2"), encoding="utf-8").read()
    assert "8082" in traceway_tpl

    assert 'network_mode = "host"' in world_model

    mosquitto_tpl = open(os.path.join(REPO_ROOT, "ansible/roles/mqtt/templates/mosquitto.conf.j2"), encoding="utf-8").read()
    assert "use_identity_as_username true" in mosquitto_tpl

    radicle_tpl = open(os.path.join(REPO_ROOT, "ansible/roles/radicle/templates/radicle.nomad.j2"), encoding="utf-8").read()
    assert "siryu66/radicle-node:latest" in radicle_tpl
    assert "HTTPD_LISTEN" in radicle_tpl
    assert "NODE_LISTEN" in radicle_tpl

    e2a_tpl = open(os.path.join(REPO_ROOT, "ansible/roles/e2a/templates/e2a.nomad.j2"), encoding="utf-8").read()
    assert 'path     = "/api/health"' in e2a_tpl
    assert "local/e2a.yaml" in e2a_tpl
