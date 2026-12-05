import pytest
import asyncio
from pipecatapp.workflow.context import WorkflowContext
from pipecatapp.workflow.nodes.tool_nodes import ToolExecutorNode
from pipecatapp.tools.frugal_sandbox_tool import FrugalSandboxTool
from pipecatapp.agent_factory import _safe_create

@pytest.mark.asyncio
async def test_tool_executor_resolves_from_tools_dict_in_global_inputs():
    """Verify ToolExecutorNode resolves tools when provided via tools_dict in global_inputs."""
    node_config = {
        "id": "test_executor",
        "type": "ToolExecutorNode",
        "inputs": [
            {
                "name": "tool_call_data",
                "value": {
                    "tool": "frugal_sandbox.run",
                    "args": {
                        "task_query": "Calculate sum 2+2",
                        "proposed_code": "print(2 + 2)"
                    }
                }
            }
        ]
    }
    wf_def = {"nodes": [node_config]}
    context = WorkflowContext(wf_def)
    
    sandbox_tool = FrugalSandboxTool()
    context.global_inputs["tools_dict"] = {"frugal_sandbox": sandbox_tool}
    
    node = ToolExecutorNode(node_config)
    await node.execute(context)
    result = context.node_outputs.get("test_executor", {}).get("tool_result")
    assert result is not None
    assert "4" in str(result)

@pytest.mark.asyncio
async def test_tool_executor_resolves_without_method_dot():
    """Verify ToolExecutorNode resolves default run method when tool string lacks dot."""
    node_config = {
        "id": "test_executor_nodot",
        "type": "ToolExecutorNode",
        "inputs": [
            {
                "name": "tool_call_data",
                "value": {
                    "tool": "frugal_sandbox",
                    "args": {
                        "task_query": "Calculate 3*3",
                        "proposed_code": "print(3 * 3)"
                    }
                }
            }
        ]
    }
    wf_def = {"nodes": [node_config]}
    context = WorkflowContext(wf_def)
    
    sandbox_tool = FrugalSandboxTool()
    context.global_inputs["tools"] = {"frugal_sandbox": sandbox_tool}
    
    node = ToolExecutorNode(node_config)
    await node.execute(context)
    result = context.node_outputs.get("test_executor_nodot", {}).get("tool_result")
    assert result is not None
    assert "9" in str(result)

@pytest.mark.asyncio
async def test_tool_executor_graceful_missing_tool():
    """Verify ToolExecutorNode handles missing tools gracefully without raising uncaught exception."""
    node_config = {
        "id": "test_executor_missing",
        "type": "ToolExecutorNode",
        "inputs": [
            {
                "name": "tool_call_data",
                "value": {
                    "tool": "non_existent_tool.run",
                    "args": {}
                }
            }
        ]
    }
    wf_def = {"nodes": [node_config]}
    context = WorkflowContext(wf_def)
    context.global_inputs["tools_dict"] = {}
    
    node = ToolExecutorNode(node_config)
    # Should not raise exception
    await node.execute(context)
    result = context.node_outputs.get("test_executor_missing", {}).get("tool_result")
    assert result is not None
    assert "Tool 'non_existent_tool' not found" in result

def test_agent_factory_safe_create():
    """Verify _safe_create catches errors without crashing."""
    def broken_factory():
        raise RuntimeError("simulated factory failure")
    
    res = _safe_create("broken_tool", broken_factory)
    assert res is None

@pytest.mark.asyncio
async def test_tool_executor_handles_string_args():
    """Verify ToolExecutorNode parses JSON-string args and rejects non-dict args cleanly."""
    sandbox_tool = FrugalSandboxTool()

    # 1. Valid JSON object string
    node_config = {
        "id": "test_executor_str_json",
        "type": "ToolExecutorNode",
        "inputs": [
            {
                "name": "tool_call_data",
                "value": {
                    "tool": "frugal_sandbox.run",
                    "args": '{"task_query": "Calculate 5+5", "proposed_code": "print(5 + 5)"}'
                }
            }
        ]
    }
    context = WorkflowContext({"nodes": [node_config]})
    context.global_inputs["tools_dict"] = {"frugal_sandbox": sandbox_tool}
    await ToolExecutorNode(node_config).execute(context)
    result = context.node_outputs.get("test_executor_str_json", {}).get("tool_result")
    assert "10" in str(result)

    # 2. Unparseable plain string
    node_config_bad = {
        "id": "test_executor_str_bad",
        "type": "ToolExecutorNode",
        "inputs": [
            {
                "name": "tool_call_data",
                "value": {
                    "tool": "frugal_sandbox.run",
                    "args": "not json"
                }
            }
        ]
    }
    context_bad = WorkflowContext({"nodes": [node_config_bad]})
    context_bad.global_inputs["tools_dict"] = {"frugal_sandbox": sandbox_tool}
    await ToolExecutorNode(node_config_bad).execute(context_bad)
    result_bad = context_bad.node_outputs.get("test_executor_str_bad", {}).get("tool_result")
    assert "Tool argument validation failed" in str(result_bad)
