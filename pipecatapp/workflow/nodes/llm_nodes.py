from .registry import registry
from ..node import Node
from ..context import WorkflowContext
import logging
import os
import httpx
import asyncio
import re

try:
    from ...secret_manager import secret_manager
except ImportError:
    from pipecatapp.secret_manager import secret_manager

def build_extensible_payload(base_payload: dict, context: WorkflowContext, node_config: dict | None = None) -> dict:
    """
    Extends a standard LLM RPC payload with a GGEP-inspired 'pipecat_extensions'
    block. This ensures forward compatibility and allows passing rich routing,
    tracing, or experimental metadata down to the expert nodes without breaking
    standard OpenAI-compatible API schemas.
    """
    extensions = {
        "flow_id": getattr(context, "flow_id", "unknown"),
        "timestamp": context.global_inputs.get("timestamp", "unknown"),
        "routing_tier": node_config.get("model_tier", "unknown") if node_config else "unknown",
        "client_version": "pipecat-legacy-1.0"
    }

    # Only add to a copy to prevent mutating the original reference
    payload = base_payload.copy()

    if node_config:
        if "effort_level" in node_config:
            effort_level = context.global_inputs.get("reasoning_effort", node_config["effort_level"])
            extensions["effort_level"] = effort_level
            payload["reasoning_effort"] = effort_level
        if "model_alias" in node_config:
            extensions["model_alias"] = node_config["model_alias"]
        if "fallback_models" in node_config:
            extensions["fallback_models"] = node_config["fallback_models"]
        if "auto_compact_window" in node_config:
            extensions["auto_compact_window"] = node_config["auto_compact_window"]
        if "prompt_caching" in node_config:
            extensions["prompt_caching"] = node_config["prompt_caching"]

    payload["pipecat_extensions"] = extensions
    return payload

def _select_available_model(models_data: list, requested_model: str | None = None) -> str | None:
    """Selects a valid model ID from an OpenAI-compatible /v1/models response."""
    if not isinstance(models_data, list) or not models_data:
        return None

    req_lower = (requested_model or "").lower()
    loaded = []
    all_ids = []
    for entry in models_data:
        if not isinstance(entry, dict):
            continue
        model_id = entry.get("id")
        if not model_id:
            continue
        all_ids.append(model_id)
        status = entry.get("status")
        if isinstance(status, dict) and status.get("value") == "loaded":
            loaded.append(model_id)

    if not all_ids:
        return None

    if req_lower:
        for model_id in loaded:
            if req_lower in model_id.lower():
                return model_id
    if loaded:
        return loaded[0]
    if req_lower:
        for model_id in all_ids:
            if req_lower in model_id.lower():
                return model_id
    return all_ids[0]

async def _post_chat_with_model_fallback(
    client: httpx.AsyncClient,
    chat_url: str,
    payload: dict,
    timeout: float = 120,
) -> httpx.Response:
    """Posts a chat completion request, retrying once with a discovered model ID on 400 model-not-found."""
    res = await client.post(chat_url, json=payload, timeout=timeout)
    if res.status_code == 400:
        err_text = (res.text or "").lower()
        if "model" in err_text or "not found" in err_text or not err_text:
            models_url = chat_url.rsplit("/chat/completions", 1)[0] + "/models"
            try:
                models_res = await client.get(models_url, timeout=5.0)
                if models_res.status_code == 200:
                    models_data = models_res.json().get("data", [])
                    fallback_model = _select_available_model(models_data, payload.get("model"))
                    if fallback_model and fallback_model != payload.get("model"):
                        logging.warning(
                            f"Model '{payload.get('model')}' rejected by {chat_url}; "
                            f"retrying with available model '{fallback_model}'."
                        )
                        retry_payload = payload.copy()
                        retry_payload["model"] = fallback_model
                        res = await client.post(chat_url, json=retry_payload, timeout=timeout)
            except Exception as lookup_err:
                logging.debug(f"Model fallback lookup failed for {models_url}: {lookup_err}")
    res.raise_for_status()
    return res

def _format_llm_error(tier: str, exc: Exception) -> str:
    """Formats an LLM request exception, including HTTP response body details when available."""
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        detail = (exc.response.text or "").strip()
        if detail:
            if len(detail) > 300:
                detail = detail[:300] + "..."
            return f"Error interacting with {tier} model: {exc} | Response: {detail}"
    return f"Error interacting with {tier} model: {exc}"

# Discovers the main LLM service for agent inference
async def discover_main_llm_service(consul_http_addr=None):
    env_override = os.getenv("LLM_BASE_URL")
    if env_override:
        return env_override.rstrip("/")

    consul_host = os.getenv("CONSUL_HOST", os.getenv("CLUSTER_IP", "127.0.0.1"))
    consul_port = os.getenv("CONSUL_PORT", "8500")
    consul_url = consul_http_addr or f"http://{consul_host}:{consul_port}"
    token = secret_manager.get_secret("CONSUL_HTTP_TOKEN")
    headers = {"X-Consul-Token": token} if token else {}

    candidates = ["vllm-main", "vllm-server", "vllm", "smol-agent-server", "expert-api-main", "llama-api-main", "llamacpp-rpc-api", "router-api"]
    try:
        async with httpx.AsyncClient() as client:
            for service in candidates:
                try:
                    resp = await client.get(f"{consul_url}/v1/health/service/{service}?passing", headers=headers, timeout=2.0)
                    if resp.status_code == 200:
                        instances = resp.json()
                        if instances:
                            addr = instances[0]["Service"]["Address"]
                            port = instances[0]["Service"]["Port"]
                            return f"http://{addr}:{port}/v1"
                except Exception:
                    pass
    except Exception:
        pass

    return f"http://{consul_host}:8091/v1"

@registry.register
class VisionLLMNode(Node):
    """A node that calls the main vision-capable LLM."""
    async def execute(self, context: WorkflowContext):
        messages = self.get_input(context, "messages")

        base_url = await discover_main_llm_service()
        chat_url = f"{base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        # We need a way to get the vision model name
        vision_model_name = os.getenv("VISION_MODEL_NAME", "llava-llama-3")
        payload = {"model": vision_model_name, "messages": messages, "max_tokens": 1024, "temperature": 0.7}

        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(chat_url, headers=headers, json=payload, timeout=120)
            response.raise_for_status()
            result = response.json()["choices"][0]["message"]["content"]
            self.set_output(context, "response_text", result)
        except (httpx.RequestError, KeyError, IndexError) as e:
            print(f"Error calling/parsing vision LLM: {e}")
            self.set_output(context, "response_text", "Error interacting with vision model.")

@registry.register
class PromptBuilderNode(Node):
    """A node that constructs the prompt for the LLM."""
    async def execute(self, context: WorkflowContext):
        system_prompt = self.get_input(context, "system_prompt")
        user_text = self.get_input(context, "user_text")
        screenshot = self.get_input(context, "screenshot")
        tool_result = self.get_input(context, "tool_result")

        # In a real implementation, we would manage a persistent message history.
        # For now, we'll just build it fresh on each turn.
        messages = [
            {"role": "system", "content": [{"type": "text", "text": system_prompt}]},
            {"role": "user", "content": [
                {"type": "text", "text": user_text},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{screenshot}"}}
            ]}
        ]

        if tool_result:
            messages.append({"role": "tool", "content": [{"type": "text", "text": tool_result}]})

        self.set_output(context, "messages", messages)

@registry.register
class SimpleLLMNode(Node):
    """A simple LLM node with configurable model tiers and Ensembling support."""
    async def execute(self, context: WorkflowContext):
        # 1. Gather Inputs
        messages = None
        # Check if 'messages' is a configured input
        if any(i["name"] == "messages" for i in self.config.get("inputs", [])):
             messages = self.get_input(context, "messages")

        if not messages:
            # Fallback to constructing messages from user_text or other inputs
            user_text = ""
            if any(i["name"] == "user_text" for i in self.config.get("inputs", [])):
                 user_text = self.get_input(context, "user_text") or ""

            # Aggregate other inputs (e.g. reports, file_content, context_summary)
            # This ensures that any input connected to this node is included in the prompt
            for input_config in self.config.get("inputs", []):
                 name = input_config["name"]
                 if name not in ["messages", "user_text", "reasoning", "system_prompt"]:
                     val = self.get_input(context, name)
                     if val:
                         user_text += f"\n\n--- {name.replace('_', ' ').title()} ---\n{val}\n---------------------------"

            if not user_text:
                user_text = "Hello"

            system_prompt = self.config.get("system_prompt", "You are a helpful assistant.")
            # Allow overriding system prompt via input
            if any(i["name"] == "system_prompt" for i in self.config.get("inputs", [])):
                input_system_prompt = self.get_input(context, "system_prompt")
                if input_system_prompt:
                    system_prompt = input_system_prompt

            if len(system_prompt) > 4000:
                system_prompt = system_prompt[:4000] + "\n[System prompt truncated for context limit]"

            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_text}
            ]

        # 2. Determine Service based on Tier
        tier = self.config.get("model_tier", "balanced")
        consul_http_addr = context.global_inputs.get("consul_http_addr")

        tier_candidates = {
            "fast": ["vllm-main", "smol-agent-server", "expert-api-main", "rpc-router"],
            "capable": ["vllm-main", "expert-api-external", "expert-api-coding", "smol-agent-server", "rpc-coding"],
            "balanced": ["vllm-main", "expert-api-external", "smol-agent-server", "expert-api-main", "rpc-main"]
        }
        candidates = tier_candidates.get(tier, ["smol-agent-server", "expert-api-main"])
        target_service = candidates[0]
        chat_url = None
        response_text = f"Error: Could not reach {tier} service."

        # 3. Discovery
        if consul_http_addr:
            try:
                token = secret_manager.get_secret("CONSUL_HTTP_TOKEN")
                headers = {"X-Consul-Token": token} if token else {}
                async with httpx.AsyncClient(headers=headers) as client:
                    for srv in candidates:
                        try:
                            response = await client.get(f"{consul_http_addr}/v1/health/service/{srv}?passing", timeout=2.0)
                            if response.status_code == 200:
                                services = response.json()
                                if services:
                                    svc = services[0]['Service']
                                    address = svc['Address']
                                    port = svc['Port']
                                    chat_url = f"http://{address}:{port}/v1/chat/completions"
                                    model_tag = next((t.split("=", 1)[1] for t in svc.get("Tags", []) if t.startswith("model=")), None)
                                    target_service = model_tag or self.config.get("config", {}).get("model") or self.config.get("model") or srv
                                    break
                        except Exception:
                            continue
            except Exception as e:
                logging.warning(f"Consul discovery error in SimpleLLMNode: {e}")

        if not chat_url:
            base_url = await discover_main_llm_service(consul_http_addr)
            chat_url = f"{base_url}/chat/completions"
            target_service = "smol-agent-server"

        # 4. Call Service
        if chat_url:
            try:
                async with httpx.AsyncClient() as client:

                        # CHECK FOR ENSEMBLING
                        ensemble_size = self.config.get("ensemble_size", 1)
                        # Also allow overriding from input
                        if any(i["name"] == "ensemble_size" for i in self.config.get("inputs", [])):
                             input_size = self.get_input(context, "ensemble_size")
                             if input_size:
                                 ensemble_size = int(input_size)

                        payload = {
                            "model": target_service,
                            "messages": messages,
                            "temperature": 0.7
                        }

                        # Check for reasoning config
                        reasoning_config = None
                        if any(i["name"] == "reasoning" for i in self.config.get("inputs", [])):
                            reasoning_config = self.get_input(context, "reasoning")
                        reasoning_config = reasoning_config or self.config.get("reasoning")

                        if reasoning_config:
                            payload["reasoning"] = reasoning_config

                        payload = build_extensible_payload(payload, context, self.config)

                        if ensemble_size <= 1:
                            # Standard Single Execution
                            llm_res = await _post_chat_with_model_fallback(client, chat_url, payload, timeout=120)
                            response_data = llm_res.json()
                            response_text = response_data["choices"][0]["message"]["content"]

                            reasoning_details = response_data["choices"][0]["message"].get("reasoning_details") or \
                                                response_data["choices"][0]["message"].get("reasoning")
                            if reasoning_details:
                                 self.set_output(context, "reasoning_details", reasoning_details)
                        else:
                            # ENSEMBLE EXECUTION (Best-of-N)
                            tasks = []
                            for i in range(ensemble_size):
                                # Vary temperature slightly if needed, or rely on inherent stochasticity
                                # Here we keep it simple or slightly boost temp for variety
                                p = payload.copy()
                                if i > 0:
                                    p["temperature"] = 0.8 # Slightly higher for candidates

                                tasks.append(_post_chat_with_model_fallback(client, chat_url, p, timeout=120))

                            results = await asyncio.gather(*tasks, return_exceptions=True)
                            candidates = []
                            for r in results:
                                if isinstance(r, httpx.Response) and r.status_code == 200:
                                    candidates.append(r.json()["choices"][0]["message"]["content"])

                            if not candidates:
                                response_text = "Error: All ensemble calls failed."
                            elif len(candidates) == 1:
                                response_text = candidates[0]
                            else:
                                # SELECT BEST CANDIDATE
                                # We ask the same model (or a fast one) to pick the best.
                                # Using the same model for simplicity.
                                selection_prompt = "Select the most coherent, complete, and correct response from the following options. Respond ONLY with the index number (e.g., 0, 1, 2).\n\n"
                                for idx, cand in enumerate(candidates):
                                    selection_prompt += f"--- Option {idx} ---\n{cand}\n\n"

                                sel_payload = {
                                    "model": target_service,
                                    "messages": [{"role": "user", "content": selection_prompt}],
                                    "temperature": 0.0
                                }
                                sel_payload = build_extensible_payload(sel_payload, context, self.config)
                                sel_res = await client.post(chat_url, json=sel_payload, timeout=60)
                                if sel_res.status_code == 200:
                                    sel_text = sel_res.json()["choices"][0]["message"]["content"]
                                    match = re.search(r"\d+", sel_text)
                                    if match:
                                        best_idx = int(match.group(0))
                                        if 0 <= best_idx < len(candidates):
                                            response_text = candidates[best_idx]
                                        else:
                                            response_text = candidates[0]
                                    else:
                                        response_text = candidates[0]
                                else:
                                    response_text = candidates[0]


            except Exception as e:
                print(f"Error in SimpleLLMNode ({tier}): {e}")
                response_text = _format_llm_error(tier, e)

        self.set_output(context, "response", response_text)

from collections import defaultdict
import time
import socket
from typing import Dict, List

_cold_request_counts: Dict[str, List[float]] = defaultdict(list)

@registry.register
class ExpertRouterNode(Node):
    """A node that routes a query to a specific expert LLM service."""
    async def execute(self, context: WorkflowContext):
        expert_name = self.get_input(context, "expert_name")
        query = self.get_input(context, "query")
        consul_http_addr = context.global_inputs.get("consul_http_addr")

        if not expert_name or not query or not consul_http_addr:
            self.set_output(context, "expert_response", "Error: expert_name, query, and consul_http_addr are required.")
            return

        service_name = f"rpc-{expert_name}"
        expert_response = f"Could not find or contact expert service: {expert_name}"

        try:
            token = secret_manager.get_secret("CONSUL_HTTP_TOKEN")
            headers = {"X-Consul-Token": token} if token else {}
            async with httpx.AsyncClient(headers=headers) as client:
                response = await client.get(f"{consul_http_addr}/v1/health/service/{service_name}?passing")
                response.raise_for_status()
                services = response.json()

                if services:
                    address = services[0]['Service']['Address']
                    port = services[0]['Service']['Port']
                    base_url = f"http://{address}:{port}/v1"

                    # We need a way to get the system prompt for the expert
                    # For now, we'll just send the query.
                    payload = {"model": expert_name, "messages": [{"role": "user", "content": query}]}

                    # Check for reasoning config
                    reasoning_config = self.get_input(context, "reasoning") or self.config.get("reasoning")
                    if reasoning_config:
                        payload["reasoning"] = reasoning_config

                    payload = build_extensible_payload(payload, context, self.config)

                    chat_url = f"{base_url}/chat/completions"

                    expert_res = await client.post(chat_url, json=payload, timeout=120)
                    expert_res.raise_for_status()
                    expert_data = expert_res.json()
                    expert_response = expert_data["choices"][0]["message"]["content"]

                    reasoning_details = expert_data["choices"][0]["message"].get("reasoning_details") or \
                                        expert_data["choices"][0]["message"].get("reasoning")
                    if reasoning_details:
                        self.set_output(context, "reasoning_details", reasoning_details)
                else:
                    # CAR: Service is cold. Track request.
                    now = time.time()
                    _cold_request_counts[service_name].append(now)
                    # Clean up old requests (e.g., older than 5 minutes)
                    _cold_request_counts[service_name] = [t for t in _cold_request_counts[service_name] if now - t < 300]

                    request_count = len(_cold_request_counts[service_name])
                    logging.info(f"ExpertRouterNode: {service_name} is cold. Request count in last 5m: {request_count}")

                    # Backfill (Wakeup) logic if threshold met
                    if request_count >= 2:
                        logging.info(f"ExpertRouterNode: Threshold met for {service_name}. Triggering background wakeup.")
                        asyncio.create_task(self._trigger_wakeup(client, consul_http_addr, service_name))

                    # Substitute logic: Route to rpc-main instead
                    logging.info(f"ExpertRouterNode: Falling back to substitute service 'rpc-main' for '{expert_name}'.")
                    sub_service_name = "rpc-main"
                    sub_response = await client.get(f"{consul_http_addr}/v1/health/service/{sub_service_name}?passing")
                    sub_response.raise_for_status()
                    sub_services = sub_response.json()

                    if sub_services:
                        address = sub_services[0]['Service']['Address']
                        port = sub_services[0]['Service']['Port']
                        base_url = f"http://{address}:{port}/v1"

                        payload = {
                            "model": "rpc-main",
                            "messages": [{"role": "system", "content": f"You are acting as a substitute for the {expert_name} expert. Answer the following query as best you can."}, {"role": "user", "content": query}]
                        }

                        reasoning_config = self.get_input(context, "reasoning") or self.config.get("reasoning")
                        if reasoning_config:
                            payload["reasoning"] = reasoning_config

                        payload = build_extensible_payload(payload, context, self.config)

                        chat_url = f"{base_url}/chat/completions"

                        expert_res = await client.post(chat_url, json=payload, timeout=120)
                        expert_res.raise_for_status()
                        expert_data = expert_res.json()
                        expert_response = f"[Substitute response from {sub_service_name}]: " + expert_data["choices"][0]["message"]["content"]

                        reasoning_details = expert_data["choices"][0]["message"].get("reasoning_details") or \
                                            expert_data["choices"][0]["message"].get("reasoning")
                        if reasoning_details:
                            self.set_output(context, "reasoning_details", reasoning_details)
                    else:
                        expert_response = f"Could not find expert service {expert_name} OR substitute service {sub_service_name}."

        except (httpx.RequestError, KeyError, IndexError) as e:
            print(f"Error routing to expert {expert_name}: {e}")

        self.set_output(context, "expert_response", expert_response)

    async def _trigger_wakeup(self, client: httpx.AsyncClient, consul_http_addr: str, service_name: str):
        """Sends a dummy request to the cold service's port to trigger the power agent."""
        try:
            response = await client.get(f"{consul_http_addr}/v1/catalog/service/{service_name}")
            response.raise_for_status()
            services = response.json()
            if services:
                address = services[0]['ServiceAddress'] or services[0]['Address']
                port = services[0]['ServicePort']
                logging.info(f"Sending wakeup ping to {service_name} at {address}:{port}")

                # Send a simple dummy TCP connection to wake it up
                reader, writer = await asyncio.open_connection(address, port)
                writer.close()
                await writer.wait_closed()
            else:
                logging.warning(f"Could not find catalog entry for {service_name} to wake it up.")
        except Exception as e:
            logging.error(f"Error triggering wakeup for {service_name}: {e}")

@registry.register
class EvaluatorNode(Node):
    """
    Evaluates a sub-agent's trace and outcome to decide whether to pass it forward.
    Input: 'objective', 'result', and optionally 'trace'.
    Output: 'status' (PASS/FAIL) and 'feedback'.
    """
    async def execute(self, context: WorkflowContext):
        objective = self.get_input(context, "objective")
        result = self.get_input(context, "result")
        trace = self.get_input(context, "trace")

        if not objective or not result:
            self.set_output(context, "status", "FAIL")
            self.set_output(context, "feedback", "Error: 'objective' and 'result' are required for evaluation.")
            return

        consul_http_addr = context.global_inputs.get("consul_http_addr")
        judge_service = self.config.get("judge_service", "rpc-main")

        system_prompt = (
            "You are an expert evaluator assessing the work of an AI sub-agent. "
            "Your job is to determine if the agent successfully achieved the specified objective based on the final result and the execution trace (if provided). "
            "Evaluate based on accuracy, completeness, and adherence to the objective.\n\n"
            "If the objective is fully met, output 'PASS' as the status and leave the critique empty or state 'Good job'.\n"
            "If the objective is not met, output 'FAIL' as the status and provide specific, actionable feedback on what went wrong and how to fix it.\n\n"
            "You MUST respond ONLY with a valid JSON object in the following format, with no other text or markdown:\n"
            '{"status": "PASS" or "FAIL", "feedback": "your feedback here"}'
        )

        user_content = f"Objective: {objective}\n\nFinal Result: {result}\n"
        if trace:
            user_content += f"\nExecution Trace:\n{trace}\n"

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content}
        ]

        payload = {
            "model": judge_service,
            "messages": messages,
            "temperature": 0.1
        }

        payload = build_extensible_payload(payload, context, self.config)

        status = "FAIL"
        feedback = "Evaluation failed due to service error."

        if consul_http_addr:
            try:
                token = secret_manager.get_secret("CONSUL_HTTP_TOKEN")
                headers = {"X-Consul-Token": token} if token else {}

                async with httpx.AsyncClient(headers=headers) as client:
                    resp = await client.get(f"{consul_http_addr}/v1/health/service/{judge_service}?passing")
                    resp.raise_for_status()
                    services = resp.json()

                    if services:
                        address = services[0]['Service']['Address']
                        port = services[0]['Service']['Port']
                        base_url = f"http://{address}:{port}/v1"
                        chat_url = f"{base_url}/chat/completions"

                        judge_res = await client.post(chat_url, json=payload, timeout=120)
                        judge_res.raise_for_status()
                        judge_response_text = judge_res.json()["choices"][0]["message"]["content"]

                        import json
                        try:
                            start_idx_json = judge_response_text.find('{')
                            end_idx_json = judge_response_text.rfind('}')
                            if start_idx_json != -1 and end_idx_json != -1 and end_idx_json > start_idx_json:
                                json_str = judge_response_text[start_idx_json:end_idx_json+1]
                                judge_data = json.loads(json_str)
                            else:
                                judge_data = {"status": "FAIL", "feedback": f"Failed to parse judge output: {judge_response_text}"}
                        except json.JSONDecodeError:
                            judge_data = {"status": "FAIL", "feedback": f"Invalid JSON from judge: {judge_response_text}"}

                        status = judge_data.get("status", "FAIL")
                        feedback = judge_data.get("feedback", "")
                    else:
                        feedback = f"Error: Judge service {judge_service} not found in Consul."

            except Exception as e:
                logging.error(f"Error in EvaluatorNode: {e}")
                feedback = f"Error communicating with judge service: {e}"

        self.set_output(context, "status", status)
        self.set_output(context, "feedback", feedback)

@registry.register
class ExternalLLMNode(Node):
    """A node that calls an external LLM service directly (e.g., OpenRouter, OpenAI)."""
    async def execute(self, context: WorkflowContext):
        expert_id = self.config.get("expert_id")
        raw_input = self.get_input(context, "messages")
        external_experts_config = context.global_inputs.get("external_experts_config", {})

        # Construct messages payload
        messages = []

        # 1. Add System Prompt from Config
        system_prompt = self.config.get("system_prompt")
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})

        # 2. Handle Input
        if isinstance(raw_input, str):
            messages.append({"role": "user", "content": raw_input})
        elif isinstance(raw_input, list):
            messages.extend(raw_input)
        else:
            # Fallback for unexpected types
            messages.append({"role": "user", "content": str(raw_input)})

        if not expert_id:
             self.set_output(context, "response", "Error: expert_id is required in node config.")
             return

        if expert_id not in external_experts_config:
             self.set_output(context, "response", f"Error: Expert '{expert_id}' not found in external configuration.")
             return

        expert_config = external_experts_config[expert_id]
        base_url = expert_config.get("base_url")
        api_key_env = expert_config.get("api_key_env")
        model = expert_config.get("model")

        api_key = secret_manager.get_secret(api_key_env) if api_key_env else None
        if api_key_env and not api_key:
             self.set_output(context, "response", f"Error: API key environment variable '{api_key_env}' not found in SecretManager.")
             return

        # Prepare payload
        payload = {
            "model": model,
            "messages": messages,
            "temperature": self.config.get("temperature", 0.7)
        }

        # Support reasoning parameters if provided in input
        reasoning_config = self.get_input(context, "reasoning")
        if reasoning_config:
             payload["reasoning"] = reasoning_config

        chat_url = f"{base_url}/chat/completions"
        headers = {
            "Content-Type": "application/json"
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        # OpenRouter specific headers
        if "openrouter.ai" in base_url:
             headers["HTTP-Referer"] = "https://pipecat-agent.internal"
             headers["X-Title"] = "Pipecat Agent"

        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(chat_url, headers=headers, json=payload, timeout=120)
                response.raise_for_status()
                response_data = response.json()
                result = response_data["choices"][0]["message"]["content"]

                # Check for reasoning details
                reasoning_details = response_data["choices"][0]["message"].get("reasoning_details") or \
                                    response_data["choices"][0]["message"].get("reasoning")
                if reasoning_details:
                     self.set_output(context, "reasoning_details", reasoning_details)

                self.set_output(context, "response", result)

        except Exception as e:
            print(f"Error calling external expert {expert_id}: {e}")
            self.set_output(context, "response", f"Error calling external expert: {e}")
@registry.register
class DynamicRouterNode(Node):
    """
    Implements the Routing Pattern (Conditional Intelligence) by dynamically
    deciding which path a request should take based on LLM classification.
    """
    async def execute(self, context: WorkflowContext):
        query = self.get_input(context, "user_text")

        # `self.config` typically contains the config defined in yaml for the node.
        # Fallback to direct lookup if "config" dictionary doesn't exist
        node_config = self.config.get("config", self.config)

        target_service = node_config.get("model_service", "rpc-main")
        routes = node_config.get("routes", ["booker", "info", "unclear"])

        if not query:
             self.set_output(context, "decision", "unclear")
             self.set_output(context, "unclear", query)
             for route in routes:
                 if route != "unclear":
                     self.set_output(context, route, None)
             return

        consul_http_addr = context.global_inputs.get("consul_http_addr")

        system_prompt = node_config.get("system_prompt")
        if not system_prompt:
            system_prompt = (
                "Analyze the user's request and determine which specialist handler should process it.\n"
                f"Available routes: {', '.join(routes)}.\n"
                "If the request is related to booking flights or hotels, output 'booker'.\n"
                "For all other general information questions, output 'info'.\n"
                "If the request is unclear or doesn't fit either category, output 'unclear'.\n"
                f"ONLY output one word from the available routes list."
            )

        decision = "unclear" # Default fallback

        if consul_http_addr:
            try:
                token = secret_manager.get_secret("CONSUL_HTTP_TOKEN")
                headers = {"X-Consul-Token": token} if token else {}

                async with httpx.AsyncClient(headers=headers) as client:
                    response = await client.get(f"{consul_http_addr}/v1/health/service/{target_service}?passing")
                    response.raise_for_status()
                    services = response.json()

                    if services:
                        address = services[0]['Service']['Address']
                        port = services[0]['Service']['Port']
                        base_url = f"http://{address}:{port}/v1"
                        chat_url = f"{base_url}/chat/completions"

                        messages = [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": query}
                        ]

                        payload = {
                            "model": target_service,
                            "messages": messages,
                            "temperature": 0.0 # Deterministic routing
                        }

                        payload = build_extensible_payload(payload, context, self.config)

                        res = await client.post(chat_url, json=payload, timeout=30)
                        res.raise_for_status()
                        decision = res.json()["choices"][0]["message"]["content"].strip().lower()

                        # Validate decision is one of the allowed routes
                        if decision not in routes:
                            decision = "unclear"

            except Exception as e:
                logging.error(f"Error in DynamicRouterNode: {e}")
                decision = "unclear"

        # We output the original request on the decided port
        self.set_output(context, "decision", decision)

        # Output the request to the specific dynamic port
        self.set_output(context, decision, query)

        # Set all other route ports to None so conditional logic downstream works
        for route in routes:
            if route != decision:
                self.set_output(context, route, None)


class ModelCapabilitiesRegistry:
    """
    A registry mapping model families to specific capabilities and features.
    """
    _registry = {
        "planner": {"supports_reasoning_effort": True},
        "executor": {"supports_reasoning_effort": True},
        "opusplan": {"supports_reasoning_effort": True},
        "claude-3-7-sonnet": {"supports_reasoning_effort": True},
        "o1": {"supports_reasoning_effort": True},
        "o3": {"supports_reasoning_effort": True},
        "deepseek-reasoner": {"supports_reasoning_effort": True},
    }

    @classmethod
    def get_capabilities(cls, model_name: str) -> dict:
        capabilities = {}
        for key, value in cls._registry.items():
            if key in model_name.lower():
                capabilities.update(value)
        return capabilities

@registry.register
class LLMRouterNode(Node):
    """
    Routes a query to the best available expert using LLMRouter.
    """
    async def execute(self, context: WorkflowContext):
        query = self.get_input(context, "user_text")

        try:
            from llmrouter.models import KNNRouter
            import os

            # Determine paths for the trained router. Since we are running dynamically,
            # we check if the trained model exists. If not, fallback to heuristic logic.
            base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            model_path = os.path.join(base_dir, "router_trained_model.pkl")
            config_path = os.path.join(base_dir, "router_config.yaml")

            if os.path.exists(model_path) and os.path.exists(config_path):
                # We have a fully trained LLMRouter instance
                router = KNNRouter(config_path)
                route_result = router.route_single({"query": query})
                selected_model = route_result.get("model_name", "llama-3-8b")
                # knn_model returns a numpy str in some versions, so we cast it to standard string
                selected_model = str(selected_model)
            else:
                # Simple heuristic fallback (PoC logic) mimicking what a router might do
                if "code" in query.lower() or "python" in query.lower() or "function" in query.lower():
                    selected_model = "qwen2.5-coder"
                elif "vision" in query.lower() or "see" in query.lower() or "image" in query.lower():
                    selected_model = "llava-llama-3"
                else:
                    selected_model = "llama-3-8b"

            # Map selected model to Consul service
            service_mapper = {
                "qwen2.5-coder": "rpc-coding",
                "llava-llama-3": "rpc-vision", # Hypothetical
                "llama-3-8b": "rpc-main",
                "phi-3": "rpc-router"
            }

            service_name = service_mapper.get(selected_model, "rpc-main")

            # Reusing logic similar to SimpleLLMNode to call the service
            consul_http_addr = context.global_inputs.get("consul_http_addr")
            response_text = f"Error: Could not reach {service_name}."

            if consul_http_addr:
                token = secret_manager.get_secret("CONSUL_HTTP_TOKEN")
                headers = {"X-Consul-Token": token} if token else {}
                async with httpx.AsyncClient(headers=headers) as client:
                    response = await client.get(f"{consul_http_addr}/v1/health/service/{service_name}?passing")
                    response.raise_for_status()
                    services = response.json()

                    if services:
                        address = services[0]['Service']['Address']
                        port = services[0]['Service']['Port']
                        base_url = f"http://{address}:{port}/v1"

                        payload = {
                            "model": service_name,
                            "messages": [{"role": "user", "content": query}],
                            "temperature": 0.7
                        }

                        # Dynamically inject feature flags like reasoning effort
                        caps = ModelCapabilitiesRegistry.get_capabilities(selected_model)
                        if caps.get("supports_reasoning_effort"):
                            payload["reasoning_effort"] = context.global_inputs.get("reasoning_effort", "medium")

                        payload = build_extensible_payload(payload, context, self.config)

                        chat_url = f"{base_url}/chat/completions"
                        llm_res = await client.post(chat_url, json=payload, timeout=120)
                        llm_res.raise_for_status()
                        response_text = llm_res.json()["choices"][0]["message"]["content"]
                    else:
                        response_text = f"Error: Service {service_name} (mapped from {selected_model}) not found."

        except ImportError:
            response_text = "Error: LLMRouter library not installed."
        except Exception as e:
            print(f"Error in LLMRouterNode: {e}")
            response_text = f"Error routing query: {e}"

        self.set_output(context, "response", response_text)

@registry.register
class LoopedReasoningNode(Node):
    """
    Implements iterative latent reasoning (Ouro concept) using standard LLMs.
    It loops through a critique-and-refine process before outputting the final answer.
    """
    async def execute(self, context: WorkflowContext):
        user_text = self.get_input(context, "user_text")

        node_config = self.config.get("config", {})
        iterations = node_config.get("iterations", self.config.get("iterations", 3))
        target_service = node_config.get("model_service", self.config.get("model_service", "rpc-main"))
        judge_service = node_config.get("judge_service", self.config.get("judge_service", target_service))

        input_iterations = self.get_input(context, "iterations")
        if input_iterations:
            try:
                iterations = int(input_iterations)
            except ValueError:
                pass

        if not user_text:
             self.set_output(context, "response", "Error: No user_text provided.")
             return

        consul_http_addr = context.global_inputs.get("consul_http_addr")
        current_answer = None
        history = []

        if consul_http_addr:
            try:
                token = secret_manager.get_secret("CONSUL_HTTP_TOKEN")
                headers = {"X-Consul-Token": token} if token else {}

                async def get_chat_url(service_name):
                    async with httpx.AsyncClient(headers=headers) as discovery_client:
                        resp = await discovery_client.get(f"{consul_http_addr}/v1/health/service/{service_name}?passing")
                        resp.raise_for_status()
                        services = resp.json()
                        if not services:
                            return None
                        address = services[0]['Service']['Address']
                        port = services[0]['Service']['Port']
                        return f"http://{address}:{port}/v1/chat/completions"

                async with httpx.AsyncClient(headers=headers) as client:
                    chat_url = await get_chat_url(target_service)
                    judge_chat_url = await get_chat_url(judge_service)

                    if not chat_url:
                        self.set_output(context, "response", f"Error: Service {target_service} not found.")
                        return
                    if not judge_chat_url:
                        self.set_output(context, "response", f"Error: Judge service {judge_service} not found.")
                        return

                    initial_system_prompt = "You are a helpful AI assistant. Provide a comprehensive answer to the user's request."
                    messages = [
                        {"role": "system", "content": initial_system_prompt},
                        {"role": "user", "content": user_text}
                    ]

                    payload = {
                        "model": target_service,
                        "messages": messages,
                        "temperature": 0.7
                    }

                    payload = build_extensible_payload(payload, context, self.config)

                    logging.debug(f"LoopedReasoning - Initial Pass")
                    res = await client.post(chat_url, json=payload, timeout=120)
                    res.raise_for_status()
                    current_answer = res.json()["choices"][0]["message"]["content"]
                    history.append(f"Iteration 0: {current_answer}")

                    passed = False
                    for i in range(1, iterations + 1):
                        logging.debug(f"LoopedReasoning - Judge Evaluation Iteration {i}")

                        jp_parts = [
                            "You are an expert evaluator. Your task is to review the worker's answer to the user's original request.",
                            "Evaluate the answer based on:",
                            "1. Accuracy and correctness.",
                            "2. Completeness (did it answer the whole prompt?).",
                            "3. Clarity and lack of reasoning flaws.",
                            "",
                            f"User Request: '{user_text}'",
                            f"Worker Answer: '{current_answer}'",
                            "",
                            'If the answer completely and correctly addresses the request with high quality, output a status of "PASS" and leave the critique empty.',
                            'If the answer is flawed, incomplete, or needs improvement, output a status of "FAIL" and provide a specific, actionable critique for the worker to improve upon.',
                            "",
                            'You MUST respond ONLY with a valid JSON object in the following format, with no other text or markdown:',
                            '{"status": "PASS" or "FAIL", "critique": "your feedback here"}'
                        ]
                        judge_prompt = "\n".join(jp_parts)

                        judge_messages = [
                            {"role": "system", "content": "You are a strict and meticulous evaluator."},
                            {"role": "user", "content": judge_prompt}
                        ]

                        judge_payload = {
                            "model": judge_service,
                            "messages": judge_messages,
                            "temperature": 0.1
                        }
                        judge_payload = build_extensible_payload(judge_payload, context, self.config)

                        judge_res = await client.post(judge_chat_url, json=judge_payload, timeout=120)
                        judge_res.raise_for_status()
                        judge_response_text = judge_res.json()["choices"][0]["message"]["content"]

                        import json
                        try:
                            start_idx_json = judge_response_text.find('{')
                            end_idx_json = judge_response_text.rfind('}')
                            if start_idx_json != -1 and end_idx_json != -1 and end_idx_json > start_idx_json:
                                json_str = judge_response_text[start_idx_json:end_idx_json+1]
                                judge_data = json.loads(json_str)
                            else:
                                judge_data = {"status": "FAIL", "critique": f"Failed to parse judge output: {judge_response_text}"}
                        except json.JSONDecodeError:
                            judge_data = {"status": "FAIL", "critique": f"Invalid JSON from judge: {judge_response_text}"}

                        status = judge_data.get("status", "FAIL")
                        critique = judge_data.get("critique", "")

                        history.append(f"Judge Evaluation {i}: Status={status}, Critique={critique}")

                        if status == "PASS":
                            passed = True
                            break

                        logging.debug(f"LoopedReasoning - Iteration {i}")
                        rp_parts = [
                            f"Here is the user's original request:",
                            f"'{user_text}'",
                            "",
                            f"Here is your previous answer:",
                            f"'{current_answer}'",
                            "",
                            f"The judge has provided the following critique that you MUST address:",
                            f"'{critique}'",
                            "",
                            "Provide a refined and improved answer that fixes the issues mentioned in the critique. ",
                            "Do not mention the critique process in the final output unless necessary for clarity. ",
                            "Just provide the best possible answer."
                        ]
                        refine_prompt = "\n".join(rp_parts)

                        messages = [
                            {"role": "system", "content": "You are a meticulous editor and expert. Improve the previous answer based on the critique."},
                            {"role": "user", "content": refine_prompt}
                        ]

                        payload["messages"] = messages
                        payload = build_extensible_payload(payload, context, self.config)

                        res = await client.post(chat_url, json=payload, timeout=120)
                        res.raise_for_status()
                        current_answer = res.json()["choices"][0]["message"]["content"]
                        history.append(f"Iteration {i}: {current_answer}")

                    if not passed:
                        current_answer += "\n\n*[Warning: Result returned after hitting max iterations without passing judge validation]*"

            except Exception as e:
                logging.error(f"Error in LoopedReasoningNode: {e}")
                self.set_output(context, "response", f"Error: {e}")
                return

        self.set_output(context, "response", current_answer)
        trace_sep = "\n\n---\n\n"
        self.set_output(context, "trace", trace_sep.join(history))
@registry.register
class DynamicSupervisorNode(Node):
    """
    Evaluates the result of a worker node against the original prompt.
    If the result meets the requirements, it routes to 'pass_route'.
    If the result is incomplete or struggling, it routes to 'escalate_route' with feedback.
    """
    async def execute(self, context: WorkflowContext):
        user_text = self.get_input(context, "user_text")
        current_result = self.get_input(context, "current_result")

        node_config = self.config.get("config", self.config)
        judge_service = node_config.get("judge_service", "rpc-main")

        # We'll always output to these ports. One will have data, the other None.
        self.expected_outputs = ["pass_route", "escalate_route", "feedback"]

        if not user_text or not current_result:
            self.set_output(context, "escalate_route", current_result or "No result")
            self.set_output(context, "pass_route", None)
            self.set_output(context, "feedback", "Error: 'user_text' or 'current_result' missing.")
            return

        consul_http_addr = context.global_inputs.get("consul_http_addr")

        system_prompt = (
            "You are an expert supervisor evaluating an AI worker's response to a task.\n"
            "Compare the User Request with the Worker Result.\n"
            "Determine if the worker fully and correctly addressed the request, including any constraints or complex requirements.\n\n"
            "If the result is complete, accurate, and follows all instructions, output 'PASS'.\n"
            "If the worker struggled, dropped requirements, provided a partial answer, or got stuck, output 'FAIL' and provide actionable feedback on what is missing.\n\n"
            "You MUST respond ONLY with a valid JSON object in this exact format:\n"
            '{"status": "PASS" or "FAIL", "feedback": "your critique here"}'
        )

        user_content = f"User Request:\n{user_text}\n\nWorker Result:\n{current_result}"

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content}
        ]

        payload = {
            "model": judge_service,
            "messages": messages,
            "temperature": 0.1
        }

        # Need to import build_extensible_payload or ensure it's available in context

        status = "FAIL"
        feedback = "Evaluation failed due to service error."

        if consul_http_addr:
            try:
                # Use secret_manager if available, otherwise just no token
                token = secret_manager.get_secret("CONSUL_HTTP_TOKEN") if 'secret_manager' in globals() else None
                headers = {"X-Consul-Token": token} if token else {}

                async with httpx.AsyncClient(headers=headers) as client:
                    resp = await client.get(f"{consul_http_addr}/v1/health/service/{judge_service}?passing")
                    resp.raise_for_status()
                    services = resp.json()

                    if services:
                        address = services[0]['Service']['Address']
                        port = services[0]['Service']['Port']
                        base_url = f"http://{address}:{port}/v1"
                        chat_url = f"{base_url}/chat/completions"

                        if 'build_extensible_payload' in globals():
                            payload = build_extensible_payload(payload, context, self.config)

                        judge_res = await client.post(chat_url, json=payload, timeout=120)
                        judge_res.raise_for_status()
                        judge_response_text = judge_res.json()["choices"][0]["message"]["content"]

                        import json
                        try:
                            start_idx = judge_response_text.find('{')
                            end_idx = judge_response_text.rfind('}')
                            if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
                                json_str = judge_response_text[start_idx:end_idx+1]
                                judge_data = json.loads(json_str)
                            else:
                                judge_data = {"status": "FAIL", "feedback": f"Failed to parse judge output: {judge_response_text}"}
                        except json.JSONDecodeError:
                            judge_data = {"status": "FAIL", "feedback": f"Invalid JSON from judge: {judge_response_text}"}

                        status = judge_data.get("status", "FAIL")
                        feedback = judge_data.get("feedback", "")
                    else:
                        feedback = f"Error: Judge service {judge_service} not found."
            except Exception as e:
                import logging
                logging.error(f"Error in DynamicSupervisorNode: {e}")
                feedback = f"Error communicating with judge service: {e}"
        else:
             # For local testing without consul, just pass it through or mock it
             # Wait, how does local testing work for other nodes? They check consul.
             # We should probably support a direct URL fallback if needed, but let's stick to the pattern.
             pass

        self.set_output(context, "feedback", feedback)

        if status == "PASS":
            self.set_output(context, "pass_route", current_result)
            self.set_output(context, "escalate_route", None)
        else:
            self.set_output(context, "pass_route", None)
            # Pass the result AND the feedback to the next node?
            # Usually we just pass the text. Let's pass a structured string or just the feedback.
            # Actually, the escalated node needs the original user_text, the current_result, AND the feedback.
            # The escalate route can just be a trigger, and the next node grabs inputs from context, or we can pass a dict.
            # Let's pass a dict.
            escalation_payload = {
                "user_text": user_text,
                "current_result": current_result,
                "feedback": feedback
            }
            self.set_output(context, "escalate_route", escalation_payload)
