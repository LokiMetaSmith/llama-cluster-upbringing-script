import httpx
import os
import logging
from typing import Dict, Any, Optional

from pipecatapp.local_world_model import LocalWorldModel

logger = logging.getLogger(__name__)


class MQTTWorldModelClient:
    """
    Client for interacting with the distributed MQTT-based World Model Service,
    with Consul service discovery and LocalWorldModel enrichment/fallback.
    """
    def __init__(self):
        self._explicit_url = os.getenv("WORLD_MODEL_URL", "").strip()
        self.world_model_url = self._explicit_url or f"http://{os.getenv('CLUSTER_IP', '127.0.0.1')}:8000"
        self._local_fallback = LocalWorldModel()

    def _resolve_url(self) -> str:
        if self._explicit_url:
            return self._explicit_url
        consul_addr = (
            os.getenv("CONSUL_ADDR")
            or os.getenv("CONSUL_HTTP_ADDR")
            or f"http://{os.getenv('CONSUL_HOST', os.getenv('CLUSTER_IP', '127.0.0.1'))}:{os.getenv('CONSUL_PORT', '8500')}"
        ).rstrip("/")
        headers = {}
        consul_token = (os.getenv("CONSUL_HTTP_TOKEN") or os.getenv("CONSUL_TOKEN") or "").strip().strip('"').strip("'")
        if consul_token:
            headers["X-Consul-Token"] = consul_token
        try:
            with httpx.Client(timeout=2.0, headers=headers) as client:
                resp = client.get(f"{consul_addr}/v1/health/service/world-model-api?passing")
                if resp.status_code == 200:
                    entries = resp.json()
                    if isinstance(entries, list) and entries:
                        svc = entries[0].get("Service", {})
                        addr = svc.get("Address") or "127.0.0.1"
                        port = svc.get("Port")
                        if port:
                            self.world_model_url = f"http://{addr}:{port}"
                            return self.world_model_url
        except Exception as e:
            logger.debug(f"Consul lookup for world-model-api failed: {e}")
        return self.world_model_url

    def refresh_state(self):
        """Refreshes the local ontology/cluster view and merges external MQTT state if available."""
        self._local_fallback.refresh_state()

    def get_state(self) -> Dict[str, Any]:
        """Fetches the combined world state (local ontology/cluster + external MQTT telemetry)."""
        state = self._local_fallback.get_state()
        url = self._resolve_url()
        try:
            with httpx.Client(timeout=3.0) as client:
                response = client.get(f"{url}/state")
                response.raise_for_status()
                mqtt_state = response.json()
                if isinstance(mqtt_state, dict) and mqtt_state:
                    state["mqtt_telemetry"] = mqtt_state
        except Exception as e:
            logger.debug(f"External world model at {url} unavailable ({e}); using local world model state.")
        return state

    def get_context_summary(self) -> str:
        """Returns a concise summary of environment, occupants, compute, and services."""
        summary = self._local_fallback.get_context_summary()
        url = self._resolve_url()
        try:
            with httpx.Client(timeout=2.0) as client:
                response = client.get(f"{url}/state")
                if response.status_code == 200:
                    mqtt_state = response.json()
                    if isinstance(mqtt_state, dict) and mqtt_state:
                        summary += f"\nLive MQTT Telemetry Topics: {', '.join(sorted(mqtt_state.keys())[:10])}"
        except Exception:
            pass
        return summary

    async def dispatch_job(self, model_name: str, prompt: str, cpu: int = 1000, memory: int = 4096, gpu_count: int = 1, context: str = "") -> Any:
        """Dispatches a Nomad batch job via the external service, falling back to LocalWorldModel."""
        url = f"{self._resolve_url()}/dispatch-job"
        payload = {
            "model_name": model_name,
            "prompt": prompt,
            "cpu": cpu,
            "memory": memory,
            "gpu_count": gpu_count,
            "context": context,
        }

        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                response = await client.post(url, json=payload)
                response.raise_for_status()
                return response.json()
            except Exception as e:
                logger.warning(f"External dispatch-job at {url} failed ({e}); falling back to LocalWorldModel.")
                return await self._local_fallback.dispatch_job(model_name, prompt, cpu, memory, gpu_count, context)
