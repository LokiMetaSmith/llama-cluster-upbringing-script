import yaml
import asyncio
import time
import os
import uuid
import copy
import json
from typing import Dict, Any, List, Optional
from .context import WorkflowContext
from .nodes.registry import registry
from .node import Node
from .history import WorkflowHistory
try:
    from ..security import redact_sensitive_data, SENSITIVE_KEYS
except ImportError:
    from pipecatapp.security import redact_sensitive_data, SENSITIVE_KEYS

def make_serializable(obj, depth=0, max_depth=50, sanitize=False):
    """
    Recursively ensures that an object is JSON-serializable by converting
    unknown types to their string representation.
    Optionally sanitizes the data by removing sensitive keys and redacting strings.
    """
    if depth > max_depth:
        res = str(obj)
        return redact_sensitive_data(res) if sanitize else res

    if obj is None or isinstance(obj, (int, float, bool)):
        return obj

    if isinstance(obj, str):
        return redact_sensitive_data(obj) if sanitize else obj

    if isinstance(obj, dict):
        new_dict = {}
        for k, v in obj.items():
            if sanitize and k in SENSITIVE_KEYS:
                continue
            new_dict[str(k)] = make_serializable(v, depth+1, max_depth, sanitize)
        return new_dict

    if isinstance(obj, (list, tuple)):
        return [make_serializable(v, depth+1, max_depth, sanitize) for v in obj]

    res = str(obj)
    return redact_sensitive_data(res) if sanitize else res

def _safe_context_to_dict(context: Optional['WorkflowContext'], sanitize=False) -> Dict[str, Any]:
    """Helper function to serialize workflow context to a dictionary.
    Safe to run in background thread."""
    if not context:
        return {}

    # Bolt ⚡ Optimization: Use recursive check instead of json.dumps
    # This avoids expensive serialization of large strings just to check validity.
    # Also optionally sanitizes in the same pass.
    serializable_outputs = {}
    for node_id, outputs in context.node_outputs.items():
        serializable_outputs[node_id] = make_serializable(outputs, sanitize=sanitize)

    global_inputs = make_serializable(context.global_inputs, sanitize=sanitize)
    final_output = make_serializable(context.final_output, sanitize=sanitize)

    return {
        "global_inputs": global_inputs,
        "node_outputs": serializable_outputs,
        "final_output": final_output
    }

def _save_run_background(runner_id, workflow_name, start_time, end_time, status, context, error):
    """Background task to save workflow history."""
    try:
        # Perform CPU-bound serialization in the thread
        # Bolt ⚡ Optimization: Sanitize context to avoid serializing heavy objects (tools_dict)
        # and to prevent persisting secrets to the history database.
        context_data = _safe_context_to_dict(context, sanitize=True)

        # Perform I/O-bound DB write
        history = WorkflowHistory()
        history.save_run(
            runner_id=runner_id,
            workflow_name=workflow_name,
            start_time=start_time,
            end_time=end_time,
            status=status,
            context=context_data,
            error=error
        )
    except Exception as e:
        # We catch exceptions here because this runs in a fire-and-forget task
        print(f"Failed to save workflow history in background: {e}")

class ActiveWorkflows:
    """A simple singleton to track active workflow runners."""
    _instance = None
    runners: Dict[str, 'WorkflowRunner'] = {}

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(ActiveWorkflows, cls).__new__(cls)
            cls._instance.runners = {}
        return cls._instance

    def add_runner(self, runner_id: str, runner: 'WorkflowRunner'):
        self.runners[runner_id] = runner

    def get_runner(self, runner_id: str) -> Optional['WorkflowRunner']:
        return self.runners.get(runner_id)

    def remove_runner(self, runner_id: str):
        if runner_id in self.runners:
            del self.runners[runner_id]

    def get_all_states(self, sanitize: bool = False) -> Dict[str, Any]:
        return {runner_id: runner.context_to_dict(sanitize=sanitize) for runner_id, runner in self.runners.items()}

class OpenGates:
    """A simple singleton to track open gates that are waiting for approval."""
    _instance = None
    gates: Dict[str, asyncio.Event] = {}

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(OpenGates, cls).__new__(cls)
            # Maps: { "request_id": asyncio.Event() }
            cls._instance.gates = {}
        return cls._instance

    def register_gate(self, request_id: str, event: asyncio.Event):
        self.gates[request_id] = event

    def approve(self, request_id: str):
        if request_id in self.gates:
            event = self.gates.pop(request_id)
            event.set()
            return True
        return False

class WorkflowRunner:
    """Loads and executes a workflow defined in a YAML file."""

    # Bolt ⚡ Optimization: Cache loaded workflow definitions to avoid repeated file I/O and parsing
    # Key: path, Value: (mtime, parsed_definition)
    _workflow_cache: Dict[str, Any] = {}

    def __init__(self, workflow_path: str, runner_id: Optional[str] = None):
        self.workflow_definition = self._load_workflow_definition(workflow_path)
        self.nodes: Dict[str, Node] = {}
        self.workflow_name = os.path.basename(workflow_path)
        self.runner_id = runner_id if runner_id else str(uuid.uuid4())
        self.global_mission = self.workflow_definition.get("global_mission") or self.workflow_definition.get("workflow_goal")

    def _load_workflow_definition(self, path: str) -> Dict[str, Any]:
        """Loads workflow definition from cache or file if updated."""
        if not os.path.isabs(path) and not os.path.exists(path):
            pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            candidate = os.path.join(pkg_root, path)
            if os.path.exists(candidate):
                path = candidate

        try:
            current_mtime = os.path.getmtime(path)
        except OSError:
            # File might not exist yet or permissions issue; let open() fail later naturally
            current_mtime = 0

        cached_entry = self._workflow_cache.get(path)

        if cached_entry:
            cached_mtime, definition = cached_entry
            if current_mtime == cached_mtime:
                # Return a deep copy to prevent state pollution if nodes modify the config
                return copy.deepcopy(definition)

        # Not in cache or file modified
        with open(path, 'r') as f:
            definition = yaml.safe_load(f)

        self._workflow_cache[path] = (current_mtime, definition)
        # Return a deep copy
        return copy.deepcopy(definition)

    def _instantiate_nodes(self):
        """Instantiate all nodes defined in the workflow."""
        self.nodes: Dict[str, Node] = {}
        for node_config in self.workflow_definition["nodes"]:
            node_class = registry.get_node_class(node_config["type"])
            if not node_class:
                raise ValueError(f"Unknown node type: {node_config['type']}")

            node_instance = node_class(node_config)

            # Haystack Idea: Pre-runtime component I/O validation
            validation_errors = node_instance.validate_io()
            if validation_errors:
                print(f"Warning: Workflow validation failed for node {node_config['id']}:")
                for err in validation_errors:
                    print(f"  - {err}")

            self.nodes[node_config["id"]] = node_instance

    def _get_execution_order(self) -> List[str]:
        """Determine the execution order of nodes using Kahn's algorithm for topological sorting."""

        # 1. Initialize graph and in-degrees
        # Use a safe get for in-degree initialization to avoid KeyErrors if graph construction fails
        graph: Dict[str, List[str]] = {node["id"]: [] for node in self.workflow_definition["nodes"]}
        in_degree: Dict[str, int] = {node["id"]: 0 for node in self.workflow_definition["nodes"]}

        # 2. Build graph and in-degrees from connections
        for node in self.workflow_definition["nodes"]:
            node_id = node["id"]
            for input_config in node.get("inputs", []):
                if "connection" in input_config:
                    from_node_id = input_config["connection"]["from_node"]
                    # Add edge from the dependency to the current node
                    if from_node_id in graph:
                        graph[from_node_id].append(node_id)
                    # Increment in-degree of the current node
                    if node_id in in_degree:
                        in_degree[node_id] += 1

        # 3. Initialize the queue with all nodes having an in-degree of 0
        queue = [node_id for node_id, degree in in_degree.items() if degree == 0]

        # 4. Process the queue
        sorted_order = []
        while queue:
            current_node_id = queue.pop(0)
            sorted_order.append(current_node_id)

            # Decrement the in-degree of each neighbor
            if current_node_id in graph:
                for neighbor_id in graph[current_node_id]:
                    if neighbor_id in in_degree:
                        in_degree[neighbor_id] -= 1
                        # If in-degree becomes 0, add it to the queue
                        if in_degree[neighbor_id] == 0:
                            queue.append(neighbor_id)

        # 5. Check for cycles
        if len(sorted_order) != len(self.workflow_definition["nodes"]):
            raise ValueError("Workflow contains a cycle and cannot be executed.")

        return sorted_order



    def context_to_dict(self, sanitize: bool = False) -> Dict[str, Any]:
        """Returns a serializable dictionary of the current workflow context."""
        # Use shared helper
        context = getattr(self, 'context', None)
        data = _safe_context_to_dict(context, sanitize=sanitize)
        current_node = getattr(self, "current_node_id", None)
        started_at = getattr(self, "current_node_started_at", None)
        if current_node:
            data["current_node"] = current_node
            data["current_node_elapsed_s"] = round(max(0.0, time.time() - started_at), 1) if started_at else 0.0
        return data

    async def _execute_node_tracked(self, node_id: str, node: Any) -> None:
        """Execute a node while recording active-node timing for live UI inspection."""
        self.current_node_id: Optional[str] = node_id
        self.current_node_started_at: Optional[float] = time.time()
        try:
            await node.execute(self.context)
        finally:
            self.current_node_id = None
            self.current_node_started_at = None

    def _interpolate_variables(self, value: Any, global_inputs: Dict[str, Any], var_pattern=None) -> Any:
        """Recursively search for and interpolate {{ $vars.KEY }} variables in strings."""
        if var_pattern is None:
            import re
            var_pattern = re.compile(r"\{\{\s*\$vars\.([a-zA-Z0-9_]+)\s*\}\}")

        if isinstance(value, str):
            def replace_match(match):
                var_name = match.group(1).strip()
                if var_name in global_inputs:
                    return str(global_inputs[var_name])
                return match.group(0) # Leave unchanged if not found
            return var_pattern.sub(replace_match, value)
        elif isinstance(value, dict):
            return {k: self._interpolate_variables(v, global_inputs, var_pattern) for k, v in value.items()}
        elif isinstance(value, list):
            return [self._interpolate_variables(v, global_inputs, var_pattern) for v in value]
        return value

    async def run(self, global_inputs: Dict[str, Any]) -> Dict[str, Any]:
        """Execute the workflow.

        Args:
            global_inputs (Dict[str, Any]): A dictionary of global inputs to the workflow.

        Returns:
            A dictionary containing the final output(s) of the workflow.
        """
        start_time = time.time()
        status = "COMPLETED"
        error = None

        try:
            original_def = self.workflow_definition
            self.workflow_definition = self._interpolate_variables(copy.deepcopy(self.workflow_definition), global_inputs)
            if isinstance(self.workflow_definition.get("nodes"), list):
                self.workflow_definition["nodes"] = [
                    n for n in self.workflow_definition["nodes"]
                    if n.get("type") not in ("scope", "group")
                ]

            try:
                self._instantiate_nodes()
                self.context = WorkflowContext(self.workflow_definition)
                for name, value in global_inputs.items():
                    self.context.set_global_input(name, value)

                # HITL Enforcement Check
                enforce_hitl = global_inputs.get("enforce_hitl", False)
                if enforce_hitl:
                    high_risk_tools = {"shell", "ansible", "desktop_control", "autoresearch"}
                    uses_high_risk = False
                    has_approval_node = False

                    if "nodes" in self.workflow_definition:
                        for node_def in self.workflow_definition["nodes"]:
                            node_type = node_def.get("type", "")
                            if node_type == "HumanApprovalNode":
                                has_approval_node = True

                            # Check for high-risk tools in configuration
                            config = node_def.get("config", {})

                            # Check if it's a ToolNode using a high-risk tool directly
                            if node_type == "ToolNode" and config.get("tool_name") in high_risk_tools:
                                uses_high_risk = True

                            # Check if it's an Agent node that is configured with high-risk tools
                            agent_tools = config.get("tools", [])
                            if isinstance(agent_tools, list):
                                for tool in agent_tools:
                                    tool_name = tool if isinstance(tool, str) else tool.get("name", "")
                                    if tool_name in high_risk_tools:
                                        uses_high_risk = True
                                        break

                            # Fallback heuristic: check if any high-risk tool name is literally anywhere in the config values
                            for val in config.values():
                                if isinstance(val, str) and val in high_risk_tools:
                                    uses_high_risk = True
                                elif isinstance(val, list):
                                    for item in val:
                                        if isinstance(item, str) and item in high_risk_tools:
                                            uses_high_risk = True

                    if uses_high_risk and not has_approval_node:
                        raise ValueError("HITL Enforcement: HumanApprovalNode is required for workflows utilizing shell, ansible, desktop_control, or autoresearch when enforce_hitl is enabled.")

                # Use iterative execution if a cycle is detected or explicitly requested
                has_cycle = False
                try:
                    execution_order = self._get_execution_order()
                except ValueError as e:
                    if "cycle" in str(e):
                        has_cycle = True
                    else:
                        raise e

                if has_cycle:
                    await self._execute_cyclic_graph()
                else:
                    for node_id in execution_order:
                        node = self.nodes[node_id]
                        await self._execute_node_tracked(node_id, node)

                return self.context.final_output or {}
            finally:
                self.workflow_definition = original_def

        except Exception as e:
            status = "FAILED"
            error = str(e)
            raise e

        finally:
            end_time = time.time()
            # Bolt ⚡ Optimization: Offload history saving to background thread
            # This prevents disk I/O and JSON serialization from blocking the return
            try:
                loop = asyncio.get_running_loop()
                # We pass the context object itself. Since 'run' instantiates a NEW context
                # at the beginning, this object reference is safe to use in the background
                # even if 'run' is called again on the same runner instance.
                context_ref = getattr(self, 'context', None)

                loop.run_in_executor(
                    None,
                    _save_run_background,
                    self.runner_id,
                    self.workflow_name,
                    start_time,
                    end_time,
                    status,
                    context_ref,
                    error
                )
            except Exception as h_e:
                # Should rarely happen (scheduling error)
                print(f"Failed to schedule workflow history saving: {h_e}")

    async def _execute_cyclic_graph(self):
        """Execute a graph with cycles iteratively until OutputNode is hit or max loops reached."""
        # Start with all nodes that don't depend on another node OR depend on a node that is "optional" (we won't check optional here but rely on inputs)
        active_nodes = [node["id"] for node in self.workflow_definition["nodes"] if node["type"] == "InputNode"]
        if not active_nodes:
             active_nodes = [self.workflow_definition["nodes"][0]["id"]] # Fallback

        executed_nodes = set()
        iteration = 0
        is_infinite = self.workflow_definition.get("cyclic") == "infinite" or self.workflow_definition.get("cyclic") == True
        max_iterations = 1000000 if is_infinite else 100

        while active_nodes and iteration < max_iterations:
            next_active = set()
            for node_id in active_nodes:
                node = self.nodes[node_id]

                # If this node crashes during execution we just let the error bubble up, keeping outputs clean.
                try:
                    await self._execute_node_tracked(node_id, node)
                except ValueError as e:
                    pass

                executed_nodes.add(node_id)

                if node_id == "output" or node.config["type"] == "OutputNode":
                     if not is_infinite:
                         return # End of cyclic execution when Output Node is successfully run

            # Compute what to run next based on the NEW states
            for potential_child in self.workflow_definition["nodes"]:
                child_id = potential_child["id"]

                edge_activated = False
                for input_config in potential_child.get("inputs", []):
                    if "connection" in input_config:
                        from_node_id = input_config["connection"]["from_node"]

                        # Only activate if the from_node was just executed in this active_nodes pass
                        if from_node_id in active_nodes:
                            required_output = input_config["connection"]["from_output"]

                            node_outputs = self.context.node_outputs.get(from_node_id, {})

                            # If the required output was produced (not None), this edge is active
                            if required_output in node_outputs and node_outputs[required_output] is not None:
                                edge_activated = True
                                break

                if edge_activated:
                    next_active.add(child_id)

            # To avoid an infinite state history, we must periodically prune old histories for infinite loops
            # Only prune nodes that are not active anymore and not needed for next step
            # We don't prune InputNode since it might hold static configurations
            if is_infinite and iteration > 0 and iteration % 10 == 0:
                nodes_to_keep = set(next_active) | set(active_nodes) | {n["id"] for n in self.workflow_definition["nodes"] if n["type"] == "InputNode"}
                keys_to_delete = [k for k in self.context.node_outputs if k not in nodes_to_keep]
                for k in keys_to_delete:
                    del self.context.node_outputs[k]

            active_nodes = list(next_active)

            iteration += 1

        if iteration >= max_iterations:
             raise RuntimeError(f"Cyclic workflow reached maximum iterations ({max_iterations}) without terminating.")
