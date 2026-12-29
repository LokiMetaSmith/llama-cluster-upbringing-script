import os
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from pipecatapp.cluster_storage import build_cluster_storage_report
from pipecatapp.web_server import _storage_cache, app, get_api_key, standard_limiter

app.dependency_overrides[get_api_key] = lambda: "test-key"
app.dependency_overrides[standard_limiter] = lambda: None

client = TestClient(app)


def test_build_cluster_storage_report_detects_congestion_and_dedupes_replicas():
    nomad_nodes = [
        {"ID": "node-1111-aaaa", "Name": "pipecat", "Address": "100.64.0.1", "Status": "ready"},
        {"ID": "node-2222-bbbb", "Name": "pipecat-1-worker", "Address": "100.64.0.2", "Status": "ready"},
    ]
    local_vols = {f"local_vol_{i}": {"Path": f"/opt/nomad/volumes/v{i}"} for i in range(11)}
    local_vols["seaweedfs_homebox_data"] = {"Path": "/mnt/seaweedfs/homebox_data"}
    local_vols["snd"] = {"Path": "/dev/snd"}

    node_details = {
        "node-1111-aaaa": {
            "Attributes": {
                "unique.storage.bytestotal": str(500 * 1024**3),
                "unique.storage.bytesfree": str(150 * 1024**3),
                "unique.storage.volume": "/dev/sda1",
            },
            "HostVolumes": local_vols,
        },
        "node-2222-bbbb": {
            "Attributes": {
                "unique.storage.bytestotal": str(1800 * 1024**3),
                "unique.storage.bytesfree": str(1600 * 1024**3),
                "unique.storage.volume": "/dev/sda2",
            },
            "HostVolumes": {"seaweedfs_homebox_data": {"Path": "/mnt/seaweedfs/homebox_data"}},
        },
    }
    dir_status = {
        "Topology": {
            "Max": 43,
            "Free": 39,
            "Layouts": [{"replication": "010", "collection": "", "writables": [1, 2]}],
            "DataCenters": [
                {
                    "Id": "dc1",
                    "Racks": [
                        {"Id": "pipecat", "DataNodes": [{"Url": "100.64.0.1:8180", "Volumes": 2, "Max": 3}]},
                        {"Id": "pipecat-1-worker", "DataNodes": [{"Url": "100.64.0.2:8180", "Volumes": 2, "Max": 40}]},
                    ],
                }
            ],
        }
    }
    vol_status = {
        "Volumes": {
            "DataCenters": {
                "dc1": {
                    "pipecat": {
                        "100.64.0.1:8180": [
                            {"Id": 1, "Collection": "_meta", "Size": 300 * 1024**2, "DeletedByteCount": 0, "FileCount": 100}
                        ]
                    },
                    "pipecat-1-worker": {
                        "100.64.0.2:8180": [
                            {"Id": 1, "Collection": "_meta", "Size": 300 * 1024**2, "DeletedByteCount": 0, "FileCount": 100}
                        ]
                    },
                }
            }
        }
    }
    ipfs_stats = {
        "100.64.0.1": {"RepoSize": 79 * 1024**3, "StorageMax": 10 * 1024**3, "NumObjects": 300000},
        "100.64.0.2": {"RepoSize": 3 * 1024**3, "StorageMax": 10 * 1024**3, "NumObjects": 12000},
    }
    vault_summary = {
        "machines": ["loki-omega"],
        "unique_objects": 227,
        "unique_bytes": 32 * 1024**3,
        "replicated_objects": 52,
        "staged_offloads": 21,
        "staged_offload_bytes": 31 * 1024**3,
        "categories": [{"category": "archives", "count": 37, "bytes": 28 * 1024**3}],
    }

    report = build_cluster_storage_report(
        nomad_nodes=nomad_nodes,
        node_details=node_details,
        seaweed_dir_status=dir_status,
        seaweed_vol_status=vol_status,
        seaweed_filer_dirs=[{"name": "homebox_data", "path": "/mnt/seaweedfs/homebox_data", "file_count": 5, "subdir_count": 1, "direct_bytes": 4096}],
        ipfs_stats_by_ip=ipfs_stats,
        vault_summary=vault_summary,
        timestamp=1234.0,
    )

    assert report["summary"]["congested_nodes"] == 1
    assert report["summary"]["vault_unique_objects"] == 227
    pipecat_node = next(n for n in report["nodes"] if n["name"] == "pipecat")
    assert pipecat_node["congestion"]["level"] == "congested"
    assert pipecat_node["ipfs"]["quota_pct"] == 790.0
    assert pipecat_node["seaweedfs"]["slot_pct"] == 66.7
    assert pipecat_node["volumes"]["shared_count"] == 1
    assert pipecat_node["volumes"]["local_data_count"] == 11
    assert any("StorageMax" in r for r in pipecat_node["congestion"]["reasons"])
    assert any("pinned local HostVolumes" in r for r in pipecat_node["congestion"]["reasons"])
    assert any(a["node"] == "household-vault" for a in report["alerts"])

    # Volume 1 replica deduplication across 2 racks
    vols = report["seaweedfs"]["volumes"]
    assert len(vols) == 1
    assert vols[0]["racks"] == ["pipecat", "pipecat-1-worker"]
    assert vols[0]["replica_count"] == 2


def test_api_cluster_storage_endpoint(mocker):
    _storage_cache["ts"] = 0.0
    _storage_cache["data"] = None
    fake_payload = {
        "summary": {"total_disk_bytes": 1000, "used_disk_bytes": 500, "alert_count": 0},
        "alerts": [],
        "nodes": [],
        "seaweedfs": {"volumes": [], "shared_dirs": []},
        "vault": {},
        "timestamp": 1.0,
    }
    mocker.patch("pipecatapp.cluster_storage.collect_cluster_storage", new=AsyncMock(return_value=fake_payload))

    resp = client.get("/api/cluster/storage?force=1")
    assert resp.status_code == 200
    assert resp.json()["summary"]["total_disk_bytes"] == 1000


def test_cluster_html_has_file_storage_view():
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    with open(os.path.join(repo_root, "pipecatapp", "static", "cluster.html"), "r", encoding="utf-8") as f:
        html = f.read()

    assert 'id="tab-storage"' in html
    assert 'id="file-storage-panel"' in html
    assert "/api/cluster/storage" in html
    assert "/api/vault/search" in html
