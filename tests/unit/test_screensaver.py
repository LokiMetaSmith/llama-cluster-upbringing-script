"""Screensaver / burn-in prevention: CommandDeck kiosk, RAMOS terminal, Plasma."""

import importlib.machinery
import importlib.util
import io
import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RAMOS_STATUS_PATH = (
    REPO_ROOT / "os-image/config/includes.chroot/usr/local/bin/ramos-status"
)


def _load_ramos_status():
    loader = importlib.machinery.SourceFileLoader("ramos_status", str(RAMOS_STATUS_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _isolate_state(mod, tmp_path, monkeypatch, text="STAGE=AUDIT\nSTATUS=working\nMESSAGE=Scanning\n"):
    state_dir = tmp_path / "ramos-status"
    state_dir.mkdir(exist_ok=True)
    (state_dir / "state").write_text(text, encoding="utf-8")
    monkeypatch.setattr(mod, "STATE_DIR", str(state_dir))
    monkeypatch.setattr(mod, "STATE_FILE", str(state_dir / "state"))


def test_screensaver_idle_default_and_override(monkeypatch):
    mod = _load_ramos_status()
    monkeypatch.delenv("RAMOS_SCREENSAVER_IDLE_SECS", raising=False)
    assert mod._screensaver_idle_secs() == 120.0
    monkeypatch.setenv("RAMOS_SCREENSAVER_IDLE_SECS", "0")
    assert mod._screensaver_idle_secs() == 0.0
    monkeypatch.setenv("RAMOS_SCREENSAVER_IDLE_SECS", "bogus")
    assert mod._screensaver_idle_secs() == 120.0


def _host_indent(frame_out: str) -> int:
    for line in frame_out.splitlines():
        if "HOST" in line and "KERNEL" not in line:
            return len(line) - len(line.lstrip(" "))
    raise AssertionError("HOST line not found")


def test_saver_frame_offsets_and_dims_panel(tmp_path, monkeypatch):
    mod = _load_ramos_status()
    _isolate_state(mod, tmp_path, monkeypatch)
    frames = []
    for frame in (0, 1):
        buf = io.StringIO()
        mod._render_saver_frame(frame, out=buf)
        frames.append(buf.getvalue())
    assert frames[1].startswith("\033[2m")
    assert "\033[H\033[2J" in frames[1]
    assert "STATUS: WORKING" in frames[1]
    # Frame 1 drifts 3 columns further right than frame 0.
    assert _host_indent(frames[1]) - _host_indent(frames[0]) == 3


def test_saver_frame_every_sixth_blanks_screen(tmp_path, monkeypatch):
    mod = _load_ramos_status()
    _isolate_state(mod, tmp_path, monkeypatch)
    buf = io.StringIO()
    mod._render_saver_frame(5, out=buf)
    assert buf.getvalue() == "\033[H\033[2J\n"


def test_saver_frames_move_so_no_pixel_is_static(tmp_path, monkeypatch):
    mod = _load_ramos_status()
    _isolate_state(mod, tmp_path, monkeypatch)
    frames = []
    for frame in range(4):
        buf = io.StringIO()
        mod._render_saver_frame(frame, out=buf)
        frames.append(buf.getvalue())
    assert len(set(frames)) == 4


def test_command_deck_frontend_has_idle_screensaver():
    html = (REPO_ROOT / "command_deck/frontend/index.html").read_text()
    css = (REPO_ROOT / "command_deck/frontend/style.css").read_text()
    js = (REPO_ROOT / "command_deck/frontend/script.js").read_text()
    assert 'id="screensaver"' in html
    assert ".screensaver" in css and "@keyframes screensaver-pan" in css
    assert "screensaverIdleMs" in js and "showScreensaver" in js
    # Must not hide live task progress.
    assert "pollInterval" in js and "screensaverIdleMs === 0" in js


def test_plasma_skeleton_and_logind_idle_timeout():
    rc = (
        REPO_ROOT
        / "os-image/config/includes.chroot/etc/skel/.config/kscreenlockerrc"
    ).read_text()
    assert "Timeout=300" in rc and "Autolock=true" in rc
    common = (REPO_ROOT / "ansible/roles/common/tasks/main.yaml").read_text()
    assert "IdleActionSec=300" in common


def test_matrix_waterfall_screensaver_animates_and_moves(monkeypatch):
    mod = _load_ramos_status()
    monkeypatch.delenv("RAMOS_SCREENSAVER_MODE", raising=False)
    assert mod._screensaver_mode() == "matrix"
    monkeypatch.setenv("RAMOS_SCREENSAVER_MODE", "drift")
    assert mod._screensaver_mode() == "drift"

    frames = []
    for idx in range(4):
        buf = io.StringIO()
        mod._render_matrix_frame(idx, out=buf, cols=40, rows=12)
        frames.append(buf.getvalue())

    assert len(set(frames)) == 4
    assert frames[0].startswith("\033[H\033[2J")
    assert "\033[1;32m" in frames[0] or "\033[2;32m" in frames[0]
    assert "RAMOS IDLE - PRESS ANY KEY" in frames[0]
