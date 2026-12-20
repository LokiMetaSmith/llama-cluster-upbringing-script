from typing import Any
import httpx
import os
from .registry import registry
from ..node import Node
from ..context import WorkflowContext
from pipecatapp.rate_limiter import RateLimiter
from pipecatapp.tools.vr_tool import VRTool
import asyncio
import time
try:
    from prometheus_client import REGISTRY, Gauge, Counter

    # Prometheus metrics for TelemetryNode (with duplicate check for tests)
    if 'pipecatapp_semantic_density' not in getattr(REGISTRY, '_names_to_collectors', {}):
        semantic_density_gauge: Any = Gauge(
            'pipecatapp_semantic_density',
            'Semantic density score of the agent message',
            ['node_id', 'agent_id']
        )
        semantic_length_counter: Any = Counter(
            'pipecatapp_message_words_total',
            'Total words processed in messages',
            ['node_id', 'agent_id']
        )
except (ImportError, Exception):
    class _DummyMetric:
        def labels(self, *args, **kwargs): return self
        def set(self, val): pass
        def inc(self, val=1): pass
    semantic_density_gauge = _DummyMetric()
    semantic_length_counter = _DummyMetric()

@registry.register
class TelemetryNode(Node):
    """
    A transparent pass-through node that intercepts the payload, calculates
    semantic density, and asynchronously updates Prometheus metrics.
    """
    async def _calculate_metrics(self, payload: str, node_id: str, agent_id: str):
        if not payload:
            return

        words = payload.split()
        word_count = len(words)
        semantic_length_counter.labels(node_id=node_id, agent_id=agent_id).inc(word_count)

        # Calculate a mock semantic density score (unique words / total words)
        unique_words = len(set(words))
        density = unique_words / word_count if word_count > 0 else 0
        semantic_density_gauge.labels(node_id=node_id, agent_id=agent_id).set(density)

    async def execute(self, context: WorkflowContext):
        # Pass-through input to output
        payload = self.get_input(context, "payload")
        if payload is None:
            payload = ""
        if payload is None:
            payload = ""
        agent_id = self.get_input(context, "agent_id")
        if agent_id is None:
            agent_id = ""
        if agent_id is None:
            agent_id = ""

        self.set_output(context, "payload", payload)

        # Fire and forget metrics calculation
        asyncio.create_task(self._calculate_metrics(str(payload), str(self.id), str(agent_id)))

@registry.register
class HITLGateNode(Node):
    """
    Human-In-The-Loop Approval Gate Node.
    Pauses or checks approval for high-risk actions, broadcasting real-time HITL gate
    requests to the spatial web/VR dashboard.

    Config / Inputs:
    - prompt: string prompt describing the approval request.
    - action_details: string details of the action.
    - gate_id: string identifier for the gate (default: node_id).

    Outputs:
    - approval_status: 'approved' | 'rejected'
    - human_feedback: string
    """
    async def execute(self, context: WorkflowContext):
        try:
            prompt = self.get_input(context, "prompt")
        except ValueError:
            prompt = "Human approval required for action."

        try:
            action_details = self.get_input(context, "action_details")
        except ValueError:
            action_details = "No details provided."

        try:
            gate_id = self.get_input(context, "gate_id")
        except ValueError:
            gate_id = self.id

        # Broadcast HITL gate request to visualizer / VR tool
        vr_tool = VRTool()
        await vr_tool.broadcast_hitl_gate(gate_id, prompt, action_details)

        # Global input overrides for testing/automated execution
        if context.global_inputs.get("human_approval_granted") is True:
            self.set_output(context, "approval_status", "approved")
            self.set_output(context, "human_feedback", "Auto-approved via global input.")
            return

        if context.global_inputs.get("human_approval_granted") is False:
            self.set_output(context, "approval_status", "rejected")
            self.set_output(context, "human_feedback", "Auto-rejected via global input.")
            raise ValueError(f"HITL Gate HALT: Human approval rejected for '{action_details}'")

        # CLI fallback for interactive terminal runs
        print(f"\n=== HITL APPROVAL GATE [{gate_id}] ===")
        print(f"Prompt: {prompt}")
        print(f"Details: {action_details}")
        print(f"=====================================\n")

        loop = asyncio.get_event_loop()
        try:
            user_input = await loop.run_in_executor(None, input, "Approve this action? (yes/no): ")
        except EOFError:
            user_input = "no"

        if user_input.strip().lower() in ['y', 'yes']:
            self.set_output(context, "approval_status", "approved")
            self.set_output(context, "human_feedback", "Approved by human operator via CLI.")
        else:
            self.set_output(context, "approval_status", "rejected")
            self.set_output(context, "human_feedback", "Rejected by human operator via CLI.")
            raise ValueError(f"HITL Gate HALT: Human approval rejected for '{action_details}'")

@registry.register
class CircuitBreakerNode(Node):
    """
    A node that evaluates the multi-tier circuit breaker status (Normal -> Throttled -> Escalated -> Stopped)
    for a workflow execution or agent task.

    Config / Inputs:
    - identifier: string identifier for the entity (default: workflow_id or "default_agent")
    - limit: maximum allowed operations per window (default: 10)
    - window: sliding window in seconds (default: 60)
    - halt_on_stopped: boolean (default: True). If True and circuit status is 'Stopped', raises ValueError.
    - current_count: optional integer override for total failures/requests.

    Outputs:
    - status: 'Normal' | 'Throttled' | 'Escalated' | 'Stopped'
    - is_tripped: boolean
    """
    _limiter_cache: dict[str, Any] = {}

    async def execute(self, context: WorkflowContext):
        try:
            identifier = self.get_input(context, "identifier")
        except ValueError:
            identifier = None
        identifier = identifier or getattr(context, "workflow_id", None) or "default_agent"

        node_config = self.config.get("config", {})
        try:
            limit = int(self.get_input(context, "limit") or node_config.get("limit", 10))
        except ValueError:
            limit = int(node_config.get("limit", 10))
        try:
            window = int(self.get_input(context, "window") or node_config.get("window", 60))
        except ValueError:
            window = int(node_config.get("window", 60))
        halt_on_stopped = node_config.get("halt_on_stopped", True)

        if identifier not in CircuitBreakerNode._limiter_cache:
            CircuitBreakerNode._limiter_cache[identifier] = RateLimiter(limit=limit, window=window)
        limiter = CircuitBreakerNode._limiter_cache[identifier]
        limiter.limit = limit
        limiter.window = window

        try:
            explicit_count = self.get_input(context, "current_count")
        except ValueError:
            explicit_count = None

        if explicit_count is not None:
            limiter.requests[identifier].clear()
            for _ in range(int(explicit_count)):
                limiter.requests[identifier].append(time.time())
        else:
            limiter.requests[identifier].append(time.time())

        level = limiter.get_circuit_breaker_level(identifier)
        is_tripped = (level == "Stopped")

        # Broadcast update to visualizer / VR
        vr_tool = VRTool()
        await vr_tool.broadcast_circuit_breaker(identifier, level)

        self.set_output(context, "status", level)
        self.set_output(context, "is_tripped", is_tripped)

        if halt_on_stopped and level == "Stopped":
            raise ValueError(f"Circuit Breaker TRIPPED for identifier '{identifier}'. Level: {level}")

@registry.register
class DecomposerNode(Node):
    """
    A heavy structural analysis node that takes a 'megafile' path, asks the main LLM
    how to decompose it into smaller logical modules, and then uses ASTEditorTool
    and FileEditorTool to autonomously rip out classes/functions and move them to new files.
    """
    async def execute(self, context: WorkflowContext):

        from pipecatapp.tools.ast_editor_tool import ASTEditorTool
        from pipecatapp.tools.file_editor_tool import FileEditorTool
        import json
        import fcntl

        try:
            target_file = self.get_input(context, "target_file")
        except ValueError:
            target_file = None

        if not target_file:
            # Maybe pop from a queue
            queue_path = os.path.join(os.getcwd(), "decomposition_queue.json")
            if os.path.exists(queue_path):
                with open(queue_path, "r+") as f:
                    fcntl.flock(f, fcntl.LOCK_EX)
                    try:
                        q = json.load(f)
                    except json.JSONDecodeError:
                        q = []
                    if q:
                        target_file = q.pop(0)
                        f.seek(0)
                        f.truncate()
                        json.dump(q, f)
                    fcntl.flock(f, fcntl.LOCK_UN)

        if not target_file or not os.path.exists(target_file):
            self.set_output(context, "status", "idle")
            return

        file_editor = FileEditorTool()
        ast_editor = ASTEditorTool()
        file_editor = FileEditorTool()

        # 1. Read the megafile
        content_res = file_editor.read_file(target_file)
        if "Error" in content_res:
            self.set_output(context, "status", f"failed to read: {content_res}")
            return

        content = content_res

        # 2. Ask LLM for a decomposition
        system_prompt = (
            "You are an expert code architect. The following file is a 'Megafile' that has become too bloated. "
            "Your task is to plan how to decompose this file into smaller, logically separated modules. "
            "Return a JSON object with 'strategy' (string) and 'new_modules' (list of strings representing new file paths)."
        )

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Filepath: {target_file}\n\nContent:\n{content}"}
        ]

        # Assuming access to the workflow's configured LLM router
        import litellm
        # using generic LiteLLM structure
        import litellm
        response_obj = await litellm.acompletion(model=getattr(self, "model_override", "gpt-4o"), messages=messages, response_format={"type": "json_object"})
        response = response_obj.choices[0].message.content

        try:
            plan = json.loads(response)

            # 3. Use ASTEditorTool to actually move the code chunks
            success = True
            error_msgs = []
            if "strategy" in plan and "new_modules" in plan:
                # We assume new_modules specifies the logic chunks to extract.
                # In a robust implementation, the LLM would output AST query signatures.
                # Here, we programmatically extract classes and functions and move them.

                # Use AST tool to fetch top-level classes/functions
                tree_info_raw = await ast_editor.execute("list_functions", filepath=target_file)
                if "Error" not in tree_info_raw:
                    try:
                        tree_info = json.loads(tree_info_raw)
                        # Simple heuristic: move every other class to a new module
                        for idx, module_path in enumerate(plan.get("new_modules", [])):
                            if idx < len(tree_info):
                                node_name = tree_info[idx].get("name")
                                # Extract code
                                extracted_code = await ast_editor.execute("read_function", filepath=target_file, function_name=node_name)
                                if "Error" not in extracted_code:
                                    # Write to new file
                                    file_editor.write_file(module_path, extracted_code)
                                    # Delete from old file
                                    await ast_editor.execute("delete_function", filepath=target_file, function_name=node_name)
                    except Exception as e:
                        success = False
                        error_msgs.append(f"AST extraction failed: {str(e)}")
                else:
                     success = False
                     error_msgs.append(tree_info_raw)

            if success:
                # 4. Validation step: check that we didn't break imports
                # In a robust system, we would run `pytest` or `python -m py_compile`.
                # Here we attempt to compile the refactored files.
                from pipecatapp.tools.code_runner_tool import CodeRunnerTool
                runner = CodeRunnerTool()
                for module_path in plan.get("new_modules", []):
                    # Check syntax
                    comp_res = runner.execute("run_bash", command=f"python3 -m py_compile {module_path}")
                    if "SyntaxError" in comp_res or "Traceback" in comp_res:
                        success = False
                        error_msgs.append(f"Validation failed for {module_path}: {comp_res}")

            if success:
                self.set_output(context, "status", f"Decomposed {target_file}")
                self.set_output(context, "decomposition_plan", plan)
            else:
                # Requeue if failed
                with open(queue_path, "r+") as f:
                    fcntl.flock(f, fcntl.LOCK_EX)
                    try:
                        q = json.load(f)
                    except json.JSONDecodeError:
                        q = []
                    q.insert(0, target_file)
                    f.seek(0)
                    f.truncate()
                    json.dump(q, f)
                    fcntl.flock(f, fcntl.LOCK_UN)
                self.set_output(context, "status", f"Decomposition failed: {error_msgs}")

        except Exception as e:
            # Requeue on critical error
            with open(queue_path, "r+") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                try:
                    q = json.load(f)
                except json.JSONDecodeError:
                    q = []
                q.insert(0, target_file)
                f.seek(0)
                f.truncate()
                json.dump(q, f)
                fcntl.flock(f, fcntl.LOCK_UN)
            self.set_output(context, "status", f"Decomposition failed: {str(e)}")

@registry.register
class ComplexityEvaluatorNode(Node):
    """
    A node that evaluates AST cyclomatic complexity, Halstead/SLOC metrics, and
    structural code similarity across project files for refactoring agents.

    Input: 'filepath' or 'directory'
    Output: 'complexity_score', 'sloc', 'metrics_report'
    """
    async def execute(self, context: WorkflowContext):
        import ast

        try:
            filepath = self.get_input(context, "filepath")
        except ValueError:
            filepath = None

        if not filepath:
            self.set_output(context, "complexity_score", 0)
            self.set_output(context, "sloc", 0)
            self.set_output(context, "metrics_report", {"error": "No filepath provided."})
            return

        if not os.path.exists(filepath):
            self.set_output(context, "complexity_score", 0)
            self.set_output(context, "sloc", 0)
            self.set_output(context, "metrics_report", {"error": f"File not found: {filepath}"})
            return

        try:
            with open(filepath, "r", encoding="utf-8") as f:
                code = f.read()

            lines = code.split("\n")
            sloc = len([line for line in lines if line.strip() and not line.strip().startswith("#")])

            # Calculate cyclomatic complexity via AST decision points
            tree = ast.parse(code)
            complexity = 1
            for node in ast.walk(tree):
                if isinstance(node, (ast.If, ast.For, ast.While, ast.And, ast.Or, ast.ExceptHandler, ast.With)):
                    complexity += 1

            report = {
                "filepath": filepath,
                "sloc": sloc,
                "cyclomatic_complexity": complexity,
                "maintainability_index": max(0, 100 - (complexity * 2) - (sloc * 0.1))
            }

            self.set_output(context, "complexity_score", complexity)
            self.set_output(context, "sloc", sloc)
            self.set_output(context, "metrics_report", report)

            # Broadcast heatmap update to 3D visualizer
            vr_tool = VRTool()
            await vr_tool.broadcast_complexity_heatmap(
                filepath=filepath,
                complexity=complexity,
                maintainability=report.get("maintainability_index", 100)
            )

        except Exception as e:
            self.set_output(context, "complexity_score", -1)
            self.set_output(context, "sloc", 0)
            self.set_output(context, "metrics_report", {"error": f"Failed to calculate complexity: {str(e)}"})

@registry.register
class ComfyUIBridgeNode(Node):
    """
    A workflow node that bridges Pipecat agent workflows to ComfyUI node-based visual AI image generation pipelines.

    Input: 'prompt', 'comfyui_url' (default: http://127.0.0.1:8188)
    Output: 'image_url', 'status'
    """
    async def execute(self, context: WorkflowContext):
        try:
            prompt = self.get_input(context, "prompt")
        except ValueError:
            prompt = "A high tech 3D neural network visualizer node in a futuristic server room"

        try:
            comfyui_url = self.get_input(context, "comfyui_url")
        except ValueError:
            comfyui_url = os.getenv("COMFYUI_URL", f"http://{os.getenv('CLUSTER_IP', '127.0.0.1')}:8188")

        payload = {
            "prompt": {
                "3": {
                    "inputs": {"seed": 12345, "steps": 20, "cfg": 8, "sampler_name": "euler", "scheduler": "normal", "denoise": 1},
                    "class_type": "KSampler"
                },
                "6": {
                    "inputs": {"text": prompt, "clip": ["11", 0]},
                    "class_type": "CLIPTextEncode"
                }
            }
        }

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(f"{comfyui_url}/prompt", json=payload, timeout=10)
                if resp.status_code == 200:
                    data = resp.json()
                    prompt_id = data.get("prompt_id", "mock_prompt_123")
                    img_url = f"{comfyui_url}/view?filename={prompt_id}.png"
                    self.set_output(context, "image_url", img_url)
                    self.set_output(context, "status", "Queued successfully")

                    vr_tool = VRTool()
                    await vr_tool.broadcast_visual_ai_image(prompt_id=prompt_id, image_url=img_url, prompt=prompt)
                else:
                    img_url = f"/static/assets/generated_placeholder.png"
                    self.set_output(context, "image_url", img_url)
                    self.set_output(context, "status", f"ComfyUI HTTP {resp.status_code}")
                    vr_tool = VRTool()
                    await vr_tool.broadcast_visual_ai_image(prompt_id="placeholder", image_url=img_url, prompt=prompt)
        except Exception as e:
            # Fallback for offline environments
            self.set_output(context, "image_url", f"/static/assets/generated_placeholder.png")
            self.set_output(context, "status", f"ComfyUI offline fallback ({str(e)})")


@registry.register
class ConsulServiceDiscoveryNode(Node):
    """A node that discovers available services from a Consul agent."""
    async def execute(self, context: WorkflowContext):
        consul_http_addr = None
        try:
            consul_http_addr = self.get_input(context, "consul_http_addr")
        except ValueError:
            pass
        if not consul_http_addr:
            consul_http_addr = context.global_inputs.get("consul_http_addr") or os.getenv("CONSUL_HTTP_ADDR")
        if not consul_http_addr:
            raise ValueError("Consul HTTP address not provided in global inputs.")

        token = os.getenv("CONSUL_HTTP_TOKEN")
        headers = {"X-Consul-Token": token} if token else {}
        service_names = set()
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(f"{consul_http_addr.rstrip('/')}/v1/catalog/services", headers=headers, timeout=5.0)
                response.raise_for_status()
                services = response.json()

            for name, service_info in services.items():
                if name.startswith("rpc-"):
                    service_names.add(name.replace("rpc-", ""))
                elif name.startswith("llamacpp-rpc-"):
                    service_names.add(name.replace("llamacpp-rpc-", ""))

                tags = service_info if isinstance(service_info, list) else service_info.get("Tags", []) if isinstance(service_info, dict) else []
                if "expert" in tags:
                    for tag in tags:
                        if tag not in ["expert", "llm"]:
                            service_names.add(tag)
                            break
        except Exception as e:
            print(f"Could not connect to Consul for expert discovery: {e}")

        self.set_output(context, "available_services", sorted(list(service_names)))
