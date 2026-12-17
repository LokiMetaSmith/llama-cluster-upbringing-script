import os
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
import pytest

import pipecatapp.docs_search as docs_search
import pipecatapp.web_server as web_server

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    docs_search.reset_docs_caches()
    monkeypatch.delenv("TERNLIGHT_SERVICE_URL", raising=False)
    monkeypatch.delenv("PIPECAT_DOCS_DIR", raising=False)
    web_server.strict_limiter.requests.clear()
    web_server.standard_limiter.requests.clear()
    web_server.monitor_poll_limiter.requests.clear()
    yield
    docs_search.reset_docs_caches()
    web_server.strict_limiter.requests.clear()
    web_server.standard_limiter.requests.clear()
    web_server.monitor_poll_limiter.requests.clear()


def test_chunk_markdown_splits_headings_and_long_sections():
    long_para_a = "Alpha cluster telemetry paragraph. " * 25
    long_para_b = "Beta Nomad service discovery paragraph. " * 25
    md = (
        "# Tiny\n\nok\n\n"
        "## Architecture Overview\n\n"
        "Consul runs on port 8500 and coordinates cluster discovery reliably.\n\n"
        "## Deep Dive\n\n"
        f"{long_para_a}\n\n{long_para_b}\n"
    )
    chunks = docs_search.chunk_markdown(md, source="docs/sample.md", max_chars=950)
    headings = [c["heading"] for c in chunks]
    assert "Tiny" not in headings
    assert "Architecture Overview" in headings
    assert headings.count("Deep Dive") >= 2
    assert all(c["source"] == "docs/sample.md" for c in chunks)
    assert all(c["line_start"] >= 1 for c in chunks)


def test_real_repo_docs_bm25_search():
    index = docs_search.DocsSearchIndex()
    index.ensure_loaded()
    assert len(index.sources) >= 15
    assert "AGENTS.md" in index.sources

    tls_hits = index.search_bm25("Nomad TLS", top_k=5)
    assert len(tls_hits) > 0
    assert any("AGENTS.md" in hit["source"] for hit in tls_hits)
    assert all(0.0 < hit["score"] <= 1.0 and hit["snippet"] for hit in tls_hits)

    mesh_hits = index.search_bm25("Consul 8500 Hierarchy of Stability", top_k=5)
    assert len(mesh_hits) > 0
    assert mesh_hits[0]["score"] > 0


@pytest.mark.asyncio
async def test_ternlight_service_online_proxy(monkeypatch):
    monkeypatch.setenv("TERNLIGHT_SERVICE_URL", "http://ternlight.internal:8000")

    mock_client = MagicMock()
    health_resp = MagicMock(status_code=200)
    health_resp.json.return_value = {"status": "ok", "engine": "ternlight"}

    async def _fake_get(url, **kwargs):
        assert url == "http://ternlight.internal:8000/health"
        return health_resp

    async def _fake_post(url, json=None, headers=None, **kwargs):
        assert url == "http://ternlight.internal:8000/similar"
        first_doc = json["documents"][0]
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"results": [{"id": first_doc["id"], "score": 0.91}]}
        return resp

    mock_client.get = AsyncMock(side_effect=_fake_get)
    mock_client.post = AsyncMock(side_effect=_fake_post)
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_client)
    mock_cm.__aexit__ = AsyncMock(return_value=False)

    with patch("httpx.AsyncClient", return_value=mock_cm):
        payload = await docs_search.search_docs("Nomad TLS", top_k=3)

    assert payload["engine"] == "ternlight"
    assert payload["ternlight_service_online"] is True
    assert len(payload["results"]) == 1
    assert payload["results"][0]["score"] == 0.91


@pytest.mark.asyncio
async def test_ternlight_health_rejects_pipecat_health_false_positive(monkeypatch):
    monkeypatch.setenv("TERNLIGHT_SERVICE_URL", "http://127.0.0.1:8007")

    mock_client = MagicMock()
    health_resp = MagicMock(status_code=200)
    # pipecat-app's /health returns {"status": "ok"} without engine="ternlight"
    health_resp.json.return_value = {"status": "ok"}
    mock_client.get = AsyncMock(return_value=health_resp)
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_client)
    mock_cm.__aexit__ = AsyncMock(return_value=False)

    with patch("httpx.AsyncClient", return_value=mock_cm):
        payload = await docs_search.search_docs("Nomad TLS", top_k=3)

    assert payload["ternlight_service_online"] is False
    assert payload["engine"] == "bm25-local"
    assert len(payload["results"]) > 0


def test_api_docs_routes_end_to_end():
    client = TestClient(web_server.app)

    status_resp = client.get("/api/docs/status")
    assert status_resp.status_code == 200
    status_data = status_resp.json()
    assert status_data["indexed_files"] >= 15
    assert status_data["indexed_sections"] > 20
    assert status_data["engine"] in {"bm25-local", "ternlight"}

    samples_resp = client.get("/api/docs/samples?limit=5")
    assert samples_resp.status_code == 200
    samples_data = samples_resp.json()
    assert isinstance(samples_data, list)
    assert len(samples_data) == 5
    assert all("source" in s and "content" in s for s in samples_data)

    bad_resp = client.post("/api/docs/search", json={"query": "   "})
    assert bad_resp.status_code == 400

    search_resp = client.post("/api/docs/search", json={"query": "Nomad TLS", "top_k": 4})
    assert search_resp.status_code == 200
    search_data = search_resp.json()
    assert len(search_data["results"]) >= 1
    assert any("AGENTS.md" in r["source"] for r in search_data["results"])


def test_frontend_ternlight_wiring():
    client_js_path = os.path.join(REPO_ROOT, "pipecatapp", "static", "js", "ternlight_client.js")
    monitor_html_path = os.path.join(REPO_ROOT, "pipecatapp", "static", "monitor.html")

    with open(client_js_path, "r", encoding="utf-8") as fh:
        client_js = fh.read()
    with open(monitor_html_path, "r", encoding="utf-8") as fh:
        monitor_html = fh.read()

    assert "/api/docs/status" in client_js
    assert "/api/docs/search" in client_js
    assert "/similar" not in client_js
    assert "refreshTernlightStatus" in monitor_html
    assert "ternlight_client.js?v=" in monitor_html
    assert "payload && payload.took_ms" in monitor_html
    assert "onkeydown=\"if (event.key === 'Enter') runTernlightSearch()\"" in monitor_html
    assert "/api/docs/samples" not in monitor_html

    client = TestClient(web_server.app)
    static_resp = client.get("/static/js/ternlight_client.js")
    assert static_resp.status_code == 200
    assert static_resp.headers.get("cache-control") == "no-cache"
