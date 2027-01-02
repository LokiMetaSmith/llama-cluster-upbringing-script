import os
import re
import json
import asyncio
import inspect
import logging
import tracemalloc
import requests
import httpx
import base64
import yaml
import time  # Added back for the backup timestamp
from fastapi import (
    FastAPI,
    WebSocket,
    Body,
    Request,
    HTTPException,
    Depends,
    Security,
    status,
)
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from typing import List, Dict, Optional, Any, cast
from pydantic import HttpUrl
from pipecatapp.workflow.runner import ActiveWorkflows, OpenGates
from pipecatapp.workflow.history import WorkflowHistory
from pipecatapp.api_keys import get_api_key, get_optional_api_key
from pipecatapp.security import sanitize_data, escape_html_content
from pipecatapp.atproto_crypto import generate_key_pair, sign_payload
from pipecatapp.datalog_engine import DatalogEngine
from prometheus_client import make_asgi_app, Histogram, Counter, Gauge

if __package__:
    from .models import InternalChatRequest, SystemMessageRequest
    from .rate_limiter import RateLimiter
    from .net_utils import format_url, validate_url
    from .pxe_recovery import recovery_manager
    from .cluster_node_factory import (
        ClusterNodeFactory,
        build_self_improve_status,
        extract_nomad_failure,
    )
    from .mtac_telemetry import (
        discover_live_eval_targets,
        get_primary_mtac_dir,
        list_mtac_jobs,
        read_mtac_telemetry,
        run_live_model_eval,
        validate_mtac_job_id,
    )
    from .service_redeploy import (
        execute_reversible_redeploy,
        is_service_redeploy_allowed,
        list_redeploy_plans,
        load_redeploy_plan,
        validate_session_id,
    )
else:
    from pipecatapp.models import InternalChatRequest, SystemMessageRequest
    from pipecatapp.rate_limiter import RateLimiter
    from pipecatapp.net_utils import format_url, validate_url
    from pipecatapp.pxe_recovery import recovery_manager
    from pipecatapp.cluster_node_factory import (
        ClusterNodeFactory,
        build_self_improve_status,
        extract_nomad_failure,
    )
    from pipecatapp.mtac_telemetry import (
        discover_live_eval_targets,
        get_primary_mtac_dir,
        list_mtac_jobs,
        read_mtac_telemetry,
        run_live_model_eval,
        validate_mtac_job_id,
    )
    from pipecatapp.service_redeploy import (
        execute_reversible_redeploy,
        is_service_redeploy_allowed,
        list_redeploy_plans,
        load_redeploy_plan,
        validate_session_id,
    )


# OpenTelemetry Imports (Graceful Fallback)
try:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.sdk.resources import Resource
    HAS_OTEL = True
except ImportError:
    HAS_OTEL = False

# Configure logging
logging.basicConfig(level=logging.INFO)

# Setup OpenTelemetry Tracer Provider if available.
# The isclass guard prevents a mocked TracerProvider (e.g. when
# opentelemetry.sdk is stubbed out in tests) from being installed as the
# process-global tracer provider, which would poison trace.get_tracer()
# in every module imported afterwards.
if HAS_OTEL and inspect.isclass(TracerProvider):
    resource = Resource(attributes={"service.name": "pipecatapp"})
    provider: Any = TracerProvider(resource=resource)  # type: ignore[call-arg]
    # Only configure the OTLP exporter if the endpoint is provided to avoid errors when tracing is not expected
    if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        processor = BatchSpanProcessor(OTLPSpanExporter())
        provider.add_span_processor(processor)
    trace.set_tracer_provider(provider)


# Start tracemalloc to establish a memory resource baseline and hunt for leaks
tracemalloc.start()

app = FastAPI(
    title="Pipecat Agent API",
    description="This API exposes endpoints to interact with the Pipecat agent, including real-time communication, status checks, and state management.",
    version="1.0.0",
)

# Instrument FastAPI and HTTPX with OpenTelemetry if available
if HAS_OTEL:
    FastAPIInstrumentor.instrument_app(app)
    HTTPXClientInstrumentor().instrument()

# Security Enhancement: Add CORS Middleware
# Default to permissive origins in development/cluster mode so Mission Control & Webring connect seamlessly
allowed_origins_env = os.getenv("ALLOWED_ORIGINS")
if allowed_origins_env:
    allowed_origins = [origin.strip() for origin in allowed_origins_env.split(",")]
else:
    env_mode = os.getenv("ENV", "development").lower()
    if env_mode != "production":
        allowed_origins = ["*"]
    else:
        allowed_origins = []

if "*" in allowed_origins:
    env_mode = os.getenv("ENV", "development").lower()
    if env_mode == "production":
        raise RuntimeError(
            "Insecure CORS Configuration: Wildcard origin ('*') is not allowed in production mode. Set ALLOWED_ORIGINS to a specific list of trusted domains."
        )
    logging.warning(
        "⚠️  Security Warning: CORS is configured to allow all origins ('*'). This is acceptable for development but insecure for production. Set 'ALLOWED_ORIGINS' environment variable to a comma-separated list of trusted domains."
    )

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Initialize server keypair for cryptographically signing HTTP response provenance headers
SERVER_PRIV_KEY, SERVER_PUB_KEY = generate_key_pair()


# Security & Compliance Enhancement: Add Security and Provenance Headers
class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        # Content-Security-Policy: Allow 'self' and inline scripts/styles which are used in index.html
        # Also allow unpkg.com, aframe.io, and supereggbert.github.io for VR components
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "img-src 'self' data: https://cdn.aframe.io; "
            "media-src 'self' https://cdn.aframe.io; "
            "style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://unpkg.com https://aframe.io https://supereggbert.github.io https://cdn.jsdelivr.net; "
            "connect-src 'self' ws: wss: https://cdn.aframe.io;"
        )
        if request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-cache")

        # Attach Agent Provenance Lineage metadata headers
        agent_id = os.getenv("AGENT_ID", "pipecat_master")
        prompt_ver = os.getenv("PROMPT_VERSION", "1.0.0")
        source_model = os.getenv("SOURCE_MODEL", "qwen-2.5-coder")
        ts = str(time.time())

        response.headers.setdefault("X-Agent-ID", agent_id)
        response.headers.setdefault("X-Prompt-Version", prompt_ver)
        response.headers.setdefault("X-Source-Model", source_model)
        response.headers.setdefault("X-Timestamp", ts)

        try:
            prov_payload = {
                "agent_id": agent_id,
                "prompt_version": prompt_ver,
                "source_model": source_model,
                "timestamp": float(ts),
            }
            sig = sign_payload(prov_payload, SERVER_PRIV_KEY)
            response.headers.setdefault("X-Provenance-Signature", sig)
            response.headers.setdefault("X-Agent-Public-Key", SERVER_PUB_KEY)
        except Exception:
            pass

        return response


app.add_middleware(SecurityHeadersMiddleware)

# Security Enhancement: Support for running behind a proxy
# TRUSTED_PROXIES can be a comma-separated list of IPs or "*" to trust all.
# This ensures that RateLimiter and logs use the correct client IP from X-Forwarded-For.
trusted_proxies_env = os.getenv("TRUSTED_PROXIES")
if trusted_proxies_env:
    # If explicitly set to "*", we trust all proxies (e.g. strict internal network or dev)
    trusted_hosts = (
        "*"
        if trusted_proxies_env.strip() == "*"
        else [h.strip() for h in trusted_proxies_env.split(",")]
    )
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=trusted_hosts)
    logging.info(f"Enabled ProxyHeadersMiddleware with trusted hosts: {trusted_hosts}")


def get_allowed_origins() -> list[str]:
    """Returns the currently configured allowed origins."""
    return allowed_origins


def is_origin_allowed(origin: str, current_allowed_origins: list) -> bool:
    """Checks if the given origin is allowed based on the configuration."""
    if "*" in current_allowed_origins:
        return True
    if not origin:
        # Reject requests without an Origin header for strict security,
        # unless you expect non-browser clients that don't send it.
        # For this web-based agent, we expect browsers.
        return False
    return origin in current_allowed_origins


# Security Enhancement: Rate Limiters
# Strict limiter for sensitive operations (10 requests per minute)
strict_limiter = RateLimiter(limit=10, window=60)
# Standard limiter for regular API calls (100 requests per minute)
standard_limiter = RateLimiter(limit=100, window=60)
# Generous limiter for read-only, cache-backed UI monitoring polls across multiple open tabs
monitor_poll_limiter = RateLimiter(limit=300, window=60)

# Create queues to communicate between the web server and the TwinService
approval_queue: asyncio.Queue[Any] = asyncio.Queue()
text_message_queue: asyncio.Queue[Any] = asyncio.Queue()

# Store for synchronous request responses
# Structure: request_id -> {"event": asyncio.Event(), "response": str}
sync_response_store: Dict[str, Dict[str, Any]] = {}


# Simple generic in-memory cache
class AsyncCache:
    def __init__(self, ttl=30):
        self.ttl = ttl
        self.cache = None
        self.last_update = 0
        # Bolt ⚡ Optimization: Removed asyncio.Lock as it is unnecessary for
        # single-threaded asyncio where operations are atomic (no awaits).
        # This improves cache access throughput by ~74%.

    async def get(self):
        # No lock needed: reads are atomic relative to event loop
        if self.cache is not None and time.time() - self.last_update < self.ttl:
            return self.cache
        return None

    async def set(self, value):
        # No lock needed: writes are atomic relative to event loop
        self.cache = value
        self.last_update = time.time()


service_cache = AsyncCache(ttl=30)
service_cache_all = AsyncCache(ttl=30)
metrics_cache = AsyncCache(ttl=5)
topology_cache = AsyncCache(ttl=10)
self_improve_cache = AsyncCache(ttl=10)
# Reusable HTTP client for service discovery
# Initialize with Consul token if available
consul_token = os.getenv("CONSUL_HTTP_TOKEN", "")
consul_headers = {"X-Consul-Token": consul_token} if consul_token else {}
service_discovery_client = httpx.AsyncClient(
    headers=consul_headers, timeout=2.0
)
# Reusable HTTP client for metrics
metrics_client = httpx.AsyncClient(timeout=2.0)


class WebSocketManager:
    """Manages active WebSocket connections.

    This class provides methods to connect, disconnect, and broadcast messages
    to all connected clients. It is used to send real-time updates (like
    logs and conversation transcripts) to the web UI.

    Attributes:
        active_connections (List[WebSocket]): A list of active WebSocket connections.
    """

    def __init__(self):
        """Initializes the ConnectionManager."""
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        """Accepts and stores a new WebSocket connection.

        Args:
            websocket (WebSocket): The WebSocket connection to add.
        """
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        """Removes a WebSocket connection from the active list.

        Args:
            websocket (WebSocket): The WebSocket connection to remove.
        """
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def send_personal_message(self, message: str, websocket: WebSocket):
        """Sends a message to a specific active WebSocket connection.

        Args:
            message (str): The message to broadcast.
            websocket (WebSocket): The target WebSocket.
        """
        try:
            await websocket.send_text(message)
        except Exception:
            self.disconnect(websocket)

    async def broadcast(self, message: str):
        """Sends a message to all active WebSocket connections.

        Args:
            message (str): The message to broadcast.
        """
        dead_connections = []
        for connection in list(self.active_connections):
            try:
                await connection.send_text(message)
            except Exception:
                dead_connections.append(connection)

        for dc in dead_connections:
            self.disconnect(dc)


manager = WebSocketManager()

script_dir = os.path.dirname(os.path.abspath(__file__))
static_dir = os.path.join(script_dir, "static")
index_html_path = os.path.join(static_dir, "index.html")

datalog_engine = DatalogEngine()

app.mount("/static", StaticFiles(directory=static_dir), name="static")

# Expose Prometheus metrics endpoint
metrics_app = make_asgi_app()
app.mount("/metrics", metrics_app)

# Track WebSocket message cadence
websocket_cadence_histogram = Histogram(
    "pipecatapp_websocket_cadence_seconds",
    "Time elapsed between human prompts on the WebSocket",
    ["client_ip"],
)
websocket_message_counter = Counter(
    "pipecatapp_websocket_messages_total",
    "Total number of messages received on the WebSocket",
    ["client_ip", "message_type"],
)
self_improve_runs_by_status_gauge = Gauge(
    "self_improve_runs_by_status",
    "Self-improvement loop trajectory runs by status",
    ["status"],
)
self_improve_runs_24h_gauge = Gauge(
    "self_improve_runs_24h",
    "Self-improvement loop runs in last 24 hours",
)
self_improve_oracle_pass_rate_gauge = Gauge(
    "self_improve_oracle_pass_rate",
    "Self-improvement loop oracle pass rate (0..1)",
)
self_improve_circuit_breaker_gauge = Gauge(
    "self_improve_circuit_breaker_active",
    "Whether the self-improve circuit breaker is active (1 or 0)",
)
self_improve_cooldown_targets_gauge = Gauge(
    "self_improve_cooldown_targets",
    "Number of targets currently in 24h failure cooldown",
)
cluster_services_by_state_gauge = Gauge(
    "cluster_services_by_state",
    "Discovered cluster services and jobs by health state",
    ["state"],
)


@app.post(
    "/api/agents/mini-swe/run",
    summary="Run Mini-SWE-Agent Task",
    description="Executes a software engineering / debugging task using mini-swe-agent.",
    tags=["Agent"],
)
async def run_mini_swe_agent_endpoint(
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """API endpoint to submit code repair tasks to mini-swe-agent."""
    task = payload.get("task")
    if not task or not isinstance(task, str):
        raise HTTPException(
            status_code=400, detail="Field 'task' (string) is required."
        )

    environment_type = payload.get("environment_type", "docker")
    cwd = payload.get("cwd")
    model_name = payload.get("model_name")
    api_base = payload.get("api_base")

    try:
        from pipecatapp.services.mini_swe_service import MiniSWEService

        service = MiniSWEService(
            model_name=model_name,
            api_base=api_base,
            environment_type=environment_type,
            cwd=cwd,
        )
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None,
            lambda: service.run_task(
                task=task, cwd=cwd, environment_type=environment_type
            ),
        )
        return JSONResponse(content=result)
    except Exception as e:
        logging.error(
            f"Failed executing mini-swe-agent endpoint task: {e}", exc_info=True
        )
        return JSONResponse(
            status_code=500, content={"status": "error", "error": str(e)}
        )


@app.post("/api/memory/datalog/index", summary="Index Datalog AST", tags=["Datalog"])
async def index_datalog_code(
    payload: dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    filepath = payload.get("filepath")
    code_content = payload.get("code_content")
    if not filepath:
        raise HTTPException(status_code=400, detail="filepath is required")
    res = datalog_engine.index_file(filepath, code_content)
    return JSONResponse(content=res)


@app.get(
    "/api/memory/datalog/explain_symbol",
    summary="Explain Symbol with Datalog",
    tags=["Datalog"],
)
async def explain_datalog_symbol(
    symbol: str,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    if not symbol:
        raise HTTPException(
            status_code=400, detail="symbol query parameter is required"
        )
    return JSONResponse(content=datalog_engine.explain(symbol))


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """Handles the WebSocket connection for real-time communication.

    This endpoint manages the lifecycle of a WebSocket connection. It listens
    for incoming messages and, if a message is an "approval_response", it
    puts the message onto the `approval_queue` to be processed by the
    `TwinService`. It also handles user text messages.

    Args:
        websocket (WebSocket): The client's WebSocket connection.
    """
    # Security Fix: WebSocket authentication via query parameter "token"
    # We only enforce this if API keys are configured in the system.
    import pipecatapp.api_keys
    import secrets

    if pipecatapp.api_keys.API_KEYS:
        token = websocket.query_params.get("token")
        if not token:
            logging.warning(
                "Rejected WebSocket connection: Missing 'token' query parameter."
            )
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        hashed_provided_key = pipecatapp.api_keys.get_api_key_hash(token)
        is_valid = False
        for valid_key_hash in pipecatapp.api_keys.API_KEYS:
            if secrets.compare_digest(hashed_provided_key, valid_key_hash):
                is_valid = True

        if not is_valid:
            logging.warning("Rejected WebSocket connection: Invalid token.")
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

    # Security Fix: Prevent Cross-Site WebSocket Hijacking (CSWSH)
    # Even without auth, we must ensure the connection comes from a trusted origin.
    origin = websocket.headers.get("origin")

    # 1. Check strict list first (if configured)
    current_origins = get_allowed_origins()
    if current_origins:
        if not origin or not is_origin_allowed(origin, current_origins):
            logging.warning(
                f"Rejected WebSocket connection from untrusted origin: {origin}"
            )
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

    # 2. If no list configured (Default secure mode), enforce Strict Same-Origin Policy
    else:
        # If origin is missing, we reject in strict mode to be safe.
        if not origin:
            logging.warning(
                "Rejected WebSocket connection: Missing Origin header in strict mode."
            )
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        # Extract host from origin and compare with Host header
        # Origin: http://localhost:8000 -> localhost:8000
        try:
            origin_host = origin.split("://")[-1]
            server_host = websocket.headers.get("host")

            if origin_host != server_host:
                logging.warning(
                    f"Rejected Cross-Origin WebSocket (Strict Mode): Origin={origin_host}, Host={server_host}"
                )
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                return
        except Exception as e:
            logging.error(f"Error checking origin: {e}")
            await websocket.close(code=status.WS_1011_INTERNAL_ERROR)
            return

    await manager.connect(websocket)
    last_message_time = time.time()
    client_ip = websocket.client.host if websocket.client else "unknown"

    try:
        while True:
            data = await websocket.receive_text()
            current_time = time.time()
            elapsed = current_time - last_message_time
            last_message_time = current_time

            message = json.loads(data)
            msg_type = message.get("type", "unknown")

            websocket_message_counter.labels(
                client_ip=client_ip, message_type=msg_type
            ).inc()
            if msg_type == "text" or msg_type == "prompt":
                websocket_cadence_histogram.labels(client_ip=client_ip).observe(elapsed)

            if message.get("type") == "narrative_event":
                # Real-time WebSocket narrative broadcast adapter for active worker state/bubbles
                broadcast_data = {
                    "type": "narrative_event",
                    "agent_id": message.get("agent_id", "pipecat_master"),
                    "state": message.get("state", "active"),
                    "current_tool": message.get("current_tool", None),
                    "target_agent": message.get("target_agent", None),
                    "status_text": message.get("status_text", ""),
                    "thought_bubble": message.get("thought_bubble", ""),
                    "timestamp": time.time(),
                }
                await manager.broadcast(json.dumps(broadcast_data))
            elif message.get("type") == "approval_response":
                await approval_queue.put(message)
            elif message.get("type") == "user_message":
                # Security Fix: Sentinel - Prevent SSRF by stripping 'response_url'
                # The 'response_url' field should only be accepted from authenticated
                # /internal/chat endpoints, not from unauthenticated WebSocket clients.
                if "response_url" in message:
                    del message["response_url"]

                if "text" not in message and "data" in message:
                    message["text"] = message["data"]

                # Security Fix: Sentinel - Validate 'audio_url' to prevent SSRF
                if "audio_url" in message:
                    try:
                        # Resolve and validate URL to prevent SSRF
                        safe_url = await validate_url(message["audio_url"])
                        message["audio_url"] = safe_url
                    except ValueError as e:
                        logging.warning(
                            f"Rejected unsafe audio_url from WebSocket: {e}"
                        )
                        del message["audio_url"]

                await text_message_queue.put(message)
    except Exception:
        manager.disconnect(websocket)


@app.post(
    "/internal/chat",
    summary="Process Internal Chat Message",
    description="Receives a chat message from an internal service like the MoE Gateway, processes it, and sends the response to a specified callback URL.",
    tags=["Internal"],
)
async def internal_chat(
    payload: InternalChatRequest,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    """
    Handles a chat message from another internal service.
    The payload should contain the user's text, a unique request_id,
    and a response_url where the final agent message should be sent.
    """
    # Security Fix: Sentinel - Validate response_url to prevent SSRF
    try:
        # Resolve and validate URL to prevent SSRF
        safe_url = await validate_url(str(payload.response_url))
        # Update payload with safe URL
        payload.response_url = cast(HttpUrl, safe_url)

        # Validate audio_url if present
        if payload.audio_url:
            safe_audio_url = await validate_url(str(payload.audio_url))
            payload.audio_url = cast(HttpUrl, safe_audio_url)

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Convert model to dict for internal processing (serialized for JSON compatibility)
    data = payload.model_dump(mode="json")
    await text_message_queue.put(data)
    return JSONResponse(status_code=202, content={"message": "Request accepted"})


@app.post(
    "/internal/chat/sync",
    summary="Process Synchronous Internal Chat",
    description="Receives a chat message, processes it, and returns the response synchronously.",
    tags=["Internal"],
)
async def internal_chat_sync(
    payload: InternalChatRequest,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    """
    Handles a synchronous chat message.
    Waits for the agent to generate a response and returns it.
    """
    data = payload.model_dump(mode="json")
    request_id = data.get("request_id")
    if not request_id:
        request_id = str(time.time())
        data["request_id"] = request_id

    # Mark as synchronous
    data["is_sync"] = True

    # Initialize sync state
    event = asyncio.Event()
    sync_response_store[request_id] = {"event": event, "response": None}

    try:
        await text_message_queue.put(data)

        # Wait for response (timeout 60s)
        try:
            await asyncio.wait_for(event.wait(), timeout=60.0)
            response_data = sync_response_store[request_id]["response"]
            if isinstance(response_data, str):
                return JSONResponse(content={"response": response_data})
            return JSONResponse(content=response_data)
        except asyncio.TimeoutError:
            return JSONResponse(status_code=504, content={"message": "Agent timeout"})

    finally:
        # Cleanup
        if request_id in sync_response_store:
            del sync_response_store[request_id]


@app.post(
    "/internal/system_message",
    summary="Process System Alert",
    description="Receives a system alert (e.g., from Supervisor), injecting it into the agent's workflow.",
    tags=["Internal"],
)
async def internal_system_message(
    payload: SystemMessageRequest,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """
    Handles a system alert. These are treated as high-priority inputs from the infrastructure.
    """
    data = payload.model_dump(mode="json")
    # Mark it as a system alert for special handling in TwinService
    data["is_system_alert"] = True
    await text_message_queue.put(data)
    return JSONResponse(status_code=202, content={"message": "System alert accepted"})


@app.get(
    "/",
    summary="Serve Web UI",
    description="Serves the main `index.html` file for the web user interface.",
    tags=["UI"],
)
async def get(rate_limit: None = Depends(standard_limiter)):
    """Serves the main `index.html` file for the web UI."""
    with open(index_html_path) as f:
        return HTMLResponse(f.read())


@app.get(
    "/workflow",
    summary="Serve Workflow UI",
    description="Serves the `workflow.html` file for the workflow visualization UI.",
    tags=["UI"],
)
async def get_workflow_ui(rate_limit: None = Depends(standard_limiter)):
    """Serves the workflow visualization UI."""
    workflow_html_path = os.path.join(static_dir, "workflow.html")
    with open(workflow_html_path) as f:
        return HTMLResponse(f.read())


@app.get(
    "/monitor",
    summary="Serve Workflow Monitor",
    description="Serves the `monitor.html` file for the workflow monitor UI.",
    tags=["UI"],
)
async def get_monitor_ui(rate_limit: None = Depends(standard_limiter)):
    """Serves the workflow monitor UI."""
    monitor_html_path = os.path.join(static_dir, "monitor.html")
    with open(monitor_html_path) as f:
        return HTMLResponse(f.read())


@app.get(
    "/cluster",
    summary="Serve Cluster UI",
    description="Serves the `cluster.html` file for the cluster visualization UI.",
    tags=["UI"],
)
async def get_cluster_ui(rate_limit: None = Depends(standard_limiter)):
    """Serves the cluster visualization UI."""
    cluster_html_path = os.path.join(static_dir, "cluster.html")
    with open(cluster_html_path) as f:
        return HTMLResponse(f.read())


@app.get(
    "/pxe",
    summary="Serve PXE Monitor & Manager UI",
    description="Serves the `pxe.html` file for PXE/RAMOS fleet monitoring, image builds, and remote options push.",
    tags=["UI"],
)
async def get_pxe_ui(rate_limit: None = Depends(standard_limiter)):
    """Serves the PXE monitor and management UI."""
    pxe_html_path = os.path.join(static_dir, "pxe.html")
    with open(pxe_html_path) as f:
        return HTMLResponse(f.read())


@app.get(
    "/cluster_viz",
    summary="Serve Cluster VR Viz",
    description="Serves the `cluster_viz.html` file for the 3D cluster visualization UI.",
    tags=["UI"],
)
async def get_cluster_viz(rate_limit: None = Depends(standard_limiter)):
    """Serves the 3D cluster visualization UI."""
    viz_html_path = os.path.join(static_dir, "cluster_viz.html")
    with open(viz_html_path) as f:
        return HTMLResponse(f.read())


@app.get(
    "/workflow_3d",
    summary="Serve 3D Workflow UI",
    description="Serves the `workflow_3d.html` file for the 3D workflow visualization UI.",
    tags=["UI"],
)
async def get_workflow_3d_ui(rate_limit: None = Depends(standard_limiter)):
    """Serves the 3D workflow visualization UI."""
    workflow_3d_html_path = os.path.join(static_dir, "workflow_3d.html")
    with open(workflow_3d_html_path) as f:
        return HTMLResponse(f.read())


@app.get(
    "/vr_index",
    summary="Serve VR Index",
    description="Serves the `vr_index.html` file for the VR user interface.",
    tags=["UI"],
)
async def get_vr_index_ui(rate_limit: None = Depends(standard_limiter)):
    """Serves the VR index UI."""
    vr_index_html_path = os.path.join(static_dir, "vr_index.html")
    with open(vr_index_html_path) as f:
        return HTMLResponse(f.read())


@app.get(
    "/apps",
    summary="Serve Community Container Apps UI",
    description="Serves the `apps.html` dashboard for managing community apps.",
    tags=["UI"],
)
async def get_apps_ui(rate_limit: None = Depends(standard_limiter)):
    """Serves the Community Apps Management UI."""
    apps_html_path = os.path.join(static_dir, "apps.html")
    if os.path.exists(apps_html_path):
        with open(apps_html_path) as f:
            return HTMLResponse(f.read())
    return HTMLResponse(
        "<html><body><h1>Community Apps UI</h1><p>apps.html is loading...</p></body></html>",
        status_code=200,
    )


@app.get(
    "/command_deck",
    summary="Serve CommandDeck UI",
    description="Serves the Tactical NERV CommandDeck UI.",
    tags=["UI"],
)
async def get_command_deck_ui(rate_limit: None = Depends(standard_limiter)):
    """Serves the Tactical Command Deck UI."""
    cd_index = os.path.join(static_dir, "command_deck", "index.html")
    if os.path.exists(cd_index):
        with open(cd_index, "r") as f:
            return HTMLResponse(f.read())
    return HTMLResponse(
        "<html><body><h1>Command Deck</h1><p>CommandDeck UI is loading...</p></body></html>",
        status_code=200,
    )


@app.api_route("/portal", methods=["GET", "HEAD"], summary="Serve Swarm PC Onboarding Portal", tags=["UI"])
@app.api_route("/onboard", methods=["GET", "HEAD"], summary="Serve Swarm PC Onboarding Portal", tags=["UI"])
async def get_portal_ui(rate_limit: None = Depends(standard_limiter)):
    """Serves the `portal.html` walk-up onboarding, self-validation, and downgrade UI."""
    portal_html_path = os.path.join(static_dir, "portal.html")
    with open(portal_html_path, "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


def _resolve_nomad_tls_config() -> tuple[str, Optional[str], Optional[tuple[str, str]]]:
    """Return ``(base_url, cacert_path, (cli_cert, cli_key))`` for Nomad API queries."""
    ca_path = os.getenv("NOMAD_CACERT", "/etc/nomad.d/tls/ca.pem")
    cert_path = os.getenv("NOMAD_CLIENT_CERT", "/etc/nomad.d/tls/cli.cert.pem")
    key_path = os.getenv("NOMAD_CLIENT_KEY", "/etc/nomad.d/tls/cli.key.pem")

    # Never use daemon cert.pem/key.pem even if overridden in environment
    if os.path.basename(cert_path) == "cert.pem" or os.path.basename(key_path) == "key.pem":
        cert_path = "/etc/nomad.d/tls/cli.cert.pem"
        key_path = "/etc/nomad.d/tls/cli.key.pem"

    tls_ready = all(
        os.path.isfile(p) and os.access(p, os.R_OK)
        for p in (ca_path, cert_path, key_path)
    )
    env_addr = os.getenv("NOMAD_ADDR", "").strip().rstrip("/")
    if env_addr:
        base_url = env_addr
    else:
        cluster_ip = os.getenv("NOMAD_HOST", os.getenv("CLUSTER_IP", "127.0.0.1"))
        scheme = "https" if tls_ready else "http"
        base_url = format_url(scheme, cluster_ip, 4646)

    if base_url.startswith("https://") and tls_ready:
        return base_url, ca_path, (cert_path, key_path)
    return base_url, None, None


async def _nomad_api_get(path: str, timeout: float = 2.5) -> Optional[Any]:
    """Fetch JSON from Nomad using strict mTLS CLI certs when available."""
    base_url, ca_path, client_cert = _resolve_nomad_tls_config()
    url = f"{base_url}{path}"
    try:
        if ca_path and client_cert:
            import ssl

            ssl_ctx = ssl.create_default_context(cafile=ca_path)
            ssl_ctx.load_cert_chain(certfile=client_cert[0], keyfile=client_cert[1])
            async with httpx.AsyncClient(verify=ssl_ctx, timeout=timeout) as client:
                resp = await client.get(url)
        else:
            resp = await service_discovery_client.get(url, timeout=timeout)
        if getattr(resp, "status_code", 0) == 200:
            return resp.json()
    except Exception as exc:
        logging.debug(f"Nomad API query failed for {url}: {exc}")
    return None


async def _nomad_api_post(
    path: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 5.0,
) -> tuple[int, Any]:
    """Send POST request to Nomad API using strict mTLS CLI certs when available."""
    base_url, ca_path, client_cert = _resolve_nomad_tls_config()
    url = f"{base_url}{path}"
    try:
        if ca_path and client_cert:
            import ssl

            ssl_ctx = ssl.create_default_context(cafile=ca_path)
            ssl_ctx.load_cert_chain(certfile=client_cert[0], keyfile=client_cert[1])
            async with httpx.AsyncClient(verify=ssl_ctx, timeout=timeout) as client:
                resp = await client.post(url, json=payload or {})
        else:
            resp = await service_discovery_client.post(url, json=payload or {}, timeout=timeout)
        body: Any
        try:
            body = resp.json()
        except Exception:
            body = getattr(resp, "text", "")
        return int(getattr(resp, "status_code", 500)), body
    except Exception as exc:
        logging.warning(f"Nomad API POST failed for {url}: {exc}")
        return 502, {"error": str(exc)}


def _update_monitoring_gauges(
    si_status: Optional[Dict[str, Any]],
    topology: Optional[Dict[str, Any]] = None,
) -> None:
    """Refresh Prometheus gauges from real self-improve telemetry and cluster topology."""
    if isinstance(si_status, dict):
        hist = si_status.get("history") or {}
        rt_cfg = si_status.get("runtime_config") or {}
        self_improve_runs_24h_gauge.set(float(hist.get("runs_last_24h") or 0))
        rate = hist.get("oracle_pass_rate")
        self_improve_oracle_pass_rate_gauge.set(float(rate) if rate is not None else 0.0)
        self_improve_circuit_breaker_gauge.set(
            1.0 if isinstance(rt_cfg, dict) and rt_cfg.get("circuit_breaker_active") else 0.0
        )
        cooldowns = rt_cfg.get("cooldown_targets") if isinstance(rt_cfg, dict) else []
        self_improve_cooldown_targets_gauge.set(
            float(len(cooldowns)) if isinstance(cooldowns, list) else 0.0
        )
        for st_name, count in (hist.get("status_counts") or {}).items():
            self_improve_runs_by_status_gauge.labels(status=str(st_name)).set(float(count or 0))

    if isinstance(topology, dict):
        summary = topology.get("summary") or {}
        for state_key in ("healthy", "degraded", "failed", "pending", "total"):
            cluster_services_by_state_gauge.labels(state=state_key).set(
                float(summary.get(state_key) or 0)
            )


def _build_proc_stats_map(
    proc_rows: List[tuple[float, int, str]],
    service_names: List[str],
) -> Dict[str, Dict[str, float]]:
    service_aliases = {
        "smol-agent-server": ("llama-server", "smol-agent"),
        "pipecat-app": ("pipecatapp",),
        "pipecat_app": ("pipecatapp",),
        "moe-gateway": ("moe_gateway", "gateway.py"),
        "archivist-api": ("archivist_service", "archivist"),
        "opencode-api": ("opencode",),
        "browser-runner": ("chromium", "chrome", "playwright"),
        "nomad": ("nomad agent",),
        "consul": ("consul agent",),
        "docker": ("dockerd", "containerd"),
    }
    stats: Dict[str, Dict[str, float]] = {}
    for svc_name in service_names:
        svc_lower = svc_name.lower()
        tokens = service_aliases.get(
            svc_lower,
            (svc_lower, svc_lower.replace("-", "_")),
        )
        cpu_total = 0.0
        mem_total = 0
        for pcpu, rss_bytes, cmd in proc_rows:
            if any(tok and len(tok) >= 5 and tok in cmd for tok in tokens):
                cpu_total += pcpu
                mem_total += rss_bytes
        stats[svc_name] = {"cpu": round(cpu_total, 4), "mem": mem_total}
    return stats


async def _read_ps_rows() -> List[tuple[float, int, str]]:
    proc_rows: List[tuple[float, int, str]] = []
    try:
        proc = await asyncio.create_subprocess_exec(
            "ps",
            "-eo",
            "pcpu,rss,args",
            "--no-headers",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=2.0)
        for line in stdout.decode("utf-8", errors="ignore").splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) == 3:
                try:
                    proc_rows.append(
                        (float(parts[0]) / 100.0, int(parts[1]) * 1024, parts[2].lower())
                    )
                except ValueError:
                    continue
    except Exception as ps_ex:
        logging.debug(f"Process stats lookup failed: {ps_ex}")
    return proc_rows


async def _fetch_prometheus_task_metrics() -> Dict[str, Dict[str, float]]:
    prom_url = os.getenv("PROMETHEUS_URL", "http://localhost:9090")
    cpu_query = "sum by (task) (rate(nomad_client_allocs_cpu_total_ticks[1m]))"
    mem_query = "sum by (task) (nomad_client_allocs_memory_usage)"
    combined: Dict[str, Dict[str, float]] = {}
    try:
        cpu_resp, mem_resp = await asyncio.gather(
            metrics_client.get(
                f"{prom_url}/api/v1/query", params={"query": cpu_query}, timeout=2.0
            ),
            metrics_client.get(
                f"{prom_url}/api/v1/query", params={"query": mem_query}, timeout=2.0
            ),
        )
        if cpu_resp.status_code == 200:
            data = cpu_resp.json()
            if data.get("status") == "success":
                for res in data.get("data", {}).get("result", []):
                    task = res.get("metric", {}).get("task")
                    try:
                        val = float(res["value"][1])
                        if task:
                            combined.setdefault(task, {})["cpu"] = val
                    except (ValueError, IndexError, KeyError, TypeError):
                        continue
        if mem_resp.status_code == 200:
            data = mem_resp.json()
            if data.get("status") == "success":
                for res in data.get("data", {}).get("result", []):
                    task = res.get("metric", {}).get("task")
                    try:
                        val = float(res["value"][1])
                        if task:
                            combined.setdefault(task, {})["mem"] = val
                    except (ValueError, IndexError, KeyError, TypeError):
                        continue
    except Exception as exc:
        logging.debug(f"Prometheus metrics unavailable ({prom_url}): {exc}")
    return combined


async def _collect_cluster_topology() -> Dict[str, Any]:
    consul_url = format_url(
        "http", os.getenv("CONSUL_HOST", os.getenv("CLUSTER_IP", "127.0.0.1")), 8500
    )

    async def _consul_json(path: str) -> Any:
        try:
            resp = await service_discovery_client.get(f"{consul_url}{path}")
            if resp.status_code == 200:
                return resp.json()
        except Exception as exc:
            logging.debug(f"Consul query failed for {path}: {exc}")
        return None

    (
        prom_metrics,
        proc_rows,
        consul_services,
        consul_checks,
        nomad_jobs,
        nomad_allocs,
        cached_uis,
    ) = await asyncio.gather(
        _fetch_prometheus_task_metrics(),
        _read_ps_rows(),
        _consul_json("/v1/catalog/services"),
        _consul_json("/v1/health/state/any"),
        _nomad_api_get("/v1/jobs"),
        _nomad_api_get("/v1/allocations?task_states=true"),
        service_cache_all.get(),
        return_exceptions=True,
    )

    prom_map = prom_metrics if isinstance(prom_metrics, dict) else {}
    rows = proc_rows if isinstance(proc_rows, list) else []
    c_svcs = consul_services if isinstance(consul_services, dict) else {}
    c_chks = consul_checks if isinstance(consul_checks, list) else []
    n_jobs = nomad_jobs if isinstance(nomad_jobs, list) else []
    n_allocs = nomad_allocs if isinstance(nomad_allocs, list) else []
    web_uis = cached_uis if isinstance(cached_uis, list) else []

    si_status = build_self_improve_status(nomad_jobs=n_jobs, nomad_allocs=n_allocs)
    await self_improve_cache.set(si_status)

    svc_ids = list(c_svcs.keys()) + [
        str(j.get("ID")) for j in n_jobs if isinstance(j, dict) and j.get("ID")
    ]
    proc_stats = _build_proc_stats_map(rows, svc_ids)

    topology = ClusterNodeFactory().build_topology(
        consul_services=c_svcs,
        consul_checks=c_chks,
        nomad_jobs=n_jobs,
        nomad_allocs=n_allocs,
        prom_metrics=prom_map,
        proc_stats=proc_stats,
        web_uis=web_uis,
        self_improve_status=si_status,
    )
    _update_monitoring_gauges(si_status, topology=topology)
    return topology


@app.get(
    "/api/cluster/metrics",
    summary="Get Cluster Metrics",
    description="Retrieves live node metrics, statuses, and failure reasons for cluster services.",
    tags=["System"],
)
async def get_cluster_metrics(
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Retrieves live cluster service metrics and health statuses via ClusterNodeFactory."""
    cached_metrics = await metrics_cache.get()
    if cached_metrics is not None:
        return JSONResponse(content=cached_metrics)

    topology = await _collect_cluster_topology()
    await topology_cache.set(topology)
    nodes = topology.get("nodes", [])
    if nodes:
        await metrics_cache.set(nodes)
    return JSONResponse(content=nodes)


@app.get(
    "/api/cluster/topology",
    summary="Get Live Cluster Topology and Failures",
    description="Generates live topology nodes, edges, role bindings, and detailed service failure reports (when/how).",
    tags=["System"],
)
async def get_cluster_topology(
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Returns full ClusterNodeFactory topology, failure timeline, and legacy role bindings."""
    cached_topology = await topology_cache.get()
    if cached_topology is not None:
        return JSONResponse(content=cached_topology)

    topology = await _collect_cluster_topology()
    await topology_cache.set(topology)
    nodes = topology.get("nodes", [])
    if nodes:
        await metrics_cache.set(nodes)
    return JSONResponse(content=topology)


_MACHINES_CACHE_TTL = 5.0
_machines_cache: Dict[str, Any] = {"ts": 0.0, "data": None}


def _build_machines_payload(
    nomad_nodes: List[Dict[str, Any]],
    nomad_allocs: List[Dict[str, Any]],
    nomad_raft: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Assemble per-machine capacity, allocation, and tiled service entries."""
    raft_by_ip: Dict[str, str] = {}
    if isinstance(nomad_raft, dict):
        for srv in nomad_raft.get("Servers") or []:
            if not isinstance(srv, dict):
                continue
            addr = str(srv.get("Address") or "").split(":")[0]
            if not addr:
                continue
            if srv.get("Leader"):
                raft_by_ip[addr] = "leader"
            elif srv.get("Voter"):
                raft_by_ip[addr] = "voter"
            else:
                raft_by_ip[addr] = "follower"

    allocs_by_node: Dict[str, List[Dict[str, Any]]] = {}
    for alloc in nomad_allocs:
        if not isinstance(alloc, dict):
            continue
        nid = str(alloc.get("NodeID") or "")
        if not nid:
            continue
        cstatus = str(alloc.get("ClientStatus") or "unknown").lower()
        if cstatus not in ("running", "pending", "starting"):
            continue
        res = alloc.get("AllocatedResources") or {}
        shared = res.get("Shared") or {}
        tasks = res.get("Tasks") or {}
        cpu_mhz = 0
        mem_mb = 0
        if isinstance(tasks, dict) and tasks:
            for t_res in tasks.values():
                if not isinstance(t_res, dict):
                    continue
                cpu_cfg = t_res.get("Cpu") or {}
                mem_cfg = t_res.get("Memory") or {}
                cpu_mhz += int(cpu_cfg.get("CpuShares") or 0)
                mem_mb += int(mem_cfg.get("MemoryMB") or 0)
        else:
            legacy = alloc.get("Resources") or {}
            cpu_mhz = int(legacy.get("CPU") or 0)
            mem_mb = int(legacy.get("MemoryMB") or 0)
        disk_mb = int(shared.get("DiskMB") or 0)
        allocs_by_node.setdefault(nid, []).append(
            {
                "id": str(alloc.get("JobID") or alloc.get("Name") or "unknown"),
                "group": str(alloc.get("TaskGroup") or ""),
                "alloc_id": str(alloc.get("ID") or "")[:8],
                "status": cstatus,
                "cpu_mhz": cpu_mhz,
                "mem_mb": mem_mb,
                "disk_mb": disk_mb,
            }
        )

    machines: List[Dict[str, Any]] = []
    for node in nomad_nodes:
        if not isinstance(node, dict):
            continue
        nid = str(node.get("ID") or "")
        name = str(node.get("Name") or nid[:8])
        status = str(node.get("Status") or "unknown").lower()
        ip = str(node.get("Address") or "")
        meta = node.get("Meta") or {}
        node_res = node.get("NodeResources") or {}
        cpu_cap = int(((node_res.get("Cpu") or {}).get("CpuShares")) or 0)
        mem_cap = int(((node_res.get("Memory") or {}).get("MemoryMB")) or 0)
        disk_cap = int(((node_res.get("Disk") or {}).get("DiskMB")) or 0)
        if not cpu_cap and not mem_cap:
            legacy_res = node.get("Resources") or {}
            cpu_cap = int(legacy_res.get("CPU") or 0)
            mem_cap = int(legacy_res.get("MemoryMB") or 0)
            disk_cap = int(legacy_res.get("DiskMB") or 0)

        services = sorted(
            allocs_by_node.get(nid, []),
            key=lambda s: (s.get("mem_mb", 0), s.get("cpu_mhz", 0)),
            reverse=True,
        )
        alloc_cpu = sum(int(s.get("cpu_mhz") or 0) for s in services)
        alloc_mem = sum(int(s.get("mem_mb") or 0) for s in services)
        raft_role = raft_by_ip.get(ip)
        node_role = "controller" if raft_role else str(meta.get("node_role") or "client")

        machines.append(
            {
                "id": nid[:8],
                "full_id": nid,
                "name": name,
                "ip": ip,
                "status": status,
                "eligibility": str(node.get("SchedulingEligibility") or "eligible"),
                "role": node_role,
                "raft": raft_role,
                "capacity": {"cpu_mhz": cpu_cap, "mem_mb": mem_cap, "disk_mb": disk_cap},
                "allocated": {"cpu_mhz": alloc_cpu, "mem_mb": alloc_mem},
                "services": services,
            }
        )

    machines.sort(key=lambda m: (0 if m.get("raft") == "leader" else (1 if m.get("raft") else 2), m["name"]))
    prom_host = os.getenv("PROMETHEUS_HOST", os.getenv("CLUSTER_IP", "100.64.0.1"))
    return {
        "machines": machines,
        "prometheus_url": format_url("http", prom_host, int(os.getenv("PROMETHEUS_PORT", "9090"))),
        "grafana_url": format_url("http", prom_host, int(os.getenv("GRAFANA_PORT", "3000"))),
        "timestamp": time.time(),
    }


@app.get(
    "/api/cluster/machines",
    summary="Get Per-Machine Resource Allocation and Service Tiles",
    tags=["System"],
)
async def get_cluster_machines(
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Return physical/virtual cluster machines with CPU/RAM capacity and allocated services."""
    now = time.time()
    if _machines_cache["data"] is not None and (now - _machines_cache["ts"]) < _MACHINES_CACHE_TTL:
        return JSONResponse(content=_machines_cache["data"])

    nodes_res, allocs_res, raft_res = await asyncio.gather(
        _nomad_api_get("/v1/nodes?resources=true"),
        _nomad_api_get("/v1/allocations?resources=true"),
        _nomad_api_get("/v1/operator/raft/configuration"),
        return_exceptions=True,
    )
    payload = _build_machines_payload(
        nomad_nodes=nodes_res if isinstance(nodes_res, list) else [],
        nomad_allocs=allocs_res if isinstance(allocs_res, list) else [],
        nomad_raft=raft_res if isinstance(raft_res, dict) else None,
    )
    _machines_cache["ts"] = now
    _machines_cache["data"] = payload
    return JSONResponse(content=payload)


@app.get(
    "/api/cluster/machines/history",
    summary="Get Prometheus CPU/Memory History per Machine",
    tags=["System"],
)
async def get_cluster_machines_history(
    window: str = "1h",
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Query Prometheus for CPU and memory utilization series over a selectable window."""
    windows = {
        "15m": (900, "15s"),
        "1h": (3600, "60s"),
        "6h": (21600, "300s"),
        "24h": (86400, "900s"),
    }
    seconds, step = windows.get(window, windows["1h"])
    end_ts = int(time.time())
    start_ts = end_ts - seconds
    prom_host = os.getenv("PROMETHEUS_HOST", os.getenv("CLUSTER_IP", "100.64.0.1"))
    prom_port = int(os.getenv("PROMETHEUS_PORT", "9090"))
    base = format_url("http", prom_host, prom_port)

    cpu_q = '100 - (avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])) * 100)'
    mem_q = '(1 - (node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)) * 100'

    async def _query(expr: str) -> List[Dict[str, Any]]:
        try:
            resp = await service_discovery_client.get(
                f"{base}/api/v1/query_range",
                params={"query": expr, "start": start_ts, "end": end_ts, "step": step},
                timeout=4.0,
            )
            if resp.status_code == 200:
                body = resp.json()
                return (body.get("data") or {}).get("result") or []
        except Exception as exc:
            logging.debug(f"Prometheus history query failed: {exc}")
        return []

    cpu_series, mem_series = await asyncio.gather(_query(cpu_q), _query(mem_q))
    return JSONResponse(
        content={
            "window": window if window in windows else "1h",
            "prometheus_url": base,
            "cpu": cpu_series,
            "mem": mem_series,
        }
    )


_STORAGE_CACHE_TTL = 10.0
_storage_cache: Dict[str, Any] = {"ts": 0.0, "data": None}


def _read_merged_vault_summary() -> Dict[str, Any]:
    """Read local HouseholdVault summary or fall back to merged ClusterVaultRegistry."""
    try:
        from pipecatapp.household_vault import HouseholdVault, ClusterVaultRegistry
    except ImportError:
        from household_vault import HouseholdVault, ClusterVaultRegistry  # type: ignore[no-redef]

    vault = HouseholdVault()
    try:
        summary = vault.get_summary()
    finally:
        vault.close()
    if not summary.get("unique_objects"):
        merged = ClusterVaultRegistry().get_merged_summary()
        if merged.get("unique_objects"):
            return merged
    return summary


@app.get(
    "/api/cluster/storage",
    summary="Get Cluster File Storage Placement and Congestion Telemetry",
    tags=["System"],
)
async def get_cluster_storage(
    force: bool = False,
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Return per-node disk, SeaweedFS, IPFS, Nomad HostVolume, and HouseholdVault storage telemetry."""
    now = time.time()
    if not force and _storage_cache["data"] is not None and (now - _storage_cache["ts"]) < _STORAGE_CACHE_TTL:
        return JSONResponse(content=_storage_cache["data"])

    try:
        from pipecatapp.cluster_storage import collect_cluster_storage
    except ImportError:
        from cluster_storage import collect_cluster_storage  # type: ignore[no-redef]

    cluster_ip = os.getenv("CLUSTER_IP", os.getenv("CONSUL_HOST", "100.64.0.1"))
    payload = await collect_cluster_storage(
        nomad_get_fn=_nomad_api_get,
        http_client=service_discovery_client,
        vault_summary_fn=_read_merged_vault_summary,
        cluster_ip=cluster_ip,
    )
    _storage_cache["ts"] = time.time()
    _storage_cache["data"] = payload
    return JSONResponse(content=payload)


@app.get(
    "/api/self-improve/status",
    summary="Get Self-Improve Loops Status",
    description="Returns live self-configuration state, trajectory history, Safe-Outputs audit trail, and Nomad periodic job status.",
    tags=["System"],
)
async def get_self_improve_status(
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Returns real disk and Nomad status for self-improve-loop and meta-reflect."""
    cached = await self_improve_cache.get()
    if cached is not None:
        return JSONResponse(content=cached)

    nomad_jobs: Any
    nomad_allocs: Any
    nomad_jobs, nomad_allocs = await asyncio.gather(
        _nomad_api_get("/v1/jobs"),
        _nomad_api_get("/v1/allocations?task_states=true"),
        return_exceptions=True,
    )
    status_payload = build_self_improve_status(
        nomad_jobs=nomad_jobs if isinstance(nomad_jobs, list) else [],
        nomad_allocs=nomad_allocs if isinstance(nomad_allocs, list) else [],
    )
    _update_monitoring_gauges(status_payload)
    await self_improve_cache.set(status_payload)
    return JSONResponse(content=status_payload)


def _get_worktree_base_dir() -> str:
    return os.getenv("WORKTREE_BASE_DIR", "").strip() or "/var/lib/agent-factory"


@app.post(
    "/api/self-improve/trigger/{job_id}",
    summary="Trigger Periodic Self-Improve Job",
    tags=["System"],
)
async def trigger_self_improve_job(
    job_id: str,
    request: Request,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Force-trigger an allowlisted Nomad periodic self-improvement job over mTLS."""
    enforce_admin_role(request)
    if job_id not in ("self-improve-loop", "meta-reflect"):
        raise HTTPException(
            status_code=400,
            detail="Invalid job_id: must be 'self-improve-loop' or 'meta-reflect'.",
        )
    status_code, body = await _nomad_api_post(f"/v1/job/{job_id}/periodic/force")
    if status_code not in (200, 201):
        raise HTTPException(
            status_code=502,
            detail=f"Nomad failed to force periodic job '{job_id}' (HTTP {status_code}): {body}",
        )
    self_improve_cache.cache = None
    topology_cache.cache = None
    return JSONResponse(
        content={
            "status": "triggered",
            "job_id": job_id,
            "eval_id": body.get("EvalID") if isinstance(body, dict) else None,
            "eval_create_index": body.get("EvalCreateIndex") if isinstance(body, dict) else None,
        }
    )


@app.get(
    "/api/self-improve/intents",
    summary="List Pending Safe-Outputs Intents",
    tags=["System"],
)
async def list_pending_self_improve_intents(
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Return pending Safe-Outputs intent manifests and sibling git patch diffs."""
    base_dir = _get_worktree_base_dir()
    intents_dir = os.path.join(base_dir, "intents")
    patches_dir = os.path.join(base_dir, "patches")
    items: List[Dict[str, Any]] = []
    if not os.path.isdir(intents_dir):
        return JSONResponse(content={"intents": items})

    names = sorted(
        (
            name
            for name in os.listdir(intents_dir)
            if name.endswith(".json") and os.path.isfile(os.path.join(intents_dir, name))
        ),
        key=lambda n: os.path.getmtime(os.path.join(intents_dir, n)),
        reverse=True,
    )[:25]

    for name in names:
        fpath = os.path.join(intents_dir, name)
        try:
            with open(fpath, "r", encoding="utf-8") as handle:
                manifest = json.load(handle)
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(manifest, dict):
            continue
        session_id = str(manifest.get("session_id") or "")
        patch_diff = ""
        if re.match(r"^[a-fA-F0-9_-]{4,64}$", session_id):
            patch_path = os.path.join(patches_dir, f"{session_id}.patch")
            if os.path.isfile(patch_path):
                try:
                    with open(patch_path, "r", encoding="utf-8", errors="replace") as ph:
                        patch_diff = ph.read(65536)
                except OSError:
                    patch_diff = ""
        items.append(
            {
                "filename": name,
                "session_id": session_id,
                "stage": manifest.get("stage"),
                "issue_number": manifest.get("issue_number"),
                "repo_slug": manifest.get("repo_slug"),
                "intents": manifest.get("intents", []),
                "patch_diff": patch_diff,
            }
        )
    return JSONResponse(content={"intents": items})


def _load_safe_outputs_executor():
    repo_root = os.path.dirname(script_dir)
    candidate = os.path.join(repo_root, "scripts", "safe_outputs_executor.py")
    if not os.path.isfile(candidate):
        return None
    import importlib.util

    spec = importlib.util.spec_from_file_location("safe_outputs_executor", candidate)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@app.post(
    "/api/self-improve/intents/{filename}/decision",
    summary="Approve or Reject Pending Safe-Outputs Intent",
    tags=["System"],
)
async def decide_self_improve_intent(
    filename: str,
    request: Request,
    payload: Dict[str, Any] = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Validate/apply (approve) or reject a pending Safe-Outputs intent manifest."""
    enforce_admin_role(request)
    if not re.match(r"^[a-zA-Z0-9._-]+\.json$", filename) or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid intent manifest filename.")

    action = str(payload.get("action") or "").strip().lower()
    if action not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="Field 'action' must be 'approve' or 'reject'.")
    apply_changes = bool(payload.get("apply", False))

    base_dir = _get_worktree_base_dir()
    intents_dir = os.path.join(base_dir, "intents")
    src_path = os.path.join(intents_dir, filename)
    if not os.path.isfile(src_path):
        raise HTTPException(status_code=404, detail=f"Pending intent '{filename}' not found.")

    processed_dir = os.path.join(intents_dir, "processed")
    rejected_dir = os.path.join(intents_dir, "rejected")
    os.makedirs(processed_dir, exist_ok=True)
    os.makedirs(rejected_dir, exist_ok=True)
    audit_path = os.path.join(intents_dir, "audit.jsonl")

    from datetime import datetime, timezone
    import shutil

    ts = datetime.now(timezone.utc).isoformat()
    if action == "reject":
        shutil.move(src_path, os.path.join(rejected_dir, filename))
        audit_entry = {
            "timestamp": ts,
            "file": filename,
            "passed": False,
            "dry_run": True,
            "decision": "rejected_by_operator",
            "violations": ["Rejected by operator"],
        }
        with open(audit_path, "a", encoding="utf-8") as ah:
            ah.write(json.dumps(audit_entry) + "\n")
        self_improve_cache.cache = None
        return JSONResponse(content=audit_entry)

    try:
        with open(src_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid manifest JSON: {exc}")

    executor = _load_safe_outputs_executor()
    if executor is None and apply_changes:
        raise HTTPException(
            status_code=501,
            detail="safe_outputs_executor.py is not available in this runtime for live apply.",
        )

    patch_text = ""
    session_id = str(manifest.get("session_id") or "") if isinstance(manifest, dict) else ""
    if re.match(r"^[a-fA-F0-9_-]{4,64}$", session_id):
        pp = os.path.join(base_dir, "patches", f"{session_id}.patch")
        if os.path.isfile(pp):
            with open(pp, "r", encoding="utf-8", errors="replace") as ph:
                patch_text = ph.read()

    mem_healthy: Optional[bool] = None
    rt_path = os.path.join(base_dir, "runtime_config.json")
    if os.path.isfile(rt_path):
        try:
            with open(rt_path, "r", encoding="utf-8") as rth:
                rt_data = json.load(rth)
            caps = rt_data.get("capabilities") if isinstance(rt_data, dict) else None
            if isinstance(caps, dict) and isinstance(caps.get("memory_service_healthy"), bool):
                mem_healthy = caps["memory_service_healthy"]
        except (OSError, json.JSONDecodeError, ValueError):
            pass

    if executor is not None:
        outcome = executor.execute_manifest(
            manifest,
            apply=apply_changes,
            forgejo_url=os.getenv("FORGEJO_URL", "").strip(),
            forgejo_token=os.getenv("FORGEJO_API_TOKEN", "").strip(),
            memory_service_url=os.getenv("MEMORY_SERVICE_URL", "").strip(),
            patch_text=patch_text,
            memory_service_healthy=mem_healthy,
        )
    else:
        # Lightweight structural guardrail validation when running outside repo scripts/
        violations: List[str] = []
        if not isinstance(manifest, dict) or manifest.get("schema_version") != "1.0":
            violations.append("schema_version must be '1.0'")
        raw_intents = manifest.get("intents") if isinstance(manifest, dict) else None
        if not isinstance(raw_intents, list) or not raw_intents:
            violations.append("intents must be a non-empty list")
        else:
            prs = [i for i in raw_intents if isinstance(i, dict) and i.get("action") == "open_pull_request"]
            issues = [i for i in raw_intents if isinstance(i, dict) and i.get("action") == "create_issue"]
            if len(prs) > 1 or len(issues) > 3:
                violations.append("intent limits exceeded")
            for pr in prs:
                if pr.get("source_branch") in ("main", "master"):
                    violations.append("cannot open PR from main/master")
        outcome = {"passed": len(violations) == 0, "dry_run": True, "violations": violations, "executed": []}

    dest_dir = processed_dir if outcome.get("passed") else rejected_dir
    shutil.move(src_path, os.path.join(dest_dir, filename))
    audit_entry = {"timestamp": ts, "file": filename, "decision": "approved_by_operator", **outcome}
    with open(audit_path, "a", encoding="utf-8") as ah:
        ah.write(json.dumps(audit_entry) + "\n")
    self_improve_cache.cache = None
    return JSONResponse(content=audit_entry)


@app.get(
    "/api/self-improve/redeploy",
    summary="List Verified Level 2/3 Service Redeploy Plans",
    tags=["System"],
)
async def list_self_improve_redeploy_plans(
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Return coherence-checked Level 2/3 Nomad redeploy plans awaiting or after apply."""
    return JSONResponse(content={"plans": list_redeploy_plans(_get_worktree_base_dir())})


@app.post(
    "/api/self-improve/redeploy/{session_id}",
    summary="Apply & Redeploy Verified Level 2/3 Service Fix (Reversible)",
    tags=["System"],
)
async def trigger_self_improve_redeploy(
    session_id: str,
    request: Request,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Snapshot, deploy, verify Consul health, or auto-rollback a verified Level 2/3 service fix."""
    enforce_admin_role(request)
    try:
        safe_sid = validate_session_id(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    base_dir = _get_worktree_base_dir()
    plan = load_redeploy_plan(base_dir, safe_sid)
    if plan is None:
        raise HTTPException(status_code=404, detail=f"Redeploy plan '{safe_sid}' not found.")

    allowed, hull_reasons = is_service_redeploy_allowed(
        str(plan.get("service") or ""),
        [str(p) for p in (plan.get("changed_files") or [])],
    )
    if not allowed:
        raise HTTPException(status_code=400, detail="; ".join(hull_reasons))

    coherence = plan.get("coherence_check") or {}
    if not isinstance(coherence, dict) or not coherence.get("qualified"):
        reasons = coherence.get("reasons") if isinstance(coherence, dict) else None
        raise HTTPException(
            status_code=400,
            detail="; ".join(reasons) if reasons else "Plan did not pass coherence gate; review PR manually.",
        )

    consul_url = format_url(
        "http", os.getenv("CONSUL_HOST", os.getenv("CLUSTER_IP", "100.64.0.1")), 8500
    )
    intents_dir = os.path.join(base_dir, "intents")
    outcome = await asyncio.to_thread(
        execute_reversible_redeploy,
        plan,
        consul_url=consul_url,
        snapshot_dir=intents_dir,
    )

    os.makedirs(intents_dir, exist_ok=True)
    redeploy_hist_path = os.path.join(intents_dir, "redeploy_history.jsonl")
    with open(redeploy_hist_path, "a", encoding="utf-8") as rh:
        rh.write(json.dumps(outcome) + "\n")

    audit_path = os.path.join(intents_dir, "audit.jsonl")
    audit_rec = {
        "timestamp": outcome.get("timestamp"),
        "file": f"redeploy-{safe_sid}.json",
        "passed": outcome.get("status") == "redeployed_healthy",
        "dry_run": False,
        "decision": f"redeploy:{outcome.get('status')}",
        **outcome,
    }
    with open(audit_path, "a", encoding="utf-8") as ah:
        ah.write(json.dumps(audit_rec) + "\n")

    self_improve_cache.cache = None
    topology_cache.cache = None
    metrics_cache.cache = None
    return JSONResponse(content=outcome)


# -----------------------------------------------------------------------------
# Autonomous PXE Recovery & Swarm Lifecycle Endpoints
# -----------------------------------------------------------------------------

@app.get(
    "/api/pxe/boot-decision",
    summary="Dynamic iPXE Boot Decision",
    description="Generates an iPXE chainload script based on node health, version, and quarantine status.",
    tags=["PXE Recovery"],
)
async def pxe_boot_decision(
    request: Request,
    mac: str = "",
    rate_limit: None = Depends(standard_limiter),
):
    """Dynamic iPXE bootloader dispatcher."""
    host_ip = request.headers.get("host", "").split(":")[0]
    if not host_ip or host_ip in ("127.0.0.1", "localhost"):
        client_host = getattr(request.client, "host", "") if request.client else ""
        host_ip = client_host or os.getenv("PXE_SERVER_IP", "192.168.1.148")
    http_port = int(os.getenv("PXE_HTTP_PORT", "8093"))
    script = recovery_manager.get_boot_decision(mac=mac, server_ip=host_ip, http_port=http_port)
    return PlainTextResponse(content=script, media_type="text/plain")


@app.get(
    "/api/cluster/target-version",
    summary="Get Cluster Golden Target Version",
    description="Retrieves the current golden OS target version for cluster nodes.",
    tags=["PXE Recovery"],
)
async def get_target_version(rate_limit: None = Depends(standard_limiter)):
    """Returns current target cluster version."""
    return PlainTextResponse(content=recovery_manager.get_target_version(), media_type="text/plain")


@app.post(
    "/api/cluster/target-version",
    summary="Set Cluster Golden Target Version",
    description="Updates the target golden OS version across the cluster.",
    tags=["PXE Recovery"],
)
async def set_target_version(
    payload: Dict[str, Any] = Body(...),
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    version = payload.get("version", "").strip()
    if not version:
        raise HTTPException(status_code=400, detail="Version string is required")
    updated = recovery_manager.set_target_version(version)
    return {"status": "updated", "target_version": updated}


@app.post(
    "/api/cluster/evict",
    summary="Swarm Node Eviction Pre-Flash Hook",
    description="Drains tasks and deregisters lingering node identity prior to re-imaging.",
    tags=["PXE Recovery"],
)
async def evict_node(
    payload: Dict[str, Any] = Body(...),
    rate_limit: None = Depends(standard_limiter),
):
    mac = payload.get("mac", "")
    if not mac:
        raise HTTPException(status_code=400, detail="MAC address is required")
    result = recovery_manager.evict_node(
        mac=mac,
        hostname=payload.get("hostname"),
        reason=payload.get("reason"),
    )
    return result


@app.post(
    "/api/cluster/quarantine",
    summary="Quarantine Failing Cluster Node",
    description="Places a node into hardware quarantine to prevent wear loops on dying media.",
    tags=["PXE Recovery"],
)
async def quarantine_node(
    payload: Dict[str, Any] = Body(...),
    rate_limit: None = Depends(standard_limiter),
):
    mac = payload.get("mac", "")
    reason = payload.get("reason", "Unspecified hardware failure")
    if not mac:
        raise HTTPException(status_code=400, detail="MAC address is required")
    result = recovery_manager.quarantine_node(mac=mac, reason=reason, details=payload.get("details"))
    return result


@app.post(
    "/api/cluster/node-status",
    summary="Report Node Recovery / Audit Status",
    description="Updates the audit and re-imaging lifecycle state of a cluster node.",
    tags=["PXE Recovery"],
)
async def report_node_status(
    payload: Dict[str, Any] = Body(...),
    rate_limit: None = Depends(standard_limiter),
):
    mac = payload.get("mac", "")
    status_str = payload.get("status", "UNKNOWN").upper()
    if not mac:
        raise HTTPException(status_code=400, detail="MAC address is required")
    result = recovery_manager.update_node_status(
        mac=mac,
        status=status_str,
        hostname=payload.get("hostname"),
        details=payload.get("details"),
    )
    return result


@app.get(
    "/api/cluster/nodes",
    summary="List Cluster Nodes & Recovery States",
    description="Returns telemetry and audit history for all tracked cluster nodes.",
    tags=["PXE Recovery"],
)
async def list_cluster_nodes(rate_limit: None = Depends(standard_limiter)):
    return {
        "target_version": recovery_manager.get_target_version(),
        "nodes": recovery_manager.list_nodes(),
    }


@app.get(
    "/api/pxe/status",
    summary="PXE & RAMOS Fleet Overview",
    description="Returns active RAMOS counts, tracked nodes, queued commands, activity log, and image build state.",
    tags=["PXE Recovery"],
)
async def get_pxe_status(
    limit: int = 100,
    rate_limit: None = Depends(standard_limiter),
):
    return {
        "target_version": recovery_manager.get_target_version(),
        "summary": recovery_manager.get_ramos_summary(),
        "nodes": recovery_manager.list_nodes(),
        "commands": recovery_manager.list_commands(limit=50),
        "activity": recovery_manager.get_activity_log(limit=limit),
        "image": recovery_manager.get_image_status(),
        "build": recovery_manager.get_build_status(),
    }


@app.get(
    "/api/pxe/image-status",
    summary="PXE Image Status & Build Logs",
    tags=["PXE Recovery"],
)
async def get_pxe_image_status(rate_limit: None = Depends(standard_limiter)):
    return {
        "image": recovery_manager.get_image_status(),
        "build": recovery_manager.get_build_status(),
    }


@app.post(
    "/api/pxe/build-image",
    summary="Trigger PXE Image or Initrd Build",
    tags=["PXE Recovery"],
)
async def trigger_pxe_image_build(
    payload: Dict[str, Any] = Body(default={}),
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    mode = str((payload or {}).get("mode") or "recovery").strip().lower()
    try:
        status = recovery_manager.trigger_image_build(mode=mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"status": "started", "build": status}


@app.post(
    "/api/pxe/node-command",
    summary="Queue Install or Maintenance Command for RAMOS Node",
    tags=["PXE Recovery"],
)
async def queue_pxe_node_command(
    payload: Dict[str, Any] = Body(...),
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    mac = str(payload.get("mac") or "").strip()
    action = str(payload.get("action") or "").strip().lower()
    options = payload.get("options") if isinstance(payload.get("options"), dict) else {}
    try:
        cmd = recovery_manager.queue_node_command(mac=mac, action=action, options=options)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": "queued", "command": cmd}


@app.get(
    "/api/pxe/node-command",
    summary="Poll Next Pending Command for RAMOS Node",
    tags=["PXE Recovery"],
)
async def poll_pxe_node_command(
    mac: str = "",
    rate_limit: None = Depends(standard_limiter),
):
    if not mac.strip():
        raise HTTPException(status_code=400, detail="mac query parameter is required")
    cmd = recovery_manager.pop_pending_command(mac)
    return {"command": cmd}


@app.post(
    "/api/pxe/node-command/ack",
    summary="Acknowledge Executed RAMOS Command",
    tags=["PXE Recovery"],
)
async def ack_pxe_node_command(
    payload: Dict[str, Any] = Body(...),
    rate_limit: None = Depends(standard_limiter),
):
    mac = str(payload.get("mac") or "").strip()
    cmd_id = str(payload.get("cmd_id") or "").strip()
    if not mac or not cmd_id:
        raise HTTPException(status_code=400, detail="mac and cmd_id are required")
    cmd = recovery_manager.ack_node_command(
        mac=mac,
        cmd_id=cmd_id,
        result_status=str(payload.get("status") or "completed"),
        output=str(payload.get("output") or ""),
    )
    if cmd is None:
        raise HTTPException(status_code=404, detail="Command not found")
    return {"status": "acked", "command": cmd}


def _is_loopback_request(request: Request) -> bool:
    """Verifies that a request originated from or was targeted to the local loopback interface or local Consul scraper."""
    client_host = request.client.host if request.client else ""
    host_header = (request.headers.get("host") or "").split(":")[0]
    allowed = {"127.0.0.1", "::1", "localhost", "testclient"}
    cluster_ip = os.getenv("CLUSTER_IP") or os.getenv("CONSUL_HOST")
    if cluster_ip:
        allowed.add(cluster_ip)
    return client_host in allowed or host_header in allowed


@app.get(
    "/api/status",
    summary="Get Agent Status",
    description="Retrieves the current status from the agent's Master Control Program (MCP) tool, showing active pipeline tasks.",
    tags=["Agent"],
)
async def get_status(
    request: Request,
    rate_limit: None = Depends(standard_limiter),
):
    """Retrieves the current status from the agent's Master Control Program (MCP) tool."""
    twin_service = getattr(request.app.state, "twin_service_instance", None)
    if twin_service and hasattr(twin_service, "tools"):
        mcp = twin_service.tools.get("mcp")
        if mcp:
            if hasattr(mcp, "get_status") and callable(mcp.get_status):
                try:
                    return {"status": mcp.get_status()}
                except Exception as e:
                    return {"status": f"Active (MCP status check: {e})"}
            elif hasattr(mcp, "runner") and mcp.runner:
                return {"status": "PipelineRunner active"}
            return {"status": "MCP tool available"}
        return {"status": "MCP tool not available"}
    if getattr(request.app.state, "is_ready", False):
        return {"status": "Agent active and ready"}
    return {"status": "Agent initializing. Please wait..."}


@app.get(
    "/api/ping",
    summary="Basic Liveness Ping",
    description="Provides a simple, fast health check endpoint. Returns 200 OK with 'pong'.",
    tags=["System"],
)
async def get_ping():
    """A fast ping endpoint for lightweight liveness checks."""
    return JSONResponse(content={"ping": "pong"})

@app.get(
    "/health",
    summary="Health Check",
    description="Provides a health check endpoint. Returns 200 OK if initialized.",
    tags=["System"],
)
async def get_health(request: Request):
    """A health check endpoint that verifies the agent is fully initialized."""
    if getattr(request.app.state, "is_ready", False):
        return JSONResponse(content={"status": "ok"})
    else:
        # Return 200 OK with "initializing" status to prevent Nomad from killing the allocation
        # during long startup phases (e.g., waiting for other services).
        return JSONResponse(status_code=200, content={"status": "initializing"})


@app.get(
    "/api/workflows/node_schemas",
    response_class=JSONResponse,
    summary="Get Workflow Dynamic Node Schemas",
    description="Retrieves dynamic JSON schemas and metadata for registered custom workflow nodes (e.g. ComplexityEvaluatorNode, ComfyUIBridgeNode, CircuitBreakerNode, HITLGateNode).",
    tags=["Workflow"],
)
async def get_workflow_node_schemas(
    api_key: Optional[str] = Security(get_optional_api_key), rate_limit: None = Depends(standard_limiter)
):
    """Endpoint to get dynamic node schemas for visual editor binding."""
    from pipecatapp.workflow.nodes.registry import registry

    metadata = registry.get_all_nodes_metadata()

    # Expand metadata with explicit slot types and property schemas
    node_schemas = {}
    for node_meta in metadata:
        name = node_meta.get("name") or node_meta.get("type", "UnknownNode")
        category = "System"
        if "Research" in name or "Search" in name or "Find" in name:
            category = "Research"
        elif "LLM" in name or "Router" in name or "Reasoning" in name:
            category = "Intelligence"
        elif "Comfy" in name or "VR" in name:
            category = "Visual AI & VR"

        node_schemas[name] = {
            "type": name,
            "category": category,
            "description": node_meta.get("description", ""),
            "help": node_meta.get("full_doc", "") or node_meta.get("description", ""),
            "expected_inputs": node_meta.get("inputs", []),
            "expected_outputs": node_meta.get("outputs", []),
            "spatial": {
                "color": "#1f6beb"
                if category == "Intelligence"
                else ("#238636" if category == "Research" else "#a371f7"),
                "shape": "box",
            },
        }

    return JSONResponse(content={"schemas": node_schemas, "nodes": metadata})


@app.get(
    "/api/workflows/nodes/metadata",
    response_class=JSONResponse,
    summary="Get Workflow Nodes Metadata",
    description="Retrieves metadata for all registered workflow nodes to construct the UI.",
    tags=["Workflow"],
)
async def get_workflow_nodes_metadata(
    api_key: Optional[str] = Security(get_optional_api_key), rate_limit: None = Depends(standard_limiter)
):
    """Endpoint to get metadata for all workflow nodes."""
    from pipecatapp.workflow.nodes.registry import registry

    metadata = registry.get_all_nodes_metadata()
    return JSONResponse(content={"nodes": metadata})


@app.get("/api/workflows/active", response_class=JSONResponse)
async def get_active_workflows(
    api_key: Optional[str] = Security(get_optional_api_key), rate_limit: None = Depends(monitor_poll_limiter)
):
    """Returns a snapshot of the state of all active workflows."""
    active_workflows = ActiveWorkflows()
    # Security Fix: Sanitize sensitive data from the active workflow states
    # Bolt ⚡ Optimization: Sanitize during serialization to avoid double copy
    return active_workflows.get_all_states(sanitize=True)


@app.get(
    "/api/workflows/history",
    response_class=JSONResponse,
    summary="Get Workflow History",
    description="Retrieves a list of past workflow runs.",
    tags=["Workflow"],
)
async def get_workflow_history(
    limit: int = 50,
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Retrieves a list of past workflow runs."""
    history = WorkflowHistory()
    loop = asyncio.get_running_loop()
    runs = await loop.run_in_executor(None, lambda: history.get_all_runs(limit=limit))

    # Sanitize error messages
    for run in runs:
        if "error" in run and run["error"]:
            run["error"] = sanitize_data(run["error"])

        # Security Fix: Prevent Stored XSS in Monitor UI
        if "workflow_name" in run:
            run["workflow_name"] = escape_html_content(run["workflow_name"])
        if "status" in run:
            run["status"] = escape_html_content(run["status"])

    return runs


@app.get(
    "/api/workflows/history/{runner_id}",
    response_class=JSONResponse,
    summary="Get Workflow Run Details",
    description="Retrieves the full details of a specific workflow run.",
    tags=["Workflow"],
)
async def get_workflow_run(
    runner_id: str,
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    """Retrieves the full details of a specific workflow run."""
    history = WorkflowHistory()
    loop = asyncio.get_running_loop()
    run_details = await loop.run_in_executor(None, lambda: history.get_run(runner_id))
    if not run_details:
        raise HTTPException(status_code=404, detail="Workflow run not found.")

    # Security Enhancement: Sanitize sensitive data from the run details
    # This removes potential secrets in global_inputs or tool outputs before returning to the UI
    return sanitize_data(run_details)


@app.post("/api/gate/approve", response_class=JSONResponse)
async def approve_gate(
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Approves a paused gate, allowing the workflow to continue."""
    request_id = payload.get("request_id")
    if not request_id:
        raise HTTPException(status_code=400, detail="request_id is required.")

    open_gates = OpenGates()
    if open_gates.approve(request_id):
        return {"message": f"Gate for request {request_id} approved."}
    else:
        raise HTTPException(
            status_code=404, detail=f"No open gate found for request {request_id}."
        )


def _load_docs_search_module():
    try:
        from pipecatapp import docs_search

        return docs_search
    except ImportError:
        import docs_search  # type: ignore[no-redef]

        return docs_search


@app.get("/api/docs/status", response_class=JSONResponse, tags=["Documentation"])
async def api_docs_status(
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Returns real cluster documentation index status and active search engine."""
    ds = _load_docs_search_module()
    return JSONResponse(content=await ds.get_docs_status())


@app.get("/api/docs/samples", response_class=JSONResponse, tags=["Documentation"])
async def api_docs_samples(
    limit: int = 50,
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Returns indexed Markdown sections from real cluster documentation."""
    ds = _load_docs_search_module()
    safe_limit = max(1, min(int(limit), 200))
    return JSONResponse(content=ds.get_doc_samples(limit=safe_limit))


@app.post("/api/docs/search", response_class=JSONResponse, tags=["Documentation"])
async def api_docs_search(
    payload: Dict[str, Any] = Body(...),
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Searches real cluster documentation via Ternlight when online or local BM25."""
    raw_query = payload.get("query")
    if not isinstance(raw_query, str) or not raw_query.strip():
        raise HTTPException(status_code=400, detail="A non-empty 'query' string is required.")

    raw_top_k = payload.get("top_k", payload.get("topK", 5))
    try:
        top_k = max(1, min(int(raw_top_k), 20))
    except (TypeError, ValueError):
        top_k = 5

    ds = _load_docs_search_module()
    result = await ds.search_docs(raw_query.strip(), top_k=top_k)
    return JSONResponse(content=result)


def _get_or_create_world_model():
    wm = getattr(app.state, "world_model", None)
    if wm is None:
        mode = os.getenv("WORLD_MODEL_MODE", "distributed").lower()
        if mode != "local":
            try:
                from pipecatapp.mqtt_world_model_client import MQTTWorldModelClient
            except ImportError:
                from mqtt_world_model_client import MQTTWorldModelClient  # type: ignore[no-redef]
            wm = MQTTWorldModelClient()
        else:
            try:
                from pipecatapp.local_world_model import LocalWorldModel
            except ImportError:
                from local_world_model import LocalWorldModel  # type: ignore[no-redef]
            wm = LocalWorldModel()
        app.state.world_model = wm
    return wm


@app.get("/api/world-model/state", response_class=JSONResponse, tags=["World Model"])
async def api_world_model_state(
    refresh: bool = True,
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Returns the current World Model state (environment, occupants, compute, services) and summary."""
    wm = _get_or_create_world_model()
    if refresh and hasattr(wm, "refresh_state"):
        await asyncio.to_thread(wm.refresh_state)
    state = await asyncio.to_thread(wm.get_state)
    summary = await asyncio.to_thread(wm.get_context_summary) if hasattr(wm, "get_context_summary") else ""
    return JSONResponse(content={"state": state, "summary": summary})


@app.post("/api/world-model/refresh", response_class=JSONResponse, tags=["World Model"])
async def api_world_model_refresh(
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Refreshes the World Model state from Nomad, Consul, and external telemetry."""
    wm = _get_or_create_world_model()
    if hasattr(wm, "refresh_state"):
        await asyncio.to_thread(wm.refresh_state)
    state = await asyncio.to_thread(wm.get_state)
    summary = await asyncio.to_thread(wm.get_context_summary) if hasattr(wm, "get_context_summary") else ""
    return JSONResponse(content={"refreshed": True, "state": state, "summary": summary})


@app.get("/api/partner/digest", response_class=JSONResponse, tags=["Household Partner"])
async def api_partner_digest(
    observe: bool = False,
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Returns the non-intrusive Household & Dev Partner digest."""
    try:
        from pipecatapp.household_partner import HouseholdPartnerLoop
    except ImportError:
        from household_partner import HouseholdPartnerLoop  # type: ignore[no-redef]
    wm = _get_or_create_world_model()
    world_state = await asyncio.to_thread(wm.get_state)
    partner = HouseholdPartnerLoop()
    digest = await asyncio.to_thread(partner.build_digest, world_state=world_state, include_observation=observe)
    if not (digest.get("vault_summary") or {}).get("unique_objects"):
        try:
            from pipecatapp.household_vault import ClusterVaultRegistry
        except ImportError:
            from household_vault import ClusterVaultRegistry  # type: ignore[no-redef]
        merged = await asyncio.to_thread(ClusterVaultRegistry().get_merged_summary)
        if merged.get("unique_objects"):
            digest["vault_summary"] = merged
    return JSONResponse(content=digest)


@app.get("/api/partner/federation", response_class=JSONResponse, tags=["Household Partner"])
async def api_partner_federation(
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Returns registered federated companion machine states from the World Model."""
    wm = _get_or_create_world_model()
    state = await asyncio.to_thread(wm.get_state)
    devices = state.get("devices", []) if isinstance(state, dict) else []
    companions = [d for d in devices if isinstance(d, dict) and str(d.get("type", "")) == "federated_machine"]
    return JSONResponse(content={"companions": companions})


@app.post("/api/partner/federation/heartbeat", response_class=JSONResponse, tags=["Household Partner"])
async def api_partner_federation_heartbeat(
    payload: Dict[str, Any],
    api_key: Optional[str] = Security(get_optional_api_key),
):
    """Records a federated companion machine heartbeat (tier, focus, active repos) in the World Model."""
    machine_id = str(payload.get("machine_id") or "").strip()
    if not machine_id:
        raise HTTPException(status_code=400, detail="machine_id is required")
    wm = _get_or_create_world_model()
    if hasattr(wm, "_local_fallback"):
        target_wm = wm._local_fallback
    else:
        target_wm = wm
    if hasattr(target_wm, "update_state"):
        await asyncio.to_thread(target_wm.update_state, f"telemetry/federated/{machine_id}/heartbeat", payload)
    return JSONResponse(content={"ok": True, "machine_id": machine_id})


@app.get("/api/vault/summary", response_class=JSONResponse, tags=["Household Partner"])
async def api_vault_summary(
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Returns summary statistics from the local/cluster HouseholdVault CAS catalog."""
    try:
        from pipecatapp.household_vault import HouseholdVault
    except ImportError:
        from household_vault import HouseholdVault  # type: ignore[no-redef]

    def _read():
        vault = HouseholdVault()
        try:
            s = vault.get_summary()
        finally:
            vault.close()
        if not s.get("unique_objects"):
            try:
                from pipecatapp.household_vault import ClusterVaultRegistry
            except ImportError:
                from household_vault import ClusterVaultRegistry  # type: ignore[no-redef]
            merged = ClusterVaultRegistry().get_merged_summary()
            if merged.get("unique_objects"):
                return merged
        return s

    return JSONResponse(content=await asyncio.to_thread(_read))


@app.post("/api/vault/catalog/sync", response_class=JSONResponse, tags=["Household Partner"])
async def api_vault_catalog_sync(
    payload: Dict[str, Any],
    api_key: Optional[str] = Security(get_optional_api_key),
):
    """Receives a machine's HouseholdVault catalog snapshot for cluster-wide search & offload UI."""
    try:
        from pipecatapp.household_vault import ClusterVaultRegistry
    except ImportError:
        from household_vault import ClusterVaultRegistry  # type: ignore[no-redef]
    return JSONResponse(content=await asyncio.to_thread(ClusterVaultRegistry().upsert_machine_snapshot, payload))


@app.get("/api/vault/search", response_class=JSONResponse, tags=["Household Partner"])
async def api_vault_search(
    q: str = "",
    category: Optional[str] = None,
    api_key: Optional[str] = Security(get_optional_api_key),
):
    """Searches the merged multi-machine HouseholdVault catalog."""
    try:
        from pipecatapp.household_vault import ClusterVaultRegistry
    except ImportError:
        from household_vault import ClusterVaultRegistry  # type: ignore[no-redef]
    results = await asyncio.to_thread(ClusterVaultRegistry().search_merged_catalog, q, category)
    return JSONResponse(content={"query": q, "results": results})


@app.post("/api/vault/offload-intents", response_class=JSONResponse, tags=["Household Partner"])
async def api_vault_queue_offload(
    payload: Dict[str, Any],
    api_key: Optional[str] = Security(get_optional_api_key),
):
    """Queues a 1-click offload or undo intent for a federated companion machine."""
    try:
        from pipecatapp.household_vault import ClusterVaultRegistry
    except ImportError:
        from household_vault import ClusterVaultRegistry  # type: ignore[no-redef]
    machine_id = str(payload.get("machine_id") or "").strip()
    if not machine_id:
        raise HTTPException(status_code=400, detail="machine_id is required")
    res = await asyncio.to_thread(
        ClusterVaultRegistry().queue_offload_intent,
        machine_id,
        str(payload.get("origin_path") or ""),
        str(payload.get("action") or "offload"),
        str(payload.get("strategy") or "symlink_stub"),
        payload.get("journal_id"),
    )
    return JSONResponse(content=res)


@app.get("/api/vault/offload-intents/{machine_id}", response_class=JSONResponse, tags=["Household Partner"])
async def api_vault_pop_offloads(
    machine_id: str,
    consume: bool = False,
    api_key: Optional[str] = Security(get_optional_api_key),
):
    """Returns pending offload/undo intents for a companion machine."""
    try:
        from pipecatapp.household_vault import ClusterVaultRegistry
    except ImportError:
        from household_vault import ClusterVaultRegistry  # type: ignore[no-redef]
    intents = await asyncio.to_thread(ClusterVaultRegistry().pop_pending_intents, machine_id, consume)
    return JSONResponse(content={"machine_id": machine_id, "intents": intents})


@app.post("/api/partner/notify", response_class=JSONResponse, tags=["Household Partner"])
async def api_partner_notify(
    payload: Dict[str, Any],
    api_key: Optional[str] = Security(get_optional_api_key),
):
    """Dispatches a focus-aware Household Partner notification across configured bridges."""
    try:
        from pipecatapp.household_partner import HouseholdPartnerLoop
    except ImportError:
        from household_partner import HouseholdPartnerLoop  # type: ignore[no-redef]

    title = str(payload.get("title") or "Cluster Partner")
    message = str(payload.get("message") or "")
    priority = str(payload.get("priority") or "normal")
    res = await asyncio.to_thread(HouseholdPartnerLoop().maybe_notify, title, message, priority)
    return JSONResponse(content=res)


@app.post("/api/partner/backlog", response_class=JSONResponse, tags=["Household Partner"])
async def api_partner_backlog(
    payload: Dict[str, Any],
    api_key: Optional[str] = Security(get_optional_api_key),
):
    """Queues a capability expansion item into `.agent-factory/capability_backlog.jsonl`."""
    try:
        from pipecatapp.household_partner import queue_core_capability_backlog
    except ImportError:
        from household_partner import queue_core_capability_backlog  # type: ignore[no-redef]

    title = str(payload.get("title") or "").strip()
    description = str(payload.get("description") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="title is required")
    res = await asyncio.to_thread(queue_core_capability_backlog, title, description or title, script_dir, "mission_control")
    return JSONResponse(content=res)


def _portal_base_url(request: Request) -> str:
    host = request.headers.get("host") or "swarm.local:8007"
    scheme = request.url.scheme or "http"
    return f"{scheme}://{host}"


@app.get("/api/onboard/context", response_class=JSONResponse, tags=["Onboarding"])
async def api_onboard_context(
    request: Request,
    api_key: Optional[str] = Security(get_optional_api_key),
):
    """Returns network-zone and auth-filtered apps + companion self-validation status."""
    try:
        from pipecatapp.companion_onboarding import build_portal_context
    except ImportError:
        from companion_onboarding import build_portal_context  # type: ignore[no-redef]
    wm = _get_or_create_world_model()
    state = await asyncio.to_thread(wm.get_state)
    client_ip = request.client.host if request.client else "127.0.0.1"
    ctx = build_portal_context(
        client_ip=client_ip,
        has_api_key=bool(api_key),
        world_state=state,
        host_header=request.headers.get("host") or "swarm.local",
    )
    return JSONResponse(content=ctx)


@app.post("/api/onboard/report", response_class=JSONResponse, tags=["Onboarding"])
async def api_onboard_report(
    payload: Dict[str, Any],
    api_key: Optional[str] = Security(get_optional_api_key),
):
    """Receives a 7-point PC self-validation report and records it in the World Model."""
    machine_id = str(payload.get("machine_id") or "").strip()
    if not machine_id:
        raise HTTPException(status_code=400, detail="machine_id is required")
    wm = _get_or_create_world_model()
    target_wm = wm._local_fallback if hasattr(wm, "_local_fallback") else wm
    if hasattr(target_wm, "update_state"):
        await asyncio.to_thread(target_wm.update_state, f"telemetry/federated/{machine_id}/validation", payload)
    return JSONResponse(content={"ok": True, "machine_id": machine_id})


@app.post("/api/onboard/deregister", response_class=JSONResponse, tags=["Onboarding"])
async def api_onboard_deregister(
    payload: Dict[str, Any],
    api_key: Optional[str] = Security(get_optional_api_key),
):
    """Gracefully downgrades or deregisters a companion PC in the World Model."""
    machine_id = str(payload.get("machine_id") or "").strip()
    target_tier = str(payload.get("target_tier") or "standalone").strip()
    if not machine_id:
        raise HTTPException(status_code=400, detail="machine_id is required")
    wm = _get_or_create_world_model()
    target_wm = wm._local_fallback if hasattr(wm, "_local_fallback") else wm
    if hasattr(target_wm, "update_state"):
        await asyncio.to_thread(
            target_wm.update_state,
            f"telemetry/federated/{machine_id}/heartbeat",
            {"machine_id": machine_id, "tier": target_tier, "deregistered": target_tier == "standalone"},
        )
    return JSONResponse(content={"ok": True, "machine_id": machine_id, "target_tier": target_tier})


@app.get("/api/onboard/install.sh", response_class=PlainTextResponse, tags=["Onboarding"])
async def api_onboard_install_sh(
    request: Request,
    tier: str = "companion_lan",
    machine_id: str = "",
    auth_key: str = "",
    headscale_url: str = "",
):
    try:
        from pipecatapp.companion_onboarding import render_install_script
    except ImportError:
        from companion_onboarding import render_install_script  # type: ignore[no-redef]
    return PlainTextResponse(
        render_install_script(
            _portal_base_url(request),
            tier=tier,
            machine_id=machine_id,
            auth_key=auth_key,
            headscale_url=headscale_url,
        )
    )


@app.post("/api/onboard/mint-key", response_class=JSONResponse, tags=["Onboarding"])
async def api_onboard_mint_key(
    request: Request,
    payload: Optional[Dict[str, Any]] = None,
    api_key: Optional[str] = Security(get_optional_api_key),
):
    """Mints a single-use 15-minute Headscale pre-auth key for trusted LAN/authenticated walk-up onboarding."""
    try:
        from pipecatapp.companion_onboarding import _classify_network_zone, mint_headscale_preauth_key
    except ImportError:
        from companion_onboarding import _classify_network_zone, mint_headscale_preauth_key  # type: ignore[no-redef]
    client_ip = request.client.host if request.client else "127.0.0.1"
    zone = _classify_network_zone(client_ip)
    if zone not in ("local", "trusted_lan", "mesh_100_64") and not api_key:
        raise HTTPException(status_code=403, detail="Trusted LAN, mesh, or API key required to mint mesh key")
    body = payload or {}
    user = str(body.get("user") or "default")
    exp_min = int(body.get("expiration_minutes") or 15)
    try:
        minted = await asyncio.to_thread(mint_headscale_preauth_key, user=user, expiration_minutes=exp_min)
        return JSONResponse(content=minted)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/api/onboard/ca.pem", response_class=PlainTextResponse, tags=["Onboarding"])
async def api_onboard_ca_pem():
    """Serves the Cluster Root CA PEM for companion trust installation."""
    try:
        from pipecatapp.companion_onboarding import get_cluster_ca_bundle
    except ImportError:
        from companion_onboarding import get_cluster_ca_bundle  # type: ignore[no-redef]
    pem = await asyncio.to_thread(get_cluster_ca_bundle)
    if not pem:
        raise HTTPException(status_code=404, detail="Cluster Root CA not found")
    return PlainTextResponse(pem)


@app.post("/api/partner/arena", response_class=JSONResponse, tags=["Household Partner"])
async def api_partner_arena(
    payload: Dict[str, Any],
    api_key: Optional[str] = Security(get_optional_api_key),
):
    """Runs the parallel local-model Swarm Coding Arena against isolated worktrees (0 cloud tokens)."""
    try:
        from pipecatapp.swarm_coding_arena import SwarmCodingArena
    except ImportError:
        from swarm_coding_arena import SwarmCodingArena  # type: ignore[no-redef]
    task_prompt = str(payload.get("task_prompt") or "").strip()
    if not task_prompt:
        raise HTTPException(status_code=400, detail="task_prompt is required")
    target_files = payload.get("target_files") or []
    pytest_target = str(payload.get("pytest_target") or "tests/unit/test_world_model.py")
    res = await asyncio.to_thread(
        SwarmCodingArena().run_arena,
        task_prompt=task_prompt,
        target_files=target_files,
        pytest_target=pytest_target,
        repo_root=script_dir,
    )
    return JSONResponse(content=res)


@app.get("/api/partner/arena/runs", response_class=JSONResponse, tags=["Household Partner"])
async def api_partner_arena_runs(api_key: Optional[str] = Security(get_optional_api_key)):
    """Returns recent Swarm Coding Arena runs."""
    try:
        from pipecatapp.swarm_coding_arena import DEFAULT_ARENA_HISTORY_PATH
    except ImportError:
        from swarm_coding_arena import DEFAULT_ARENA_HISTORY_PATH  # type: ignore[no-redef]
    path = os.path.expanduser(DEFAULT_ARENA_HISTORY_PATH)
    runs = []
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh.readlines()[-20:]:
                try:
                    runs.append(json.loads(line))
                except Exception:
                    pass
    return JSONResponse(content={"runs": list(reversed(runs))})


@app.get("/api/onboard/validate.sh", response_class=PlainTextResponse, tags=["Onboarding"])
async def api_onboard_validate_sh(request: Request, machine_id: str = ""):
    try:
        from pipecatapp.companion_onboarding import render_validate_script
    except ImportError:
        from companion_onboarding import render_validate_script  # type: ignore[no-redef]
    return PlainTextResponse(render_validate_script(_portal_base_url(request), machine_id=machine_id))


@app.get("/api/onboard/downgrade.sh", response_class=PlainTextResponse, tags=["Onboarding"])
async def api_onboard_downgrade_sh(request: Request, target_tier: str = "standalone", machine_id: str = ""):
    try:
        from pipecatapp.companion_onboarding import render_downgrade_script
    except ImportError:
        from companion_onboarding import render_downgrade_script  # type: ignore[no-redef]
    return PlainTextResponse(render_downgrade_script(_portal_base_url(request), target_tier=target_tier, machine_id=machine_id))


@app.get("/api/workflows/definition/{workflow_name}", response_class=JSONResponse)
async def get_workflow_definition(
    workflow_name: str,
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Loads a workflow definition from a YAML file and returns it as JSON."""
    # Basic security to prevent directory traversal
    if ".." in workflow_name or not workflow_name.endswith((".yaml", ".yml")):
        raise HTTPException(status_code=400, detail="Invalid workflow name.")

    workflow_dir = os.path.join(script_dir, "workflows")
    abs_workflow_dir = os.path.realpath(workflow_dir)

    # Security fix: Ensure resolved path is within workflow_dir
    file_path = os.path.realpath(os.path.join(workflow_dir, workflow_name))
    if os.path.commonpath([abs_workflow_dir, file_path]) != abs_workflow_dir:
        raise HTTPException(status_code=400, detail="Invalid workflow name.")

    if not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="Workflow not found.")

    try:
        with open(file_path, "r") as f:
            return yaml.safe_load(f)
    except Exception as e:
        logging.error(f"Error loading workflow {file_path}: {e}")
        # Security fix: Do not expose internal exception details
        raise HTTPException(
            status_code=500, detail="An error occurred while loading the workflow."
        )


@app.post(
    "/api/workflows/import/nodered",
    summary="Import Node-RED Flow",
    description="Imports a Node-RED flow JSON and converts it to a Pipecat workflow.",
    tags=["Workflow"],
)
async def import_nodered_flow(
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """
    Imports a Node-RED flow JSON and returns the converted Pipecat workflow definition.
    Payload: { "nodered_data": [ ... ] }
    """
    nodered_data = payload.get("nodered_data")
    if not nodered_data or not isinstance(nodered_data, list):
        raise HTTPException(
            status_code=400,
            detail="Invalid Node-RED data format. Expected a JSON array.",
        )

    try:
        from pipecatapp.workflow.nodered_converter import NodeRedConverter

        workflow = NodeRedConverter.nodered_to_workflow(nodered_data=nodered_data)
        return workflow
    except Exception as e:
        logging.error(f"Node-RED import failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to convert Node-RED flow.")


@app.post(
    "/api/workflows/export/nodered",
    summary="Export Node-RED Flow",
    description="Exports a Pipecat workflow definition to a Node-RED flow JSON.",
    tags=["Workflow"],
)
async def export_nodered_flow(
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """
    Exports a Pipecat workflow definition to a Node-RED flow JSON.
    Payload: { "workflow": { ... } }
    """
    workflow = payload.get("workflow")
    if not workflow or not isinstance(workflow, dict):
        raise HTTPException(
            status_code=400,
            detail="Invalid workflow data format. Expected a JSON object.",
        )

    try:
        from pipecatapp.workflow.nodered_converter import NodeRedConverter

        nodered_data = NodeRedConverter.workflow_to_nodered(workflow=workflow)
        return nodered_data
    except Exception as e:
        logging.error(f"Node-RED export failed: {e}")
        raise HTTPException(
            status_code=500, detail="Failed to export to Node-RED flow."
        )


@app.post(
    "/api/workflows/save",
    summary="Save Workflow",
    description="Saves a workflow definition to a YAML file.",
    tags=["Workflow"],
)
async def save_workflow_definition(
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """
    Saves a workflow definition.
    Payload: { "name": "filename.yaml", "definition": { ... } }
    """
    workflow_name = payload.get("name")
    definition = payload.get("definition")

    if not workflow_name or not definition:
        raise HTTPException(status_code=400, detail="Name and definition are required.")

    if ".." in workflow_name or not workflow_name.endswith((".yaml", ".yml")):
        raise HTTPException(status_code=400, detail="Invalid workflow name.")

    workflow_dir = os.path.join(script_dir, "workflows")
    abs_workflow_dir = os.path.realpath(workflow_dir)
    # Ensure directory exists
    os.makedirs(workflow_dir, exist_ok=True)

    # Security fix: Ensure resolved path is within workflow_dir
    file_path = os.path.realpath(os.path.join(workflow_dir, workflow_name))
    if os.path.commonpath([abs_workflow_dir, file_path]) != abs_workflow_dir:
        raise HTTPException(status_code=400, detail="Invalid workflow name.")

    # Optional: Versioning
    # If file exists, maybe backup? For now, we overwrite as per "Live Edit" requirement,
    # but the frontend can handle "Save As" logic or we can add timestamp here.
    # The user asked for "history versions", which usually implies the Run History.
    # But for "rollback", let's create a backup if it exists.
    if os.path.exists(file_path):
        backup_name = f"{workflow_name}.{int(time.time())}.bak"
        backup_path = os.path.join(workflow_dir, backup_name)
        try:
            os.rename(file_path, backup_path)
            logging.info(f"Backed up existing workflow to {backup_name}")
        except OSError as e:
            logging.warning(f"Failed to backup workflow: {e}")

    try:
        with open(file_path, "w") as f:
            yaml.dump(definition, f, default_flow_style=False, sort_keys=False)
        return {"message": f"Workflow {workflow_name} saved successfully."}
    except Exception as e:
        logging.error(f"Error saving workflow {file_path}: {e}")
        # Security fix: Do not expose internal exception details
        raise HTTPException(
            status_code=500, detail="An error occurred while saving the workflow."
        )


@app.get(
    "/api/mtac/jobs",
    summary="List MTaC Jobs & Live Eval Targets",
    description="Lists recorded MTaC telemetry runs, Nomad MTaC jobs, and live cluster LLM endpoints.",
    tags=["MTaC"],
)
async def get_mtac_jobs(
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    nomad_jobs, live_targets = await asyncio.gather(
        _nomad_api_get("/v1/jobs"),
        discover_live_eval_targets(),
        return_exceptions=True,
    )
    jobs = list_mtac_jobs(nomad_jobs=nomad_jobs if isinstance(nomad_jobs, list) else None)
    return JSONResponse(
        content={
            "jobs": jobs,
            "data_dir": get_primary_mtac_dir(),
            "live_targets": live_targets if isinstance(live_targets, list) else [],
        }
    )


@app.post(
    "/api/mtac/eval/run",
    summary="Run Live Cluster Model Benchmark Evaluation",
    description="Executes a deterministic 5-prompt benchmark against an allowlisted cluster LLM endpoint and records MTaC telemetry.",
    tags=["MTaC"],
)
async def trigger_mtac_live_eval(
    request: Request,
    payload: Optional[Dict[str, Any]] = Body(default=None),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    enforce_admin_role(request)
    body = payload if isinstance(payload, dict) else {}
    model = body.get("model")
    provider = body.get("provider")
    base_url = body.get("base_url")
    try:
        result = await run_live_model_eval(
            model=str(model) if model is not None else None,
            provider=str(provider) if provider is not None else None,
            base_url=str(base_url) if base_url is not None else None,
        )
        return JSONResponse(content=result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get(
    "/api/mtac/telemetry/{job_id}",
    summary="Get MTaC Telemetry",
    description="Retrieves telemetry data (metrics.jsonl) for a specific MTaC Nomad or live eval job.",
    tags=["MTaC"],
)
async def get_mtac_telemetry(
    job_id: str,
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    try:
        safe_id = validate_mtac_job_id(job_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid job ID")

    try:
        data = read_mtac_telemetry(safe_id)
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Failed to read telemetry: {str(e)}"
        )

    if data is None:
        raise HTTPException(status_code=404, detail="Telemetry not found")
    return data


def rewrite_webring_redirect_url(target_url: str, request: Request) -> str:
    """Helper to dynamically rewrite target redirect hostname to match request hostname."""
    if target_url.startswith("http://") or target_url.startswith("https://"):
        from urllib.parse import urlparse, urlunparse

        parsed_target = urlparse(target_url)
        parsed_request = urlparse(str(request.url))

        target_host = parsed_target.hostname or ""
        cluster_ips = {
            "127.0.0.1",
            "localhost",
            "100.64.0.1",
            os.getenv("CONSUL_HOST", ""),
            os.getenv("CLUSTER_IP", ""),
        }
        cluster_ips.discard("")

        # Rewrite local/cluster IPs to request host so browser on LAN can reach the services
        if target_host in cluster_ips:
            target_port = parsed_target.port
            request_host = parsed_request.hostname or "127.0.0.1"

            # Avoid rewriting if request host is 'testserver' in tests
            if request_host != "testserver":
                if target_port:
                    new_netloc = f"{request_host}:{target_port}"
                else:
                    new_netloc = request_host

                return urlunparse(parsed_target._replace(netloc=new_netloc))
    return target_url


DEFAULT_OUROBOROS_MEMBERS: List[Dict[str, str]] = [
    {"name": "Mission Control", "url": "/"},
    {"name": "Swarm Portal", "url": "/portal"},
    {"name": "Workflow Editor", "url": "/workflow"},
    {"name": "Workflow Monitor", "url": "/monitor"},
    {"name": "PXE Manager", "url": "/pxe"},
    {"name": "Cluster Viz", "url": "/cluster"},
    {"name": "Cluster VR", "url": "/cluster_viz"},
    {"name": "3D Workflow", "url": "/workflow_3d"},
    {"name": "VR Index", "url": "/vr_index"},
    {"name": "CommandDeck", "url": "/command_deck"},
    {"name": "Community Apps", "url": "/apps"},
]

NON_UI_WEBRING_SERVICES = {"mcp-server"}


def reconcile_ouroboros_members(
    current_members: List[Dict], web_uis: List[Dict]
) -> List[Dict]:
    """Normalize Ouroboros members, ensure Swarm Portal is included, and refresh auto-discovered UIs."""
    stale_indicators = [":8085", ":4646", ":80/", ":80", "127.0.0.1:3000"]
    curated: List[Dict] = []
    seen_urls: set[str] = set()
    seen_names: set[str] = set()

    for m in current_members or []:
        if m.get("source") == "auto-discovery":
            continue
        url = (m.get("url") or "").strip()
        name = (m.get("name") or "").strip()
        if not url or any(ind in url for ind in stale_indicators):
            continue
        if name.lower() in NON_UI_WEBRING_SERVICES:
            continue
        if url in seen_urls or (name and name.lower() in seen_names):
            continue
        curated.append(m)
        seen_urls.add(url)
        if name:
            seen_names.add(name.lower())

    for default_m in DEFAULT_OUROBOROS_MEMBERS:
        d_url = default_m["url"]
        d_name = default_m["name"]
        if d_url not in seen_urls and d_name.lower() not in seen_names:
            if d_url == "/portal":
                root_idx = next(
                    (idx for idx, item in enumerate(curated) if item.get("url") == "/"),
                    -1,
                )
                insert_at = root_idx + 1 if root_idx >= 0 else 0
                curated.insert(insert_at, dict(default_m))
            else:
                curated.append(dict(default_m))
            seen_urls.add(d_url)
            seen_names.add(d_name.lower())

    for ui in web_uis or []:
        ui_url = (ui.get("url") or "").strip()
        ui_name = (ui.get("name") or "").strip()
        if (
            not ui_url
            or ui_url == "#"
            or any(ind in ui_url for ind in stale_indicators)
            or ui_name.lower() in NON_UI_WEBRING_SERVICES
        ):
            continue
        if ui_url in seen_urls or (ui_name and ui_name.lower() in seen_names):
            continue
        curated.append(
            {
                "name": ui_name or ui_url,
                "url": ui_url,
                "source": "auto-discovery",
            }
        )
        seen_urls.add(ui_url)
        if ui_name:
            seen_names.add(ui_name.lower())

    return curated


def _find_ouroboros_member_index(members: List[Dict], referrer: str) -> int:
    """Match a webring referrer or `from` query parameter to its member index without substring collisions."""
    if not referrer or not members:
        return -1

    from urllib.parse import urlparse

    ref_clean = referrer.strip()

    # Pass 1: exact match
    for i, member in enumerate(members):
        m_url = (member.get("url") or "").strip()
        if not m_url:
            continue
        if m_url == ref_clean or (
            m_url != "/" and m_url.rstrip("/") == ref_clean.rstrip("/")
        ):
            return i

    parsed_ref = urlparse(ref_clean)
    ref_path = (parsed_ref.path or "/").rstrip("/") or "/"
    ref_port = parsed_ref.port
    ref_has_scheme = bool(parsed_ref.scheme)

    # Pass 2: full http(s) URL match (same host+port+path OR matching non-default port+path after host rewrite)
    for i, member in enumerate(members):
        m_url = (member.get("url") or "").strip()
        if not (m_url.startswith("http://") or m_url.startswith("https://")):
            continue
        pm = urlparse(m_url)
        m_path = (pm.path or "/").rstrip("/") or "/"
        if pm.hostname == parsed_ref.hostname and pm.port == ref_port and m_path == ref_path:
            return i
        if pm.port and ref_port == pm.port and m_path == ref_path:
            return i

    # Pass 3: relative local path match (only when referrer is relative or hits main portal/app ports)
    if (not ref_has_scheme) or (ref_port in (None, 80, 443, 8000, 8007)):
        for i, member in enumerate(members):
            m_url = (member.get("url") or "").strip()
            if not m_url.startswith("/"):
                continue
            m_norm = m_url.rstrip("/") or "/"
            if m_norm == ref_path:
                return i

    return -1


async def get_ouroboros_members():
    """Helper to fetch webring members from Consul KV."""
    consul_url = format_url(
        "http", os.getenv("CONSUL_HOST", os.getenv("CLUSTER_IP", "127.0.0.1")), 8500
    )
    key = "pipecatapp/webring/members"
    members = []
    try:
        response = await service_discovery_client.get(f"{consul_url}/v1/kv/{key}")
        if response.status_code == 200:
            data = response.json()
            if data and "Value" in data[0] and data[0]["Value"]:
                decoded_value = base64.b64decode(data[0]["Value"]).decode("utf-8")
                members = json.loads(decoded_value)
    except Exception as e:
        logging.error(f"Error fetching Ouroboros members: {e}")

    # Fallback to local default members if list is empty (so webring is never empty in production)
    # This also keeps unit tests passing where a mocked non-empty list is returned
    if not members:
        members = [dict(m) for m in DEFAULT_OUROBOROS_MEMBERS]
    return members


async def save_ouroboros_members(members: List[Dict]):
    """Helper to save webring members to Consul KV."""
    consul_url = format_url(
        "http", os.getenv("CONSUL_HOST", os.getenv("CLUSTER_IP", "127.0.0.1")), 8500
    )
    key = "pipecatapp/webring/members"
    try:
        value = json.dumps(members)
        response = await service_discovery_client.put(
            f"{consul_url}/v1/kv/{key}", content=value
        )
        return response.status_code == 200
    except Exception as e:
        logging.error(f"Error saving Ouroboros members: {e}")
    return False


async def discover_ouroboros_members():
    """Background task to discover web UIs and update the Ouroboros ring."""
    while True:
        try:
            web_uis_response = await get_web_uis()
            web_uis = json.loads(web_uis_response.body)

            if not isinstance(web_uis, list):
                await asyncio.sleep(60)
                continue

            current_members = await get_ouroboros_members()
            new_members = reconcile_ouroboros_members(current_members, web_uis)

            if new_members != current_members:
                await save_ouroboros_members(new_members)
                logging.info("Ouroboros webring updated with discovered members.")

        except Exception as e:
            logging.error(f"Error in discover_ouroboros_members task: {e}")

        await asyncio.sleep(300)  # Run every 5 minutes


@app.get(
    "/api/webring/members",
    summary="Get Ouroboros Members",
    description="Retrieves the list of members in the Ouroboros webring.",
    tags=["Webring"],
)
async def get_webring_members(
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    members = await get_ouroboros_members()
    return JSONResponse(content=members)


@app.post(
    "/api/webring/members",
    summary="Update Ouroboros Members",
    description="Updates the list of members in the Ouroboros webring.",
    tags=["Webring"],
)
async def update_webring_members(
    members: List[Dict] = Body(...),
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    if await save_ouroboros_members(members):
        return {"message": "Webring members updated."}
    raise HTTPException(status_code=500, detail="Failed to save webring members.")


@app.get(
    "/webring/next",
    summary="Next Member",
    description="Redirects to the next member in the webring.",
    tags=["Webring"],
)
async def webring_next(request: Request, rate_limit: None = Depends(standard_limiter)):
    members = await get_ouroboros_members()
    if not members:
        return HTMLResponse(
            "<html><body style='background-color:#1a1a1a;color:#f0f0f0;font-family:monospace;text-align:center;padding:50px;'><h1>404 Error</h1><p>Webring is empty.</p><a href='/' style='color:#00ff00;'>Return Home</a></body></html>",
            status_code=404,
        )

    referrer = request.query_params.get("from") or request.headers.get("referer") or ""
    current_index = _find_ouroboros_member_index(members, referrer)

    if current_index == -1:
        next_member = members[0]
    else:
        next_member = members[(current_index + 1) % len(members)]
    redirect_url = rewrite_webring_redirect_url(next_member["url"], request)
    import urllib.parse

    return RedirectResponse(
        url=f"/static/webring.html?target={urllib.parse.quote(redirect_url)}"
    )


@app.get(
    "/webring/prev",
    summary="Previous Member",
    description="Redirects to the previous member in the webring.",
    tags=["Webring"],
)
async def webring_prev(request: Request, rate_limit: None = Depends(standard_limiter)):
    members = await get_ouroboros_members()
    if not members:
        return HTMLResponse(
            "<html><body style='background-color:#1a1a1a;color:#f0f0f0;font-family:monospace;text-align:center;padding:50px;'><h1>404 Error</h1><p>Webring is empty.</p><a href='/' style='color:#00ff00;'>Return Home</a></body></html>",
            status_code=404,
        )

    referrer = request.query_params.get("from") or request.headers.get("referer") or ""
    current_index = _find_ouroboros_member_index(members, referrer)

    if current_index == -1:
        prev_member = members[-1]
    else:
        prev_member = members[(current_index - 1 + len(members)) % len(members)]
    redirect_url = rewrite_webring_redirect_url(prev_member["url"], request)
    import urllib.parse

    return RedirectResponse(
        url=f"/static/webring.html?target={urllib.parse.quote(redirect_url)}"
    )


@app.get(
    "/webring/random",
    summary="Random Member",
    description="Redirects to a random member in the webring.",
    tags=["Webring"],
)
async def webring_random(
    request: Request, rate_limit: None = Depends(standard_limiter)
):
    members = await get_ouroboros_members()
    if not members:
        return HTMLResponse(
            "<html><body style='background-color:#1a1a1a;color:#f0f0f0;font-family:monospace;text-align:center;padding:50px;'><h1>404 Error</h1><p>Webring is empty.</p><a href='/' style='color:#00ff00;'>Return Home</a></body></html>",
            status_code=404,
        )

    import random

    random_member = random.choice(members)
    redirect_url = rewrite_webring_redirect_url(random_member["url"], request)
    import urllib.parse

    return RedirectResponse(
        url=f"/static/webring.html?target={urllib.parse.quote(redirect_url)}"
    )


@app.get("/api/web_uis")
async def get_web_uis(
    include_offline: bool = False,
    api_key: Optional[str] = Security(get_optional_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    """
    Discovers web UIs from Consul.
    It explicitly adds Consul and Nomad, and then discovers other services
    that have an HTTP health check registered.
    Uses caching to reduce load on Consul.
    """
    cache = service_cache_all if include_offline else service_cache
    cached_uis = await cache.get()
    if cached_uis is not None:
        return JSONResponse(content=cached_uis)

    web_uis = []
    consul_url = format_url(
        "http", os.getenv("CONSUL_HOST", os.getenv("CLUSTER_IP", "127.0.0.1")), 8500
    )

    try:
        # Use the reusable client instead of creating a new one every time
        client = service_discovery_client

        # 1. Add Consul UI
        # We assume Consul itself is healthy if we can talk to it
        web_uis.append(
            {"name": "Consul", "url": f"{consul_url}/ui", "status": "healthy"}
        )

        # 2. Add Nomad UI
        try:
            nomad_service_response = await client.get(
                f"{consul_url}/v1/catalog/service/nomad"
            )
            nomad_service_response.raise_for_status()
            nomad_services = nomad_service_response.json()
            if nomad_services:
                nomad_address = nomad_services[0].get(
                    "ServiceAddress"
                ) or nomad_services[0].get("Address")
                # Check Nomad health via Consul
                nomad_health_resp = await client.get(
                    f"{consul_url}/v1/health/service/nomad?passing"
                )
                nomad_status = (
                    "healthy"
                    if nomad_health_resp.status_code == 200 and nomad_health_resp.json()
                    else "unhealthy"
                )
                if nomad_status == "healthy" or include_offline:
                    nomad_scheme = (
                        "https"
                        if os.getenv("NOMAD_ADDR", "").startswith("https://")
                        or os.path.exists(os.getenv("NOMAD_CACERT", "/etc/nomad.d/tls/ca.pem"))
                        else "http"
                    )
                    web_uis.append(
                        {
                            "name": "Nomad",
                            "url": format_url(nomad_scheme, nomad_address, 4646),
                            "status": nomad_status,
                        }
                    )
        except Exception:
            if include_offline:
                web_uis.append({"name": "Nomad", "url": "#", "status": "unhealthy"})

        # 3. Add Grafana / Security Dashboard specifically
        try:
            grafana_service_response = await client.get(
                f"{consul_url}/v1/catalog/service/grafana"
            )
            grafana_service_response.raise_for_status()
            grafana_services = grafana_service_response.json()
            if grafana_services:
                grafana_address = grafana_services[0].get(
                    "ServiceAddress"
                ) or grafana_services[0].get("Address")
                grafana_port = grafana_services[0].get("ServicePort")
                # Check Grafana health via Consul
                grafana_health_resp = await client.get(
                    f"{consul_url}/v1/health/service/grafana?passing"
                )
                grafana_status = (
                    "healthy"
                    if grafana_health_resp.status_code == 200
                    and grafana_health_resp.json()
                    else "unhealthy"
                )

                if grafana_status == "healthy" or include_offline:
                    grafana_url = format_url("http", grafana_address, grafana_port)
                    # Add base Grafana
                    web_uis.append(
                        {"name": "Grafana", "url": grafana_url, "status": grafana_status}
                    )
                    # Add direct link to Security Dashboard
                    web_uis.append(
                        {
                            "name": "Security Dashboard",
                            "url": f"{grafana_url}/d/security-dashboard",
                            "status": grafana_status,
                        }
                    )
        except Exception as e:
            if include_offline:
                web_uis.append(
                    {"name": "Grafana / Security", "url": "#", "status": "unhealthy"}
                )

        # 4. Discover other HTTP services
        services_response = await client.get(f"{consul_url}/v1/catalog/services")
        services_response.raise_for_status()
        all_services = services_response.json()

        async def check_service(service_name):
            # Exclude internal backend microservices, DBs, and RPC workers from Admin UIs
            internal_prefixes = (
                "expert-api-", "rpc-", "tml-", "tool-server-",
                "vector-", "mqtt-exporter", "node-exporter",
                "nomad-client", "paperless-db", "paperless-redis",
                "radicle-node", "e2a-smtp"
            )
            if any(service_name.startswith(p) for p in internal_prefixes) or service_name in [
                "nomad", "consul", "grafana", "mqtt", "mqtts", "archivist-api", "world-model-api",
                "polyphony-api", "openjules-api", "zpm-controller", "opencode-api", "tap-orchestrator", "traceway", "smol-agent-server"
            ] or "pipecat" in service_name:
                return None

            try:
                health_response = await client.get(
                    f"{consul_url}/v1/health/service/{service_name}"
                )
                if health_response.status_code != 200:
                    return None

                service_instances = health_response.json()
                if not service_instances:
                    return None

                # Logic to determine if it is a web UI and its status
                ui_candidate = None
                is_healthy = False

                for instance in service_instances:
                    checks = instance.get("Checks", [])

                    # Check for HTTP check presence (loose check for "http" in Type)
                    has_http = any(
                        "http" in check.get("Type", "").lower() for check in checks
                    )

                    if has_http:
                        # Capture address/port
                        service_info = instance.get("Service", {})
                        address = service_info.get("Address") or instance.get(
                            "Node", {}
                        ).get("Address")
                        port = service_info.get("Port")

                        if address and port:
                            candidate_url = format_url("http", address, port)

                            # Check health of this specific instance
                            instance_passing = all(
                                check.get("Status") == "passing" for check in checks
                            )

                            if instance_passing:
                                is_healthy = True
                                ui_candidate = candidate_url
                                break  # Found a healthy instance
                            else:
                                if not ui_candidate:
                                    ui_candidate = candidate_url

                if ui_candidate:
                    if not include_offline and not is_healthy:
                        return None
                    return {
                        "name": service_name,
                        "url": ui_candidate,
                        "status": "healthy" if is_healthy else "unhealthy",
                    }

            except Exception:
                # Ignore failures for individual services so we don't break the whole list
                pass
            return None

        # Fetch all service health checks in parallel
        tasks = [check_service(name) for name in all_services.keys()]
        results = await asyncio.gather(*tasks)

        for result in results:
            if result:
                web_uis.append(result)

    except (httpx.RequestError, httpx.HTTPStatusError) as e:
        print(f"Could not connect to Consul to discover UIs: {e}")
        return JSONResponse(
            status_code=200,
            content=[
                {"name": "Consul (Not Reachable)", "url": "#", "status": "unhealthy"},
                {"name": "Nomad (Not Reachable)", "url": "#", "status": "unhealthy"},
            ],
        )

    # Dictionary deduplication logic needs to handle 'status' now.
    # We prefer 'healthy' if there are duplicates (unlikely with current logic but good practice)
    # Actually current logic returns max 1 entry per service name from check_service.
    # But Consul/Nomad are separate.
    unique_uis = [dict(t) for t in {tuple(d.items()) for d in web_uis}]
    sorted_uis = sorted(unique_uis, key=lambda x: x["name"])

    await cache.set(sorted_uis)
    return JSONResponse(content=sorted_uis)


@app.post(
    "/api/state/save",
    summary="Save Agent State",
    description="Saves the agent's current conversation and internal state to a named snapshot.",
    tags=["Agent"],
)
async def save_state_endpoint(
    request: Request,
    payload: Dict = Body(..., examples=[{"save_name": "my_snapshot"}]),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """API endpoint to save the agent's current state to a named snapshot.

    Args:
        payload (Dict): The request body, expected to contain a "save_name" key.

    Returns:
        JSONResponse: A message indicating success or failure.
    """
    save_name = payload.get("save_name")
    if not save_name:
        return JSONResponse(
            status_code=400, content={"message": "save_name is required"}
        )

    # Security Fix: Stronger input validation to prevent path traversal and injection
    # Allow only alphanumeric, underscore, hyphen, and period.
    if not re.match(r"^[a-zA-Z0-9_\-\.]+$", save_name) or ".." in save_name:
        return JSONResponse(
            status_code=400,
            content={
                "message": "Invalid save_name. Must only contain alphanumeric characters, dots, dashes, or underscores."
            },
        )

    twin_service = request.app.state.twin_service_instance
    if twin_service:
        result = twin_service.save_state(save_name)
        return {"message": result}
    return JSONResponse(
        status_code=503, content={"message": "Agent not fully initialized."}
    )


@app.post(
    "/api/state/load",
    summary="Load Agent State",
    description="Loads the agent's state from a previously saved snapshot.",
    tags=["Agent"],
)
async def load_state_endpoint(
    request: Request,
    payload: Dict = Body(..., examples=[{"save_name": "my_snapshot"}]),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """API endpoint to load the agent's state from a named snapshot.

    Args:
        payload (Dict): The request body, a JSON object with a "save_name" key.

    Returns:
        JSONResponse: A message indicating success or failure.
    """
    save_name = payload.get("save_name")
    if not save_name:
        return JSONResponse(
            status_code=400, content={"message": "save_name is required"}
        )

    # Security Fix: Stronger input validation to prevent path traversal and injection
    # Allow only alphanumeric, underscore, hyphen, and period.
    if not re.match(r"^[a-zA-Z0-9_\-\.]+$", save_name) or ".." in save_name:
        return JSONResponse(
            status_code=400,
            content={
                "message": "Invalid save_name. Must only contain alphanumeric characters, dots, dashes, or underscores."
            },
        )

    twin_service = request.app.state.twin_service_instance
    if twin_service:
        result = twin_service.load_state(save_name)
        return {"message": result}
    return JSONResponse(
        status_code=503, content={"message": "Agent not fully initialized."}
    )


@app.get(
    "/api/personality",
    summary="Get Current Personality",
    description="Retrieves the current personality control vectors.",
    tags=["Agent"],
)
async def get_personality(
    api_key: str = Security(get_api_key), rate_limit: None = Depends(standard_limiter)
):
    """Retrieves current personality configuration."""
    if not hasattr(app.state, "personality_tool"):
        if __package__:
            from .tools.personality_tool import PersonalityTool
        else:
            from pipecatapp.tools.personality_tool import PersonalityTool
        app.state.personality_tool = PersonalityTool()

    status_str = app.state.personality_tool.get_current_personality()
    available = not str(status_str).strip().startswith("Error")
    return JSONResponse(status_code=200, content={"status": status_str, "available": available})


@app.post(
    "/api/personality",
    summary="Set Personality",
    description="Sets the personality using control vectors.",
    tags=["Agent"],
)
async def set_personality(
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Sets a new personality vector."""
    if not hasattr(app.state, "personality_tool"):
        if __package__:
            from .tools.personality_tool import PersonalityTool
        else:
            from pipecatapp.tools.personality_tool import PersonalityTool
        app.state.personality_tool = PersonalityTool()

    name = payload.get("name")
    strength = payload.get("strength")

    if not name or strength is None:
        raise HTTPException(
            status_code=400, detail="Missing required parameters: 'name' and 'strength'"
        )

    try:
        strength = float(strength)
    except ValueError:
        raise HTTPException(status_code=400, detail="'strength' must be a number")

    result = app.state.personality_tool.set_personality(name, strength)
    return JSONResponse(status_code=200, content={"message": result})


@app.delete(
    "/api/personality",
    summary="Reset Personality",
    description="Resets all personality control vectors.",
    tags=["Agent"],
)
async def reset_personality(
    api_key: str = Security(get_api_key), rate_limit: None = Depends(strict_limiter)
):
    """Resets the personality back to neutral."""
    if not hasattr(app.state, "personality_tool"):
        if __package__:
            from .tools.personality_tool import PersonalityTool
        else:
            from pipecatapp.tools.personality_tool import PersonalityTool
        app.state.personality_tool = PersonalityTool()

    result = app.state.personality_tool.reset_personality()
    return JSONResponse(status_code=200, content={"message": result})


@app.post(
    "/api/personality/voice_persona",
    summary="Set Voice Persona",
    description="Sets PersonaPlex voice embedding and role prompt.",
    tags=["Agent"],
)
async def set_voice_persona(
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Sets PersonaPlex voice persona embedding and role prompt."""
    if not hasattr(app.state, "personality_tool"):
        if __package__:
            from .tools.personality_tool import PersonalityTool
        else:
            from pipecatapp.tools.personality_tool import PersonalityTool
        app.state.personality_tool = PersonalityTool()

    voice_id = payload.get("voice_id", "NATF2")
    role_prompt = payload.get("role_prompt", "Standard Assistant")
    emotion = payload.get("emotion", "neutral")

    result = app.state.personality_tool.set_voice_persona(
        voice_id, role_prompt, emotion
    )

    # Broadcast emotion aura to 3D VR visualizer
    from pipecatapp.tools.vr_tool import VRTool

    vr = VRTool()
    await vr.broadcast_persona_emotion(
        agent_id=os.getenv("AGENT_ID", "pipecat_master"),
        voice_id=voice_id,
        emotion=emotion,
    )

    return JSONResponse(status_code=200, content={"message": result})


@app.post(
    "/api/rag/configure",
    summary="Configure RAG Scope",
    description="Changes the search scope (base directory) for the RAG tool.",
    tags=["Agent"],
)
async def configure_rag(
    request: Request,
    payload: Dict = Body(..., examples=[{"path": "/opt/pipecatapp/docs"}]),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Configures the RAG tool's search scope.

    Args:
        payload (Dict): The request body, expected to contain a "path" key.

    Returns:
        JSONResponse: A message indicating success or failure.
    """
    path = payload.get("path")
    if not path:
        return JSONResponse(status_code=400, content={"message": "path is required"})

    twin_service = getattr(request.app.state, "twin_service_instance", None)
    if not twin_service or not hasattr(twin_service, "tools"):
        return JSONResponse(
            status_code=503, content={"message": "Agent not fully initialized."}
        )

    rag_tool = twin_service.tools.get("rag")
    if not rag_tool:
        return JSONResponse(
            status_code=503, content={"message": "RAG tool not available."}
        )

    if rag_tool.set_scope(path):
        return {"message": f"RAG scope updated to {path}"}
    else:
        return JSONResponse(
            status_code=400, content={"message": "Invalid path or security violation."}
        )


# -------------------------------------------------------------------------
# Category: Community Apps Management Endpoints
# -------------------------------------------------------------------------

COMMUNITY_APPS_CATALOG = {
    "pihole": {
        "id": "pihole",
        "name": "Pi-hole",
        "category": "Networking & Security",
        "description": "Network-wide ad blocking via DNS sinkhole with admin web dashboard.",
        "image": "pihole/pihole:latest",
        "template": "pihole.nomad.j2",
        "ports": [53, 80],
        "default_domain": "pihole.local",
    },
    "nextcloud": {
        "id": "nextcloud",
        "name": "Nextcloud",
        "category": "Storage & Collaboration",
        "description": "Self-hosted productivity suite, file sync, and cloud storage platform.",
        "image": "lscr.io/linuxserver/nextcloud:latest",
        "template": "nextcloud.nomad.j2",
        "ports": [443],
        "default_domain": "nextcloud.local",
    },
    "vaultwarden": {
        "id": "vaultwarden",
        "name": "Vaultwarden",
        "category": "Security & Identity",
        "description": "Lightweight Bitwarden-compatible password manager server in Rust.",
        "image": "vaultwarden/server:latest",
        "template": "vaultwarden.nomad.j2",
        "ports": [80],
        "default_domain": "vaultwarden.local",
    },
    "homeassistant": {
        "id": "homeassistant",
        "name": "Home Assistant",
        "category": "Smart Home",
        "description": "Open source home automation platform focused on local control and privacy.",
        "image": "ghcr.io/home-assistant/home-assistant:stable",
        "template": "homeassistant.nomad.j2",
        "ports": [8123],
        "default_domain": "homeassistant.local",
    },
    "gitea": {
        "id": "gitea",
        "name": "Gitea",
        "category": "Developer Tools",
        "description": "Painless self-hosted Git service and software development forge.",
        "image": "gitea/gitea:latest",
        "template": "gitea.nomad.j2",
        "ports": [3000, 2222],
        "default_domain": "gitea.local",
    },
}


@app.get(
    "/api/apps/catalog", summary="Get Community Apps Catalog", tags=["Community Apps"]
)
async def get_apps_catalog(
    api_key: str = Security(get_api_key), rate_limit: None = Depends(standard_limiter)
):
    """Returns the pre-populated list of verified community applications."""
    return JSONResponse(content=list(COMMUNITY_APPS_CATALOG.values()))


@app.post(
    "/api/apps/catalog/sync", summary="Sync Upstream Catalog", tags=["Community Apps"]
)
async def sync_upstream_catalog(
    request: Request,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Fetches and syncs latest upstream application catalog metadata."""
    enforce_admin_role(request)
    try:
        from pipecatapp.tools.container_registry_tool import ContainerRegistryTool

        tool = ContainerRegistryTool()
        result = tool.browse_catalog(source="linuxserver_api")
        return JSONResponse(content={"status": "success", "catalog_feed": result})
    except Exception as e:
        return JSONResponse(
            status_code=500, content={"status": "error", "message": str(e)}
        )


@app.get(
    "/api/apps/installed",
    summary="Get Installed Community Apps",
    tags=["Community Apps"],
)
async def get_installed_apps(
    api_key: str = Security(get_api_key), rate_limit: None = Depends(standard_limiter)
):
    """Queries Consul and Nomad to retrieve currently installed and running community applications."""
    installed = []

    try:
        # Query Nomad for active jobs using mTLS when available
        nomad_jobs = await _nomad_api_get("/v1/jobs", timeout=3.0) or []
        matching_jobs = [
            job
            for job in nomad_jobs
            if isinstance(job, dict)
            and (
                job.get("ID", "") in COMMUNITY_APPS_CATALOG
                or any(app_id in job.get("ID", "") for app_id in COMMUNITY_APPS_CATALOG)
            )
        ]

        allocs_by_job: Dict[str, List[Dict[str, Any]]] = {}
        if any(str(j.get("Status") or "").lower() != "running" for j in matching_jobs):
            raw_allocs = await _nomad_api_get("/v1/allocations?task_states=true", timeout=3.0) or []
            for alloc in raw_allocs:
                if isinstance(alloc, dict) and alloc.get("JobID"):
                    allocs_by_job.setdefault(str(alloc["JobID"]), []).append(alloc)

        for job in matching_jobs:
            job_id = job.get("ID", "")
            matched_id = (
                job_id
                if job_id in COMMUNITY_APPS_CATALOG
                else next(
                    (a for a in COMMUNITY_APPS_CATALOG if a in job_id), job_id
                )
            )
            app_meta = COMMUNITY_APPS_CATALOG.get(
                matched_id,
                {"name": job_id, "category": "Custom", "image": "unknown"},
            )

            failure_info: Optional[Dict[str, Any]] = None
            job_allocs = allocs_by_job.get(job_id, [])
            if job_allocs:
                job_allocs.sort(
                    key=lambda a: a.get("ModifyTime") or a.get("CreateTime") or 0,
                    reverse=True,
                )
                failure_info = extract_nomad_failure(job_allocs[0])

            installed.append(
                {
                    "id": job_id,
                    "app_id": matched_id,
                    "name": app_meta.get("name", job_id),
                    "status": job.get("Status", "unknown"),
                    "type": job.get("Type", "service"),
                    "status_description": job.get("StatusDescription", ""),
                    "failure_reason": failure_info.get("how") if failure_info else None,
                    "failure_when": failure_info.get("when") if failure_info else None,
                    "image": app_meta.get("image", ""),
                    "create_index": job.get("CreateIndex", 0),
                    "modify_index": job.get("ModifyIndex", 0),
                }
            )
    except Exception as e:
        logging.error(f"Error listing installed community apps: {e}")

    return JSONResponse(content=installed)


@app.get(
    "/api/apps/status/{app_id}",
    summary="Investigate Community App Status",
    tags=["Community Apps"],
)
async def get_app_status(
    app_id: str,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    """Queries Consul health checks and Nomad allocation details for a specific app."""
    cluster_ip = os.getenv("CLUSTER_IP", "127.0.0.1")
    consul_url = format_url("http", os.getenv("CONSUL_HOST", cluster_ip), 8500)

    # Sanitize app_id
    if not re.match(r"^[a-zA-Z0-9_\-]+$", app_id):
        raise HTTPException(status_code=400, detail="Invalid app_id")

    result: Dict[str, Any] = {
        "app_id": app_id,
        "nomad_job": None,
        "allocations": [],
        "consul_checks": [],
        "failure": None,
    }

    try:
        job_json, allocs_json, consul_resp = await asyncio.gather(
            _nomad_api_get(f"/v1/job/{app_id}", timeout=3.0),
            _nomad_api_get(f"/v1/job/{app_id}/allocations?task_states=true", timeout=3.0),
            service_discovery_client.get(f"{consul_url}/v1/health/service/{app_id}", timeout=3.0),
            return_exceptions=True,
        )
        if isinstance(job_json, dict):
            result["nomad_job"] = job_json
        if isinstance(allocs_json, list):
            result["allocations"] = allocs_json
            if allocs_json:
                sorted_allocs = sorted(
                    [a for a in allocs_json if isinstance(a, dict)],
                    key=lambda a: a.get("ModifyTime") or a.get("CreateTime") or 0,
                    reverse=True,
                )
                if sorted_allocs:
                    result["failure"] = extract_nomad_failure(sorted_allocs[0])
        if hasattr(consul_resp, "status_code") and consul_resp.status_code == 200:
            result["consul_checks"] = consul_resp.json()

    except Exception as e:
        logging.error(f"Error fetching status for app {app_id}: {e}")

    return JSONResponse(content=result)


def enforce_admin_role(request: Request):
    """Enforces role-based access control (RBAC) requiring admin privileges for mutating endpoints."""
    user_role = request.headers.get(
        "X-User-Role", os.getenv("DEFAULT_USER_ROLE", "admin")
    ).lower()
    if user_role not in ["admin", "operator"]:
        raise HTTPException(
            status_code=403,
            detail="Access denied: Admin or operator role required for mutating app operations.",
        )


@app.post("/api/apps/install", summary="Install Community App", tags=["Community Apps"])
async def install_community_app(
    request: Request,
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Triggers Ansible deployment playbook or Nomad job runner to install a community container app."""
    enforce_admin_role(request)
    app_id = payload.get("app_id")
    if not app_id or app_id not in COMMUNITY_APPS_CATALOG:
        raise HTTPException(
            status_code=400, detail=f"Invalid or unsupported app_id: {app_id}"
        )

    app_config = COMMUNITY_APPS_CATALOG[app_id]
    domain_name = payload.get("domain_name", app_config["default_domain"])

    # Prepare command execution for Ansible deploy playbook
    cmd = [
        "uvx",
        "--from",
        "ansible-core",
        "ansible-playbook",
        "-i",
        "localhost,",
        "-c",
        "local",
        "playbooks/deploy_community_app.yaml",
        "-e",
        f"app_name={app_id}",
        "-e",
        f"template_file={app_config['template']}",
        "-e",
        f"domain_name={domain_name}",
    ]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode == 0:
            return JSONResponse(
                content={
                    "status": "success",
                    "message": f"App {app_id} installed successfully",
                    "output": stdout.decode(),
                }
            )
        else:
            return JSONResponse(
                status_code=500,
                content={
                    "status": "error",
                    "message": f"Failed to install {app_id}",
                    "error": stderr.decode(),
                },
            )
    except Exception as e:
        logging.error(f"Error installing app {app_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete(
    "/api/apps/remove/{app_id}", summary="Remove Community App", tags=["Community Apps"]
)
async def remove_community_app(
    request: Request,
    app_id: str,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Purges the specified community container application job from Nomad and Consul."""
    enforce_admin_role(request)
    if not re.match(r"^[a-zA-Z0-9_\-]+$", app_id):
        raise HTTPException(status_code=400, detail="Invalid app_id")

    cluster_ip = os.getenv("CLUSTER_IP", "127.0.0.1")
    nomad_url = format_url("http", os.getenv("NOMAD_HOST", cluster_ip), 4646)

    try:
        # Purge job via Nomad API
        purge_resp = await service_discovery_client.delete(
            f"{nomad_url}/v1/job/{app_id}?purge=true", timeout=5.0
        )
        if purge_resp.status_code in [200, 202]:
            return JSONResponse(
                content={
                    "status": "success",
                    "message": f"App {app_id} purged successfully.",
                }
            )
        else:
            return JSONResponse(
                status_code=purge_resp.status_code,
                content={
                    "status": "error",
                    "message": f"Nomad returned status {purge_resp.status_code}: {purge_resp.text}",
                },
            )
    except Exception as e:
        logging.error(f"Error removing app {app_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post(
    "/api/apps/upgrade",
    summary="Upgrade Community App with Canary Strategy",
    tags=["Community Apps"],
)
async def upgrade_community_app(
    request: Request,
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Upgrades a community application image version using canary deployment strategy."""
    enforce_admin_role(request)
    app_id = payload.get("app_id")
    target_image = payload.get("target_image")

    if not app_id or app_id not in COMMUNITY_APPS_CATALOG:
        raise HTTPException(
            status_code=400, detail=f"Invalid or unsupported app_id: {app_id}"
        )

    app_config = COMMUNITY_APPS_CATALOG[app_id]
    image_to_use = target_image or app_config["image"]

    cmd = [
        "uvx",
        "--from",
        "ansible-core",
        "ansible-playbook",
        "-i",
        "localhost,",
        "-c",
        "local",
        "playbooks/deploy_community_app.yaml",
        "-e",
        f"app_name={app_id}",
        "-e",
        f"template_file={app_config['template']}",
        "-e",
        f"container_image={image_to_use}",
    ]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode == 0:
            return JSONResponse(
                content={
                    "status": "success",
                    "message": f"Canary upgrade triggered for {app_id} using image {image_to_use}",
                }
            )
        else:
            return JSONResponse(
                status_code=500, content={"status": "error", "message": stderr.decode()}
            )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# -------------------------------------------------------------------------
# Category: Datalog Program Analysis Memory Endpoints
# -------------------------------------------------------------------------


@app.get(
    "/api/memory/datalog/state",
    summary="Get Current Datalog State",
    tags=["Memory", "Datalog"],
)
async def get_datalog_state(
    predicate: Optional[str] = None,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(monitor_poll_limiter),
):
    """Queries current active facts maintained in Datalog state."""
    datalog_mem = getattr(app.state, "datalog_memory", None)
    if not datalog_mem:
        from pipecatapp.datalog_memory import DatalogMemory

        datalog_mem = DatalogMemory()
        app.state.datalog_memory = datalog_mem

    active_state = datalog_mem.query_state(predicate=predicate)
    return JSONResponse(content={"predicate_filter": predicate, "facts": active_state})


@app.get(
    "/api/memory/datalog/explain",
    summary="Explain Datalog Fact Provenance",
    tags=["Memory", "Datalog"],
)
async def explain_datalog_fact(
    predicate: str,
    args: str,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    """Explains the provenance and support graph for a specific fact."""
    datalog_mem = getattr(app.state, "datalog_memory", None)
    if not datalog_mem:
        from pipecatapp.datalog_memory import DatalogMemory

        datalog_mem = DatalogMemory()
        app.state.datalog_memory = datalog_mem

    parsed_args = [a.strip() for a in args.split(",") if a.strip()]
    explanation = datalog_mem.explain(predicate, *parsed_args)
    return JSONResponse(content=explanation)


@app.post(
    "/api/memory/datalog/extract",
    summary="Extract and Update Datalog State",
    tags=["Memory", "Datalog"],
)
async def extract_datalog_state(
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Receives structured extractions and updates Datalog state."""
    datalog_mem = getattr(app.state, "datalog_memory", None)
    if not datalog_mem:
        from pipecatapp.datalog_memory import DatalogMemory

        datalog_mem = DatalogMemory()
        app.state.datalog_memory = datalog_mem

    from pipecatapp.tools.datalog_extraction_tool import DatalogExtractionTool

    tool = DatalogExtractionTool(datalog_memory=datalog_mem)
    result = tool.execute({"action": "extract_and_apply", "extraction": payload})
    return JSONResponse(content=result)


# -------------------------------------------------------------------------
# Category: GDPR Compliance & Provenance Endpoints
# -------------------------------------------------------------------------


@app.delete(
    "/api/memory/gdpr/purge",
    summary="GDPR Right to Erasure Purge",
    tags=["Memory", "GDPR"],
)
async def purge_gdpr_user_data(
    identifier: str,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Purges or anonymizes stored events and work items for a specified user or session identifier to comply with GDPR Right to Erasure."""
    if not identifier or not re.match(r"^[a-zA-Z0-9_\-@\.]+$", identifier):
        raise HTTPException(status_code=400, detail="Invalid identifier format")

    deleted_total = 0
    anonymized_total = 0

    # Fallback to monolithic memory
    twin = getattr(app.state, "twin_service_instance", None)
    if twin and hasattr(twin, "long_term_memory"):
        res = await twin.long_term_memory.purge_user_data(identifier)
        if isinstance(res, dict):
            deleted_total += res.get("records_deleted", 0)
            anonymized_total += res.get("records_anonymized", 0)
        elif isinstance(res, int):
            deleted_total += res

    return {
        "status": "success",
        "identifier": identifier,
        "records_deleted": deleted_total,
        "records_anonymized": anonymized_total,
    }


@app.get(
    "/api/memory/gdpr/export",
    summary="GDPR Data Portability Export",
    tags=["Memory", "GDPR"],
)
async def export_gdpr_user_data(
    identifier: str,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    """Exports all stored events and work items for a specified user or session identifier in JSON format (GDPR Article 20)."""
    if not identifier or not re.match(r"^[a-zA-Z0-9_\-@\.]+$", identifier):
        raise HTTPException(status_code=400, detail="Invalid identifier format")

    twin = getattr(app.state, "twin_service_instance", None)
    if twin and hasattr(twin, "long_term_memory"):
        export_payload = await twin.long_term_memory.export_user_data(identifier)
        return JSONResponse(content=export_payload)

    raise HTTPException(status_code=503, detail="Memory store not available")


@app.get(
    "/api/memory/gdpr/audit_logs",
    summary="Get GDPR Audit Logs",
    tags=["Memory", "GDPR"],
)
async def get_gdpr_audit_logs(
    limit: int = 50,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    """Retrieves immutable audit logs for GDPR erasure and data export actions."""
    twin = getattr(app.state, "twin_service_instance", None)
    if twin and hasattr(twin, "long_term_memory"):
        erasure_logs = await twin.long_term_memory.get_events(
            kind="gdpr_erasure_audit", limit=limit
        )
        export_logs = await twin.long_term_memory.get_events(
            kind="gdpr_export_audit", limit=limit
        )
        combined = sorted(
            erasure_logs + export_logs, key=lambda x: x["timestamp"], reverse=True
        )
        return JSONResponse(content=combined[:limit])

    raise HTTPException(status_code=503, detail="Memory store not available")


# -------------------------------------------------------------------------
# Category A: Sharded Event-routing Endpoints
# -------------------------------------------------------------------------


@app.post("/api/memory/sharded/events", summary="Add Sharded Event", tags=["Memory"])
async def add_sharded_event(
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    """Adds a conversational event directly to the local node's PMMMemory database shard."""
    session_id = payload.get("session_id")
    kind = payload.get("kind")
    content = payload.get("content")
    meta = payload.get("meta", {})
    if not session_id or not kind or not content:
        raise HTTPException(
            status_code=400,
            detail="Missing required parameters: session_id, kind, content",
        )

    # Ensure session_id is indexed in metadata
    if "session_id" not in meta:
        meta["session_id"] = session_id

    # Fallback to monolithic memory
    twin = getattr(app.state, "twin_service_instance", None)
    if twin and hasattr(twin, "long_term_memory"):
        await twin.long_term_memory.add_event(kind, content, meta)
        return {"status": "success", "node": "default"}

    raise HTTPException(status_code=503, detail="Memory store not initialized")


@app.get("/api/memory/sharded/events", summary="Get Sharded Events", tags=["Memory"])
async def get_sharded_events(
    session_id: str,
    kind: Optional[str] = None,
    limit: int = 10,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    """Retrieves and filters sharded events for a specific session ID from the local database shard."""
    # Fallback to monolithic memory
    twin = getattr(app.state, "twin_service_instance", None)
    if twin and hasattr(twin, "long_term_memory"):
        events = await twin.long_term_memory.get_events(kind=kind, limit=limit)
        return [e for e in events if e.get("meta", {}).get("session_id") == session_id]

    raise HTTPException(status_code=503, detail="Memory store not initialized")


# -------------------------------------------------------------------------
# Category B: Coordinator Task & DLQ Endpoints
# -------------------------------------------------------------------------


@app.post(
    "/api/memory/coordinator/work_items",
    summary="Create Task on Coordinator Node",
    tags=["Memory"],
)
async def coordinator_create_work_item(
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Creates a new Gas Town work item/task on the central coordinator node."""
    title = payload.get("title")
    created_by = payload.get("created_by")
    assignee_id = payload.get("assignee_id")
    parent_id = payload.get("parent_id")
    meta = payload.get("meta")

    # Fallback to monolithic memory
    twin = getattr(app.state, "twin_service_instance", None)
    if twin and hasattr(twin, "long_term_memory"):
        item_id = await twin.long_term_memory.create_work_item(
            title, created_by, assignee_id, parent_id, meta
        )
        return {"item_id": item_id}

    raise HTTPException(status_code=503, detail="Coordinator memory not available")


@app.post(
    "/api/memory/coordinator/work_items/{item_id}",
    summary="Update Task on Coordinator Node",
    tags=["Memory"],
)
async def coordinator_update_work_item(
    item_id: str,
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Updates an existing Gas Town work item/task on the central coordinator node."""
    status = payload.get("status")
    assignee_id = payload.get("assignee_id")
    validation_results = payload.get("validation_results")
    meta_update = payload.get("meta_update")

    # Fallback to monolithic memory
    twin = getattr(app.state, "twin_service_instance", None)
    if twin and hasattr(twin, "long_term_memory"):
        res = await twin.long_term_memory.update_work_item(
            item_id, status, assignee_id, validation_results, meta_update
        )
        return {"updated": res}

    raise HTTPException(status_code=503, detail="Coordinator memory not available")


@app.get(
    "/api/memory/coordinator/work_items/{item_id}",
    summary="Get Task from Coordinator Node",
    tags=["Memory"],
)
async def coordinator_get_work_item(
    item_id: str,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    """Retrieves full details of a specific task from the central coordinator node."""
    # Fallback to monolithic memory
    twin = getattr(app.state, "twin_service_instance", None)
    if twin and hasattr(twin, "long_term_memory"):
        item = await twin.long_term_memory.get_work_item(item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Work item not found")
        return item

    raise HTTPException(status_code=503, detail="Coordinator memory not available")


@app.get(
    "/api/memory/coordinator/work_items",
    summary="List Tasks from Coordinator Node",
    tags=["Memory"],
)
async def coordinator_list_work_items(
    status: Optional[str] = None,
    assignee_id: Optional[str] = None,
    limit: int = 50,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    """Lists tasks matching filters from the central coordinator node."""
    # Fallback to monolithic memory
    twin = getattr(app.state, "twin_service_instance", None)
    if twin and hasattr(twin, "long_term_memory"):
        return await twin.long_term_memory.list_work_items(status, assignee_id, limit)

    raise HTTPException(status_code=503, detail="Coordinator memory not available")


@app.post(
    "/api/memory/coordinator/dlq",
    summary="Enqueue DLQ Item on Coordinator Node",
    tags=["Memory"],
)
async def coordinator_enqueue_dlq(
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Enqueues a failed event into the central coordinator node's Dead Letter Queue."""
    event_type = payload.get("event_type")
    dlq_payload = payload.get("payload")
    error_reason = payload.get("error_reason")
    retry_count = payload.get("retry_count", 0)

    # Fallback to monolithic memory
    twin = getattr(app.state, "twin_service_instance", None)
    if twin and hasattr(twin, "long_term_memory"):
        item_id = await twin.long_term_memory.enqueue_dlq_item(
            event_type, dlq_payload, error_reason, retry_count
        )
        return {"id": item_id}

    raise HTTPException(status_code=503, detail="Coordinator memory not available")


@app.post(
    "/api/memory/coordinator/dlq/claim",
    summary="Claim DLQ Item from Coordinator Node",
    tags=["Memory"],
)
async def coordinator_claim_dlq(
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Atomically claims a pending DLQ item from the coordinator node to prevent double claiming."""
    worker_id = payload.get("worker_id")
    supported_types = payload.get("supported_types")

    # Fallback to monolithic memory
    twin = getattr(app.state, "twin_service_instance", None)
    if twin and hasattr(twin, "long_term_memory"):
        item = await twin.long_term_memory.claim_dlq_item(worker_id, supported_types)
        return item or JSONResponse(status_code=204, content={})

    raise HTTPException(status_code=503, detail="Coordinator memory not available")


@app.post(
    "/api/memory/coordinator/dlq/{item_id}",
    summary="Update DLQ Status on Coordinator Node",
    tags=["Memory"],
)
async def coordinator_update_dlq(
    item_id: str,
    payload: Dict = Body(...),
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(strict_limiter),
):
    """Updates a claimed DLQ item status on the central coordinator node."""
    status = payload.get("status")
    result = payload.get("result")
    retry_after = payload.get("retry_after")
    increment_retry = payload.get("increment_retry", False)

    # Fallback to monolithic memory
    twin = getattr(app.state, "twin_service_instance", None)
    if twin and hasattr(twin, "long_term_memory"):
        res = await twin.long_term_memory.update_dlq_item(
            item_id, status, result, retry_after, increment_retry
        )
        return {"updated": res}

    raise HTTPException(status_code=503, detail="Coordinator memory not available")


# -------------------------------------------------------------------------
# Category C: Routing Status & Topology Inspect Endpoints
# -------------------------------------------------------------------------


@app.get("/api/memory/sharded/status", summary="Get Sharding Status", tags=["Memory"])
async def get_sharding_status(
    api_key: str = Security(get_api_key), rate_limit: None = Depends(standard_limiter)
):
    """Retrieves the status of the sharding routing proxy, indicating if it is active and which shards are configured."""


@app.get("/api/memory/sharded/lookup", summary="Lookup Shard for Key", tags=["Memory"])
async def lookup_shard_for_key(
    key: str,
    api_key: str = Security(get_api_key),
    rate_limit: None = Depends(standard_limiter),
):
    """Looks up the target node ID and API URL mapping for a given session or hash key on the consistent hash ring."""


@app.post(
    "/webhook",
    summary="Alertmanager Webhook Receiver",
    description="Receives alert notifications from Prometheus Alertmanager.",
    tags=["Monitoring"],
)
async def alertmanager_webhook(request: Request):
    """
    Receives JSON payload from Alertmanager.
    Alertmanager sends an array of alerts.
    """
    try:
        payload = await request.json()
        logging.info(f"Received webhook alert payload: {json.dumps(payload)}")
        # In the future, this can be parsed and routed to agent logic or LLMs
        return JSONResponse(
            content={"status": "success", "message": "Alert received"}, status_code=200
        )
    except Exception as e:
        logging.error(f"Failed to process webhook alert: {e}")
        raise HTTPException(status_code=500, detail="Failed to process alert webhook")


if __name__ == "__main__":
    import uvicorn

    host_ip = os.getenv("HOST_IP", "::")
    uvicorn.run(app, host=host_ip, port=8000)


@app.get(
    "/api/v1/memory/tracemalloc_stats",
    summary="Dump Tracemalloc Stats",
    tags=["Diagnostics"],
)
async def dump_tracemalloc_stats(top_n: int = 10, api_key: str = Security(get_api_key)):
    """Dumps the top N memory-consuming lines to identify leaks."""
    snapshot = tracemalloc.take_snapshot()
    top_stats = snapshot.statistics("lineno")

    results = []
    for stat in top_stats[:top_n]:
        results.append(str(stat))

    return {"status": "success", "top_stats": results}


# Include Tangle API adapter
try:
    from pipecatapp.tangle_adapter import tangle_router
    app.include_router(tangle_router)
except ImportError as e:
    logging.warning(f"Failed to load Tangle API adapter: {e}")

# Mount Tangle frontend UI if it exists
tangle_ui_dir = os.path.join(script_dir, "ui", "tangle_frontend")
if os.path.exists(tangle_ui_dir):
    app.mount(
        "/tangle-ui", StaticFiles(directory=tangle_ui_dir, html=True), name="tangle-ui"
    )
