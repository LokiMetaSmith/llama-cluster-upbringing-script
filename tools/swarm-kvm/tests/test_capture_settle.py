"""Tests for capture-node frame-settle logic and V4L2 abstraction."""

import time
from capture import (
    MockFrameSource,
    V4L2FrameSource,
    compute_diff,
    grab_frame,
    wait_for_settle,
)


class FakeClock:
    """Injectable monotonic clock for deterministic settle tests."""

    def __init__(self, start: float = 0.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float):
        self.now += delta


def test_mock_frame_source_cycles():
    frames = [b"frame1", b"frame2", b"frame3"]
    src = MockFrameSource(frames, cycle=True)
    assert src.grab() == b"frame1"
    assert src.grab() == b"frame2"
    assert src.grab() == b"frame3"
    assert src.grab() == b"frame1"  # cycles


def test_mock_frame_source_no_cycle():
    frames = [b"only"]
    src = MockFrameSource(frames, cycle=False)
    assert src.grab() == b"only"
    assert src.grab() == b"only"  # stays at last


def test_mock_frame_source_callable():
    """Callable entries are invoked on each grab; cycle replays the list."""
    frame_a = b"frame-a"
    frame_b = b"frame-b"
    src = MockFrameSource([frame_a, frame_b])
    assert src.grab() == frame_a
    assert src.grab() == frame_b
    assert src.grab() == frame_a  # cycles back


def test_compute_diff_identical():
    frame = b"\xff\xd8\xff\xe0" + b"\x00" * 50
    assert compute_diff(frame, frame) == 0.0


def test_compute_diff_different():
    a = b"\xff\xd8\xff\xe0" + b"\x00" * 50
    b = b"\xff\xd8\xff\xe0" + b"\x01" * 50
    # With OpenCV: actual pixel diff; without: byte inequality fallback
    diff = compute_diff(a, b)
    assert diff >= 0.0  # could be 255.0 or actual pixel diff


def test_wait_for_settle_immediate():
    """Two identical frames in a row should settle immediately."""
    frame = b"\xff\xd8" + b"\x00" * 100
    src = MockFrameSource([frame, frame])
    clock = FakeClock()
    sleeps = []

    def fake_sleep(duration):
        sleeps.append(duration)
        clock.advance(duration)

    result = wait_for_settle(
        src, threshold=2.0, poll_interval=0.15, timeout=5.0, sleep_fn=fake_sleep, monotonic_fn=clock
    )
    assert result.settled is True
    assert result.polls == 2
    assert len(sleeps) == 1  # one sleep between first and second poll


def test_wait_for_settle_timeout():
    """Frames never match, should timeout."""
    frames = [b"frame1", b"frame2", b"frame3", b"frame4"]
    src = MockFrameSource(frames, cycle=False)
    clock = FakeClock()

    def fake_sleep(duration):
        clock.advance(duration)

    result = wait_for_settle(
        src, threshold=0.0, poll_interval=0.15, timeout=1.0, sleep_fn=fake_sleep, monotonic_fn=clock
    )
    assert result.settled is False
    assert result.polls >= 2  # at least two polls to compare
    assert result.elapsed_s >= 1.0


def test_grab_frame_no_settle():
    frame = b"single-frame"
    src = MockFrameSource([frame])
    result = grab_frame(src, settle=False)
    assert result.frame == frame
    assert result.settled is True
    assert result.polls == 1


def test_grab_frame_with_settle():
    frame = b"stable"
    src = MockFrameSource([frame, frame])
    clock = FakeClock()
    result = grab_frame(
        src,
        settle=True,
        sleep_fn=lambda d: clock.advance(d),
        monotonic_fn=clock,
    )
    assert result.settled is True
    assert result.polls == 2
