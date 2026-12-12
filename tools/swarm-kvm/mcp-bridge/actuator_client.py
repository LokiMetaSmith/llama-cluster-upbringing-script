"""MQTT actuator client for ESP32-S3 HID keyboard.

Payload format must match esp32-actuator/src/main.cpp firmware:
    kvm/<id>/hid/key    -> {"key": "DEL", "modifiers": ["ctrl", "alt"]}
    kvm/<id>/hid/type   -> {"text": "hello"}
    kvm/<id>/hid/macro  -> {"key": "DEL", "interval_ms": 150, "duration_ms": 10000}

Valid keys: A-Z, 0-9, F1-F12, ENTER, ESC, TAB, SPACE, BACKSPACE, INSERT,
DELETE, HOME, END, PAGEUP, PAGEDOWN, UP, DOWN, LEFT, RIGHT, NUMLOCK, etc.
"""

from __future__ import annotations

import json
import time
from typing import Callable, Optional, Protocol


class ActuatorClient(Protocol):
    """Protocol for sending HID commands to an actuator."""

    def send_key(self, key: str, modifiers: Optional[list[str]] = None) -> None: ...

    def type_text(self, text: str) -> None: ...

    def spam_key(self, key: str, interval_ms: int, duration_ms: int) -> None: ...


VALID_KEYS = {
    "A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M",
    "N", "O", "P", "Q", "R", "S", "T", "U", "V", "W", "X", "Y", "Z",
    "0", "1", "2", "3", "4", "5", "6", "7", "8", "9",
    "F1", "F2", "F3", "F4", "F5", "F6", "F7", "F8", "F9", "F10", "F11", "F12",
    "ENTER", "ESC", "TAB", "SPACE", "BACKSPACE", "INSERT", "DEL", "DELETE",
    "HOME", "END", "PAGEUP", "PAGEDOWN", "UP", "DOWN", "LEFT", "RIGHT",
    "NUMLOCK", "CAPSLOCK", "SCROLLLOCK",
}

VALID_MODIFIERS = {"ctrl", "shift", "alt", "gui", "meta"}


def key_payload(key: str, modifiers: Optional[list[str]] = None) -> dict:
    """Build a key event payload, validating key and modifiers."""
    key_upper = key.upper()
    if key_upper not in VALID_KEYS:
        raise ValueError(f"Invalid key: {key}. Must be one of {sorted(VALID_KEYS)}")

    mods = []
    if modifiers:
        for mod in modifiers:
            mod_lower = mod.lower()
            if mod_lower not in VALID_MODIFIERS:
                raise ValueError(f"Invalid modifier: {mod}. Must be one of {sorted(VALID_MODIFIERS)}")
            mods.append(mod_lower)

    return {"key": key_upper, "modifiers": mods}


def type_payload(text: str) -> dict:
    """Build a type-text payload."""
    return {"text": text}


def macro_payload(key: str, interval_ms: int, duration_ms: int) -> dict:
    """Build a key-spam macro payload, validating parameters."""
    key_upper = key.upper()
    if key_upper not in VALID_KEYS:
        raise ValueError(f"Invalid key: {key}. Must be one of {sorted(VALID_KEYS)}")
    if interval_ms < 10:
        raise ValueError(f"interval_ms too small: {interval_ms} (min 10)")
    if duration_ms < 100:
        raise ValueError(f"duration_ms too small: {duration_ms} (min 100)")
    return {"key": key_upper, "interval_ms": interval_ms, "duration_ms": duration_ms}


class MqttActuatorClient:
    """Publishes HID commands to MQTT topics for an ESP32 actuator.

    Injects a paho-mqtt client for testability. If not provided, creates one
    lazily on first command.
    """

    def __init__(
        self,
        actuator_id: str,
        mqtt_host: str = "localhost",
        mqtt_port: int = 1883,
        client: Optional[object] = None,
    ):
        self.actuator_id = actuator_id
        self.mqtt_host = mqtt_host
        self.mqtt_port = mqtt_port
        self._client = client
        self._connected = False

    def _ensure_client(self):
        if self._client is None:
            import paho.mqtt.client as mqtt

            self._client = mqtt.Client(client_id=f"swarm-kvm-{self.actuator_id}")
            self._client.connect(self.mqtt_host, self.mqtt_port, 60)
            self._client.loop_start()
            self._connected = True

    def connect(self) -> None:
        """Establish the broker connection up front (used by verify phases)."""
        self._ensure_client()

    def is_online(self) -> bool:
        """True if a broker connection has been established."""
        return self._connected

    def _publish(self, suffix: str, payload: dict):
        self._ensure_client()
        topic = f"kvm/{self.actuator_id}/{suffix}"
        self._client.publish(topic, json.dumps(payload))

    def send_key(self, key: str, modifiers: Optional[list[str]] = None) -> None:
        payload = key_payload(key, modifiers)
        self._publish("hid/key", payload)

    def type_text(self, text: str) -> None:
        payload = type_payload(text)
        self._publish("hid/type", payload)

    def spam_key(self, key: str, interval_ms: int, duration_ms: int) -> None:
        payload = macro_payload(key, interval_ms, duration_ms)
        self._publish("hid/macro", payload)


class MockActuatorClient:
    """Records all commands sent; used in tests and dry-run mode."""

    def __init__(self, online: bool = True):
        self.commands: list[dict] = []
        self._online = online

    def is_online(self) -> bool:
        return self._online

    def send_key(self, key: str, modifiers: Optional[list[str]] = None) -> None:
        payload = key_payload(key, modifiers)
        self.commands.append({"action": "key", **payload})

    def type_text(self, text: str) -> None:
        self.commands.append({"action": "type", "text": text})

    def spam_key(self, key: str, interval_ms: int, duration_ms: int) -> None:
        payload = macro_payload(key, interval_ms, duration_ms)
        self.commands.append({"action": "macro", **payload})
