import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


@pytest.fixture
def client(tmp_path):
    settings = Settings(
        sqlite_path=tmp_path / "sessions.db",
        evaluation_ledger_path=str(tmp_path / "evaluations.db"),
    )
    client = TestClient(create_app(settings))
    try:
        yield client
    finally:
        client.close()


def test_list_memory_providers(client):
    """List builtin/project memory providers returns 200 with provider list."""
    response = client.get("/chat/external-memory/memory-providers")
    assert response.status_code == 200
    data = response.json()
    assert "providers" in data
    assert isinstance(data["providers"], list)


def test_set_enabled(client):
    """Setting enabled providers returns 200."""
    response = client.post(
        "/chat/external-memory/set-enabled",
        json={"enabled": ["builtin"]},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
