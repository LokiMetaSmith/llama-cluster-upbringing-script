import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
import pytest

import pipecatapp.mtac_pipeline as mtac_pipeline
import pipecatapp.mtac_telemetry as mtac_telemetry
import pipecatapp.web_server as web_server

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


@pytest.fixture(autouse=True)
def _reset_rate_limiters():
    web_server.strict_limiter.requests.clear()
    web_server.standard_limiter.requests.clear()
    web_server.monitor_poll_limiter.requests.clear()
    yield
    web_server.strict_limiter.requests.clear()
    web_server.standard_limiter.requests.clear()
    web_server.monitor_poll_limiter.requests.clear()


def test_list_mtac_jobs_and_read_telemetry(tmp_path):
    sft_dir = tmp_path / "mtac-sft-test01"
    sft_dir.mkdir()
    (sft_dir / "metrics.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"step": 1, "loss": 1.8, "model": "LFM2.5-1.2B"}),
                json.dumps({"step": 2, "loss": 0.9, "model": "LFM2.5-1.2B", "timestamp": "2026-12-16T21:00:00+00:00"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    eval_dir = tmp_path / "mtac-eval-test02"
    eval_dir.mkdir()
    (eval_dir / "metrics.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"step": 1, "stage": "eval_step", "cumulative_accuracy": 1.0, "latency_ms": 110.0, "model": "Qwen4"}),
                json.dumps(
                    {
                        "stage": "eval",
                        "model": "Qwen4",
                        "results": {"accuracy": 1.0, "passed": 5, "total": 5, "avg_latency_ms": 110.0},
                        "timestamp": "2026-12-16T21:10:00+00:00",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    nomad_jobs = [
        {"ID": "mtac-rl-pending99", "Status": "pending", "SubmitTime": 1_797_456_700_000_000_000},
        {"ID": "traefik", "Status": "running"},
    ]

    with patch.dict(os.environ, {"MTAC_DATA_DIR": str(tmp_path)}):
        jobs = mtac_telemetry.list_mtac_jobs(nomad_jobs=nomad_jobs)
        ids = [j["job_id"] for j in jobs]
        assert "mtac-eval-test02" in ids
        assert "mtac-sft-test01" in ids
        assert "mtac-rl-pending99" in ids
        assert "traefik" not in ids

        eval_job = next(j for j in jobs if j["job_id"] == "mtac-eval-test02")
        assert eval_job["accuracy"] == 1.0
        assert eval_job["stage"] == "eval"

        sft_job = next(j for j in jobs if j["job_id"] == "mtac-sft-test01")
        assert sft_job["final_loss"] == 0.9

        data = mtac_telemetry.read_mtac_telemetry("mtac-eval-test02")
        assert data is not None
        assert len(data["telemetry"]) == 2
        assert data["summary"]["accuracy"] == 1.0

        with pytest.raises(ValueError):
            mtac_telemetry.read_mtac_telemetry("../etc/passwd")


@pytest.mark.asyncio
async def test_run_live_model_eval_writes_metrics_jsonl(tmp_path):
    answers = [
        "276",
        '{"status": "ok", "port": 8007}',
        "logging",
        "8500",
        "READY_OK",
    ]
    call_idx = {"i": 0}

    async def fake_post(url, json=None):
        resp = MagicMock()
        resp.status_code = 200
        ans = answers[call_idx["i"]]
        call_idx["i"] += 1
        resp.json.return_value = {
            "choices": [{"message": {"content": ans}}],
            "usage": {"completion_tokens": 8},
        }
        return resp

    fake_client = AsyncMock()
    fake_client.__aenter__.return_value = fake_client
    fake_client.__aexit__.return_value = None
    fake_client.post.side_effect = fake_post

    endpoints_env = '[{"provider": "cluster-local", "base_url": "http://100.64.0.1:8091/v1"}]'
    with (
        patch.dict(os.environ, {"MTAC_DATA_DIR": str(tmp_path), "MTAC_EVAL_ENDPOINTS": endpoints_env}),
        patch.object(mtac_telemetry.httpx, "AsyncClient", return_value=fake_client),
    ):
        result = await mtac_telemetry.run_live_model_eval(
            model="LFM2.5-1.2B",
            provider="cluster-local",
            base_url="http://100.64.0.1:8091/v1",
        )

    assert result["status"] == "completed"
    assert result["job_id"].startswith("mtac-eval-")
    assert len(result["telemetry"]) == 6
    assert result["summary"]["accuracy"] == 1.0
    assert result["summary"]["eval_results"]["passed"] == 5
    assert os.path.isfile(result["metrics_file"])


def test_mtac_api_endpoints_and_ssrf_allowlist(tmp_path):
    job_dir = tmp_path / "mtac-eval-api01"
    job_dir.mkdir()
    (job_dir / "metrics.jsonl").write_text(
        json.dumps({"stage": "eval", "model": "LFM2.5-1.2B", "results": {"accuracy": 0.8}}) + "\n",
        encoding="utf-8",
    )

    client = TestClient(web_server.app)
    endpoints_env = '[{"provider": "cluster-local", "base_url": "http://100.64.0.1:8091/v1"}]'
    with (
        patch.dict(os.environ, {"MTAC_DATA_DIR": str(tmp_path), "MTAC_EVAL_ENDPOINTS": endpoints_env}),
        patch.object(web_server, "_nomad_api_get", new=AsyncMock(return_value=[])),
        patch.object(
            web_server,
            "discover_live_eval_targets",
            new=AsyncMock(return_value=[{"provider": "cluster-local", "base_url": "http://100.64.0.1:8091/v1", "model": "LFM2.5-1.2B"}]),
        ),
    ):
        jobs_res = client.get("/api/mtac/jobs")
        assert jobs_res.status_code == 200
        jobs_body = jobs_res.json()
        assert jobs_body["jobs"][0]["job_id"] == "mtac-eval-api01"
        assert jobs_body["live_targets"][0]["model"] == "LFM2.5-1.2B"

        tel_res = client.get("/api/mtac/telemetry/mtac-eval-api01")
        assert tel_res.status_code == 200
        assert tel_res.json()["job_id"] == "mtac-eval-api01"

        bad_id_res = client.get("/api/mtac/telemetry/..%2Fsecret")
        assert bad_id_res.status_code in (400, 404)

        ssrf_res = client.post(
            "/api/mtac/eval/run",
            headers={"X-User-Role": "admin"},
            json={"provider": "evil", "base_url": "http://169.254.169.254/latest/meta-data", "model": "x"},
        )
        assert ssrf_res.status_code == 400


def test_mtac_pipeline_orchestrator_uses_nomad_cli_mtls(tmp_path):
    ca = tmp_path / "ca.pem"
    cli_cert = tmp_path / "cli.cert.pem"
    cli_key = tmp_path / "cli.key.pem"
    for p in (ca, cli_cert, cli_key):
        p.write_text("pem", encoding="utf-8")

    with patch.dict(
        os.environ,
        {
            "CLUSTER_IP": "100.64.0.1",
            "NOMAD_CACERT": str(ca),
            "NOMAD_CLIENT_CERT": str(cli_cert),
            "NOMAD_CLIENT_KEY": str(cli_key),
            "MTAC_DATA_DIR": str(tmp_path / "mtac_data"),
        },
        clear=False,
    ):
        os.environ.pop("NOMAD_ADDR", None)
        orch = mtac_pipeline.MTACPipelineOrchestrator()
        assert orch.nomad_addr == "https://100.64.0.1:4646"
        assert orch._nomad_client_cert == (str(cli_cert), str(cli_key))
        assert orch.shared_mount_point == str(tmp_path / "mtac_data")


def test_monitor_html_wires_mtac_jobs_and_live_eval():
    monitor_html = open(
        os.path.join(REPO_ROOT, "pipecatapp", "static", "monitor.html"), encoding="utf-8"
    ).read()
    assert "/api/mtac/jobs" in monitor_html
    assert "/api/mtac/eval/run" in monitor_html
    assert "refreshMTaCJobs" in monitor_html
    assert "mtac-job-select" in monitor_html
    assert "getMonitorAuthHeaders" in monitor_html.split("async function fetchMTaCTelemetry")[1]
