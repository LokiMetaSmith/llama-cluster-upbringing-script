import json
import os
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

import pipecatapp.service_redeploy as service_redeploy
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


def test_hull_protection_and_service_normalization():
    assert service_redeploy.normalize_service_job_id("opengist-http") == "opengist"
    assert service_redeploy.normalize_service_job_id("opengist-ssh") == "opengist"
    assert service_redeploy.normalize_service_job_id("statsping") == "statsping"

    for protected in ("consul", "nomad", "traefik", "pipecat-app", "self-improve-loop", "forgejo"):
        allowed, reasons = service_redeploy.is_service_redeploy_allowed(
            protected, ["ansible/roles/opengist/templates/opengist.nomad.j2"]
        )
        assert allowed is False
        assert any("Protected hull service" in r for r in reasons)

    allowed, reasons = service_redeploy.is_service_redeploy_allowed(
        "opengist", ["group_vars/all.yaml", "ansible/roles/opengist/templates/opengist.nomad.j2"]
    )
    assert allowed is False
    assert any("Protected hull path" in r for r in reasons)

    allowed, _ = service_redeploy.is_service_redeploy_allowed(
        "opengist", ["ansible/roles/opengist/templates/opengist.nomad.j2"]
    )
    assert allowed is True

    tpls = service_redeploy.find_service_templates("opengist-http", REPO_ROOT)
    assert "ansible/roles/opengist/templates/opengist.nomad.j2" in tpls
    assert "ansible/roles/monitoring/templates/statsping.nomad.j2" in service_redeploy.find_service_templates("statsping", REPO_ROOT)


def test_coherence_gate_enforces_small_contract_preserving_repairs():
    small_diff = (
        "--- a/ansible/roles/opengist/templates/opengist.nomad.j2\n"
        "+++ b/ansible/roles/opengist/templates/opengist.nomad.j2\n"
        "@@ -18,0 +19 @@\n"
        "+        host_network = true\n"
    )
    ok = service_redeploy.evaluate_coherence_gate(
        "opengist",
        ["ansible/roles/opengist/templates/opengist.nomad.j2"],
        small_diff,
        oracle_passed=True,
    )
    assert ok["qualified"] is True
    assert ok["changed_lines"] == 1

    too_many_files = service_redeploy.evaluate_coherence_gate(
        "opengist",
        [
            "ansible/roles/opengist/templates/opengist.nomad.j2",
            "ansible/roles/monitoring/templates/statsping.nomad.j2",
            "ansible/roles/opengravity/templates/opengravity.nomad.j2",
        ],
        small_diff,
        oracle_passed=True,
    )
    assert too_many_files["qualified"] is False
    assert any("exceeds cap" in r for r in too_many_files["reasons"])

    huge_diff = "\n".join(f"+line {i}" for i in range(35))
    too_big = service_redeploy.evaluate_coherence_gate(
        "opengist",
        ["ansible/roles/opengist/templates/opengist.nomad.j2"],
        huge_diff,
        oracle_passed=True,
    )
    assert too_big["qualified"] is False

    bad_dep = service_redeploy.evaluate_coherence_gate(
        "opengist",
        ["ansible/roles/opengist/templates/opengist.nomad.j2", "requirements.txt"],
        small_diff,
        oracle_passed=True,
    )
    assert bad_dep["qualified"] is False


def test_execute_reversible_redeploy_healthy_and_auto_rollback(tmp_path):
    plan = {
        "session_id": "abcd1234abcd1234",
        "service": "opengist",
        "template_path": "ansible/roles/opengist/templates/opengist.nomad.j2",
        "changed_files": ["ansible/roles/opengist/templates/opengist.nomad.j2"],
        "coherence_check": {"qualified": True, "allowlisted": True, "files_changed": 1, "changed_lines": 1, "reasons": []},
        "consul_services": ["opengist-http", "opengist-ssh"],
        "parsed_job": {"ID": "opengist", "Name": "opengist", "Version": 2},
    }
    prev_job = {"ID": "opengist", "Name": "opengist", "Version": 1}

    # Happy path: snapshot -> submit -> Consul passing
    nomad_calls = []

    def fake_nomad_ok(method, path, payload=None, timeout=10.0):
        nomad_calls.append((method, path, payload))
        if method == "GET" and path == "/v1/job/opengist":
            return 200, prev_job
        if method == "POST" and path == "/v1/jobs":
            return 200, {"EvalID": "eval-ok"}
        return 404, {}

    with (
        patch.object(service_redeploy, "nomad_request_json", side_effect=fake_nomad_ok),
        patch.object(service_redeploy, "check_consul_service_healthy", return_value=(True, "passing")),
    ):
        res_ok = service_redeploy.execute_reversible_redeploy(
            plan, consul_url="http://100.64.0.1:8500", health_timeout_s=2, poll_interval_s=0.01, snapshot_dir=str(tmp_path)
        )
    assert res_ok["status"] == "redeployed_healthy"
    assert res_ok["rolled_back"] is False
    assert res_ok["snapshot_saved"] is True
    assert (tmp_path / "snapshot-opengist-abcd1234abcd1234.json").is_file()

    # Rollback path: Consul stays unhealthy -> submits previous snapshotted job
    rb_calls = []

    def fake_nomad_rb(method, path, payload=None, timeout=10.0):
        rb_calls.append((method, path, payload))
        if method == "GET" and path == "/v1/job/opengist":
            return 200, prev_job
        if method == "POST" and path == "/v1/jobs":
            return 200, {"EvalID": "eval-rb"}
        return 404, {}

    with (
        patch.object(service_redeploy, "nomad_request_json", side_effect=fake_nomad_rb),
        patch.object(service_redeploy, "check_consul_service_healthy", return_value=(False, "critical")),
    ):
        res_rb = service_redeploy.execute_reversible_redeploy(
            plan, consul_url="http://100.64.0.1:8500", health_timeout_s=1, poll_interval_s=0.01
        )
    assert res_rb["status"] == "rolled_back"
    assert res_rb["rolled_back"] is True
    assert rb_calls[-1] == ("POST", "/v1/jobs", {"Job": prev_job})


def test_redeploy_api_endpoints_rbac_hull_and_apply(tmp_path):
    base_dir = tmp_path / "af"
    plan_ok = {
        "session_id": "1111aaaa2222bbbb",
        "service": "opengist",
        "template_path": "ansible/roles/opengist/templates/opengist.nomad.j2",
        "changed_files": ["ansible/roles/opengist/templates/opengist.nomad.j2"],
        "coherence_check": {"qualified": True, "allowlisted": True, "files_changed": 1, "changed_lines": 1, "reasons": []},
        "consul_services": ["opengist-http"],
        "parsed_job": {"ID": "opengist"},
    }
    service_redeploy.save_redeploy_plan(str(base_dir), plan_ok)

    hull_plan = {
        "session_id": "9999aaaa8888bbbb",
        "service": "traefik",
        "template_path": "ansible/roles/traefik/templates/traefik.nomad.j2",
        "changed_files": ["ansible/roles/traefik/templates/traefik.nomad.j2"],
        "coherence_check": {"qualified": False, "allowlisted": False, "reasons": ["Protected hull"]},
        "parsed_job": {"ID": "traefik"},
    }
    service_redeploy.save_redeploy_plan(str(base_dir), hull_plan)

    client = TestClient(web_server.app)
    with patch.dict(os.environ, {"WORKTREE_BASE_DIR": str(base_dir)}):
        list_res = client.get("/api/self-improve/redeploy")
        assert list_res.status_code == 200
        assert len(list_res.json()["plans"]) == 2

        denied = client.post(
            "/api/self-improve/redeploy/1111aaaa2222bbbb",
            headers={"X-User-Role": "viewer"},
        )
        assert denied.status_code == 403

        hull_err = client.post(
            "/api/self-improve/redeploy/9999aaaa8888bbbb",
            headers={"X-User-Role": "admin"},
        )
        assert hull_err.status_code == 400

        with patch.object(
            web_server,
            "execute_reversible_redeploy",
            return_value={
                "timestamp": "2026-12-17T06:00:00+00:00",
                "session_id": "1111aaaa2222bbbb",
                "service": "opengist",
                "status": "redeployed_healthy",
                "rolled_back": False,
            },
        ):
            ok_res = client.post(
                "/api/self-improve/redeploy/1111aaaa2222bbbb",
                headers={"X-User-Role": "admin"},
            )
        assert ok_res.status_code == 200
        assert ok_res.json()["status"] == "redeployed_healthy"


def test_render_nomad_template_uses_sandboxed_environment(tmp_path):
    from jinja2.exceptions import SecurityError

    tpl_dir = tmp_path / "ansible" / "roles" / "demo" / "templates"
    tpl_dir.mkdir(parents=True)
    evil_tpl = tpl_dir / "demo.nomad.j2"
    evil_tpl.write_text(
        'job "demo" { x = {{ \'\'.__class__.__mro__[1].__subclasses__() }} }\n',
        encoding="utf-8",
    )

    with pytest.raises(SecurityError):
        service_redeploy.render_nomad_template(
            "ansible/roles/demo/templates/demo.nomad.j2",
            str(tmp_path),
        )

    rendered_loop = service_redeploy.render_nomad_template(
        "ansible/jobs/self-improve-loop.nomad.j2", REPO_ROOT
    )
    assert "SELF_IMPROVE_AUTO_REDEPLOY" in rendered_loop
    rendered_opengist = service_redeploy.render_nomad_template(
        "ansible/roles/opengist/templates/opengist.nomad.j2", REPO_ROOT
    )
    assert 'job "opengist"' in rendered_opengist
