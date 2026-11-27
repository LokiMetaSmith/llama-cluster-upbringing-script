import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from pipecatapp.workflow.context import WorkflowContext
from pipecatapp.workflow.nodes.registry import registry
from pipecatapp.workflow.nodes.system_nodes import ConsulServiceDiscoveryNode


def test_consul_service_discovery_node_registered():
    assert registry.get_node_class("ConsulServiceDiscoveryNode") is ConsulServiceDiscoveryNode


def test_consul_service_discovery_node_list_and_dict_services():
    wf_def = {
        "name": "consul_discovery_test",
        "nodes": [
            {
                "id": "discover_services",
                "type": "ConsulServiceDiscoveryNode",
            }
        ],
    }
    context = WorkflowContext(workflow_definition=wf_def)
    context.set_global_input("consul_http_addr", "http://127.0.0.1:8500")

    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json.return_value = {
        "rpc-Phi-3-mini": [],
        "llamacpp-rpc-qwen": [],
        "moe-coding": ["expert", "coding"],
        "dict-expert": {"Tags": ["expert", "math"]},
        "consul": [],
    }

    mock_client = AsyncMock()
    mock_client.get.return_value = mock_response
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None

    with patch("pipecatapp.workflow.nodes.system_nodes.httpx.AsyncClient", return_value=mock_client):
        node = ConsulServiceDiscoveryNode(config=wf_def["nodes"][0])
        asyncio.run(node.execute(context))

    assert context.node_outputs["discover_services"]["available_services"] == [
        "Phi-3-mini",
        "coding",
        "math",
        "qwen",
    ]
