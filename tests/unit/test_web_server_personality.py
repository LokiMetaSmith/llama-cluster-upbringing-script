import pytest
from fastapi.testclient import TestClient
from pipecatapp.web_server import app
from pipecatapp import api_keys

client = TestClient(app)


def test_get_personality_requires_key_when_configured(monkeypatch):
    # With API keys configured, unauthenticated requests must be rejected
    monkeypatch.setattr(api_keys, "API_KEYS", {api_keys.get_api_key_hash("test-key")})
    response = client.get("/api/personality")
    assert response.status_code == 401


def test_get_personality_open_when_no_keys_configured(monkeypatch):
    # get_api_key allows graceful open access when no keys are loaded
    # (dev-mode fallback documented in pipecatapp/api_keys.py)
    monkeypatch.setattr(api_keys, "API_KEYS", set())
    response = client.get("/api/personality")
    assert response.status_code == 200