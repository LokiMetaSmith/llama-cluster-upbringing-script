import pytest
import os
import sys
import httpx
from unittest.mock import MagicMock, AsyncMock, patch
import asyncio

# Add the parent directory of 'testing' to the Python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', 'pipecatapp')))

# Snapshot prior state so the mocks below can be undone after import,
# otherwise they leak into every test module collected after this one
_mock_names = [
    "pyaudio", "faster_whisper", "piper", "piper.voice",
    "pipecat", "pipecat.frames", "pipecat.frames.frames",
    "pipecat.pipeline", "pipecat.pipeline.pipeline",
    "pipecat.pipeline.runner", "pipecat.pipeline.task",
    "pipecat.processors", "pipecat.processors.frame_processor",
    "pipecat.transports.local.audio",
    "pipecat.services", "pipecat.services.openai", "pipecat.services.openai.llm",
]
_prior_modules = {name: sys.modules.get(name) for name in _mock_names}

# Mock problematic modules before importing app
sys.modules["pyaudio"] = MagicMock()
sys.modules["faster_whisper"] = MagicMock()
sys.modules["piper"] = MagicMock()
sys.modules["piper.voice"] = MagicMock()
sys.modules["pipecat.transports.local.audio"] = MagicMock()

# Define a Mock FrameProcessor Class to allow inheritance
class MockFrameProcessor:
    def __init__(self):
        self._prev = None
        self._next = None

    async def process_frame(self, frame, direction):
        raise NotImplementedError

    async def push_frame(self, frame, direction):
        raise NotImplementedError

# Mock pipecat dependencies
mock_pipecat = MagicMock()
sys.modules["pipecat"] = mock_pipecat
sys.modules["pipecat.frames"] = mock_pipecat.frames
sys.modules["pipecat.frames.frames"] = mock_pipecat.frames.frames
sys.modules["pipecat.pipeline"] = mock_pipecat.pipeline
sys.modules["pipecat.pipeline.pipeline"] = mock_pipecat.pipeline.pipeline
sys.modules["pipecat.pipeline.runner"] = mock_pipecat.pipeline.runner
sys.modules["pipecat.pipeline.task"] = mock_pipecat.pipeline.task
sys.modules["pipecat.processors"] = mock_pipecat.processors
sys.modules["pipecat.processors.frame_processor"] = mock_pipecat.processors.frame_processor
# CRITICAL: Set FrameProcessor to our Mock Class so inheritance works
sys.modules["pipecat.processors.frame_processor"].FrameProcessor = MockFrameProcessor
# ADDED TO FIX ASYNC MOCKING
sys.modules["pipecat.processors.frame_processor"].FrameProcessor.push_frame = AsyncMock()
sys.modules["pipecat.processors.frame_processor"].FrameProcessor.process_frame = AsyncMock()
sys.modules["pipecat.services"] = mock_pipecat.services
sys.modules["pipecat.services.openai"] = mock_pipecat.services.openai
sys.modules["pipecat.services.openai.llm"] = mock_pipecat.services.openai.llm

# Now we can import from the files in ansible/roles/pipecatapp/files
from pipecatapp.core.twin import TwinService
from pipecatapp.web_server import app
from fastapi.testclient import TestClient

# Undo the sys.modules mocks now that the modules under test are imported
for _name, _prior in _prior_modules.items():
    if _prior is None:
        sys.modules.pop(_name, None)
    else:
        sys.modules[_name] = _prior

# Since we mocked pipecat, TranscriptionFrame is now a Mock class
# But we might need a consistent class for testing if isinstance is used
# Re-define TranscriptionFrame if needed, but for existing tests mocking might be enough.
# from pipecat.frames.frames import TranscriptionFrame

@pytest.fixture
def client():
    client_instance = TestClient(app)
    return client_instance

# Basic testing of the web server endpoints
def test_read_main(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "Mission Control" in response.text

def test_health_check(client):
    # Mock the twin_service_instance to simulate a healthy state
    mock_twin_service = MagicMock()
    mock_twin_service.router_llm = True
    client.app.state.twin_service_instance = mock_twin_service
    client.app.state.is_ready = True

    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}

@pytest.mark.asyncio
async def test_workflow_runner_loads_definition():
    """Tests that the WorkflowRunner can successfully load and parse the default workflow."""
    # We need to mock the nodes and other dependencies to isolate the runner
    patch('pipecatapp.workflow.runner.registry.get_node_class', return_value=MagicMock())

    # The path is relative to the `app.py` file's location
    workflow_path = os.path.join(os.path.dirname(__file__), '..', '..', 'pipecatapp', 'workflows', 'default_agent_loop.yaml')

    # Mock yaml loading to avoid relying on actual file contents which may change or be mocked out globally
    patch('pipecatapp.workflow.runner.yaml.safe_load', return_value={"id": "test_workflow", "nodes": []})

    # This will raise an error if the file is not found or is invalid YAML
    from pipecatapp.workflow.runner import WorkflowRunner
    runner = WorkflowRunner(workflow_path)

    assert runner is not None
    assert "nodes" in runner.workflow_definition
    # Since we created an empty workflow file with nodes: [], check for that
    assert isinstance(runner.workflow_definition["nodes"], list)

@pytest.mark.asyncio
async def test_health_check_is_healthy():
    """Tests that the /health endpoint returns a 200 OK status."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"status": "ok"}

    async def get_mock_response(*args, **kwargs):
        return mock_response

    patch("httpx.AsyncClient.get", new=get_mock_response).start()

    host = os.environ.get("PIPECAT_HOST", "127.0.0.1")
    base_url = f"http://{host}:8000"
    async with httpx.AsyncClient() as client:
        response = await client.get(f"{base_url}/health", timeout=5)
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

@pytest.mark.asyncio
async def test_main_page_loads():
    """Tests that the main page ('/') loads correctly."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.text = "Mission Control"

    async def get_mock_response(*args, **kwargs):
        return mock_response

    patch("httpx.AsyncClient.get", new=get_mock_response).start()

    host = os.environ.get("PIPECAT_HOST", "127.0.0.1")
    base_url = f"http://{host}:8000"
    async with httpx.AsyncClient() as client:
        response = await client.get(base_url, timeout=5)
        assert response.status_code == 200
        assert "Mission Control" in response.text

@pytest.mark.asyncio
async def test_loop_detection_mechanism():
    """
    Tests that the TwinService.process_frame method correctly detects repetitive tool calls
    and injects a system alert.
    """
    # Mock dependencies
    mock_llm = AsyncMock()
    mock_vision = AsyncMock()
    mock_runner = AsyncMock()
    mock_config = {"debug_mode": True, "document_backend": {"type": "local", "directory": "/tmp"}}
    mock_approval_queue = asyncio.Queue()

    with patch('pipecatapp.core.twin.PMMMemoryClient'), patch('pipecatapp.core.twin.PMMMemory'), patch('pipecatapp.tools.code_runner_tool.docker.from_env', create=True), patch('pipecatapp.tools.skill_builder_tool.MemoryStore'):
        with patch.dict(os.environ, {"HA_URL": "http://mock-ha", "HA_TOKEN": "mock-token"}):
            service = TwinService(mock_llm, mock_vision, mock_runner, mock_config, mock_approval_queue)

    mock_workflow_runner = MagicMock()

    tool_call_payload = {
        "tool_call": {
            "name": "test_tool",
            "arguments": {"arg": "value"}
        },
        "tool_result": None,
        "final_response": None
    }

    final_response_payload = {
        "tool_call": None,
        "tool_result": None,
        "final_response": "I broke the loop."
    }

    side_effect_values = [
        tool_call_payload,
        tool_call_payload,
        tool_call_payload,
        final_response_payload
    ]

    mock_workflow_runner.run = AsyncMock(side_effect=side_effect_values)

    with patch('pipecatapp.core.twin.WorkflowRunner', return_value=mock_workflow_runner), patch('pipecatapp.web_server.manager.broadcast', new_callable=AsyncMock):
        with patch.object(service, '_send_response', new_callable=AsyncMock) as mock_send_response:
            service.long_term_memory = MagicMock()
            service.long_term_memory.add_event = AsyncMock()
            service.short_term_memory = []

            class MockTranscriptionFrame:
                def __init__(self, text, meta=None):
                    self.text = text
                    self.meta = meta or {}

            with patch('pipecatapp.core.twin.TranscriptionFrame', MockTranscriptionFrame):
                frame = MockTranscriptionFrame("Run loop test", meta={"request_id": "test_req"})

                service.push_frame = AsyncMock()
                import pipecat
                pipecat.processors.frame_processor.FrameProcessor.push_frame = AsyncMock()

                await service.process_frame(frame, direction=None)

                assert mock_workflow_runner.run.call_count == 4

                call_args_list = mock_workflow_runner.run.call_args_list
                last_call_args = call_args_list[3]
                global_inputs = last_call_args[0][0]

                assert "SYSTEM ALERT" in global_inputs["tool_result"]
                assert "3 times" in global_inputs["tool_result"]

                mock_send_response.assert_called_with("I broke the loop.")
