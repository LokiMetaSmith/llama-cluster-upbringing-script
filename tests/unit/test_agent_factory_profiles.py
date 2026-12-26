import pytest

from pipecatapp import agent_factory


@pytest.fixture()
def dummy_tools(monkeypatch):
    """Make create_tools build dummy instances instead of real tools."""
    monkeypatch.setattr(agent_factory, "_get_cls", lambda name: (lambda *a, **k: object()))
    monkeypatch.setattr(agent_factory, "_safe_create", lambda name, fn: fn())
    return agent_factory


def test_default_profile_is_full(dummy_tools):
    tools = dummy_tools.create_tools({})
    assert "ssh" in tools and "power" in tools and "ansible" in tools


def test_standard_profile_excludes_destructive(dummy_tools):
    tools = dummy_tools.create_tools({"tool_profile": "standard"})
    for name in dummy_tools.DESTRUCTIVE_TOOLS:
        assert name not in tools
    assert "file_editor" in tools and "search" in tools


def test_minimal_profile_is_read_only(dummy_tools):
    tools = dummy_tools.create_tools({"tool_profile": "minimal"})
    assert tools
    assert set(tools) <= dummy_tools.MINIMAL_TOOLS
    assert "ssh" not in tools and "power" not in tools


def test_unknown_profile_falls_back_to_full(dummy_tools, caplog):
    with caplog.at_level("WARNING"):
        tools = dummy_tools.create_tools({"tool_profile": "nope"})
    assert "ssh" in tools


def test_agent_name_defaults(dummy_tools):
    assert "ssh" not in dummy_tools.create_tools(agent_name="main_app")
    assert "ssh" not in dummy_tools.create_tools(agent_name="judge_agent")
    assert set(dummy_tools.create_tools(agent_name="judge_agent")) <= dummy_tools.MINIMAL_TOOLS
    assert "ssh" in dummy_tools.create_tools(agent_name="worker_agent")
    assert "ssh" in dummy_tools.create_tools(agent_name="workflow_tool_node")


def test_explicit_config_profile_beats_agent_default(dummy_tools):
    tools = dummy_tools.create_tools({"tool_profile": "full"}, agent_name="judge_agent")
    assert "ssh" in tools


def test_allowlist_and_denylist_override_profile(dummy_tools):
    tools = dummy_tools.create_tools(
        {"tool_profile": "full", "tool_allowlist": ["search", "goal"], "tool_denylist": ["goal"]}
    )
    assert tools.keys() == {"search"}
