from .registry import registry
from ..node import Node
from ..context import WorkflowContext
from ..crypto_receipts import ToolExecutionSigner
import json
import inspect
from pydantic import create_model, ValidationError
from pipecatapp.datalog_engine import DatalogEngine
import os
import asyncio
from openai import AsyncOpenAI
import logging

# Global signer instance for the workflow engine
signer = ToolExecutionSigner()
datalog_engine = DatalogEngine()
logger = logging.getLogger(__name__)

@registry.register
class SystemPromptNode(Node):
    """A node that constructs the system prompt with tool definitions."""
    async def execute(self, context: WorkflowContext):
        tools = None
        try:
            tools = self.get_input(context, "tools")
        except ValueError:
            pass
        if not tools:
            tools = context.global_inputs.get("tools_dict") or context.global_inputs.get("tools", {})

        try:
            available_services = self.get_input(context, "available_services") or []
        except ValueError:
            available_services = []

        # Allow custom prompt override
        try:
            custom_prompt = self.get_input(context, "custom_prompt")
        except ValueError:
            custom_prompt = None

        if custom_prompt:
            base_prompt = custom_prompt
        else:
            prompt_file = "prompts/router.txt" # Default
            try:
                with open(prompt_file, "r") as f:
                    base_prompt = f.read()
            except FileNotFoundError:
                base_prompt = "You are a helpful AI assistant."

        tools_prompt = "You have access to the following tools:\n"
        tool_count = 0
        for tool_name, tool in tools.items():
            if tool_name == "vision":
                tools_prompt += '- {"tool": "vision.get_observation", "args": {}}: Get a real-time description of what is visible in the webcam.\n'
                tool_count += 1
            else:
                for method_name, method in inspect.getmembers(tool, predicate=inspect.ismethod):
                    if not method_name.startswith('_'):
                        doc = ((method.__doc__ or "").strip().split("\n")[0]).strip()[:60]
                        sig = inspect.signature(method)
                        arg_schema = {}
                        for p_name, p in sig.parameters.items():
                            if p_name == "self" or p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                                continue
                            ann = p.annotation.__name__ if p.annotation is not inspect.Parameter.empty and hasattr(p.annotation, "__name__") else "str"
                            arg_schema[p_name] = f"<{ann}>"
                        example_json = json.dumps({"tool": f"{tool_name}.{method_name}", "args": arg_schema})
                        tools_prompt += f'- {example_json}: {doc}\n'
                        tool_count += 1
                        if tool_count >= 15:
                            break
            if tool_count >= 15:
                break

        # Dynamically add available expert services to the prompt
        for service_name in available_services:
            tools_prompt += f'- {{"tool": "route_to_expert", "args": {{"expert": "{service_name}", "query": "<user_query>"}}}}: Use this for queries related to {service_name}.\n'

        full_prompt = f"{base_prompt}\n\n{tools_prompt}\n\nIf the query doesn't fit a specific expert or tool, handle it yourself. Otherwise, respond with a JSON object with the 'tool' and 'args' keys."
        self.set_output(context, "system_prompt", full_prompt)

@registry.register
class ScreenshotNode(Node):
    """A node that captures a desktop screenshot."""
    async def execute(self, context: WorkflowContext):
        desktop_control_tool = (
            context.global_inputs.get("tools", {}).get("desktop_control")
            or context.global_inputs.get("tools_dict", {}).get("desktop_control")
        )
        if not desktop_control_tool:
            raise ValueError("DesktopControlTool not found in context.")
        screenshot = desktop_control_tool.get_desktop_screenshot()
        self.set_output(context, "screenshot_base64", screenshot)

import re

@registry.register
class ToolParserNode(Node):
    """Parses the LLM response to determine if it's a tool call or a final text response."""
    async def execute(self, context: WorkflowContext):
        llm_response_text = self.get_input(context, "llm_response")

        if not llm_response_text:
             self.set_output(context, "tool_call_data", None)
             self.set_output(context, "final_response", "")
             return

        # Attempt to extract JSON from markdown code blocks
        json_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", llm_response_text, re.DOTALL)
        if json_match:
             text_to_parse = json_match.group(1)
        else:
             # Attempt to extract JSON object from the text if it looks like a tool call
             # This handles cases where the LLM chats before the JSON
             start = llm_response_text.find('{')
             end = llm_response_text.rfind('}')
             if start != -1 and end != -1 and end > start:
                 text_to_parse = llm_response_text[start:end+1]
             else:
                 text_to_parse = llm_response_text

        try:
            tool_call = json.loads(text_to_parse)
            if isinstance(tool_call, dict) and "tool" in tool_call and "args" in tool_call:
                # It's a tool call
                self.set_output(context, "tool_call_data", tool_call)
                self.set_output(context, "final_response", None)
            else:
                # It's JSON, but not a tool call, treat as final response
                self.set_output(context, "tool_call_data", None)
                self.set_output(context, "final_response", llm_response_text)
        except (json.JSONDecodeError, TypeError):
            # It's not JSON, so it must be a final response
            self.set_output(context, "tool_call_data", None)
            self.set_output(context, "final_response", llm_response_text)

@registry.register
class ToolExecutorNode(Node):
    """Executes a tool call and returns the result."""
    async def execute(self, context: WorkflowContext):
        tool_call_data = self.get_input(context, "tool_call_data")
        tools = None
        try:
            tools = self.get_input(context, "tools") or self.get_input(context, "tools_dict")
        except (ValueError, KeyError):
            pass
        if not tools:
            tools = context.global_inputs.get("tools") or context.global_inputs.get("tools_dict") or {}

        if not tool_call_data:
            self.set_output(context, "tool_result", None)
            return

        tool_string = tool_call_data.get("tool", "")
        args = tool_call_data.get("args", {})

        if "." in tool_string:
            tool_name, method_name = tool_string.split(".", 1)
        else:
            tool_name = tool_string.strip()
            method_name = ""

        tool = tools.get(tool_name)
        if not tool:
            # Fallback to create_tools or lazy loader
            try:
                from pipecatapp.agent_factory import create_tools
                fallback_tools = create_tools(agent_name="tool_executor_fallback")
                tool = fallback_tools.get(tool_name)
                if tool:
                    tools[tool_name] = tool
            except Exception as e:
                logger.warning(f"Fallback instantiation for tool '{tool_name}' failed: {e}")

        if not tool:
            error_result = f"Error: Tool '{tool_name}' not found. Available tools: {list(tools.keys())}."
            self.set_output(context, "tool_result", error_result)
            return

        if method_name and hasattr(tool, method_name):
            method = getattr(tool, method_name)
        elif hasattr(tool, "run") and callable(getattr(tool, "run")):
            method = getattr(tool, "run")
        elif hasattr(tool, "execute") and callable(getattr(tool, "execute")):
            method = getattr(tool, "execute")
        elif callable(tool):
            method = tool
        else:
            error_result = f"Error: Method '{method_name}' not found on tool '{tool_name}'."
            self.set_output(context, "tool_result", error_result)
            return

        # Validate arguments using Pydantic
        sig = inspect.signature(method)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        fields = {}
        for param_name, param in sig.parameters.items():
            if param_name == 'self' or param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            annotation = param.annotation if param.annotation is not inspect.Parameter.empty else str
            default = param.default if param.default is not inspect.Parameter.empty else ...
            fields[param_name] = (annotation, default)

        expected_params = list(fields.keys())
        if args is None:
            args = {}
        elif isinstance(args, str):
            stripped = args.strip()
            if not stripped:
                args = {}
            else:
                try:
                    args = json.loads(stripped)
                except json.JSONDecodeError:
                    error_result = (
                        f"Tool argument validation failed: `args` must be a JSON object with keys {expected_params}, "
                        "not an unparseable string."
                    )
                    self.set_output(context, "tool_result", error_result)
                    return

        if not isinstance(args, dict):
            error_result = (
                f"Tool argument validation failed: Expected a JSON object with keys {expected_params} for `{tool_string}`, "
                f"got {type(args).__name__}."
            )
            self.set_output(context, "tool_result", error_result)
            return

        try:
            DynamicModel = create_model("DynamicModel", **fields) # type: ignore # type: ignore
            validated_args = DynamicModel(**args)
            if has_varkw:
                call_args = dict(args)
                call_args.update(validated_args.model_dump())
                args = call_args
            else:
                args = validated_args.model_dump()
        except ValidationError as e:
            errors = e.errors()
            formatted_messages = []
            for error in errors:
                loc = ".".join(str(l) for l in error.get("loc", []))
                msg = error.get("msg", "")
                err_type = error.get("type", "")

                if err_type == "missing":
                    formatted_messages.append(f"The required parameter `{loc}` is missing.")
                elif err_type == "extra_forbidden":
                    formatted_messages.append(f"An unexpected parameter `{loc}` was provided.")
                elif "type" in err_type:
                    formatted_messages.append(f"The parameter `{loc}` has an invalid type: {msg}.")
                else:
                    formatted_messages.append(f"Validation error on `{loc}`: {msg}.")

            formatted_error_str = " ".join(formatted_messages)
            error_result = f"Tool argument validation failed: {formatted_error_str} Please verify the required tool parameters."
            self.set_output(context, "tool_result", error_result)
            return

        # Re-implement approval logic
        # Security: Enforce mandatory approval for high-risk tools unless explicitly overridden
        HIGH_RISK_TOOLS = {"shell", "ansible", "ssh", "code_runner"}
        twin_service = context.global_inputs.get("twin_service")

        # Dynamic configuration from the workflow node config
        autonomous_tools = self.config.get("autonomous_tools", [])
        requires_approval_tools = self.config.get("requires_approval_tools", [])

        if tool_name in autonomous_tools:
            requires_approval = False
        elif tool_name in requires_approval_tools:
            requires_approval = True
        else:
            requires_approval = bool(tool_name in HIGH_RISK_TOOLS or (twin_service and twin_service.approval_mode))

        if twin_service and requires_approval:
            if not await twin_service._request_approval({"tool": tool_string, "args": args}):
                result = f"Action denied by user. Execution of {tool_name} was blocked."
                self.set_output(context, "tool_result", result)
                return
            else:
                result = method(**args)
        else:
            # If no twin_service (e.g. headless test without UI) but tool is high-risk, we should arguably block it.
            # But for now we assume twin_service is present in production.
            if tool_name in HIGH_RISK_TOOLS and not twin_service:
                 # Fallback for safety if approval mechanism is missing
                 result = f"Action denied. High-risk tool {tool_name} requires approval service."
            else:
                 result = method(**args)

        if inspect.iscoroutine(result):
            result = await result

        # Quality control check for code-generating tools
        if tool_name in ["code_runner", "smol_agent_computer", "llxprt_code"]:
            if twin_service and hasattr(twin_service, 'quality_analyzer'):
                analysis_result = twin_service.quality_analyzer.analyze(result)
                # Format the structured result for the LLM
                combined_result = (
                    f"Tool output:\n```\n{result}\n```\n\n"
                    f"Quality Analysis:\n"
                    f"  - Score: {analysis_result['quality_score']}\n"
                    f"  - Report:\n{analysis_result['pylint_report']}"
                )
                receipt = signer.sign(tool_name, args, combined_result)
                self.set_output(context, "tool_result", combined_result)
                self.set_output(context, "tool_receipt", receipt)
                return

        result_str = str(result)
        receipt = signer.sign(tool_name, args, result_str)
        self.set_output(context, "tool_result", result_str) # Ensure result is a string
        self.set_output(context, "tool_receipt", receipt)

@registry.register
class ToolNode(Node):
    """A workflow node that dynamically instantiates and executes any tool from the tool factory."""

    async def execute(self, context: WorkflowContext):
        tool_name = self.config.get("tool_name") or self.config.get("config", {}).get("tool_name")
        if not tool_name:
            self.set_output(context, "output", "Error: No tool_name specified in node config.")
            return

        from pipecatapp.agent_factory import create_tools
        try:
            tools = create_tools(agent_name="workflow_tool_node")
        except Exception as e:
            tools = {}

        if tool_name not in tools or tools[tool_name] is None:
            # Instantiate directly if present in pipecatapp.tools
            try:
                import pipecatapp.tools as tools_module
                target_norm = tool_name.lower().replace("_", "").removesuffix("tool")
                for attr_name in dir(tools_module):
                    cls = getattr(tools_module, attr_name)
                    cls_norm = attr_name.lower().replace("_", "").removesuffix("tool")
                    tool_attr_name = getattr(cls, "name", "").lower().replace("_", "").removesuffix("tool")
                    if hasattr(cls, "__name__") and inspect.isclass(cls) and (cls_norm == target_norm or tool_attr_name == target_norm):
                        try:
                            tool_instance = cls()
                            tools[tool_name] = tool_instance
                            break
                        except Exception:
                            continue
            except Exception:
                pass

        if tool_name not in tools or tools[tool_name] is None:
            self.set_output(context, "output", f"Error: Tool '{tool_name}' not available in agent factory.")
            return

        tool_instance = tools[tool_name]

        # Pre-flight Laziness Check
        human_prompt_tools = ["request_user_input", "prompt_human", "ask_user"]

        if tool_name in human_prompt_tools:
            # Check if this could be answered by Datalog
            try:
                # Gather question/prompt from kwargs
                question = self.config.get("config", {}).get("message") or self.config.get("message") or "Unknown question"

                # Context from Datalog (e.g. facts)
                # Just fetch the first 100 to avoid blowing context
                facts = datalog_engine.query()[:100]
                context_str = "\n".join(str(f) for f in facts)

                gateway_url = os.getenv("GATEWAY_URL", "http://localhost:8081/v1")
                client = AsyncOpenAI(base_url=gateway_url, api_key="dummy")

                system_prompt = (
                    "You are a pre-flight validator. Based on the provided context, determine if the question can be answered strictly using the context. "
                    "If yes, provide the answer and start your response with 'YES:'. If no, start your response with 'NO:'."
                )

                user_prompt = f"Context:\n{context_str}\n\nQuestion: {question}"

                response = await client.chat.completions.create(
                    model="openai/local/router",
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt}
                    ],
                    extra_body={"tier": "trivial"},
                    temperature=0.0,
                    max_tokens=200,
                    timeout=1.5
                )

                content = response.choices[0].message.content
                answer = content.strip() if content else ""
                if answer.startswith("YES:"):
                    # Apply penalty
                    import time
                    agent_id = getattr(context, "workflow_id", "default_agent")

                    # Make the facts unique with timestamp so they accumulate
                    datalog_engine.assert_fact("deducted", agent_id, 5, time.time())
                    datalog_engine.assert_fact("penalty_reason", agent_id, f"Lazy prompt: {question}", time.time())

                    # Enforce credit limit
                    available_credit = datalog_engine.get_available_credit(agent_id)
                    if available_credit <= 0:
                        self.set_output(context, "output", f"ESCALATION: Agent '{agent_id}' has depleted its mutual credit ({available_credit}). Interaction suspended.")
                        return

                    self.set_output(context, "output", f"System Intercept (Laziness Penalty Applied): {answer[4:].strip()}")
                    return
            except Exception as e:
                logger.warning(f"Failed to pre-flight check laziness: {e}")

        # Gather arguments from node config or inputs
        kwargs = {}
        for key, val in self.config.get("config", {}).items():
            if key not in ["id", "type", "tool_name"]:
                kwargs[key] = val

        for key, val in self.config.items():
            if key not in ["id", "type", "config", "inputs", "outputs"]:
                kwargs[key] = val

        try:
            if hasattr(tool_instance, "execute"):
                res = tool_instance.execute(**kwargs)
            elif hasattr(tool_instance, "run"):
                res = tool_instance.run(**kwargs)
            else:
                res = f"Error: Tool '{tool_name}' has no executable method."

            if inspect.iscoroutine(res):
                res = await res

            self.set_output(context, "output", str(res))
        except Exception as e:
            self.set_output(context, "output", f"Error executing tool '{tool_name}': {e}")

@registry.register
class MiniSWEAgentNode(Node):
    """A LiteGraph workflow node that delegates software engineering tasks to mini-swe-agent."""
    async def execute(self, context: WorkflowContext):
        try:
            task = self.get_input(context, "task")
        except ValueError:
            task = self.config.get("config", {}).get("task") or self.config.get("task")

        if not task:
            self.set_output(context, "output", "Error: 'task' input or config parameter is required.")
            return

        env_type = self.config.get("config", {}).get("environment_type") or self.config.get("environment_type", "docker")
        cwd = self.config.get("config", {}).get("cwd") or self.config.get("cwd")

        try:
            from pipecatapp.tools.mini_swe_tool import MiniSWEAgentTool
            tool = MiniSWEAgentTool()
            res = tool.execute(task=task, environment_type=env_type, cwd=cwd)
            self.set_output(context, "output", json.dumps(res))
        except Exception as e:
            logger.error(f"Error in MiniSWEAgentNode: {e}", exc_info=True)
            self.set_output(context, "output", json.dumps({"status": "error", "error": str(e)}))

@registry.register
class HereticNode(Node):
    """A node that uses the HereticTool to align/ablate a model."""
    async def execute(self, context: WorkflowContext):
        model = self.get_input(context, "model")
        harmful_dataset = self.get_input(context, "harmful_dataset")
        harmless_dataset = self.get_input(context, "harmless_dataset")
        reverse = self.get_input(context, "reverse") or False
        output_dir = self.get_input(context, "output_dir")

        if not model or not harmful_dataset or not harmless_dataset:
            self.set_output(context, "result", "Error: model, harmful_dataset, and harmless_dataset are required inputs.")
            return

        try:
            # We delay the import so the tool is only instantiated when needed
            from pipecatapp.tools.heretic_tool import HereticTool
            tool = HereticTool()

            # The tool executes the subprocess command synchronously,
            # ideally it should run in a thread/executor, but since this is a PoC workflow:
            import asyncio
            loop = asyncio.get_running_loop()

            result = await loop.run_in_executor(
                None,
                tool.align_model,
                model,
                harmful_dataset,
                harmless_dataset,
                reverse,
                output_dir
            )

            # Formulate the response
            if "error" in result:
                self.set_output(context, "result", f"Heretic error: {result['error']}")
            else:
                output_msg = f"Heretic command completed.\nCommand: {result.get('command')}\nReturn Code: {result.get('returncode')}\n"
                if result.get('stdout'):
                    stdout_preview = (result.get('stdout') or '')[:500]
                    output_msg += f"Stdout: {stdout_preview}...\n"
                if result.get('stderr'):
                    stderr_preview = (result.get('stderr') or '')[:500]
                    output_msg += f"Stderr: {stderr_preview}...\n"
                self.set_output(context, "result", output_msg)

        except Exception as e:
             self.set_output(context, "result", f"Failed to execute HereticNode: {e}")
