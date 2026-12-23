"""Unit tests for per-machine cluster resource allocation payload."""

import importlib.util
from pathlib import Path


def _load_build_machines():
    # Import directly from web_server module to test _build_machines_payload
    from pipecatapp.web_server import _build_machines_payload

    return _build_machines_payload


def test_build_machines_payload_aggregates_resources_and_raft_roles():
    build = _load_build_machines()
    nodes = [
        {
            "ID": "node-worker-1111",
            "Name": "pipecat-jawhaw",
            "Address": "100.64.0.4",
            "Status": "ready",
            "NodeResources": {
                "Cpu": {"CpuShares": 4000},
                "Memory": {"MemoryMB": 8000},
                "Disk": {"DiskMB": 190000},
            },
            "Meta": {"node_role": "worker-edge"},
        },
        {
            "ID": "node-leader-2222",
            "Name": "pipecat",
            "Address": "100.64.0.1",
            "Status": "ready",
            "NodeResources": {
                "Cpu": {"CpuShares": 16000},
                "Memory": {"MemoryMB": 64000},
                "Disk": {"DiskMB": 500000},
            },
        },
    ]
    allocs = [
        {
            "ID": "alloc-aaa-1234",
            "JobID": "pipecat-app",
            "TaskGroup": "app",
            "NodeID": "node-leader-2222",
            "ClientStatus": "running",
            "AllocatedResources": {
                "Tasks": {
                    "pipecat-app": {
                        "Cpu": {"CpuShares": 1000},
                        "Memory": {"MemoryMB": 512},
                    }
                },
                "Shared": {"DiskMB": 300},
            },
        },
        {
            "ID": "alloc-dead-5678",
            "JobID": "old-job",
            "TaskGroup": "old",
            "NodeID": "node-leader-2222",
            "ClientStatus": "complete",
            "AllocatedResources": {
                "Tasks": {"old": {"Cpu": {"CpuShares": 500}, "Memory": {"MemoryMB": 256}}}
            },
        },
    ]
    raft = {
        "Servers": [
            {"Address": "100.64.0.1:4647", "Leader": True, "Voter": True},
        ]
    }

    payload = build(nomad_nodes=nodes, nomad_allocs=allocs, nomad_raft=raft)
    machines = payload["machines"]
    assert len(machines) == 2
    assert machines[0]["name"] == "pipecat"
    assert machines[0]["role"] == "controller"
    assert machines[0]["raft"] == "leader"
    assert machines[0]["allocated"] == {"cpu_mhz": 1000, "mem_mb": 512}
    assert len(machines[0]["services"]) == 1
    assert machines[0]["services"][0]["id"] == "pipecat-app"
    assert machines[1]["name"] == "pipecat-jawhaw"
    assert machines[1]["raft"] is None
    assert machines[1]["role"] == "worker-edge"
    assert "prometheus_url" in payload
    assert "grafana_url" in payload
