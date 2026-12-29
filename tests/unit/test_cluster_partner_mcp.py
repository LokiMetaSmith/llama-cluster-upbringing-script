"""Unit tests for Cluster Partner MCP tools and self_improve_loop capability backlog."""

import json

from pipecatapp.household_partner import queue_core_capability_backlog
from scripts import cluster_partner_mcp, self_improve_loop


def test_self_improve_loop_picks_capability_backlog_when_cluster_healthy(tmp_path):
    res = queue_core_capability_backlog(
        title="Add Syncthing watcher",
        description="Watch ~/Documents for changes.",
        repo_root=str(tmp_path),
    )
    assert res["queued"] is True

    cand = self_improve_loop.select_candidate(
        probe_data={"nomad_jobs": [], "systemd_services": [], "consul_checks": []},
        repo_root=str(tmp_path),
    )
    assert cand is not None
    assert cand["kind"] == "capability_expansion"
    assert "Add Syncthing watcher" in cand["title"]


def test_cluster_partner_mcp_promote_and_run_dynamic_capability(tmp_path, monkeypatch):
    monkeypatch.setattr(cluster_partner_mcp, "REPO_ROOT", str(tmp_path))
    res_core = json.loads(
        cluster_partner_mcp.promote_synthesized_capability(
            name="core_tool",
            description="Privileged tool",
            code="def run(): return 1",
            test_code="def test_x(): assert True",
            tier="core_privileged",
        )
    )
    assert res_core["queued"] is True

    monkeypatch.setattr("pipecatapp.household_partner.DEFAULT_DYNAMIC_TOOLS_DIR", str(tmp_path / "dyn"))
    monkeypatch.setattr(cluster_partner_mcp, "DEFAULT_DYNAMIC_TOOLS_DIR", str(tmp_path / "dyn"))
    res_sb = json.loads(
        cluster_partner_mcp.promote_synthesized_capability(
            name="adder",
            description="Adds two numbers",
            code="def run(a=1, b=2):\n    return a + b\n",
            test_code="from adder import run\ndef test_add():\n    assert run(3, 4) == 7\n",
            tier="sandboxed_readonly",
        )
    )
    assert res_sb["promoted"] is True
