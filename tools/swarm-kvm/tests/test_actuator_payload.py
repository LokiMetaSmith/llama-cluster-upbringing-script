"""Tests for MQTT actuator payload formatting and mock actuator."""

import pytest

from actuator_client import (
    VALID_KEYS,
    VALID_MODIFIERS,
    MockActuatorClient,
    key_payload,
    macro_payload,
    type_payload,
)


def test_key_payload_simple():
    payload = key_payload("DEL")
    assert payload == {"key": "DEL", "modifiers": []}


def test_key_payload_with_modifiers():
    payload = key_payload("S", ["ctrl", "shift"])
    assert payload == {"key": "S", "modifiers": ["ctrl", "shift"]}


def test_key_payload_case_insensitive():
    payload = key_payload("del")
    assert payload["key"] == "DEL"


def test_key_payload_invalid_key():
    with pytest.raises(ValueError, match="Invalid key"):
        key_payload("INVALID_KEY")


def test_key_payload_invalid_modifier():
    with pytest.raises(ValueError, match="Invalid modifier"):
        key_payload("A", ["invalid_mod"])


def test_type_payload():
    payload = type_payload("hello world")
    assert payload == {"text": "hello world"}


def test_macro_payload():
    payload = macro_payload("F2", interval_ms=150, duration_ms=5000)
    assert payload == {"key": "F2", "interval_ms": 150, "duration_ms": 5000}


def test_macro_payload_invalid_key():
    with pytest.raises(ValueError, match="Invalid key"):
        macro_payload("BAD", 150, 5000)


def test_macro_payload_interval_too_small():
    with pytest.raises(ValueError, match="interval_ms too small"):
        macro_payload("DEL", interval_ms=5, duration_ms=5000)


def test_macro_payload_duration_too_small():
    with pytest.raises(ValueError, match="duration_ms too small"):
        macro_payload("DEL", interval_ms=150, duration_ms=50)


def test_mock_actuator_records_commands():
    actuator = MockActuatorClient()
    actuator.send_key("DEL")
    actuator.type_text("test")
    actuator.spam_key("F2", 100, 1000)

    assert len(actuator.commands) == 3
    assert actuator.commands[0]["action"] == "key"
    assert actuator.commands[0]["key"] == "DEL"
    assert actuator.commands[1]["action"] == "type"
    assert actuator.commands[1]["text"] == "test"
    assert actuator.commands[2]["action"] == "macro"
    assert actuator.commands[2]["key"] == "F2"


def test_valid_keys_coverage():
    """Spot-check that common BIOS keys are in the valid set."""
    assert "DEL" in VALID_KEYS
    assert "F1" in VALID_KEYS
    assert "F12" in VALID_KEYS
    assert "ESC" in VALID_KEYS
    assert "ENTER" in VALID_KEYS
    assert "NUMLOCK" in VALID_KEYS


def test_valid_modifiers_coverage():
    assert "ctrl" in VALID_MODIFIERS
    assert "alt" in VALID_MODIFIERS
    assert "shift" in VALID_MODIFIERS
    assert "gui" in VALID_MODIFIERS
