import threading
import json
import logging
import os
import ssl
import httpx
import yaml
import re
from typing import Dict, Any, List, Optional
try:
    from pipecatapp.ontology import WorldOntology, Device, Agent, Node, Cluster
except ImportError:
    try:
        from pipecatapp.ontology import WorldOntology, Device, Agent, Node, Cluster
    except ImportError:
        import sys
        import os
        current_dir = os.path.dirname(os.path.abspath(__file__))
        parent_dir = os.path.dirname(current_dir)
        if parent_dir not in sys.path:
            sys.path.insert(0, parent_dir)
        from pipecatapp.ontology import WorldOntology, Device, Agent, Node, Cluster

try:
    import paho.mqtt.client as mqtt
except ImportError:
    mqtt = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

class LocalWorldModel:
    """
    A singleton class representing the local world model state.
    It provides methods to get the state and dispatch jobs, matching
    the API of the MQTT-based world model service.
    When WORLD_MODEL_MODE is local, this class is used to store state
    in-memory and optionally fire-and-forget MQTT updates to keep
    external observers (like Home Assistant) in sync.
    """
    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super(LocalWorldModel, cls).__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self):
        if self._initialized:
            return

        self.ontology = WorldOntology()
        self.state_lock = threading.Lock()

        self.load_static_definitions()

        tls_dir = os.getenv("NOMAD_TLS_DIR", "/etc/nomad.d/tls")
        ca_cert = os.getenv("MQTT_CA_CERT") or os.path.join(tls_dir, "ca.pem")
        client_cert = os.getenv("MQTT_CLIENT_CERT") or (
            os.path.join(tls_dir, "mqtt_client.cert.pem")
            if os.path.isfile(os.path.join(tls_dir, "mqtt_client.cert.pem"))
            else os.path.join(tls_dir, "cli.cert.pem")
        )
        client_key = os.getenv("MQTT_CLIENT_KEY") or (
            os.path.join(tls_dir, "mqtt_client.key.pem")
            if os.path.isfile(os.path.join(tls_dir, "mqtt_client.key.pem"))
            else os.path.join(tls_dir, "cli.key.pem")
        )
        has_tls = all(os.path.isfile(p) for p in (ca_cert, client_cert, client_key))

        self.mqtt_host = os.getenv("MQTT_HOST", os.getenv("CLUSTER_IP", "localhost"))
        default_mqtt_port = "8883" if has_tls else "1883"
        self.mqtt_port = int(os.getenv("MQTT_PORT", default_mqtt_port))

        self.mqtt_client = None
        if mqtt is not None:
            try:
                self.mqtt_client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
            except AttributeError:
                self.mqtt_client = mqtt.Client()

            try:
                if has_tls and self.mqtt_port == 8883:
                    self.mqtt_client.tls_set(ca_certs=ca_cert, certfile=client_cert, keyfile=client_key)
                # We connect but do not loop_forever or subscribe
                # This is just for fire-and-forget publishing.
                self.mqtt_client.connect(self.mqtt_host, self.mqtt_port, 60)
                self.mqtt_client.loop_start()
            except Exception as e:
                logger.warning(f"LocalWorldModel could not connect to MQTT broker at {self.mqtt_host}:{self.mqtt_port} for publishing: {e}")
                self.mqtt_client = None

        self._initialized = True

    def load_static_definitions(self):
        """Loads static definitions from ontology.yaml if it exists."""
        candidates = []
        env_path = os.getenv("ONTOLOGY_PATH")
        if env_path:
            candidates.append(env_path)
        base_dir = os.path.dirname(os.path.abspath(__file__))
        candidates.extend([
            "ontology.yaml",
            os.path.join(base_dir, "ontology.yaml"),
            os.path.join(os.path.dirname(base_dir), "ontology.yaml"),
        ])
        ontology_path = next((p for p in candidates if p and os.path.isfile(p)), None)
        if ontology_path:
            try:
                with open(ontology_path, 'r') as f:
                    data = yaml.safe_load(f)
                    if data:
                        self.ontology = WorldOntology.model_validate(data)
                        logger.info(f"Loaded ontology from {ontology_path}")

                        # Populate global devices list from locations if not already present
                        for loc in self.ontology.locations:
                            for device in loc.infrastructure:
                                if not any(d.id == device.id for d in self.ontology.devices):
                                    self.ontology.devices.append(device)
            except Exception as e:
                logger.error(f"Failed to load ontology from {ontology_path}: {e}")
        else:
            logger.info("No static ontology definitions found.")

    def _build_nomad_httpx_kwargs(self, nomad_addr: str) -> Dict[str, Any]:
        """Builds httpx.Client kwargs for Nomad mTLS when HTTPS is used."""
        kwargs: Dict[str, Any] = {"timeout": 5.0}
        if nomad_addr.startswith("https://"):
            tls_dir = os.getenv("NOMAD_TLS_DIR", "/etc/nomad.d/tls")
            cacert = os.getenv("NOMAD_CACERT", os.path.join(tls_dir, "ca.pem"))
            cert = os.getenv("NOMAD_CLIENT_CERT", os.path.join(tls_dir, "cli.cert.pem"))
            key = os.getenv("NOMAD_CLIENT_KEY", os.path.join(tls_dir, "cli.key.pem"))
            ctx = ssl.create_default_context(cafile=cacert) if os.path.isfile(cacert) else ssl.create_default_context()
            if os.path.isfile(cert) and os.path.isfile(key):
                ctx.load_cert_chain(certfile=cert, keyfile=key)
            kwargs["verify"] = ctx
        return kwargs

    def refresh_state(self):
        """Pulls live state from Nomad (nodes, resources, stats, allocations) and Consul (services, health)."""
        cluster_ip = os.getenv("CLUSTER_IP", "127.0.0.1")
        default_nomad = f"https://{cluster_ip}:4646" if os.path.isfile("/etc/nomad.d/tls/cli.cert.pem") else f"http://{cluster_ip}:4646"
        nomad_addr = os.getenv("NOMAD_ADDR", default_nomad).rstrip("/")
        consul_addr = (
            os.getenv("CONSUL_ADDR")
            or os.getenv("CONSUL_HTTP_ADDR")
            or f"http://{os.getenv('CONSUL_HOST', cluster_ip)}:{os.getenv('CONSUL_PORT', '8500')}"
        ).rstrip("/")

        node_snapshots: List[Dict[str, Any]] = []
        try:
            # Refresh Nodes & Allocations from Nomad (with mTLS if configured)
            nomad_kwargs = self._build_nomad_httpx_kwargs(nomad_addr)
            nomad_scheme = "https" if nomad_addr.startswith("https://") else "http"
            with httpx.Client(**nomad_kwargs) as nomad_client:
                try:
                    nodes_resp = nomad_client.get(f"{nomad_addr}/v1/nodes")
                    nodes_resp.raise_for_status()
                    nomad_nodes = nodes_resp.json()

                    allocs_by_node: Dict[str, Dict[str, int]] = {}
                    try:
                        allocs_resp = nomad_client.get(f"{nomad_addr}/v1/allocations")
                        allocs_resp.raise_for_status()
                        for alloc in allocs_resp.json():
                            if alloc.get("DesiredStatus") != "run":
                                continue
                            nid = alloc.get("NodeID")
                            if not nid:
                                continue
                            counts = allocs_by_node.setdefault(nid, {"running": 0, "pending": 0, "failed": 0})
                            st = alloc.get("ClientStatus", "")
                            if st in counts:
                                counts[st] += 1
                    except Exception as e:
                        logger.debug(f"Could not fetch Nomad allocations: {e}")

                    enriched_nodes: List[Dict[str, Any]] = []
                    for n_data in nomad_nodes:
                        node_id = n_data.get("ID")
                        node_name = n_data.get("Name")
                        status = n_data.get("Status")
                        address = n_data.get("Address")
                        res_raw = n_data.get("NodeResources") or n_data.get("Resources") or {}
                        if not res_raw and node_id:
                            try:
                                detail_resp = nomad_client.get(f"{nomad_addr}/v1/node/{node_id}")
                                if detail_resp.status_code == 200:
                                    detail = detail_resp.json()
                                    res_raw = detail.get("NodeResources") or detail.get("Resources") or {}
                            except Exception as e:
                                logger.debug(f"Could not fetch Nomad node detail for {node_id}: {e}")

                        cpu_mhz = (res_raw.get("Cpu") or {}).get("CpuShares") or res_raw.get("CPU")
                        mem_mb = (res_raw.get("Memory") or {}).get("MemoryMB") or res_raw.get("MemoryMB")
                        disk_mb = (res_raw.get("Disk") or {}).get("DiskMB")

                        live_stats: Dict[str, Any] = {}
                        if status == "ready" and address:
                            try:
                                stats_resp = nomad_client.get(f"{nomad_scheme}://{address}:4646/v1/client/stats", timeout=1.5)
                                if stats_resp.status_code == 200:
                                    st_json = stats_resp.json()
                                    cpu_ticks = [c.get("Idle") for c in st_json.get("CPU", []) if isinstance(c, dict) and c.get("Idle") is not None]
                                    if cpu_ticks:
                                        avg_idle = sum(cpu_ticks) / len(cpu_ticks)
                                        live_stats["cpu_percent"] = round(max(0.0, 100.0 - avg_idle), 1)
                                    mem_info = st_json.get("Memory") or {}
                                    if mem_info.get("Total") and mem_info.get("Used") is not None:
                                        live_stats["memory_used_mb"] = int(mem_info["Used"] / (1024 * 1024))
                                        live_stats["memory_percent"] = round((mem_info["Used"] / mem_info["Total"]) * 100.0, 1)
                                    disks = st_json.get("DiskStats") or []
                                    if disks and isinstance(disks[0], dict) and disks[0].get("UsedPercent") is not None:
                                        live_stats["disk_used_percent"] = round(float(disks[0]["UsedPercent"]), 1)
                            except Exception as e:
                                logger.debug(f"Could not fetch Nomad client stats from {address}: {e}")

                        node_resources: Dict[str, Any] = {
                            "cpu_mhz": cpu_mhz,
                            "memory_mb": mem_mb,
                            "disk_mb": disk_mb,
                            "allocations": allocs_by_node.get(node_id, {}),
                        }
                        if live_stats:
                            node_resources.update(live_stats)

                        enriched_nodes.append({
                            "id": node_id,
                            "name": node_name,
                            "status": status,
                            "address": address,
                            "resources": node_resources,
                        })
                        node_snapshots.append({
                            "name": node_name,
                            "status": status,
                            "address": address,
                            "resources": node_resources,
                        })

                    with self.state_lock:
                        if not self.ontology.cluster:
                            self.ontology.cluster = Cluster(id="local_cluster", name="Local Nomad Cluster")

                        for item in enriched_nodes:
                            existing_node = next((n for n in self.ontology.cluster.nodes if n.id == item["id"]), None)
                            if existing_node:
                                existing_node.name = item["name"] or existing_node.name
                                existing_node.status = item["status"]
                                existing_node.address = item["address"]
                                existing_node.resources = item["resources"]
                            else:
                                self.ontology.cluster.nodes.append(
                                    Node(
                                        id=item["id"],
                                        name=item["name"],
                                        status=item["status"],
                                        address=item["address"],
                                        resources=item["resources"],
                                    )
                                )
                except Exception as e:
                    logger.error(f"Error refreshing nodes from Nomad: {e}")

            # Refresh Services & Health from Consul (cluster-wide via /v1/health/state/any)
            consul_headers = {}
            consul_token = (os.getenv("CONSUL_HTTP_TOKEN") or os.getenv("CONSUL_TOKEN") or "").strip().strip('"').strip("'")
            if consul_token:
                consul_headers["X-Consul-Token"] = consul_token
            with httpx.Client(timeout=5.0, headers=consul_headers) as consul_client:
                try:
                    service_health: Dict[str, Dict[str, Any]] = {}
                    any_resp = consul_client.get(f"{consul_addr}/v1/health/state/any")
                    if any_resp.status_code == 200:
                        for chk in any_resp.json():
                            svc_id = chk.get("ServiceID") or chk.get("ServiceName")
                            svc_name = chk.get("ServiceName")
                            if not svc_name:
                                continue
                            entry = service_health.setdefault(svc_id, {"Service": svc_name, "healthy": True, "Node": chk.get("Node")})
                            if chk.get("Status") in ("critical", "warning"):
                                entry["healthy"] = False
                    else:
                        services_resp = consul_client.get(f"{consul_addr}/v1/agent/services")
                        services_resp.raise_for_status()
                        services = services_resp.json()

                        critical_services: set[str] = set()
                        try:
                            crit_resp = consul_client.get(f"{consul_addr}/v1/health/state/critical")
                            crit_resp.raise_for_status()
                            for chk in crit_resp.json():
                                svc_name = chk.get("ServiceName")
                                if svc_name:
                                    critical_services.add(svc_name)
                        except Exception:
                            pass

                        for s_id, s_data in services.items():
                            svc_name = s_data.get("Service", s_id)
                            enriched = dict(s_data)
                            enriched["healthy"] = svc_name not in critical_services
                            service_health[s_id] = enriched

                    with self.state_lock:
                        for s_id, enriched in service_health.items():
                            svc_name = enriched.get("Service", s_id)
                            existing_agent = next((a for a in self.ontology.agents if a.id == s_id), None)
                            if existing_agent:
                                existing_agent.state = enriched
                            else:
                                self.ontology.agents.append(Agent(id=s_id, name=svc_name, state=enriched))
                except Exception as e:
                    logger.error(f"Error refreshing services from Consul: {e}")

            # Fire-and-forget live telemetry publish to MQTT so world-model-service /state stays populated
            if self.mqtt_client and node_snapshots:
                try:
                    for snap in node_snapshots:
                        n_name = snap.get("name") or "unknown"
                        self.mqtt_client.publish(f"telemetry/nodes/{n_name}/stats", json.dumps(snap))
                    self.mqtt_client.publish(
                        "telemetry/cluster/summary",
                        json.dumps({"node_count": len(node_snapshots), "service_count": len(self.ontology.agents)}),
                    )
                except Exception as e:
                    logger.debug(f"Could not publish telemetry snapshot to MQTT: {e}")

        except Exception as e:
            logger.error(f"Error in refresh_state: {e}")

    def get_context_summary(self) -> str:
        """Returns a concise human- and LLM-readable summary of environment, occupants, compute, and services."""
        with self.state_lock:
            lines: List[str] = []
            if self.ontology.locations:
                lines.append("Environment & Occupants:")
                for loc in self.ontology.locations:
                    occ = ", ".join(f"{o.name} ({o.type})" for o in loc.occupants) or "none"
                    devs = ", ".join(
                        f"{d.id}[{d.type}]{'=' + json.dumps(d.state) if d.state else ''}"
                        for d in loc.infrastructure
                    ) or "none"
                    lines.append(f"- {loc.name} ({loc.id}): occupants=[{occ}]; infrastructure=[{devs}]")

            if self.ontology.cluster and self.ontology.cluster.nodes:
                lines.append("Cluster Compute & Resources:")
                for node in self.ontology.cluster.nodes:
                    res = node.resources or {}
                    allocs = res.get("allocations", {})
                    mem = res.get("memory_mb")
                    cpu = res.get("cpu_mhz")
                    res_str = f"cpu={cpu}MHz, mem={mem}MB" if (cpu or mem) else "resources=unknown"
                    live_parts = []
                    if res.get("cpu_percent") is not None:
                        live_parts.append(f"cpu_used={res['cpu_percent']}%")
                    if res.get("memory_percent") is not None:
                        live_parts.append(f"mem_used={res['memory_percent']}%")
                    if res.get("disk_used_percent") is not None:
                        live_parts.append(f"disk_used={res['disk_used_percent']}%")
                    live_str = (", " + ", ".join(live_parts)) if live_parts else ""
                    alloc_str = f"allocs={allocs}" if allocs else "allocs=0"
                    lines.append(f"- {node.name} ({node.address or 'n/a'}): status={node.status}, {res_str}{live_str}, {alloc_str}")

            if self.ontology.agents:
                total = len(self.ontology.agents)
                unhealthy = [a.name for a in self.ontology.agents if not (a.state or {}).get("healthy", True)]
                lines.append(f"Services: {total - len(unhealthy)}/{total} healthy" + (f" (degraded: {', '.join(sorted(set(unhealthy)))})" if unhealthy else ""))

            return "\n".join(lines) if lines else "World model is empty."

    def get_state(self) -> Dict[str, Any]:
        """Returns the current world state as a dictionary."""
        with self.state_lock:
            return self.ontology.model_dump()

    def get_device(self, device_id: str) -> Optional[Device]:
        """Retrieves a device from the ontology by ID."""
        with self.state_lock:
            for device in self.ontology.devices:
                if device.id == device_id:
                    return device
        return None

    def get_available_compute(self) -> List[Node]:
        """Returns a list of nodes that are ready."""
        with self.state_lock:
            if not self.ontology.cluster:
                return []
            return [node for node in self.ontology.cluster.nodes if node.status == "ready"]

    def get_contextual_relationships(self, device_id: str) -> Dict[str, Any]:
        """Returns contextual relationship data for a specific device."""
        with self.state_lock:
            device = next((d for d in self.ontology.devices if d.id == device_id), None)
            if not device:
                return {"error": "Device not found"}

            location = None
            if device.location_id:
                location = next((l for l in self.ontology.locations if l.id == device.location_id), None)

            available_compute = [node.model_dump() for node in self.ontology.cluster.nodes if node.status == "ready"] if self.ontology.cluster else []

            return {
                "device": device.model_dump(),
                "location": location.model_dump() if location else None,
                "available_compute": available_compute
            }

    def update_state(self, topic: str, payload: Any):
        """
        Updates the local state via topic routing and fires an MQTT message.
        Supports:
        - telemetry/<device_id>/<subtopic>
        - telemetry/federated/<machine_id>/<subtopic> (auto-discovers federated companions)
        - zigbee2mqtt/<friendly_name> (auto-discovers Zigbee sensors/devices)
        - homeassistant/<domain>/<entity>/state (auto-discovers Home Assistant entities)
        """
        with self.state_lock:
            fed_match = re.match(r"^telemetry/federated/([^/]+)/(.*)$", topic)
            z2m_match = re.match(r"^zigbee2mqtt/([^/]+)$", topic)
            ha_match = re.match(r"^homeassistant/([^/]+)/([^/]+)/state$", topic)
            match = re.match(r"^telemetry/([^/]+)/(.*)$", topic)

            if fed_match:
                machine_id = fed_match.group(1)
                subtopic = fed_match.group(2)
                dev_id = f"federated_{machine_id}"
                device = next((d for d in self.ontology.devices if d.id == dev_id), None)
                if not device:
                    device = Device(id=dev_id, type="federated_machine", state={})
                    self.ontology.devices.append(device)
                keys = subtopic.split("/")
                cur = device.state
                for k in keys[:-1]:
                    cur = cur.setdefault(k, {})
                cur[keys[-1]] = payload
            elif z2m_match and z2m_match.group(1) != "bridge":
                friendly_name = z2m_match.group(1)
                device = next((d for d in self.ontology.devices if d.id == friendly_name), None)
                if not device:
                    device = Device(id=friendly_name, type="zigbee_sensor", state={})
                    self.ontology.devices.append(device)
                if isinstance(payload, dict):
                    device.state.update(payload)
                else:
                    device.state["value"] = payload
            elif ha_match:
                domain, entity = ha_match.group(1), ha_match.group(2)
                dev_id = f"ha_{domain}_{entity}"
                device = next((d for d in self.ontology.devices if d.id == dev_id), None)
                if not device:
                    device = Device(id=dev_id, type=f"ha_{domain}", state={})
                    self.ontology.devices.append(device)
                device.state["state"] = payload
            elif match:
                device_id = match.group(1)
                subtopic = match.group(2)

                device = next((d for d in self.ontology.devices if d.id == device_id), None)

                if device:
                    keys = subtopic.split('/')
                    current_level = device.state
                    for key in keys[:-1]:
                        current_level = current_level.setdefault(key, {})
                    current_level[keys[-1]] = payload
                else:
                    logger.debug(f"Received telemetry for unknown device {device_id} on topic {topic}. Ignoring.")
            else:
                logger.debug(f"Unmatched MQTT topic {topic}. Ignoring.")

        if self.mqtt_client:
            try:
                payload_str = json.dumps(payload) if not isinstance(payload, str) else payload
                self.mqtt_client.publish(topic, payload_str)
            except Exception as e:
                logger.error(f"Failed to publish MQTT message on topic {topic}: {e}")

    async def dispatch_job(self, model_name: str, prompt: str, cpu: int = 1000, memory: int = 4096, gpu_count: int = 1, context: str = "") -> Any:
        """
        Dispatches a Nomad batch job directly.
        """
        nomad_addr = os.getenv("NOMAD_ADDR", "http://localhost:4646")
        job_id = "llamacpp-batch"
        url = f"{nomad_addr}/v1/job/{job_id}/dispatch"

        payload = {
            "Meta": {
                "model_name": model_name,
                "prompt": prompt,
                "cpu": str(cpu),
                "memory": str(memory),
                "gpu_count": str(gpu_count),
                "context": context,
            }
        }

        async with httpx.AsyncClient() as client:
            response = await client.post(url, json=payload)
            response.raise_for_status()
            return response.json()
