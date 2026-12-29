"""Unit tests for AmbientObserver, Two-Speed Capability Promotion, and World Model auto-discovery."""

from pipecatapp.ambient_observer import AmbientObserver
from pipecatapp.federation_profile import default_loki_omega_profile
from pipecatapp.household_partner import (
    HouseholdPartnerLoop,
    audit_sandboxed_tool_code,
    disable_dynamic_capability,
    list_dynamic_capabilities,
    promote_sandboxed_tool,
)
from pipecatapp.local_world_model import LocalWorldModel


def test_shell_history_redaction_and_tool_opportunity_detection(tmp_path):
    hist = tmp_path / ".bash_history"
    hist.write_text(
        "\n".join(
            [
                "git status",
                "pytest -q",
                "git status",
                "pytest -q",
                "git status",
                "pytest -q",
                "export OPENAI_API_KEY=sk-1234567890abcdefghijklmnop",
            ]
        )
    )
    obs = AmbientObserver(profile=default_loki_omega_profile(str(tmp_path)))
    sh = obs.scan_shell_workflows(history_path=str(hist))
    assert sh["commands_analyzed"] >= 6
    assert any(p["pattern"] == "git status -> pytest -q" and p["count"] == 3 for p in sh["repeated_sequences"])

    proposals = obs.detect_tool_opportunities(shell_data=sh, session_data={"friction_counts": {}}, min_occurrences=3)
    assert len(proposals) >= 1
    assert proposals[0].tier == "sandboxed_readonly"


def test_two_speed_sandboxed_tool_promotion_and_rollback(tmp_path):
    bad_code = "import os\ndef run():\n    os.remove('/tmp/x')\n"
    assert audit_sandboxed_tool_code(bad_code)

    good_code = "def run(x: int = 2) -> int:\n    return x * 2\n"
    good_test = "from test_double import run\ndef test_run():\n    assert run(3) == 6\n"
    tools_dir = tmp_path / "dyn_tools"

    res = promote_sandboxed_tool(
        name="test_double",
        description="Doubles an integer",
        code=good_code,
        test_code=good_test,
        tools_dir=str(tools_dir),
    )
    assert res["promoted"] is True
    assert len(list_dynamic_capabilities(str(tools_dir))) == 1

    dis = disable_dynamic_capability("test_double", tools_dir=str(tools_dir))
    assert dis["disabled"] is True
    assert list_dynamic_capabilities(str(tools_dir))[0]["enabled"] is False


def test_partner_focus_suppression_and_world_model_autodiscovery(tmp_path, monkeypatch):
    LocalWorldModel._instance = None
    onto = tmp_path / "ontology.yaml"
    onto.write_text("locations: []\n")
    monkeypatch.setenv("ONTOLOGY_PATH", str(onto))
    wm = LocalWorldModel()
    wm.mqtt_client = None

    wm.update_state("zigbee2mqtt/office_temp", {"temperature": 21.4, "humidity": 44})
    wm.update_state("telemetry/federated/loki-omega/focus", {"state": "gaming"})
    assert wm.get_device("office_temp").state["temperature"] == 21.4
    assert wm.get_device("federated_loki-omega").state["focus"]["state"] == "gaming"

    partner = HouseholdPartnerLoop(profile=default_loki_omega_profile(str(tmp_path)))
    sup = partner.maybe_notify("Test", "Body", priority="normal", focus_state={"state": "gaming", "suppress_notifications": True})
    assert sup["sent"] is False
    assert sup["suppressed_reason"] == "gaming"
