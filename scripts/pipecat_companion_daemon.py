#!/home/loki/Projects/llama-cluster-upbringing-script/.venv/bin/python
"""User-space companion daemon for loki-omega and companion_mesh machines."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

import httpx

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from pipecatapp.ambient_observer import AmbientObserver  # noqa: E402
from pipecatapp.federation_profile import OffloadStrategy, SyncMode, is_gaming_active, load_machine_profile  # noqa: E402
from pipecatapp.household_partner import HouseholdPartnerLoop  # noqa: E402
from pipecatapp.household_vault import HouseholdVault  # noqa: E402


def sync_catalog_and_process_intents(prof, vault: HouseholdVault, sync_remote: bool = True) -> dict:
    """Pushes merged catalog snapshot to cluster and executes any approved offload/undo intents."""
    base_url = prof.cluster_api_url.rstrip("/")
    executed = []
    try:
        with httpx.Client(timeout=5.0) as client:
            ir = client.get(f"{base_url}/api/vault/offload-intents/{prof.machine_id}?consume=true")
            if ir.status_code == 200:
                for intent in ir.json().get("intents") or []:
                    act = intent.get("action")
                    if act == "offload" and intent.get("origin_path"):
                        res = vault.apply_staged_offload(
                            origin_path=intent["origin_path"],
                            strategy=OffloadStrategy(intent.get("strategy") or "symlink_stub"),
                            ssh_target=prof.cluster_ssh_target if sync_remote else None,
                            remote_dir=prof.seaweedfs_remote_dir if sync_remote else None,
                        )
                        executed.extend(res)
                    elif act == "undo" and intent.get("journal_id") is not None:
                        executed.append(vault.undo_move(int(intent["journal_id"])))
    except Exception:
        pass

    snap = vault.export_catalog_snapshot(prof.machine_id)
    try:
        with httpx.Client(timeout=6.0) as client:
            client.post(f"{base_url}/api/vault/catalog/sync", json=snap)
    except Exception:
        pass
    return {"snapshot_objects": len(snap.get("objects") or []), "executed_intents": executed}


def run_companion_cycle(sync_remote: bool = True, sync_catalog_only: bool = False) -> dict:
    """Runs one safe, gaming-aware companion sync + observation + heartbeat cycle."""
    prof = load_machine_profile()
    base_url = prof.cluster_api_url.rstrip("/")

    if sync_catalog_only:
        vault = HouseholdVault()
        try:
            res = sync_catalog_and_process_intents(prof, vault, sync_remote=sync_remote)
        finally:
            vault.close()
        return {"machine_id": prof.machine_id, "mode": "sync_catalog_only", **res}

    if is_gaming_active(prof):
        hb = {"machine_id": prof.machine_id, "tier": prof.tier.value, "focus": "gaming", "sync_skipped": True}
        try:
            with httpx.Client(timeout=3.0) as client:
                client.post(f"{base_url}/api/partner/federation/heartbeat", json=hb)
        except Exception:
            pass
        return hb

    vault = HouseholdVault()
    try:
        for key, policy in prof.folders.items():
            if policy.sync_mode == SyncMode.OFF or not os.path.isdir(policy.path):
                continue
            copy_cas = policy.sync_mode == SyncMode.TWO_WAY and key in ("mindforger", "desktop")
            vault.scan_directory(policy.path, folder_key=key, exclude_globs=policy.exclude_globs, copy_to_cas=copy_cas, max_files=500)
        vault.materialize_views()
        if sync_remote:
            try:
                vault.sync_objects_to_remote(prof.cluster_ssh_target, prof.seaweedfs_remote_dir)
            except Exception:
                pass
        sync_catalog_and_process_intents(prof, vault, sync_remote=sync_remote)
    finally:
        vault.close()

    obs = AmbientObserver(profile=prof).run_observation_cycle()
    digest = HouseholdPartnerLoop(profile=prof).build_digest(include_observation=False)
    hb = {
        "machine_id": prof.machine_id,
        "tier": prof.tier.value,
        "focus": obs.get("focus", {}).get("state", "active"),
        "active_repos": obs.get("git", {}).get("active_repos", [])[:5],
        "tool_proposals": len(obs.get("tool_proposals", [])),
        "vault_objects": (digest.get("vault_summary") or {}).get("unique_objects", 0),
    }
    try:
        with httpx.Client(timeout=3.0) as client:
            client.post(f"{base_url}/api/partner/federation/heartbeat", json=hb)
    except Exception:
        pass
    return hb


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Pipecat Companion Daemon")
    parser.add_argument("--once", action="store_true", help="Run a single cycle and exit")
    parser.add_argument("--loop", action="store_true", help="Run continuously")
    parser.add_argument("--interval", type=int, default=600, help="Loop interval in seconds")
    parser.add_argument("--no-remote-sync", action="store_true")
    parser.add_argument("--sync-catalog-only", action="store_true", help="Push catalog snapshot & process intents immediately")
    args = parser.parse_args(argv)

    if args.loop and not args.once:
        while True:
            print(json.dumps(run_companion_cycle(sync_remote=not args.no_remote_sync)))
            time.sleep(max(30, args.interval))
    else:
        print(json.dumps(run_companion_cycle(sync_remote=not args.no_remote_sync, sync_catalog_only=args.sync_catalog_only), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
