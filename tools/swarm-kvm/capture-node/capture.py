"""V4L2 frame capture primitives with frame-settle logic.

Pure logic lives here (injectable clock/sleep) so it is fully testable
without a camera. Heavy imports (cv2) are lazy per repo Level-1 rules.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, List, Protocol


class FrameSource(Protocol):
    """Anything that can produce one JPEG frame."""

    def grab(self) -> bytes: ...


class V4L2FrameSource:
    """Grabs JPEG frames from a V4L2 device (e.g. /dev/video0).

    cv2 is imported lazily so mock mode and tests never require OpenCV.
    """

    def __init__(self, device: str = "/dev/video0", width: int = 1920, height: int = 1080):
        self.device = device
        self.width = width
        self.height = height
        self._cap = None

    def _ensure_cap(self):
        if self._cap is None:
            import cv2  # lazy heavy import

            self._cap = cv2.VideoCapture(self.device, cv2.CAP_V4L2)
            
            # Force MJPG for USB 2.0 bandwidth (raw YUYV caps at ~5fps at 1080p)
            # OpenCV 5.x removed the module-level VideoWriter_fourcc();
            # fall back across versions.
            fourcc_fn = getattr(cv2, "VideoWriter_fourcc", None) or cv2.VideoWriter.fourcc
            self._cap.set(cv2.CAP_PROP_FOURCC, fourcc_fn(*'MJPG'))
            
            self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
            self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
            
            # Minimize buffer size to reduce latency (MS2109/MS2130 dongles have 2-4 frame ring buffer)
            self._cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            
            if not self._cap.isOpened():
                raise RuntimeError(f"Cannot open V4L2 device {self.device}")
        return self._cap

    def grab(self) -> bytes:
        import cv2

        cap = self._ensure_cap()
        
        # Drain stale frames from ring buffer before grabbing latest
        # (MS2109/MS2130 keep 2-4 frames; without drain, agent sees stale BIOS screen)
        for _ in range(3):
            cap.grab()
        
        ok, frame = cap.retrieve()
        if not ok:
            raise RuntimeError("V4L2 frame grab failed")
        ok, buf = cv2.imencode(".jpg", frame)
        if not ok:
            raise RuntimeError("JPEG encode failed")
        return buf.tobytes()

    def close(self) -> None:
        if self._cap is not None:
            self._cap.release()
            self._cap = None


class MockFrameSource:
    """Replays a scripted list of frames, cycling when exhausted.

    Each entry may be bytes or a callable returning bytes (for reactive
    sources driven by simulated keystrokes in end-to-end mock tests).
    """

    def __init__(self, frames: List[object], cycle: bool = True):
        if not frames:
            raise ValueError("MockFrameSource requires at least one frame")
        self.frames = frames
        self.cycle = cycle
        self.index = 0

    def grab(self) -> bytes:
        entry = self.frames[self.index % len(self.frames)] if self.cycle else self.frames[
            min(self.index, len(self.frames) - 1)
        ]
        self.index += 1
        return entry() if callable(entry) else entry


@dataclass
class SettleResult:
    frame: bytes
    settled: bool
    polls: int
    elapsed_s: float


def compute_diff(frame_a: bytes, frame_b: bytes) -> float:
    """Mean absolute pixel difference between two JPEG frames.

    Falls back to byte-equality when OpenCV/numpy are unavailable so the
    settle logic degrades gracefully instead of crashing.
    """
    try:
        import cv2
        import numpy as np

        a = cv2.imdecode(np.frombuffer(frame_a, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        b = cv2.imdecode(np.frombuffer(frame_b, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        if a is None or b is None:
            # Undecodable stream (corrupt JPEG): fall back to byte equality
            # so identical frames still count as "settled".
            return 0.0 if frame_a == frame_b else 255.0
        if a.shape != b.shape:
            return 255.0
        return float(np.mean(cv2.absdiff(a, b)))
    except ImportError:
        return 0.0 if frame_a == frame_b else 255.0


def wait_for_settle(
    source: FrameSource,
    threshold: float = 2.0,
    poll_interval: float = 0.15,
    timeout: float = 5.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> SettleResult:
    """Poll frames until two consecutive frames match within `threshold`.

    Returns the settled frame immediately; on timeout returns the latest
    frame with ``settled=False`` so callers can still render the screen.
    """
    start = monotonic_fn()
    prev: bytes | None = None
    polls = 0
    while True:
        frame = source.grab()
        polls += 1
        if prev is not None and compute_diff(prev, frame) < threshold:
            return SettleResult(frame=frame, settled=True, polls=polls,
                                elapsed_s=monotonic_fn() - start)
        prev = frame
        if monotonic_fn() - start >= timeout:
            return SettleResult(frame=frame, settled=False, polls=polls,
                                elapsed_s=monotonic_fn() - start)
        sleep_fn(poll_interval)


def grab_frame(
    source: FrameSource,
    settle: bool = False,
    threshold: float = 2.0,
    poll_interval: float = 0.15,
    timeout: float = 5.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> SettleResult:
    """Grab one frame, optionally waiting for the screen to settle."""
    if not settle:
        frame = source.grab()
        return SettleResult(frame=frame, settled=True, polls=1, elapsed_s=0.0)
    return wait_for_settle(source, threshold, poll_interval, timeout, sleep_fn, monotonic_fn)
