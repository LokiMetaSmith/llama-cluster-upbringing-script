"""Unit tests for Phase 2 Household & Dev Partner components."""

import os
import subprocess
import time

from pipecatapp.capability_synthesizer import synthesize_from_proposal
from pipecatapp.federation_profile import OffloadStrategy, default_loki_omega_profile
from pipecatapp.household_vault import HouseholdVault
from pipecatapp.household_vault_fuse import HouseholdVaultViewIndex
from pipecatapp.partner_notifications import build_channel_requests


def test_fuse_view_index_lists_and_tracks_access(tmp_path):
    vault = HouseholdVault(vault_root=str(tmp_path / "vault"), views_root=str(tmp_path / "views"))
    try:
        src = tmp_path / "docs"
        src.mkdir()
        book = src / "Iain Banks - Excession.epub"
        book.write_bytes(b"culture-ship-data")
        ing = vault.ingest_file(str(book), folder_key="books")

        idx = HouseholdVaultViewIndex(vault)
        assert "books-by-author" in idx.list_dir("/")
        assert "Iain Banks" in idx.list_dir("/books-by-author")
        data = idx.read_file("/books-by-author/Iain Banks/Excession.epub")
        assert data == b"culture-ship-data"
        row = vault.conn.execute("SELECT access_count FROM objects WHERE sha256 = ?", (ing["sha256"],)).fetchone()
        assert row["access_count"] == 2
    finally:
        vault.close()


def test_stage_and_apply_staged_offload_local(tmp_path):
    vault = HouseholdVault(vault_root=str(tmp_path / "vault"), views_root=str(tmp_path / "views"))
    try:
        dl = tmp_path / "Downloads"
        dl.mkdir()
        iso = dl / "debian.iso"
        iso.write_bytes(b"z" * (2 * 1024 * 1024))
        old_ts = time.time() - (20 * 86400)
        os.utime(iso, (old_ts, old_ts))
        vault.ingest_file(str(iso), folder_key="downloads", copy_to_cas=False)

        staged = vault.stage_offload_candidates("downloads", min_age_days=14, min_size_mb=1)
        assert len(staged) == 1
        assert len(vault.list_staged_offloads()) == 1

        applied = vault.apply_staged_offload(origin_path=str(iso), strategy=OffloadStrategy.SYMLINK_STUB)
        assert len(applied) == 1
        assert iso.is_symlink()
        assert len(vault.list_staged_offloads()) == 0

        vault.undo_move(applied[0]["journal_id"])
        assert iso.exists() and not iso.is_symlink()
    finally:
        vault.close()


def test_capability_synthesizer_local_first_and_backlog(tmp_path):
    prof = default_loki_omega_profile(str(tmp_path))
    assert prof.inference.cloud_token_daily_quota == 0

    sb = synthesize_from_proposal(
        {
            "name": "auto_git_check",
            "description": "Quick status helper",
            "trigger_pattern": "git status -> pytest -q",
            "tier": "sandboxed_readonly",
        },
        profile=prof,
        tools_dir=str(tmp_path / "dyn"),
        try_llm=False,
    )
    assert sb["promoted"] is True
    assert sb["cloud_allowed"] is False

    core = synthesize_from_proposal(
        {
            "name": "remediate_acl",
            "description": "Fix ACL token",
            "trigger_pattern": "acl_or_auth_error",
            "tier": "core_privileged",
        },
        profile=prof,
        repo_root=str(tmp_path),
        try_llm=False,
    )
    assert core["queued"] is True


def test_notification_bridges_and_shell_scripts():
    reqs = build_channel_requests(
        "Cluster Alert",
        "Disk 90%",
        priority="high",
        config={
            "discord_webhook_url": "https://discord.example/webhook",
            "telegram_bot_token": "tok",
            "telegram_chat_id": "123",
            "matrix_homeserver": "https://matrix.example",
            "matrix_room_id": "!room:example",
            "matrix_access_token": "mxtok",
            "ha_url": "http://192.168.1.50:8123",
            "ha_token": "hatok",
        },
    )
    assert {r["channel"] for r in reqs} == {"discord", "telegram", "matrix", "home_assistant"}

    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
    for script in ("scripts/install_companion_systemd.sh", "scripts/join_companion.sh"):
        path = os.path.join(repo_root, script)
        assert subprocess.run(["bash", "-n", path], check=False).returncode == 0
    dry = subprocess.run(["bash", os.path.join(repo_root, "scripts/join_companion.sh"), "--dry-run"], capture_output=True, text=True)
    assert dry.returncode == 0 and "dry_run=true" in dry.stdout
