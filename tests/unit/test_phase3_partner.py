"""Unit tests for Phase 3 FTS5 search, Paperless routing, Swarm Dev Runner, backlog lifecycle, and Monitor UI."""

import os
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from pipecatapp.household_partner import queue_core_capability_backlog
from pipecatapp.household_vault import HouseholdVault
from pipecatapp.swarm_dev_runner import fanout_parallel_checks
from pipecatapp.web_server import app
from scripts import self_improve_loop


def test_fts5_indexing_redaction_and_paperless_routing(tmp_path):
    vault = HouseholdVault(vault_root=str(tmp_path / "vault"), views_root=str(tmp_path / "views"))
    try:
        notes = tmp_path / "notes"
        notes.mkdir()
        n1 = notes / "cluster_notes.md"
        n1.write_text("SeaweedFS handles distributed storage. key=sk-1234567890abcdefghijklmnop")
        rec = notes / "electric_receipt_2026.pdf"
        rec.write_bytes(b"%PDF-1.4 fake receipt")

        vault.ingest_file(str(n1), folder_key="notes")
        vault.ingest_file(str(rec), folder_key="downloads")

        hits = vault.search_content("SeaweedFS distributed!")
        assert len(hits) == 1
        assert "sk-[REDACTED]" in hits[0]["snippet"]

        consume = tmp_path / "paperless_consume"
        first = vault.route_paperless_candidates(local_consume_dir=str(consume))
        assert len(first) == 1
        assert (consume / "electric_receipt_2026.pdf").is_file()

        second = vault.route_paperless_candidates(local_consume_dir=str(consume))
        assert len(second) == 0
    finally:
        vault.close()


def test_swarm_dev_runner_parallel_fanout():
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"summary": {"total": 76, "healthy": 76}}
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.get.return_value = mock_resp
    mock_client.post.return_value = mock_resp

    with patch("pipecatapp.swarm_dev_runner.httpx.Client", return_value=mock_client):
        res = fanout_parallel_checks([{"type": "world_model"}, {"type": "cluster_topology"}, {"type": "docs_search", "query": "seaweedfs"}])
    assert res["all_ok"] is True
    assert len(res["results"]) == 3


def test_capability_backlog_completion_and_monitor_ui(tmp_path):
    q = queue_core_capability_backlog("Add ZFS snapshot check", "Monitor rpool health", repo_root=str(tmp_path))
    cap_id = q["entry"]["id"]
    assert self_improve_loop.select_candidate({"nomad_jobs": [], "systemd_services": [], "consul_checks": []}, repo_root=str(tmp_path)) is not None

    assert self_improve_loop.update_capability_backlog_status(str(tmp_path), cap_id, "completed") is True
    assert self_improve_loop.select_candidate({"nomad_jobs": [], "systemd_services": [], "consul_checks": []}, repo_root=str(tmp_path)) is None

    client = TestClient(app)
    r = client.get("/monitor")
    assert r.status_code == 200
    assert "tab-partner" in r.text
    assert "Household Partner" in r.text
