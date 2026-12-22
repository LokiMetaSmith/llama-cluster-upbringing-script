import os
import json
import pytest
import threading
import urllib.request
from http.server import HTTPServer
from command_deck.backend.app import CommandDeckAPIHandler, parse_models


def test_parse_models():
    """Verifies that models are correctly parsed and categorized into resource tiers."""
    models = parse_models()
    assert isinstance(models, dict)
    assert "edge_mid" in models
    assert "core" in models

    # Check structure of the parsed models list
    for tier in ["edge_mid", "core"]:
        for model in models[tier]:
            assert "name" in model
            assert "category" in model
            assert "memory_mb" in model
            assert "memory_gb" in model
            assert isinstance(model["memory_mb"], int)
            assert isinstance(model["memory_gb"], (int, float))


def test_api_server_endpoints():
    """Spins up the CommandDeck backend server on an ephemeral port and tests real-world HTTP requests."""
    # Start on port 0 to bind to any free available port
    server = HTTPServer(('127.0.0.1', 0), CommandDeckAPIHandler)
    port = server.server_address[1]

    server_thread = threading.Thread(target=server.serve_forever)
    server_thread.daemon = True
    server_thread.start()

    try:
        # 1. Test GET /api/models
        url_models = f"http://127.0.0.1:{port}/api/models"
        with urllib.request.urlopen(url_models) as response:
            assert response.status == 200
            assert "application/json" in response.headers.get("Content-Type", "")
            data = json.loads(response.read().decode('utf-8'))
            assert "edge_mid" in data
            assert "core" in data

        # 2. Test GET /api/status
        url_status = f"http://127.0.0.1:{port}/api/status"
        with urllib.request.urlopen(url_status) as response:
            assert response.status == 200
            assert "application/json" in response.headers.get("Content-Type", "")
            data = json.loads(response.read().decode('utf-8'))
            assert "status" in data
            assert data["status"] in ["idle", "running", "finished", "error"]
            assert "log_count" in data

        # 3. Test GET /index.html (static file serving)
        url_index = f"http://127.0.0.1:{port}/index.html"
        with urllib.request.urlopen(url_index) as response:
            assert response.status == 200
            assert "text/html" in response.headers.get("Content-Type", "")
            html_content = response.read().decode('utf-8')
            assert "COMMANDDECK" in html_content
            assert "system-status-text" in html_content

    finally:
        # Shutdown server gracefully
        server.shutdown()
        server.server_close()
        server_thread.join()


def _serve(handler_cls=CommandDeckAPIHandler):
    """Start the CommandDeck backend on an ephemeral port; returns (server, port, thread)."""
    server = HTTPServer(('127.0.0.1', 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever)
    thread.daemon = True
    thread.start()
    return server, port, thread


def test_node_audit_script_exists_and_is_executable():
    """The RAMOS audit agent must ship alongside the deck or /api/node-audit cannot work."""
    from command_deck.backend import app

    assert os.path.isfile(app.NODE_AUDIT_SCRIPT), f"missing audit script: {app.NODE_AUDIT_SCRIPT}"
    assert app.NODE_AUDIT_SCRIPT.endswith("node_audit_report.sh")


def test_run_node_audit_returns_cached_error_when_script_missing(monkeypatch, tmp_path):
    """A missing/broken audit script degrades to a structured error, never a crash."""
    from command_deck.backend import app

    monkeypatch.setattr(app, "NODE_AUDIT_SCRIPT", str(tmp_path / "absent.sh"))
    monkeypatch.setattr(app, "audit_cache", {"report": None, "generated_at": 0.0, "running": False})

    report = app.run_node_audit(force=True)

    assert "error" in report
    assert "report" not in report or report is app.audit_cache["report"]


def test_run_node_audit_parses_json_output(monkeypatch, tmp_path):
    """A well-formed audit script's stdout is surfaced verbatim to the UI."""
    from command_deck.backend import app

    fake_script = tmp_path / "node_audit_report.sh"
    fake_script.write_text(
        '#!/usr/bin/env bash\n'
        'echo \'{"verdict":"BOOT_CORE","verdict_reason":"ok","cluster":{"nomad_nodes_ready":2}}\'\n'
    )
    monkeypatch.setattr(app, "NODE_AUDIT_SCRIPT", str(fake_script))
    monkeypatch.setattr(app, "audit_cache", {"report": None, "generated_at": 0.0, "running": False})

    report = app.run_node_audit(force=True)

    assert report["verdict"] == "BOOT_CORE"
    assert report["cluster"]["nomad_nodes_ready"] == 2


def test_run_node_audit_handles_timeout(monkeypatch, tmp_path):
    """A hanging hardware probe must not wedge the deck: it reports a timeout."""
    from command_deck.backend import app

    fake_script = tmp_path / "node_audit_report.sh"
    fake_script.write_text("#!/usr/bin/env bash\nsleep 30\n")
    monkeypatch.setattr(app, "NODE_AUDIT_SCRIPT", str(fake_script))
    monkeypatch.setattr(app, "NODE_AUDIT_TIMEOUT_S", 1)
    monkeypatch.setattr(app, "audit_cache", {"report": None, "generated_at": 0.0, "running": False})

    report = app.run_node_audit(force=True)

    assert "timed out" in report["error"]


def test_node_audit_endpoint_serves_json():
    """GET /api/node-audit answers JSON (200 on success, 503 when the probe errors)."""
    server, port, thread = _serve()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/node-audit") as response:
            assert "application/json" in response.headers.get("Content-Type", "")
            data = json.loads(response.read().decode('utf-8'))
            # Either a full report or a structured error - never an HTML 404.
            assert "verdict" in data or "error" in data
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
