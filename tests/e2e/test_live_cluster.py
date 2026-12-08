"""Live end-to-end verification tests for the distributed Pipecat/Nomad cluster.

Targets the live controller node (default: 192.168.1.216) and external Strix Halo
inference server (default: 192.168.1.214:8080). Skips cleanly when the target
controller is unreachable (e.g. in isolated CI sandboxes).
"""

import os
import pytest
import requests

CONTROLLER_IP = os.getenv("PIPECAT_CLUSTER_HOST", "192.168.1.216")
STRIX_HALO_URL = os.getenv("STRIX_HALO_URL", "http://192.168.1.214:8080")

PIPECAT_URL = f"http://{CONTROLLER_IP}:8007"
MOE_GATEWAY_URL = f"http://{CONTROLLER_IP}:8081"
LOCAL_LLAMA_URL = f"http://{CONTROLLER_IP}:8091"


def _is_reachable(url: str, timeout: float = 2.0) -> bool:
    try:
        resp = requests.get(url, timeout=timeout)
        return resp.status_code < 500
    except requests.RequestException:
        return False


pytestmark = pytest.mark.skipif(
    not _is_reachable(f"{PIPECAT_URL}/health"),
    reason=f"Live cluster controller {CONTROLLER_IP} is not reachable from this environment",
)


def test_pipecat_health_and_status():
    """Verify Pipecat app health and status endpoints are public and healthy."""
    health = requests.get(f"{PIPECAT_URL}/health", timeout=5)
    assert health.status_code == 200

    status = requests.get(f"{PIPECAT_URL}/api/status", timeout=5)
    assert status.status_code == 200
    data = status.json()
    assert "status" in data


def test_moe_gateway_dynamic_experts():
    """Verify moe-gateway is healthy and dynamically discovers local + external experts."""
    health = requests.get(f"{MOE_GATEWAY_URL}/health", timeout=5)
    assert health.status_code == 200

    experts_resp = requests.get(f"{MOE_GATEWAY_URL}/api/experts", timeout=5)
    assert experts_resp.status_code == 200
    experts = experts_resp.json()
    assert isinstance(experts, list)

    by_name = {e["name"]: e for e in experts if "name" in e}
    assert "llama-api-local" in by_name, f"Missing llama-api-local in {list(by_name)}"
    assert by_name["llama-api-local"].get("source") == "dynamic"
    assert "llama-api-external" in by_name, f"Missing llama-api-external in {list(by_name)}"
    assert by_name["llama-api-external"].get("source") == "dynamic"


def test_local_llama_server_completion():
    """Verify local llama-server on the controller answers a minimal completion."""
    health = requests.get(f"{LOCAL_LLAMA_URL}/health", timeout=5)
    assert health.status_code == 200

    payload = {
        "model": "LFM2.5-1.2B",
        "messages": [{"role": "user", "content": "Reply with only the word PONG."}],
        "max_tokens": 16,
        "temperature": 0.0,
    }
    resp = requests.post(f"{LOCAL_LLAMA_URL}/v1/chat/completions", json=payload, timeout=30)
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("choices")
    content = body["choices"][0]["message"]["content"].strip()
    assert len(content) > 0
    assert "internal error occurred" not in content.lower(), f"Workflow returned internal error: {content}"


def test_strix_halo_models_and_health():
    """Verify external Strix Halo llama-server is reachable and advertises models."""
    if not _is_reachable(f"{STRIX_HALO_URL}/health"):
        pytest.skip(f"Strix Halo at {STRIX_HALO_URL} not reachable from test runner")

    models_resp = requests.get(f"{STRIX_HALO_URL}/v1/models", timeout=5)
    assert models_resp.status_code == 200
    models = models_resp.json().get("data", [])
    assert len(models) > 0


def test_moe_gateway_e2e_chat_completion():
    """Verify end-to-end chat completion routed through moe-gateway."""
    payload = {
        "messages": [{"role": "user", "content": "Reply with only the word PONG."}],
        "max_tokens": 64,
        "temperature": 0.0,
    }
    resp = requests.post(f"{MOE_GATEWAY_URL}/v1/chat/completions", json=payload, timeout=60)
    assert resp.status_code == 200, f"moe-gateway returned {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body.get("choices")
    content = body["choices"][0]["message"]["content"].strip()
    assert len(content) > 0
    assert "internal error occurred" not in content.lower(), f"Workflow returned internal error: {content}"
    assert "error interacting with" not in content.lower(), f"Workflow returned LLM error: {content}"
    assert "pong" in content.lower(), f"Expected PONG in response, got: {content}"
