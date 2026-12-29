#!/usr/bin/env python3
"""CLI for HouseholdVault CAS ingestion, Multi-View POSIX projection, and reversible offloads."""

from __future__ import annotations

import argparse
import json
import os
import sys

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from pipecatapp.federation_profile import OffloadStrategy, load_machine_profile  # noqa: E402
from pipecatapp.household_vault import HouseholdVault  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="HouseholdVault CAS & Multi-View CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="Scan a directory into the CAS catalog and refresh views")
    p_scan.add_argument("directory")
    p_scan.add_argument("--folder-key", default="manual")
    p_scan.add_argument("--metadata-only", action="store_true")

    p_views = sub.add_parser("views", help="Materialize multi-view POSIX symlink trees")
    p_views.add_argument("--views-root", default=None)

    p_query = sub.add_parser("query", help="Search the CAS catalog")
    p_query.add_argument("text", nargs="?", default="")
    p_query.add_argument("--category", default=None)

    p_sync = sub.add_parser("sync-remote", help="Replicate CAS objects to SeaweedFS over SSH")
    p_sync.add_argument("--ssh-target", default=None)
    p_sync.add_argument("--remote-dir", default=None)

    p_undo = sub.add_parser("undo", help="Reverse a move_journal entry by ID")
    p_undo.add_argument("journal_id", type=int)

    p_stage = sub.add_parser("stage-offloads", help="Stage aged/large offload candidates without moving files")
    p_stage.add_argument("--folder-key", default="downloads")
    p_stage.add_argument("--min-age-days", type=int, default=14)
    p_stage.add_argument("--min-size-mb", type=int, default=100)

    sub.add_parser("list-staged", help="List staged offload candidates")

    p_apply = sub.add_parser("apply-staged", help="Replicate and offload staged candidates reversibly")
    p_apply.add_argument("--path", default=None)
    p_apply.add_argument("--strategy", default="symlink_stub", choices=["symlink_stub", "clean_move"])
    p_apply.add_argument("--max-count", type=int, default=5)

    p_fts = sub.add_parser("search-content", help="Full-text search inside indexed text/notes/code")
    p_fts.add_argument("text")

    p_rp = sub.add_parser("route-paperless", help="Idempotently route receipts/manuals to Paperless consume")
    p_rp.add_argument("--dry-run", action="store_true")

    sub.add_parser("summary", help="Print vault summary JSON")

    args = parser.parse_args(argv)
    vault = HouseholdVault()
    try:
        if args.cmd == "scan":
            res = vault.scan_directory(args.directory, folder_key=args.folder_key, copy_to_cas=not args.metadata_only)
            views = vault.materialize_views()
            print(json.dumps({"scan": res, "views": views}, indent=2))
        elif args.cmd == "views":
            print(json.dumps(vault.materialize_views(args.views_root), indent=2))
        elif args.cmd == "query":
            print(json.dumps(vault.query(args.text, category=args.category), indent=2))
        elif args.cmd == "sync-remote":
            prof = load_machine_profile()
            res = vault.sync_objects_to_remote(
                args.ssh_target or prof.cluster_ssh_target,
                args.remote_dir or prof.seaweedfs_remote_dir,
            )
            print(json.dumps(res, indent=2))
        elif args.cmd == "undo":
            print(json.dumps(vault.undo_move(args.journal_id), indent=2))
        elif args.cmd == "stage-offloads":
            print(json.dumps(vault.stage_offload_candidates(args.folder_key, args.min_age_days, args.min_size_mb), indent=2))
        elif args.cmd == "list-staged":
            print(json.dumps(vault.list_staged_offloads(), indent=2))
        elif args.cmd == "apply-staged":
            prof = load_machine_profile()
            print(
                json.dumps(
                    vault.apply_staged_offload(
                        origin_path=args.path,
                        strategy=OffloadStrategy(args.strategy),
                        ssh_target=prof.cluster_ssh_target,
                        remote_dir=prof.seaweedfs_remote_dir,
                        max_count=args.max_count,
                    ),
                    indent=2,
                )
            )
        elif args.cmd == "search-content":
            print(json.dumps(vault.search_content(args.text), indent=2))
        elif args.cmd == "route-paperless":
            prof = load_machine_profile()
            print(json.dumps(vault.route_paperless_candidates(ssh_target=prof.cluster_ssh_target, dry_run=args.dry_run), indent=2))
        elif args.cmd == "summary":
            print(json.dumps(vault.get_summary(), indent=2))
    finally:
        vault.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
