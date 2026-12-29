import os
import sys
import urllib.parse
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

for mod_name in (
    "pipecatapp.workflow.runner",
    "workflow.runner",
    "pipecatapp.workflow.history",
    "workflow.history",
):
    sys.modules.setdefault(mod_name, MagicMock())

from pipecatapp.web_server import (
    DEFAULT_OUROBOROS_MEMBERS,
    _find_ouroboros_member_index,
    app,
    get_api_key,
    reconcile_ouroboros_members,
    standard_limiter,
)

app.dependency_overrides[get_api_key] = lambda: "test-key"
app.dependency_overrides[standard_limiter] = lambda: None

client = TestClient(app)


def test_find_ouroboros_member_index_avoids_root_substring_collision():
    members = [
        {"name": "Mission Control", "url": "/"},
        {"name": "Swarm Portal", "url": "/portal"},
        {"name": "Workflow Editor", "url": "/workflow"},
        {"name": "Grafana", "url": "http://100.64.0.1:3000"},
    ]
    assert _find_ouroboros_member_index(members, "http://swarm.local/") == 0
    assert _find_ouroboros_member_index(members, "http://swarm.local/portal") == 1
    assert _find_ouroboros_member_index(members, "/portal") == 1
    assert _find_ouroboros_member_index(members, "http://swarm.local:3000") == 3
    assert _find_ouroboros_member_index(members, "http://swarm.local/unknown") == -1


def test_webring_next_and_prev_from_portal_and_root(mocker):
    mocker.patch(
        "pipecatapp.web_server.get_ouroboros_members",
        return_value=list(DEFAULT_OUROBOROS_MEMBERS),
    )

    resp_root_next = client.get("/webring/next?from=http://swarm.local/", follow_redirects=False)
    assert resp_root_next.status_code in (302, 307)
    assert resp_root_next.headers["location"] == f"/static/webring.html?target={urllib.parse.quote('/portal')}"

    resp_portal_next = client.get("/webring/next?from=http://swarm.local/portal", follow_redirects=False)
    assert resp_portal_next.status_code in (302, 307)
    assert resp_portal_next.headers["location"] == f"/static/webring.html?target={urllib.parse.quote('/workflow')}"

    resp_portal_prev = client.get("/webring/prev?from=http://swarm.local/portal", follow_redirects=False)
    assert resp_portal_prev.status_code in (302, 307)
    assert resp_portal_prev.headers["location"] == f"/static/webring.html?target={urllib.parse.quote('/')}"


def test_reconcile_ouroboros_members_adds_portal_and_prunes_stale_discovery():
    existing = [
        {"name": "Mission Control", "url": "/"},
        {"name": "Workflow Editor", "url": "/workflow"},
        {"name": "mcp-server", "url": "http://100.64.0.1:29470", "source": "auto-discovery"},
        {"name": "zigbee2mqtt", "url": "http://100.64.0.1:24769", "source": "auto-discovery"},
        {"name": "Security Dashboard", "url": "http://127.0.0.1:3000/d/security-dashboard"},
    ]
    live_uis = [
        {"name": "mcp-server", "url": "http://100.64.0.1:25321"},
        {"name": "zigbee2mqtt", "url": "http://100.64.0.1:25670"},
        {"name": "Grafana", "url": "http://100.64.0.1:3000"},
    ]
    reconciled = reconcile_ouroboros_members(existing, live_uis)
    urls = [m["url"] for m in reconciled]
    names = [m["name"] for m in reconciled]

    assert "/portal" in urls
    assert urls.index("/portal") == urls.index("/") + 1
    assert "mcp-server" not in names
    assert "http://100.64.0.1:24769" not in urls
    assert "http://100.64.0.1:25670" in urls
    assert "http://127.0.0.1:3000/d/security-dashboard" not in urls


def test_monitor_and_portal_html_invariants():
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    with open(os.path.join(repo_root, "pipecatapp", "static", "monitor.html"), "r", encoding="utf-8") as f:
        monitor_html = f.read()
    with open(os.path.join(repo_root, "pipecatapp", "static", "portal.html"), "r", encoding="utf-8") as f:
        portal_html = f.read()

    assert "getAuthHeaders(" not in monitor_html
    assert "getMonitorAuthHeaders(" in monitor_html
    assert "/webring/prev?from=/portal" in portal_html
    assert "/webring/next?from=/portal" in portal_html
