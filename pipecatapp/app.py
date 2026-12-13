import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineTask
from pipecat.pipeline.worker import ProcessorUnusablePolicy
from pipecat.services.openai.llm import OpenAILLMService
try:
    from pipecat.transports.local.audio import LocalAudioTransport, LocalAudioTransportParams
    HAS_LOCAL_AUDIO = True
except (ImportError, Exception):
    LocalAudioTransport = None
    LocalAudioTransportParams = None
    HAS_LOCAL_AUDIO = False

# Import components from newly refactored modules to maintain backward compatibility and for use in this file
from pipecatapp.core.audio_setup import find_workable_audio_input_device
from pipecatapp.core.config import load_config_from_consul
from pipecatapp.core.service_discovery import discover_main_llm_service, discover_services
from pipecatapp.core.twin import TwinService, session_locks
from pipecatapp.pipeline.processors import (
    AudioFileFrame,
    BenchmarkCollector,
    TextMessageInjector,
    UILogger,
    WebsocketAudioStreamer,
)

from pipecatapp.api_keys import initialize_api_keys
from pipecatapp.gossip_discovery import gossip_registry
from pipecatapp.local_world_model import LocalWorldModel
from pipecatapp.mqtt_world_model_client import MQTTWorldModelClient
from pipecatapp.secret_manager import secret_manager
from pipecatapp.security import redact_sensitive_data
import pipecatapp.web_server
from pipecatapp.web_server import approval_queue, text_message_queue
from pipecatapp.workflow.runner import WorkflowRunner


# -----------------------
# Logging -> web UI bridge
# -----------------------
# Suppress noisy HTTP poll log lines in terminal
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

class WebSocketLogHandler(logging.Handler):
    """A logging handler that forwards records to a WebSocket connection.

    This class allows the application's logs to be streamed in real-time
    to a web-based user interface.
    """
    def __init__(self):
        super().__init__()
        self._last_msg = None
        self._last_time = 0.0

    def emit(self, record):
        """Formats the log record and broadcasts it to WebSocket clients."""
        # Filter out noisy internal health checks / polling logs from web terminal
        if record.name in ("httpx", "httpcore"):
            return
        msg = record.getMessage()
        if "/health" in msg or "/api/status" in msg or "/api/workflows/active" in msg:
            return

        log_entry = self.format(record)
        log_entry = redact_sensitive_data(log_entry)

        # Debounce identical duplicate log emissions within 0.1s
        now = time.time()
        if log_entry == self._last_msg and (now - self._last_time) < 0.1:
            return
        self._last_msg = log_entry
        self._last_time = now

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(pipecatapp.web_server.manager.broadcast(json.dumps({"type": "log", "data": log_entry})))
        except RuntimeError:
            pass
        except Exception:
            # A logging handler must never raise: broadcasting to a broken
            # WebSocket manager would otherwise corrupt unrelated error paths
            # (e.g. an except block whose logging.error re-triggers this).
            self.handleError(record)

logger = logging.getLogger()
if not any(isinstance(h, WebSocketLogHandler) for h in logger.handlers):
    logger.addHandler(WebSocketLogHandler())

# Global variable to hold the background task
agent_task = None

async def run_agent():
    """The main entry point for the conversational AI application logic."""
    logging.info("Starting agent background task...")
    # Yield control immediately to allow web server to start and pass healthcheck
    await asyncio.sleep(0.1)

    # Security: Initialize SecretManager and scrub environment
    sensitive_keys = {
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "DEEPSEEK_API_KEY",
        "GROQ_API_KEY",
        "PIPECAT_API_KEYS",
        "PIECAT_API_KEYS",
        "CONSUL_HTTP_TOKEN"
    }
    secret_manager.initialize_from_env(sensitive_keys)

    api_keys_str = secret_manager.get_secret("PIPECAT_API_KEYS") or secret_manager.get_secret("PIECAT_API_KEYS")
    if api_keys_str:
        hashed_keys = [key.strip() for key in api_keys_str.split(',')]
        initialize_api_keys(hashed_keys)
        logging.info(f"Initialized with {len(hashed_keys)} API key(s).")
    else:
        logging.warning("No API keys found in PIPECAT_API_KEYS.")

    pipecatapp.web_server.app.state.is_ready = False
    pipecatapp.web_server.app.state.twin_service_instance = None

    world_model_mode = os.getenv("WORLD_MODEL_MODE", "distributed")
    if world_model_mode == "local":
        world_model = LocalWorldModel()
    else:
        world_model = MQTTWorldModelClient()
    pipecatapp.web_server.app.state.world_model = world_model

    consul_host = os.getenv("CONSUL_HOST", os.getenv("CLUSTER_IP", "127.0.0.1"))
    consul_port = int(os.getenv("CONSUL_PORT", 8500))

    app_config = {}
    for attempt in range(5):
        try:
            app_config = await load_config_from_consul(consul_host, consul_port)
            if app_config:
                break
        except Exception as e:
            logging.warning(f"Attempt {attempt + 1}/5 to load config from Consul failed: {e}")
        await asyncio.sleep(2)

    if not app_config:
        logging.warning("Consul config unavailable or empty. Proceeding with environment defaults.")
        app_config = {}

    app_config['consul_host'] = consul_host
    app_config['consul_port'] = consul_port

    audio_device_index = find_workable_audio_input_device()

    env_service_names = os.getenv("LLAMA_API_SERVICE_NAME")
    if env_service_names:
        main_llm_service_names = [s.strip() for s in env_service_names.split(",") if s.strip()]
    else:
        main_llm_service_names = [app_config.get("llama_api_service_name", "llamacpp-rpc-api")]

    from pipecatapp.net_utils import format_url
    consul_http_addr = format_url("http", consul_host, consul_port)
    run_local_llm = os.getenv("RUN_LOCAL_LLM", "false").lower() == "true"
    llm_provider = os.getenv("LLM_PROVIDER", "local")
    llm_api_key = "dummy"
    llm_model = "dummy"
    llm_base_url = ""

    if run_local_llm:
        from pipecatapp.local_llm import LocalLLMService
        model_path = os.getenv("LOCAL_LLM_MODEL_PATH", "/opt/nomad/models/llama-2-7b-chat.gguf")
        llm = LocalLLMService(model_path=model_path)
        llm_base_url = "local"
    else:
        if llm_provider == "groq":
            llm_base_url = "https://api.groq.com/openai/v1"
            llm_api_key = secret_manager.get_secret("GROQ_API_KEY", "")
            llm_model = os.getenv("LLM_MODEL", "llama3-70b-8192")
        elif llm_provider == "deepseek":
            llm_base_url = "https://api.deepseek.com"
            llm_api_key = secret_manager.get_secret("DEEPSEEK_API_KEY", "")
            llm_model = os.getenv("LLM_MODEL", "deepseek-chat")
        elif llm_provider == "openai":
            llm_base_url = "https://api.openai.com/v1"
            llm_api_key = secret_manager.get_secret("OPENAI_API_KEY", "")
            llm_model = os.getenv("LLM_MODEL", "gpt-4o")
        else:
            explicit_llm_url = os.getenv("LLAMA_API_BASE_URL")
            if explicit_llm_url and "localhost" in explicit_llm_url:
                 llm_base_url = explicit_llm_url
            else:
                 llm_base_url = await discover_services(main_llm_service_names, consul_http_addr)

        llm = OpenAILLMService(base_url=llm_base_url, api_key=llm_api_key, model=llm_model)

    runner = PipelineRunner()
    from pipecatapp.services.vision import YOLOv8Detector, initialize_vision_detector
    vision_detector = initialize_vision_detector(app_config)

    if isinstance(vision_detector, YOLOv8Detector):
        vision_detector.set_connection_check_callback(lambda: len(pipecatapp.web_server.manager.active_connections) > 0)

    if app_config.get("debug_mode", False):
        logging.getLogger().setLevel(logging.DEBUG)
    if app_config.get("approval_mode", False):
        logging.info("Approval mode enabled.")

    tts = None
    websocket_streamer = None

    try:
        tts_voices = app_config.get("tts_voices", [])
        if tts_voices:
            from pipecatapp.services.tts import KokoroTTSService, PiperTTSService
            first_voice = tts_voices[0]
            if first_voice["name"].startswith("kokoro"):
                tts = KokoroTTSService(model_path="")
            else:
                model_path = f"/opt/nomad/models/tts/{first_voice['model']}"
                tts = PiperTTSService(model_path=model_path)
            websocket_streamer = WebsocketAudioStreamer(sample_rate=tts.sample_rate)
        else:
            logging.warning("TTS voices not configured in Consul. Audio output will be disabled.")
    except Exception as e:
        logging.error(f"Failed to initialize TTS services: {e}")

    await asyncio.sleep(0.05)
    twin = TwinService(
        llm=llm,
        vision_detector=vision_detector,
        runner=runner,
        app_config=app_config,
        approval_queue=approval_queue,
        llm_base_url=llm_base_url,
        tts_service=tts
    )
    pipecatapp.web_server.app.state.twin_service_instance = twin

    from pipecatapp.task_supervisor import TaskSupervisor
    task_supervisor = TaskSupervisor(twin)
    twin.task_supervisor = task_supervisor
    asyncio.create_task(task_supervisor.start())

    pipecatapp.web_server.app.state.is_ready = True
    logging.info("Application is fully initialized and ready.")

    text_injector = TextMessageInjector(text_message_queue)
    pipeline_steps = []

    enable_local_audio = os.getenv("ENABLE_LOCAL_AUDIO", "false").lower() == "true"
    if enable_local_audio and audio_device_index is not None and HAS_LOCAL_AUDIO:
        logging.info("Audio device detected. Starting audio pipeline.")
        transport_params = LocalAudioTransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            audio_in_device_index=audio_device_index,
            audio_in_sample_rate=16000,
            audio_out_sample_rate=16000,
        )
        transport = LocalAudioTransport(transport_params)

        stt = None
        stt_service_name = app_config.get("stt_service") or os.getenv("STT_SERVICE", "faster-whisper")
        try:
            if stt_service_name == "faster-whisper":
                stt_provider = app_config.get("active_stt_provider", "faster-whisper")
                if stt_provider == "wyoming":
                    from pipecatapp.services.stt import WyomingSTTService
                    host = app_config.get("wyoming_host", "localhost")
                    port = int(app_config.get("wyoming_port", 10300))
                    stt = WyomingSTTService(host=host, port=port)
                else:
                    from pipecatapp.services.stt import FasterWhisperSTTService
                    stt_model_name = app_config.get("active_stt_model_name", "tiny.en")
                    if stt_model_name.startswith(f"{stt_provider}-"):
                        stt_model_name = stt_model_name[len(stt_provider) + 1:]
                    if stt_provider == "faster-whisper" and "-en" in stt_model_name:
                        stt_model_name = stt_model_name.replace("-en", ".en")
                    model_path = f"/opt/nomad/models/stt/{stt_provider}/{stt_model_name}"
                    stt = FasterWhisperSTTService(model_path=model_path, sample_rate=16000)
            elif stt_service_name == "groq":
                from pipecatapp.services.stt import GroqSTTService
                groq_key = secret_manager.get_secret("GROQ_API_KEY")
                stt = GroqSTTService(api_key=groq_key)
            else:
                logging.warning(f"STT_SERVICE '{stt_service_name}' not recognized. Audio input disabled.")
        except Exception as e:
            logging.warning(f"Failed to initialize STT service '{stt_service_name}': {e}. Falling back to text mode.")
            stt = None

        if stt:
            pipeline_steps.extend([
                transport.input(),
                stt,
                text_injector,
                UILogger(sender="user"),
                twin,
                UILogger(sender="agent")
            ])
            if tts:
                 pipeline_steps.append(tts)
                 if websocket_streamer:
                     pipeline_steps.append(websocket_streamer)
            pipeline_steps.append(transport.output())
        else:
            pipeline_steps.extend([text_injector, UILogger(sender="user"), twin, UILogger(sender="agent")])
            if tts:
                 pipeline_steps.append(tts)
                 if websocket_streamer:
                     pipeline_steps.append(websocket_streamer)
    else:
        if audio_device_index is not None and not HAS_LOCAL_AUDIO:
            logging.warning("Audio device found, but local audio transport (pyaudio) is not available. Starting in headless mode.")
        else:
            logging.warning("No audio device found. Starting in headless mode.")
        pipeline_steps.extend([text_injector, UILogger(sender="user"), twin, UILogger(sender="agent")])
        if tts:
             pipeline_steps.append(tts)
             if websocket_streamer:
                 pipeline_steps.append(websocket_streamer)

    if app_config.get("benchmark_mode", False):
        pipeline_steps.insert(1, BenchmarkCollector())

    main_pipeline = Pipeline(pipeline_steps)
    main_task = PipelineTask(
        main_pipeline,
        cancel_on_idle_timeout=False,
        cancel_runner_on_idle_timeout=False,
        idle_timeout_secs=None,
        processor_unusable_policy=ProcessorUnusablePolicy.CONTINUE,
    )
    vision_pipeline = Pipeline([vision_detector])
    vision_task = PipelineTask(
        vision_pipeline,
        cancel_on_idle_timeout=False,
        cancel_runner_on_idle_timeout=False,
        idle_timeout_secs=None,
        processor_unusable_policy=ProcessorUnusablePolicy.CONTINUE,
    )
    text_injector.start_listening()

    vision_runner = PipelineRunner()
    try:
        await asyncio.gather(
            runner.run(main_task),
            vision_runner.run(vision_task)
        )
    except asyncio.CancelledError:
        logging.info("Pipeline runner was cancelled.")
        raise
    except Exception as e:
        logging.error(f"Pipeline runner encountered unexpected error: {e}", exc_info=True)
        raise

async def supervised_agent_loop():
    """Supervisor loop that keeps the conversational pipeline permanently active."""
    while True:
        try:
            logging.info("Starting conversational pipeline runner...")
            await run_agent()
            logging.warning("Pipeline runner finished unexpectedly. Restarting in 3 seconds...")
        except asyncio.CancelledError:
            logging.info("Supervised agent loop received cancellation.")
            break
        except Exception as e:
            logging.error(f"Agent loop crashed with error: {e}. Restarting in 3 seconds...", exc_info=True)
        await asyncio.sleep(3)

@asynccontextmanager
async def lifespan(app: FastAPI):
    global agent_task
    await gossip_registry.start()

    vault_path = os.getenv("OBSIDIAN_VAULT_PATH")
    gardener = None
    if vault_path:
        from pipecatapp.services.obsidian_gardener import ObsidianGardener
        gardener = ObsidianGardener(vault_path=vault_path, workflow_runner_class=WorkflowRunner)
        gardener.start()

    agent_task = asyncio.create_task(supervised_agent_loop(), name="pipecat_agent_loop")
    asyncio.create_task(pipecatapp.web_server.discover_ouroboros_members(), name="ouroboros_discovery")

    yield

    await gossip_registry.stop()
    if gardener:
        gardener.stop()
    if agent_task:
        agent_task.cancel()
        try:
            await agent_task
        except asyncio.CancelledError:
            pass

if __name__ == "__main__":
    web_port = int(os.getenv("WEB_PORT", os.getenv("PORT", os.getenv("NOMAD_PORT_http", 8000))))
    gossip_registry.register_service("pipecatapp", web_port)
    pipecatapp.web_server.app.router.lifespan_context = lifespan

    ssl_keyfile = os.getenv("SSL_KEYFILE")
    ssl_certfile = os.getenv("SSL_CERTFILE")

    use_ssl = False
    if ssl_keyfile and ssl_certfile and os.path.exists(ssl_keyfile) and os.path.exists(ssl_certfile):
        try:
            with open(ssl_certfile, "r") as f:
                cert_content = f.read()
            with open(ssl_keyfile, "r") as f:
                key_content = f.read()
            if "BEGIN CERTIFICATE" in cert_content and ("BEGIN PRIVATE KEY" in key_content or "BEGIN RSA PRIVATE KEY" in key_content):
                use_ssl = True
            else:
                logger.warning("SSL files found but contain placeholder or invalid PEM content. Falling back to plain HTTP.")
        except Exception as e:
            logger.warning(f"Error checking SSL certificates, falling back to HTTP: {e}")

    if use_ssl:
        uvicorn.run(pipecatapp.web_server.app, host="0.0.0.0", port=web_port, log_level="info", ssl_keyfile=ssl_keyfile, ssl_certfile=ssl_certfile)
    else:
        uvicorn.run(pipecatapp.web_server.app, host="0.0.0.0", port=web_port, log_level="info")
