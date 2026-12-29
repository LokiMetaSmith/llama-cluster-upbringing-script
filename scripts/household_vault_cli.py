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

from pipecatapp.federation_profile import load_machine_profile  # noqa: E402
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
        elif args.cmd == "summary":
            print(json.dumps(vault.get_summary(), indent=2))
    finally:
        vault.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
