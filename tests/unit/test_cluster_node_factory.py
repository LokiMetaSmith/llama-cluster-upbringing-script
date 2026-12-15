"""Unit tests for ClusterNodeFactory, failure reporting, and monitoring endpoints."""

from datetime import datetime, timezone
import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from pipecatapp.cluster_node_factory import (
    ClusterNodeFactory,
    build_self_improve_status,
    extract_consul_failure,
    extract_nomad_failure,
)
import pipecatapp.web_server as web_server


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


def test_monitoring_pages_and_nomad_template_wiring():
    monitor_html = open(os.path.join(REPO_ROOT, "pipecatapp", "static", "monitor.html"), encoding="utf-8").read()
    assert "/api/self-improve/status" in monitor_html
    assert "/api/cluster/topology" in monitor_html
    assert "Fallback sample docs" not in monitor_html

    cluster_html = open(os.path.join(REPO_ROOT, "pipecatapp", "static", "cluster.html"), encoding="utf-8").read()
    assert "class ClusterNodeFactory" in cluster_html
    assert "/api/cluster/topology" in cluster_html
    assert "failures-panel" in cluster_html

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
    assert "/cert.pem" not in nomad_tpl
    assert "/key.pem" not in nomad_tpl
