"""Unit tests for Phase 4 Shared Vault Catalog, Headscale Key Minting, Writable FUSE, and Coding Arena."""

import os
import subprocess
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from pipecatapp.companion_onboarding import mint_headscale_preauth_key, render_install_script
from pipecatapp.household_vault import ClusterVaultRegistry, HouseholdVault
from pipecatapp.household_vault_fuse import FuseOSError, HouseholdVaultFS, HouseholdVaultViewIndex
from pipecatapp.swarm_coding_arena import SwarmCodingArena
from pipecatapp.web_server import app


def test_cluster_vault_registry_merge_search_and_intents(tmp_path):
    v = HouseholdVault(vault_root=str(tmp_path / "vault"), views_root=str(tmp_path / "views"))
    try:
        dl = tmp_path / "Downloads"
        dl.mkdir()
        f = dl / "Solar Notes.md"
        f.write_text("Battery bank sizing for 40ft container.")
        v.ingest_file(str(f), folder_key="downloads")
        snap = v.export_catalog_snapshot("loki-omega")
    finally:
        v.close()

    reg = ClusterVaultRegistry(state_dir=str(tmp_path / "reg"))
    reg.upsert_machine_snapshot(snap)
    merged = reg.get_merged_summary()
    assert merged["unique_objects"] == 1
    assert "loki-omega" in merged["machines"]
    assert len(reg.search_merged_catalog("Solar")) == 1

    q = reg.queue_offload_intent("loki-omega", "/tmp/x.zip", action="offload", strategy="symlink_stub")
    assert q["machine_id"] == "loki-omega"
    popped = reg.pop_pending_intents("loki-omega", consume=True)
    assert len(popped) == 1
    assert reg.pop_pending_intents("loki-omega", consume=True) == []


def test_writable_fuse_mkdir_and_rename_retags_metadata(tmp_path):
    v = HouseholdVault(vault_root=str(tmp_path / "vault"), views_root=str(tmp_path / "views"))
    try:
        src = tmp_path / "docs"
        src.mkdir()
        f = src / "Dune.epub"
        f.write_bytes(b"spice-melange")
        ing = v.ingest_file(str(f), folder_key="books")

        fs = HouseholdVaultFS(v)
        fs.mkdir("/books-by-author/Frank Herbert", 0o755)
        assert "Frank Herbert" in fs.index.list_dir("/books-by-author")

        fs.rename("/books-by-author/unknown/Dune.epub", "/books-by-author/Frank Herbert/Dune_Master.epub")
        assert fs.index.resolve_file("/books-by-author/Frank Herbert/Dune_Master.epub") is not None
        row = v.conn.execute("SELECT author, title FROM objects WHERE sha256 = ?", (ing["sha256"],)).fetchone()
        assert row["author"] == "Frank Herbert"
        assert row["title"] == "Dune_Master"

        try:
            fs.open("/books-by-author/Frank Herbert/Dune_Master.epub", os.O_WRONLY)
            assert False, "Expected EACCES on O_WRONLY"
        except FuseOSError:
            pass
    finally:
        v.close()


def test_headscale_key_mint_and_install_script_syntax(tmp_path):
    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {"preAuthKey": {"key": "hskey-test-123", "expiration": "2026-12-29T19:00:00Z"}}
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.post.return_value = mock_resp

    with patch("pipecatapp.companion_onboarding.httpx.Client", return_value=mock_client):
        res = mint_headscale_preauth_key(api_key="dummy-admin-key")
    assert res["auth_key"] == "hskey-test-123"

    script = render_install_script("http://swarm.local", tier="companion_mesh", machine_id="lap1", auth_key="hskey-test-123")
    p = tmp_path / "install.sh"
    p.write_text(script)
    assert subprocess.run(["bash", "-n", str(p)], check=False).returncode == 0
    assert "api/onboard/ca.pem" in script


def test_swarm_coding_arena_races_in_temp_worktree(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pipecatapp").mkdir()
    (repo / "tests").mkdir()
    (repo / "pipecatapp" / "math_util.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / "tests" / "test_math.py").write_text("from pipecatapp.math_util import add\ndef test_add():\n    assert add(2, 3) == 5\n")
    git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, env=git_env)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t.local"], check=True, env=git_env)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, env=git_env)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=git_env)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, env=git_env)

    good_diff = "--- a/pipecatapp/math_util.py\n+++ b/pipecatapp/math_util.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
    bad_diff = "--- a/pipecatapp/math_util.py\n+++ b/pipecatapp/math_util.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a * b\n"

    arena = SwarmCodingArena()
    with patch.object(
        arena,
        "generate_candidate_patch",
        side_effect=[
            {"model": "m-bad", "diff": bad_diff, "gen_ms": 10.0, "error": None},
            {"model": "m-good", "diff": good_diff, "gen_ms": 12.0, "error": None},
        ],
    ):
        out = arena.run_arena(
            task_prompt="Fix add",
            target_files=["pipecatapp/math_util.py"],
            pytest_target="tests/test_math.py",
            repo_root=str(repo),
            models=[{"base_url": "http://x", "model": "m-bad"}, {"base_url": "http://x", "model": "m-good"}],
            history_path=str(tmp_path / "arena.jsonl"),
        )
    assert out["cloud_tokens_used"] == 0
    assert out["winner"] is not None
    assert out["winner"]["model"] == "m-good"
