"""Unit tests for LocalWorldModel, MQTTWorldModelClient, WorldModelTool, and web_server routes."""

from unittest.mock import MagicMock, patch
from fastapi.testclient import TestClient

from pipecatapp.local_world_model import LocalWorldModel
from pipecatapp.mqtt_world_model_client import MQTTWorldModelClient
from pipecatapp.tools.world_model_tool import WorldModelTool
from pipecatapp.web_server import app


def _reset_local_world_model():
    LocalWorldModel._instance = None


def test_local_world_model_ontology_and_telemetry(tmp_path, monkeypatch):
    _reset_local_world_model()
    onto = tmp_path / "ontology.yaml"
    onto.write_text(
        """
locations:
  - id: "lab"
    name: "Compute Lab"
    infrastructure:
      - type: "sensor"
        id: "temp_1"
        location_id: "lab"
    occupants:
      - type: "human"
        name: "Loki"
"""
    )
    monkeypatch.setenv("ONTOLOGY_PATH", str(onto))
    wm = LocalWorldModel()
    wm.mqtt_client = None

    assert len(wm.ontology.locations) == 1
    assert wm.ontology.locations[0].occupants[0].name == "Loki"

    wm.update_state("telemetry/temp_1/celsius", 22.5)
    dev = wm.get_device("temp_1")
    assert dev is not None
    assert dev.state["celsius"] == 22.5

    summary = wm.get_context_summary()
    assert "Compute Lab" in summary
    assert "Loki" in summary
    assert "22.5" in summary


def test_local_world_model_refresh_state_nomad_and_consul(tmp_path, monkeypatch):
    _reset_local_world_model()
    onto = tmp_path / "ontology.yaml"
    onto.write_text("locations: []\n")
    monkeypatch.setenv("ONTOLOGY_PATH", str(onto))
    monkeypatch.setenv("NOMAD_ADDR", "http://127.0.0.1:4646")
    monkeypatch.setenv("CONSUL_ADDR", "http://127.0.0.1:8500")

    wm = LocalWorldModel()
    wm.mqtt_client = None

    def fake_get(url, **kwargs):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        if url.endswith("/v1/nodes"):
            resp.json.return_value = [
                {
                    "ID": "node-1",
                    "Name": "pipecat",
                    "Status": "ready",
                    "Address": "100.64.0.1",
                    "NodeResources": {"Cpu": {"CpuShares": 31200}, "Memory": {"MemoryMB": 32000}},
                }
            ]
        elif url.endswith("/v1/allocations"):
            resp.json.return_value = [
                {"DesiredStatus": "run", "ClientStatus": "running", "NodeID": "node-1"},
                {"DesiredStatus": "run", "ClientStatus": "pending", "NodeID": "node-1"},
            ]
        elif url.endswith("/v1/agent/services"):
            resp.json.return_value = {
                "svc-1": {"Service": "pipecat-app"},
                "svc-2": {"Service": "security-agent"},
            }
        elif url.endswith("/v1/health/state/any"):
            resp.status_code = 200
            resp.json.return_value = [
                {"ServiceID": "svc-1", "ServiceName": "pipecat-app", "Status": "passing", "Node": "pipecat"},
                {"ServiceID": "svc-2", "ServiceName": "security-agent", "Status": "critical", "Node": "pipecat"},
            ]
        elif url.endswith("/v1/health/state/critical"):
            resp.json.return_value = [{"ServiceName": "security-agent"}]
        return resp

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.get.side_effect = fake_get

    with patch("pipecatapp.local_world_model.httpx.Client", return_value=mock_client):
        wm.refresh_state()

    nodes = wm.get_available_compute()
    assert len(nodes) == 1
    assert nodes[0].name == "pipecat"
    assert nodes[0].resources["memory_mb"] == 32000
    assert nodes[0].resources["allocations"]["running"] == 1

    summary = wm.get_context_summary()
    assert "pipecat (100.64.0.1): status=ready" in summary
    assert "1/2 healthy" in summary
    assert "security-agent" in summary


def test_mqtt_world_model_client_merges_and_falls_back(tmp_path, monkeypatch):
    _reset_local_world_model()
    onto = tmp_path / "ontology.yaml"
    onto.write_text("locations:\n  - id: 'home'\n    name: 'Home'\n    occupants:\n      - type: 'pet'\n        name: 'Betty'\n")
    monkeypatch.setenv("ONTOLOGY_PATH", str(onto))
    monkeypatch.delenv("WORLD_MODEL_URL", raising=False)

    client_obj = MQTTWorldModelClient()

    def fake_get(url, **kwargs):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        if "health/service/world-model-api" in url:
            resp.status_code = 200
            resp.json.return_value = [{"Service": {"Address": "100.64.0.1", "Port": 22667}}]
        elif url.endswith("/state"):
            resp.status_code = 200
            resp.json.return_value = {"home": {"livingroom": {"temp": 71}}}
        return resp

    mock_http = MagicMock()
    mock_http.__enter__.return_value = mock_http
    mock_http.get.side_effect = fake_get

    with patch("pipecatapp.mqtt_world_model_client.httpx.Client", return_value=mock_http):
        state = client_obj.get_state()
        summary = client_obj.get_context_summary()

    assert state["locations"][0]["occupants"][0]["name"] == "Betty"
    assert state["mqtt_telemetry"]["home"]["livingroom"]["temp"] == 71
    assert "Live MQTT Telemetry Topics: home" in summary


def test_world_model_tool_and_api_routes(tmp_path, monkeypatch):
    _reset_local_world_model()
    onto = tmp_path / "ontology.yaml"
    onto.write_text("locations:\n  - id: 'site'\n    name: 'Site Alpha'\n")
    monkeypatch.setenv("ONTOLOGY_PATH", str(onto))
    wm = LocalWorldModel()
    wm.mqtt_client = None
    app.state.world_model = wm

    tool = WorldModelTool(world_model=wm)
    assert "Site Alpha" in tool.get_summary(refresh=False)

    client = TestClient(app)
    r = client.get("/api/world-model/state?refresh=false")
    assert r.status_code == 200
    body = r.json()
    assert body["state"]["locations"][0]["name"] == "Site Alpha"
    assert "Site Alpha" in body["summary"]


def test_local_world_model_node_detail_and_client_stats(tmp_path, monkeypatch):
    _reset_local_world_model()
    onto = tmp_path / "ontology.yaml"
    onto.write_text("locations: []\n")
    monkeypatch.setenv("ONTOLOGY_PATH", str(onto))
    monkeypatch.setenv("NOMAD_ADDR", "http://127.0.0.1:4646")
    monkeypatch.setenv("CONSUL_HTTP_ADDR", "http://127.0.0.1:8500")
    monkeypatch.setenv("CONSUL_HTTP_TOKEN", "test-consul-token")

    wm = LocalWorldModel()
    wm.mqtt_client = None

    def fake_get(url, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()
        if url.endswith("/v1/nodes"):
            resp.json.return_value = [
                {"ID": "n1", "Name": "pipecat-18n693", "Status": "ready", "Address": "100.64.0.3"}
            ]
        elif url.endswith("/v1/node/n1"):
            resp.json.return_value = {
                "ID": "n1",
                "NodeResources": {
                    "Cpu": {"CpuShares": 54400},
                    "Memory": {"MemoryMB": 32028},
                    "Disk": {"DiskMB": 800000},
                },
            }
        elif url.endswith("/v1/client/stats"):
            resp.json.return_value = {
                "CPU": [{"Idle": 90.0}, {"Idle": 80.0}],
                "Memory": {"Total": 1000 * 1024 * 1024, "Used": 250 * 1024 * 1024},
                "DiskStats": [{"UsedPercent": 12.5}],
            }
        elif url.endswith("/v1/allocations"):
            resp.json.return_value = []
        elif url.endswith("/v1/health/state/any"):
            resp.json.return_value = []
        return resp

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.get.side_effect = fake_get

    with patch("pipecatapp.local_world_model.httpx.Client", return_value=mock_client):
        wm.refresh_state()

    nodes = wm.get_available_compute()
    assert len(nodes) == 1
    assert nodes[0].resources["cpu_mhz"] == 54400
    assert nodes[0].resources["memory_mb"] == 32028
    assert nodes[0].resources["cpu_percent"] == 15.0
    assert nodes[0].resources["memory_percent"] == 25.0
    assert nodes[0].resources["disk_used_percent"] == 12.5
    summary = wm.get_context_summary()
    assert "cpu_used=15.0%" in summary
    assert "mem_used=25.0%" in summary


def test_mqtt_world_model_client_sends_consul_token(tmp_path, monkeypatch):
    _reset_local_world_model()
    onto = tmp_path / "ontology.yaml"
    onto.write_text("locations: []\n")
    monkeypatch.setenv("ONTOLOGY_PATH", str(onto))
    monkeypatch.delenv("WORLD_MODEL_URL", raising=False)
    monkeypatch.setenv("CONSUL_HTTP_ADDR", "http://100.64.0.1:8500")
    monkeypatch.setenv("CONSUL_HTTP_TOKEN", "secret-token")

    captured_headers = {}

    def fake_client_factory(**kwargs):
        captured_headers.update(kwargs.get("headers") or {})
        m = MagicMock()
        m.__enter__.return_value = m
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = [{"Service": {"Address": "100.64.0.1", "Port": 22667}}]
        m.get.return_value = resp
        return m

    wm = MQTTWorldModelClient()
    with patch("pipecatapp.mqtt_world_model_client.httpx.Client", side_effect=fake_client_factory):
        url = wm._resolve_url()

    assert url == "http://100.64.0.1:22667"
    assert captured_headers.get("X-Consul-Token") == "secret-token"
