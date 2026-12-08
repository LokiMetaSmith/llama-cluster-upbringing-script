import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

for mod_name in (
    "pipecat",
    "pipecat.services",
    "pipecat.services.openai",
    "pipecat.services.openai.llm",
):
    sys.modules.setdefault(mod_name, MagicMock())

try:
    import fastapi  # noqa: F401
except ImportError:
    sys.modules.setdefault("fastapi", MagicMock())

from pipecatapp.workflow.context import WorkflowContext
from pipecatapp.workflow.nodes.llm_nodes import (
    SimpleLLMNode,
    _format_llm_error,
    _post_chat_with_model_fallback,
    _select_available_model,
)


class TestModelSelectionHelper(unittest.TestCase):
    def test_prefers_loaded_matching_model(self):
        models = [
            {"id": "other-loaded", "status": {"value": "loaded"}},
            {"id": "unsloth/gemma-4-E2B-it-GGUF:Q4_K_XL", "status": {"value": "loaded"}},
        ]
        self.assertEqual(
            _select_available_model(models, "gemma"),
            "unsloth/gemma-4-E2B-it-GGUF:Q4_K_XL",
        )

    def test_prefers_any_loaded_model_over_unloaded(self):
        models = [
            {"id": "unsloth/gemma-4-E2B-it-GGUF:Q4_K_XL", "status": {"value": "unloaded"}},
            {"id": "Swift-1.5-Flash-Next-Heretic-ReverseEngineer", "status": {"value": "loaded"}},
        ]
        self.assertEqual(
            _select_available_model(models, "gemma"),
            "Swift-1.5-Flash-Next-Heretic-ReverseEngineer",
        )

    def test_falls_back_to_substring_or_first_when_none_loaded(self):
        models = [
            {"id": "llama-3-8b"},
            {"id": "unsloth/gemma-4-E2B-it-GGUF:Q4_K_XL"},
        ]
        self.assertEqual(
            _select_available_model(models, "gemma"),
            "unsloth/gemma-4-E2B-it-GGUF:Q4_K_XL",
        )
        self.assertEqual(_select_available_model(models, "expert-api-external"), "llama-3-8b")

    def test_handles_empty_or_invalid_models_list(self):
        self.assertIsNone(_select_available_model([], "gemma"))
        self.assertIsNone(_select_available_model([{"no_id": True}], "gemma"))


class TestPostChatWithModelFallback(unittest.IsolatedAsyncioTestCase):
    async def test_retries_on_400_model_not_found_and_succeeds(self):
        client = AsyncMock()

        resp_400 = MagicMock(spec=httpx.Response)
        resp_400.status_code = 400
        resp_400.text = '{"error":{"code":400,"message":"model \'expert-api-external\' not found"}}'

        resp_models = MagicMock(spec=httpx.Response)
        resp_models.status_code = 200
        resp_models.json.return_value = {
            "data": [
                {"id": "Swift-1.5-Flash", "status": {"value": "loaded"}},
            ]
        }

        resp_200 = MagicMock(spec=httpx.Response)
        resp_200.status_code = 200
        resp_200.json.return_value = {"choices": [{"message": {"content": "PONG"}}]}
        resp_200.raise_for_status.return_value = None

        client.post.side_effect = [resp_400, resp_200]
        client.get.return_value = resp_models

        payload = {"model": "expert-api-external", "messages": [{"role": "user", "content": "ping"}]}
        result = await _post_chat_with_model_fallback(
            client, "http://192.168.1.214:8080/v1/chat/completions", payload
        )

        self.assertIs(result, resp_200)
        client.get.assert_called_once_with("http://192.168.1.214:8080/v1/models", timeout=5.0)
        self.assertEqual(client.post.call_count, 2)
        retry_payload = client.post.call_args_list[1].kwargs["json"]
        self.assertEqual(retry_payload["model"], "Swift-1.5-Flash")

    async def test_simple_llm_node_includes_response_body_on_persistent_400(self):
        node = SimpleLLMNode({"id": "router_node", "type": "SimpleLLMNode", "model_tier": "balanced"})
        context = WorkflowContext({})
        context.global_inputs["consul_http_addr"] = "http://localhost:8500"

        req = httpx.Request("POST", "http://192.168.1.214:8080/v1/chat/completions")
        resp_400 = httpx.Response(
            400,
            text='{"error":{"code":400,"message":"bad payload"}}',
            request=req,
        )

        with patch("httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__.return_value = mock_client

            mock_consul_resp = MagicMock()
            mock_consul_resp.status_code = 200
            mock_consul_resp.json.return_value = [
                {"Service": {"Address": "192.168.1.214", "Port": 8080, "Tags": []}}
            ]

            mock_models_resp = MagicMock()
            mock_models_resp.status_code = 200
            mock_models_resp.json.return_value = {"data": []}

            mock_client.get.side_effect = [mock_consul_resp, mock_models_resp]
            mock_client.post.return_value = resp_400

            node.get_input = MagicMock(side_effect=lambda ctx, name: "Reply with only the word PONG." if name == "user_text" else None)

            await node.execute(context)

            output = context.node_outputs["router_node"]["response"]
            self.assertIn("Error interacting with balanced model:", output)
            self.assertIn("bad payload", output)

    def test_format_llm_error_truncates_long_body(self):
        req = httpx.Request("POST", "http://example.com/v1/chat/completions")
        resp = httpx.Response(400, text="x" * 500, request=req)
        exc = httpx.HTTPStatusError("400 Bad Request", request=req, response=resp)
        msg = _format_llm_error("balanced", exc)
        self.assertIn("Response: " + "x" * 300 + "...", msg)


if __name__ == "__main__":
    unittest.main()
