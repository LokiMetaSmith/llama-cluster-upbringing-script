"""Unit tests for HouseholdVault CAS deduplication, Multi-View projections, and undoable offloads."""

import os
import time

from pipecatapp.federation_profile import OffloadStrategy
from pipecatapp.household_vault import HouseholdVault


def test_cas_deduplication_and_multi_view_projection(tmp_path):
    vault = HouseholdVault(vault_root=str(tmp_path / "vault"), views_root=str(tmp_path / "views"))
    try:
        src_a = tmp_path / "Downloads"
        src_b = tmp_path / "Books"
        src_a.mkdir()
        src_b.mkdir()

        f1 = src_a / "Neal Stephenson - Anathem.epub"
        f2 = src_b / "Anathem_copy.epub"
        f1.write_bytes(b"same-book-bytes-123456")
        f2.write_bytes(b"same-book-bytes-123456")

        r1 = vault.ingest_file(str(f1), folder_key="downloads")
        r2 = vault.ingest_file(str(f2), folder_key="books")
        assert r1["sha256"] == r2["sha256"]
        assert r1["deduplicated"] is False
        assert r2["deduplicated"] is True

        views = vault.materialize_views()
        assert views["by-category"] == 1
        assert views["books-by-author"] == 1
        assert views["app-library"] == 1
        summary = vault.get_summary()
        assert summary["unique_objects"] == 1
        assert summary["origin_paths"] == 2
        assert os.path.islink(tmp_path / "views" / "books-by-author" / "Neal Stephenson" / "Anathem.epub")
    finally:
        vault.close()


def test_offload_strategies_and_undo_move(tmp_path):
    vault = HouseholdVault(vault_root=str(tmp_path / "vault"), views_root=str(tmp_path / "views"))
    try:
        dl = tmp_path / "Downloads"
        dl.mkdir()
        big_file = dl / "old_installer.iso"
        big_file.write_bytes(b"x" * (2 * 1024 * 1024))
        old_ts = time.time() - (30 * 86400)
        os.utime(big_file, (old_ts, old_ts))

        vault.ingest_file(str(big_file), folder_key="downloads")
        vault.conn.execute("UPDATE objects SET remote_replicated = 1")
        vault.conn.commit()

        staged = vault.offload_aged_files("downloads", OffloadStrategy.APPROVAL_DIGEST, min_age_days=14, min_size_mb=1)
        assert len(staged) == 1 and staged[0]["action"] == "staged"
        assert big_file.exists() and not big_file.is_symlink()

        moved = vault.offload_aged_files("downloads", OffloadStrategy.SYMLINK_STUB, min_age_days=14, min_size_mb=1)
        assert len(moved) == 1 and moved[0]["action"] == "symlink_stub"
        assert big_file.is_symlink()
        assert os.path.isfile(moved[0]["dst_path"])

        reverted = vault.undo_move(moved[0]["journal_id"])
        assert reverted["reverted"] is True
        assert big_file.exists() and not big_file.is_symlink()
        assert not os.path.exists(moved[0]["dst_path"])
    finally:
        vault.close()
