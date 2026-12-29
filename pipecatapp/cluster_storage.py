"""Cluster-wide file storage placement and congestion telemetry aggregator."""

from __future__ import annotations

import asyncio
import ipaddress
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional


_NON_DATA_HOST_VOLUME_PREFIXES = ("/dev/", "/etc/nomad.d/tls")


def _is_valid_ip(value: str) -> bool:
    """Return True if *value* parses as an IPv4 or IPv6 address (SSRF guard)."""
    try:
        ipaddress.ip_address(str(value or "").strip())
        return True
    except ValueError:
        return False


def _fmt_gib(num_bytes: int) -> str:
    """Format byte counts in human-readable GiB/MiB for congestion reasons."""
    b = float(max(0, num_bytes))
    if b >= 1024**3:
        return f"{b / (1024**3):.1f} GiB"
    if b >= 1024**2:
        return f"{b / (1024**2):.1f} MiB"
    return f"{int(b)} B"


def _classify_host_volumes(host_volumes: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    """Split Nomad HostVolumes into portable SeaweedFS mounts vs pinned local volumes."""
    shared: List[Dict[str, Any]] = []
    local: List[Dict[str, Any]] = []
    for name, cfg in sorted((host_volumes or {}).items()):
        path = str((cfg or {}).get("Path") or "")
        read_only = bool((cfg or {}).get("ReadOnly", False))
        entry = {"name": str(name), "path": path, "read_only": read_only}
        if str(name).startswith("seaweedfs_") or path.startswith("/mnt/seaweedfs"):
            shared.append(entry)
        else:
            entry["is_system_mount"] = any(path.startswith(p) for p in _NON_DATA_HOST_VOLUME_PREFIXES)
            local.append(entry)
    return {"shared": shared, "local": local}


def _extract_seaweed_rack_stats(
    dir_status: Optional[Dict[str, Any]],
    vol_status: Optional[Dict[str, Any]],
) -> tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """Index SeaweedFS rack capacity/volumes by rack ID and deduplicate volume replicas."""
    rack_map: Dict[str, Dict[str, Any]] = {}
    layouts: List[Dict[str, Any]] = []
    topology_summary = {"max_slots": 0, "free_slots": 0, "replication": "010"}

    if isinstance(dir_status, dict):
        topo = dir_status.get("Topology") or {}
        topology_summary["max_slots"] = int(topo.get("Max") or 0)
        topology_summary["free_slots"] = int(topo.get("Free") or 0)
        for lay in topo.get("Layouts") or []:
            if not isinstance(lay, dict):
                continue
            layouts.append(
                {
                    "collection": str(lay.get("collection") or ""),
                    "replication": str(lay.get("replication") or ""),
                    "writables": list(lay.get("writables") or []),
                }
            )
            if lay.get("replication") and not topology_summary["replication"]:
                topology_summary["replication"] = str(lay.get("replication"))
        for dc in topo.get("DataCenters") or []:
            for rack in (dc or {}).get("Racks") or []:
                rack_id = str((rack or {}).get("Id") or "")
                if not rack_id:
                    continue
                entry = rack_map.setdefault(
                    rack_id,
                    {
                        "enrolled": True,
                        "volumes_used": 0,
                        "volumes_max": 0,
                        "physical_bytes": 0,
                        "deleted_bytes": 0,
                        "file_count": 0,
                        "volume_ids": [],
                        "node_urls": [],
                    },
                )
                for dn in (rack or {}).get("DataNodes") or []:
                    if not isinstance(dn, dict):
                        continue
                    entry["volumes_used"] += int(dn.get("Volumes") or 0)
                    entry["volumes_max"] += int(dn.get("Max") or 0)
                    if dn.get("Url"):
                        entry["node_urls"].append(str(dn.get("Url")))

    replica_map: Dict[int, Dict[str, Any]] = {}
    if isinstance(vol_status, dict):
        dcs = ((vol_status.get("Volumes") or {}).get("DataCenters")) or {}
        for racks in dcs.values():
            if not isinstance(racks, dict):
                continue
            for rack_id, nodes in racks.items():
                if not isinstance(nodes, dict):
                    continue
                r_entry = rack_map.setdefault(
                    str(rack_id),
                    {
                        "enrolled": True,
                        "volumes_used": 0,
                        "volumes_max": 0,
                        "physical_bytes": 0,
                        "deleted_bytes": 0,
                        "file_count": 0,
                        "volume_ids": [],
                        "node_urls": [],
                    },
                )
                for vols in nodes.values():
                    if not isinstance(vols, list):
                        continue
                    for v in vols:
                        if not isinstance(v, dict):
                            continue
                        vid = int(v.get("Id") or 0)
                        size_b = int(v.get("Size") or 0)
                        del_b = int(v.get("DeletedByteCount") or 0)
                        fcount = int(v.get("FileCount") or 0)
                        r_entry["physical_bytes"] += size_b
                        r_entry["deleted_bytes"] += del_b
                        r_entry["file_count"] += fcount
                        if vid and vid not in r_entry["volume_ids"]:
                            r_entry["volume_ids"].append(vid)

                        rep = replica_map.setdefault(
                            vid,
                            {
                                "id": vid,
                                "collection": str(v.get("Collection") or ""),
                                "size_bytes": size_b,
                                "deleted_bytes": del_b,
                                "file_count": fcount,
                                "delete_count": int(v.get("DeleteCount") or 0),
                                "compact_revision": int(v.get("CompactRevision") or 0),
                                "read_only": bool(v.get("ReadOnly", False)),
                                "racks": [],
                            },
                        )
                        rep["size_bytes"] = max(rep["size_bytes"], size_b)
                        rep["deleted_bytes"] = max(rep["deleted_bytes"], del_b)
                        rep["file_count"] = max(rep["file_count"], fcount)
                        if str(rack_id) not in rep["racks"]:
                            rep["racks"].append(str(rack_id))

    volumes_list: List[Dict[str, Any]] = []
    for vid in sorted(replica_map):
        item = replica_map[vid]
        denom = item["size_bytes"] + item["deleted_bytes"]
        frag_pct = round((item["deleted_bytes"] / denom) * 100.0, 1) if denom > 0 else 0.0
        item["fragmentation_pct"] = frag_pct
        item["replica_count"] = len(item["racks"])
        volumes_list.append(item)

    return rack_map, volumes_list, {**topology_summary, "layouts": layouts}


def build_cluster_storage_report(
    *,
    nomad_nodes: List[Dict[str, Any]],
    node_details: Dict[str, Dict[str, Any]],
    seaweed_dir_status: Optional[Dict[str, Any]] = None,
    seaweed_vol_status: Optional[Dict[str, Any]] = None,
    seaweed_node_disk: Optional[Dict[str, Dict[str, Any]]] = None,
    seaweed_filer_dirs: Optional[List[Dict[str, Any]]] = None,
    ipfs_stats_by_ip: Optional[Dict[str, Dict[str, Any]]] = None,
    vault_summary: Optional[Dict[str, Any]] = None,
    timestamp: Optional[float] = None,
) -> Dict[str, Any]:
    """Assemble pure cluster storage placement, treemap slices, and congestion alerts."""
    rack_map, volume_replicas, sw_topo = _extract_seaweed_rack_stats(
        seaweed_dir_status, seaweed_vol_status
    )
    sw_disk_by_ip = seaweed_node_disk or {}
    ipfs_by_ip = ipfs_stats_by_ip or {}
    vault = vault_summary or {}

    nodes_out: List[Dict[str, Any]] = []
    alerts: List[Dict[str, Any]] = []
    total_disk_bytes = 0
    used_disk_bytes = 0
    free_disk_bytes = 0
    ipfs_total_bytes = 0
    seaweed_physical_total = 0

    for node in nomad_nodes or []:
        if not isinstance(node, dict):
            continue
        nid = str(node.get("ID") or "")
        name = str(node.get("Name") or nid[:8] or "unknown")
        ip = str(node.get("Address") or "")
        status = str(node.get("Status") or "unknown").lower()

        detail = node_details.get(nid) or {}
        attrs = detail.get("Attributes") or node.get("Attributes") or {}
        host_vols = detail.get("HostVolumes") or node.get("HostVolumes") or {}
        vol_split = _classify_host_volumes(host_vols)

        total_b = int(attrs.get("unique.storage.bytestotal") or 0)
        free_b = int(attrs.get("unique.storage.bytesfree") or 0)
        device = str(attrs.get("unique.storage.volume") or "")

        sw_disk = sw_disk_by_ip.get(ip) or {}
        if total_b <= 0 and sw_disk:
            total_b = int(sw_disk.get("all") or 0)
            free_b = int(sw_disk.get("free") or 0)
            device = device or str(sw_disk.get("dir") or "")

        used_b = max(0, total_b - free_b) if total_b > 0 else 0
        used_pct = round((used_b / total_b) * 100.0, 1) if total_b > 0 else 0.0

        ipfs_raw = ipfs_by_ip.get(ip)
        ipfs_avail = isinstance(ipfs_raw, dict) and ("RepoSize" in ipfs_raw)
        ipfs_repo_b = int((ipfs_raw or {}).get("RepoSize") or 0)
        ipfs_max_b = int((ipfs_raw or {}).get("StorageMax") or 0)
        ipfs_objs = int((ipfs_raw or {}).get("NumObjects") or 0)
        ipfs_path = str((ipfs_raw or {}).get("RepoPath") or "")
        ipfs_quota_pct = round((ipfs_repo_b / ipfs_max_b) * 100.0, 1) if ipfs_max_b > 0 else 0.0

        rack = rack_map.get(name) or {}
        sw_enrolled = bool(rack.get("enrolled"))
        sw_used_slots = int(rack.get("volumes_used") or 0)
        sw_max_slots = int(rack.get("volumes_max") or 0)
        sw_slot_pct = round((sw_used_slots / sw_max_slots) * 100.0, 1) if sw_max_slots > 0 else 0.0
        sw_phys_b = int(rack.get("physical_bytes") or 0)
        sw_del_b = int(rack.get("deleted_bytes") or 0)
        sw_denom = sw_phys_b + sw_del_b
        sw_frag_pct = round((sw_del_b / sw_denom) * 100.0, 1) if sw_denom > 0 else 0.0

        local_data_count = sum(1 for v in vol_split["local"] if not v.get("is_system_mount"))

        # Congestion rules
        reasons: List[str] = []
        severity = "healthy"
        score = 0

        def _bump(level: str, pts: int, msg: str) -> None:
            nonlocal severity, score
            score += pts
            reasons.append(msg)
            if level == "congested":
                severity = "congested"
            elif level == "elevated" and severity == "healthy":
                severity = "elevated"
            alerts.append({"node": name, "severity": level, "message": f"{name}: {msg}"})

        if used_pct >= 85.0:
            _bump("congested", 40, f"Root disk {used_pct}% full ({_fmt_gib(free_b)} free)")
        elif used_pct >= 65.0:
            _bump("elevated", 20, f"Root disk {used_pct}% used ({_fmt_gib(free_b)} free)")

        if ipfs_avail and ipfs_max_b > 0 and ipfs_repo_b > ipfs_max_b:
            lvl = "congested" if ipfs_quota_pct >= 200.0 else "elevated"
            _bump(
                lvl,
                35 if lvl == "congested" else 15,
                f"IPFS repo {_fmt_gib(ipfs_repo_b)} exceeds {_fmt_gib(ipfs_max_b)} StorageMax ({ipfs_quota_pct:.0f}%)",
            )

        if sw_enrolled and sw_max_slots > 0:
            if sw_slot_pct >= 85.0:
                _bump("congested", 25, f"SeaweedFS volume slots nearly full ({sw_used_slots}/{sw_max_slots})")
            elif sw_slot_pct >= 65.0:
                _bump("elevated", 12, f"SeaweedFS volume slots {sw_used_slots}/{sw_max_slots} ({sw_slot_pct:.0f}%)")

        if sw_enrolled and sw_del_b > 50 * 1024 * 1024 and sw_frag_pct >= 25.0:
            _bump(
                "elevated",
                10,
                f"SeaweedFS has {_fmt_gib(sw_del_b)} uncompacted deleted blocks ({sw_frag_pct}%)",
            )

        if local_data_count >= 10:
            _bump(
                "elevated",
                10,
                f"{local_data_count} pinned local HostVolumes tie stateful workloads to this node",
            )

        # SpaceMonger treemap slices (non-negative, bounded to disk total)
        clamped_ipfs = min(ipfs_repo_b, used_b) if used_b > 0 else ipfs_repo_b
        clamped_sw = min(sw_phys_b, max(0, used_b - clamped_ipfs)) if used_b > 0 else sw_phys_b
        local_other_b = max(0, used_b - clamped_ipfs - clamped_sw)

        slices = [
            {"id": "ipfs", "label": "IPFS Repo", "bytes": clamped_ipfs},
            {"id": "seaweedfs", "label": "SeaweedFS Replicas", "bytes": clamped_sw},
            {"id": "local", "label": "Local Volumes & OS", "bytes": local_other_b},
            {"id": "free", "label": "Free Disk", "bytes": free_b},
        ]

        total_disk_bytes += total_b
        used_disk_bytes += used_b
        free_disk_bytes += free_b
        ipfs_total_bytes += ipfs_repo_b
        seaweed_physical_total += sw_phys_b

        nodes_out.append(
            {
                "id": nid[:8],
                "name": name,
                "ip": ip,
                "status": status,
                "disk": {
                    "total_bytes": total_b,
                    "used_bytes": used_b,
                    "free_bytes": free_b,
                    "used_pct": used_pct,
                    "device": device,
                },
                "ipfs": {
                    "available": ipfs_avail,
                    "repo_bytes": ipfs_repo_b,
                    "storage_max_bytes": ipfs_max_b,
                    "quota_pct": ipfs_quota_pct,
                    "num_objects": ipfs_objs,
                    "repo_path": ipfs_path,
                },
                "seaweedfs": {
                    "enrolled": sw_enrolled,
                    "volumes_used": sw_used_slots,
                    "volumes_max": sw_max_slots,
                    "slot_pct": sw_slot_pct,
                    "physical_bytes": sw_phys_b,
                    "deleted_bytes": sw_del_b,
                    "fragmentation_pct": sw_frag_pct,
                    "file_count": int(rack.get("file_count") or 0),
                    "volume_ids": sorted(rack.get("volume_ids") or []),
                },
                "volumes": {
                    "shared": vol_split["shared"],
                    "local": vol_split["local"],
                    "shared_count": len(vol_split["shared"]),
                    "local_data_count": local_data_count,
                },
                "slices": slices,
                "congestion": {
                    "level": severity,
                    "score": score,
                    "reasons": reasons,
                },
            }
        )

    # Check HouseholdVault staged Downloads congestion
    staged_count = int(vault.get("staged_offloads") or 0)
    staged_bytes = int(vault.get("staged_offload_bytes") or 0)
    if staged_count > 0 and staged_bytes >= 1024**3:
        alerts.append(
            {
                "node": "household-vault",
                "severity": "elevated",
                "message": (
                    f"Companion Downloads congestion: {staged_count} stale files "
                    f"({_fmt_gib(staged_bytes)}) ready for 1-click Swarm offload"
                ),
            }
        )

    nodes_out.sort(key=lambda n: (-n["congestion"]["score"], n["name"]))
    congested_nodes = sum(1 for n in nodes_out if n["congestion"]["level"] == "congested")
    elevated_nodes = sum(1 for n in nodes_out if n["congestion"]["level"] == "elevated")
    seaweed_logical_bytes = sum(v["size_bytes"] for v in volume_replicas)

    return {
        "summary": {
            "total_disk_bytes": total_disk_bytes,
            "used_disk_bytes": used_disk_bytes,
            "free_disk_bytes": free_disk_bytes,
            "used_disk_pct": round((used_disk_bytes / total_disk_bytes) * 100.0, 1) if total_disk_bytes > 0 else 0.0,
            "seaweedfs_logical_bytes": seaweed_logical_bytes,
            "seaweedfs_physical_bytes": seaweed_physical_total,
            "seaweedfs_max_slots": sw_topo["max_slots"],
            "seaweedfs_free_slots": sw_topo["free_slots"],
            "seaweedfs_replication": sw_topo["replication"],
            "ipfs_total_bytes": ipfs_total_bytes,
            "vault_unique_bytes": int(vault.get("unique_bytes") or 0),
            "vault_unique_objects": int(vault.get("unique_objects") or 0),
            "vault_replicated_objects": int(vault.get("replicated_objects") or 0),
            "congested_nodes": congested_nodes,
            "elevated_nodes": elevated_nodes,
            "alert_count": len(alerts),
        },
        "alerts": alerts,
        "nodes": nodes_out,
        "seaweedfs": {
            "replication": sw_topo["replication"],
            "max_slots": sw_topo["max_slots"],
            "free_slots": sw_topo["free_slots"],
            "volumes": volume_replicas,
            "shared_dirs": list(seaweed_filer_dirs or []),
        },
        "vault": vault,
        "timestamp": timestamp if timestamp is not None else time.time(),
    }


async def _get_json(client: Any, url: str, headers: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
    try:
        resp = await client.get(url, headers=headers or {}, timeout=2.5)
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        return None
    return None


async def _post_json(client: Any, url: str) -> Optional[Dict[str, Any]]:
    try:
        resp = await client.post(url, timeout=2.5)
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        return None
    return None


async def _collect_filer_dirs(client: Any, filer_base: str) -> List[Dict[str, Any]]:
    root_data = await _get_json(client, f"{filer_base}/?limit=100", headers={"Accept": "application/json"})
    entries = (root_data or {}).get("Entries") or []
    dirs = [e for e in entries if isinstance(e, dict) and str(e.get("FullPath") or "").startswith("/")]
    if not dirs:
        return []

    async def _inspect_dir(entry: Dict[str, Any]) -> Dict[str, Any]:
        full_path = str(entry.get("FullPath") or "")
        name = full_path.lstrip("/")
        sub = await _get_json(
            client,
            f"{filer_base}/{name}/?limit=200",
            headers={"Accept": "application/json"},
        )
        sub_entries = (sub or {}).get("Entries") or []
        file_count = 0
        subdir_count = 0
        direct_bytes = 0
        for item in sub_entries:
            if not isinstance(item, dict):
                continue
            mode = int(item.get("Mode") or 0)
            # SeaweedFS Filer sets high bit (0x80000000) for directories
            if mode & 0x80000000:
                subdir_count += 1
            else:
                file_count += 1
                direct_bytes += int(item.get("FileSize") or 0)
        return {
            "name": name,
            "path": f"/mnt/seaweedfs/{name}",
            "file_count": file_count,
            "subdir_count": subdir_count,
            "direct_bytes": direct_bytes,
            "mtime": str(entry.get("Mtime") or ""),
        }

    results = await asyncio.gather(*(_inspect_dir(d) for d in dirs), return_exceptions=True)
    cleaned = [r for r in results if isinstance(r, dict)]
    cleaned.sort(key=lambda d: (-(d["direct_bytes"]), -(d["file_count"] + d["subdir_count"]), d["name"]))
    return cleaned


async def collect_cluster_storage(
    nomad_get_fn: Callable[[str], Awaitable[Any]],
    http_client: Any,
    vault_summary_fn: Callable[[], Dict[str, Any]],
    cluster_ip: str = "100.64.0.1",
) -> Dict[str, Any]:
    """Collect live storage, SeaweedFS, IPFS, Nomad HostVolumes, and HouseholdVault state."""
    nodes_raw, vault_summary = await asyncio.gather(
        nomad_get_fn("/v1/nodes?resources=true"),
        asyncio.to_thread(vault_summary_fn),
        return_exceptions=True,
    )

    nomad_nodes = nodes_raw if isinstance(nodes_raw, list) else []
    detail_tasks: List[Awaitable[Any]] = []
    detail_ids: List[str] = []
    valid_ips: List[str] = []

    for node in nomad_nodes:
        if not isinstance(node, dict):
            continue
        nid = str(node.get("ID") or "")
        ip = str(node.get("Address") or "")
        if nid:
            detail_ids.append(nid)
            detail_tasks.append(nomad_get_fn(f"/v1/node/{nid}"))
        if _is_valid_ip(ip) and ip not in valid_ips:
            valid_ips.append(ip)

    sw_candidates: List[str] = []
    for cand in [*valid_ips, cluster_ip]:
        if _is_valid_ip(cand) and cand not in sw_candidates:
            sw_candidates.append(cand)

    seaweed_host = cluster_ip
    dir_status: Optional[Dict[str, Any]] = None
    for cand in sw_candidates:
        probe = await _get_json(http_client, f"http://{cand}:9333/dir/status")
        if isinstance(probe, dict) and "Topology" in probe:
            seaweed_host = cand
            dir_status = probe
            break

    detail_results = await asyncio.gather(*detail_tasks, return_exceptions=True) if detail_tasks else []
    node_details: Dict[str, Dict[str, Any]] = {}
    for nid, res in zip(detail_ids, detail_results):
        if isinstance(res, dict):
            node_details[nid] = res

    ipfs_tasks = [_post_json(http_client, f"http://{ip}:5001/api/v0/repo/stat") for ip in valid_ips]
    sw_disk_tasks = [_get_json(http_client, f"http://{ip}:8180/status") for ip in valid_ips]
    vol_status, filer_dirs, ipfs_results, sw_disk_results = await asyncio.gather(
        _get_json(http_client, f"http://{seaweed_host}:9333/vol/status"),
        _collect_filer_dirs(http_client, f"http://{seaweed_host}:8889"),
        asyncio.gather(*ipfs_tasks, return_exceptions=True) if ipfs_tasks else asyncio.sleep(0, result=[]),
        asyncio.gather(*sw_disk_tasks, return_exceptions=True) if sw_disk_tasks else asyncio.sleep(0, result=[]),
        return_exceptions=True,
    )

    ipfs_by_ip: Dict[str, Dict[str, Any]] = {}
    sw_disk_by_ip: Dict[str, Dict[str, Any]] = {}
    for ip, res in zip(valid_ips, ipfs_results or []):
        if isinstance(res, dict):
            ipfs_by_ip[ip] = res
    for ip, res in zip(valid_ips, sw_disk_results or []):
        if isinstance(res, dict) and isinstance(res.get("DiskStatuses"), list) and res["DiskStatuses"]:
            sw_disk_by_ip[ip] = res["DiskStatuses"][0]

    return build_cluster_storage_report(
        nomad_nodes=nomad_nodes,
        node_details=node_details,
        seaweed_dir_status=dir_status if isinstance(dir_status, dict) else None,
        seaweed_vol_status=vol_status if isinstance(vol_status, dict) else None,
        seaweed_node_disk=sw_disk_by_ip,
        seaweed_filer_dirs=filer_dirs if isinstance(filer_dirs, list) else [],
        ipfs_stats_by_ip=ipfs_by_ip,
        vault_summary=vault_summary if isinstance(vault_summary, dict) else {},
    )
