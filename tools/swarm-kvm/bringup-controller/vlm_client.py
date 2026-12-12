"""OpenAI-compatible VLM client for the bringup-controller.

Talks to a local llama.cpp / vLLM-style server (POST /v1/chat/completions)
with base64-encoded JPEG frames. All VLM responses must be strict JSON;
this module validates and normalizes them so the state machine never has to
trust raw model output.

Mock mode (MockVlmClient) scripts responses for tests and --mock runs.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

# Strict enums for the structured-output contract.
VALID_SCREEN_STATES = {"ez_mode", "bios_menu", "save_dialog", "pxe", "os_boot", "error"}
VALID_ACTIONS = {"send_key", "save_and_exit", "done", "abort"}
VALID_KEYS = {"DOWN", "UP", "LEFT", "RIGHT", "ENTER", "ESC", "F7", "F10"}

BIOS_STATES = {"ez_mode", "bios_menu", "save_dialog"}

DECIDE_SYSTEM_PROMPT = """You are a BIOS/UEFI navigation agent controlling a bare-metal server \
via a keyboard emulator and a camera feed.

You will receive: a current screen frame (JPEG), the target configuration, \
a navigation guide, and safety constraints.

Respond with JSON ONLY (no prose, no markdown fences) matching exactly:
{
  "screen_state": "ez_mode | bios_menu | save_dialog | pxe | os_boot | error",
  "current_menu": "<menu name currently visible, or null>",
  "action": "send_key | save_and_exit | done | abort",
  "key": "DOWN | UP | LEFT | RIGHT | ENTER | ESC | F7 | F10 | null",
  "verified_settings": ["<settings already confirmed on screen>"],
  "reason": "<short explanation>"
}

Rules:
- Never navigate into a forbidden menu; if you see one, action must be "abort".
- "send_key" requires a non-null "key" from the allowed list.
- Use "save_and_exit" only from save_dialog.
- Use "done" only when all target settings are verified on screen.
"""

DIAGNOSE_SYSTEM_PROMPT = """You are a boot-failure diagnostician for bare-metal servers.

You will receive: a screen frame (JPEG), optional OCR text, and recent \
DHCP/PXE telemetry.

Respond with JSON ONLY (no prose, no markdown fences) matching exactly:
{
  "root_cause": "<short diagnosis>",
  "recoverable": true | false,
  "recommended_action": "<one of: continue_wait | reenter_bios | retrigger_pxe | manual_intervention | abort>"
}
"""


class VlmError(Exception):
    """Raised when the VLM response is missing, unparseable, or invalid."""


@dataclass
class VlmDecision:
    """Normalized VLM navigation decision."""

    screen_state: str
    action: str
    key: Optional[str]
    verified_settings: list[str]
    reason: str
    current_menu: Optional[str] = None
    raw: dict = field(default_factory=dict)


@dataclass
class VlmDiagnosis:
    """Normalized VLM boot-failure diagnosis."""

    root_cause: str
    recoverable: bool
    recommended_action: str
    raw: dict = field(default_factory=dict)


def extract_json(text: str) -> dict:
    """Parse JSON from a model response, tolerating markdown fences/preamble."""
    text = text.strip()
    # Strip ```json ... ``` fences if present.
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    else:
        # Fall back to the first balanced-ish JSON object in the text.
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise VlmError(f"VLM response is not valid JSON: {exc}\nRaw: {text[:200]}") from exc
    if not isinstance(data, dict):
        raise VlmError(f"VLM response is not a JSON object: {text[:200]}")
    return data


def validate_decision(data: dict) -> VlmDecision:
    """Validate a raw VLM decide() payload against the strict contract."""
    screen_state = data.get("screen_state")
    action = data.get("action")
    key = data.get("key")

    if screen_state not in VALID_SCREEN_STATES:
        raise VlmError(f"Invalid screen_state: {screen_state!r}")
    if action not in VALID_ACTIONS:
        raise VlmError(f"Invalid action: {action!r}")
    if action == "send_key":
        if key not in VALID_KEYS:
            raise VlmError(f"send_key requires key in {sorted(VALID_KEYS)}, got {key!r}")
    elif key is not None and key not in VALID_KEYS:
        raise VlmError(f"key must be null or one of {sorted(VALID_KEYS)}, got {key!r}")

    verified = data.get("verified_settings") or []
    if not isinstance(verified, list) or not all(isinstance(v, str) for v in verified):
        raise VlmError("verified_settings must be a list of strings")

    current_menu = data.get("current_menu")
    if current_menu is not None and not isinstance(current_menu, str):
        raise VlmError("current_menu must be a string or null")

    return VlmDecision(
        screen_state=screen_state,
        action=action,
        key=key,
        verified_settings=verified,
        reason=str(data.get("reason", "")),
        current_menu=current_menu,
        raw=data,
    )


def validate_diagnosis(data: dict) -> VlmDiagnosis:
    """Validate a raw VLM diagnose() payload."""
    root_cause = data.get("root_cause")
    recoverable = data.get("recoverable")
    recommended = data.get("recommended_action")

    if not isinstance(root_cause, str) or not root_cause:
        raise VlmError("diagnosis requires a non-empty string root_cause")
    if not isinstance(recoverable, bool):
        raise VlmError("diagnosis recoverable must be a boolean")
    if not isinstance(recommended, str) or not recommended:
        raise VlmError("diagnosis requires a non-empty string recommended_action")

    return VlmDiagnosis(
        root_cause=root_cause,
        recoverable=recoverable,
        recommended_action=recommended,
        raw=data,
    )


class VlmClient:
    """HTTP client for an OpenAI-compatible vision endpoint."""

    def __init__(
        self,
        api_base: str,
        model: str,
        api_key: Optional[str] = None,
        timeout: float = 120.0,
        client: Optional[Any] = None,
    ):
        self.api_base = api_base.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self._client = client  # injectable httpx.Client-like for tests

    def _post_chat(self, messages: list[dict]) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload = {
            "model": self.model,
            "messages": messages,
            "response_format": {"type": "json_object"},
            "temperature": 0.1,
        }

        if self._client is not None:
            resp = self._client.post(f"{self.api_base}/chat/completions", json=payload, headers=headers, timeout=self.timeout)
        else:
            import httpx  # lazy heavy import

            with httpx.Client() as client:
                resp = client.post(f"{self.api_base}/chat/completions", json=payload, headers=headers, timeout=self.timeout)

        if resp.status_code != 200:
            raise VlmError(f"VLM endpoint returned HTTP {resp.status_code}: {resp.text[:200]}")

        body = resp.json()
        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise VlmError(f"Unexpected VLM response shape: {body}") from exc
        return extract_json(content)

    @staticmethod
    def _image_part(frame_jpeg: bytes) -> dict:
        b64 = base64.b64encode(frame_jpeg).decode("ascii")
        return {
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
        }

    def classify(self, frame_jpeg: bytes) -> str:
        """Return the current screen_state for a frame."""
        messages = [
            {"role": "system", "content": DECIDE_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Classify this screen. Only the screen_state field matters."},
                    self._image_part(frame_jpeg),
                ],
            },
        ]
        data = self._post_chat(messages)
        return validate_decision(data).screen_state

    def decide(self, frame_jpeg: bytes, context: dict) -> VlmDecision:
        """One bounded navigation decision given a frame and controller context."""
        user_text = json.dumps(
            {
                "instruction": "Decide the next action for this BIOS session.",
                "context": context,
            },
            indent=1,
        )
        messages = [
            {"role": "system", "content": DECIDE_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    self._image_part(frame_jpeg),
                ],
            },
        ]
        return validate_decision(self._post_chat(messages))

    def diagnose(self, frame_jpeg: bytes, ocr_text: Optional[str], telemetry: dict) -> VlmDiagnosis:
        """Diagnose a boot/PXE stall from a frame, optional OCR, and telemetry."""
        user_text = json.dumps(
            {
                "instruction": "Diagnose why this machine has not reached SSH after PXE boot.",
                "ocr_text": ocr_text,
                "telemetry": telemetry,
            },
            indent=1,
        )
        messages = [
            {"role": "system", "content": DIAGNOSE_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    self._image_part(frame_jpeg),
                ],
            },
        ]
        return validate_diagnosis(self._post_chat(messages))


class MockVlmClient:
    """Scripted VLM for tests and --mock mode.

    Pops responses from per-method queues; when a queue is exhausted the
    last entry repeats (so a terminal "done" decision is stable).
    """

    def __init__(
        self,
        classify_script: Optional[list[str]] = None,
        decide_script: Optional[list[dict]] = None,
        diagnose_script: Optional[list[dict]] = None,
    ):
        self.classify_script = list(classify_script) if classify_script else ["bios_menu"]
        self.decide_script = list(decide_script) if decide_script else [
            {
                "screen_state": "save_dialog",
                "current_menu": "Exit",
                "action": "save_and_exit",
                "key": None,
                "verified_settings": ["uefi_network_stack"],
                "reason": "all target settings verified",
            },
            {
                "screen_state": "os_boot",
                "current_menu": None,
                "action": "done",
                "key": None,
                "verified_settings": ["uefi_network_stack"],
                "reason": "booting",
            },
        ]
        self.diagnose_script = list(diagnose_script) if diagnose_script else [
            {
                "root_cause": "mock: no fault",
                "recoverable": True,
                "recommended_action": "continue_wait",
            }
        ]
        self.calls: list[dict] = []

    @staticmethod
    def _pop(script: list, method: str, args: dict) -> Any:
        item = script.pop(0) if len(script) > 1 else script[0]
        return item

    def classify(self, frame_jpeg: bytes) -> str:
        self.calls.append({"method": "classify", "frame_bytes": len(frame_jpeg)})
        return self._pop(self.classify_script, "classify", {})

    def decide(self, frame_jpeg: bytes, context: dict) -> VlmDecision:
        self.calls.append({"method": "decide", "frame_bytes": len(frame_jpeg), "context": context})
        data = self._pop(self.decide_script, "decide", {})
        if isinstance(data, Callable):
            data = data(context)
        return validate_decision(data)

    def diagnose(self, frame_jpeg: bytes, ocr_text: Optional[str], telemetry: dict) -> VlmDiagnosis:
        self.calls.append({"method": "diagnose", "frame_bytes": len(frame_jpeg), "telemetry": telemetry})
        data = self._pop(self.diagnose_script, "diagnose", {})
        return validate_diagnosis(data)
