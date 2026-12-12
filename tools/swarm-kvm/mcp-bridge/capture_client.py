"""HTTP client for the capture-node service."""

from __future__ import annotations

from typing import Optional

import httpx


class CaptureClient:
    """Talks to a remote capture-node HTTP service."""

    def __init__(self, base_url: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def grab_frame(
        self,
        settle: bool = False,
        threshold: float = 2.0,
        poll_interval: float = 0.15,
        timeout: float = 5.0,
    ) -> bytes:
        """Fetch one JPEG frame from the capture node."""
        params = {
            "settle": str(settle).lower(),
            "threshold": threshold,
            "poll_interval": poll_interval,
            "timeout": timeout,
        }
        resp = httpx.get(f"{self.base_url}/frame", params=params, timeout=self.timeout)
        resp.raise_for_status()
        return resp.content

    def ocr(self) -> str:
        """Run OCR on a captured frame."""
        resp = httpx.get(f"{self.base_url}/ocr", timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()["text"]

    def health(self) -> dict:
        """Check capture node health."""
        resp = httpx.get(f"{self.base_url}/health", timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()


class MockCaptureClient:
    """Returns canned frames; used in tests and mock mode.

    With vary=True each grab returns different bytes, so frame-diff
    heuristics (e.g. verify_binding) observe a changing screen.
    """

    def __init__(self, frame: Optional[bytes] = None, vary: bool = False):
        self.frame = frame or b"\xff\xd8\xff\xe0" + b"\x00" * 50
        self.vary = vary
        self.calls: list[dict] = []
        self._counter = 0

    def grab_frame(self, settle: bool = False, **kwargs) -> bytes:
        self.calls.append({"settle": settle, **kwargs})
        if self.vary:
            self._counter += 1
            return self.frame + self._counter.to_bytes(4, "big")
        return self.frame

    def ocr(self) -> str:
        return "MOCK OCR"

    def health(self) -> dict:
        return {"status": "healthy", "mock": True}
