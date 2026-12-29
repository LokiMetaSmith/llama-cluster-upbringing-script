"""Unit tests for HTTP onboarding portal, 7-point PC self-validation, and graceful downgrade."""

import os
import subprocess

from fastapi.testclient import TestClient

from pipecatapp.companion_onboarding import (
    render_downgrade_script,
    render_install_script,
    render_validate_script,
    validate_local_pc,
)
from pipecatapp.federation_profile import default_loki_omega_profile, save_machine_profile
from pipecatapp.web_server import app


def test_validate_local_pc_7_point_suite(tmp_path):
    cfg = tmp_path / "machine.yaml"
    prof = default_loki_omega_profile(str(tmp_path))
    save_machine_profile(prof, str(cfg))

    res = validate_local_pc(profile_path=str(cfg), cluster_api_url="http://127.0.0.1:19999", vault_root=str(tmp_path / "v"))
    assert res["total_count"] == 7
    ids = {c["id"] for c in res["checks"]}
    assert {
        "system_resources",
        "fuse_capability",
        "cluster_reachability",
        "mesh_connectivity",
        "companion_profile_and_timer",
        "household_vault_integrity",
        "mcp_dev_integration",
    } == ids


def test_portal_routes_and_bash_syntax_of_generated_scripts(tmp_path):
    client = TestClient(app)
    r_html = client.get("/portal")
    assert r_html.status_code == 200
    assert "Swarm Portal" in r_html.text

    r_ctx = client.get("/api/onboard/context")
    assert r_ctx.status_code == 200
    assert len(r_ctx.json()["apps"]) >= 5

    r_rep = client.post(
        "/api/onboard/report",
        json={"machine_id": "test-laptop", "tier": "companion_mesh", "overall_status": "healthy", "passed_count": 7, "total_count": 7},
    )
    assert r_rep.status_code == 200

    r_deg = client.post("/api/onboard/deregister", json={"machine_id": "test-laptop", "target_tier": "standalone"})
    assert r_deg.status_code == 200

    for tier in ("mcp_only", "companion_lan", "companion_mesh", "surgical_assisted", "autonomous_swarm"):
        script_path = tmp_path / f"install_{tier}.sh"
        script_path.write_text(render_install_script("http://swarm.local", tier=tier, machine_id="laptop-1"))
        assert subprocess.run(["bash", "-n", str(script_path)], check=False).returncode == 0

    val_path = tmp_path / "validate.sh"
    val_path.write_text(render_validate_script("http://swarm.local", machine_id="laptop-1"))
    assert subprocess.run(["bash", "-n", str(val_path)], check=False).returncode == 0

    for dtier in ("companion_lan", "mcp_only", "standalone"):
        deg_path = tmp_path / f"downgrade_{dtier}.sh"
        deg_path.write_text(render_downgrade_script("http://swarm.local", target_tier=dtier, machine_id="laptop-1"))
        assert subprocess.run(["bash", "-n", str(deg_path)], check=False).returncode == 0


def test_downgrade_script_shellcheck_and_dry_run():
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
    script = os.path.join(repo_root, "scripts", "downgrade_companion.sh")
    assert subprocess.run(["bash", "-n", script], check=False).returncode == 0
    dry = subprocess.run(["bash", script, "--target-tier", "standalone", "--dry-run"], capture_output=True, text=True)
    assert dry.returncode == 0 and "target_tier=standalone" in dry.stdout
