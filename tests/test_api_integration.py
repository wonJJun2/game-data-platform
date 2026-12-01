import pytest
from datetime import datetime, timezone
from fastapi.testclient import TestClient

from game_data_platform import storage
from game_data_platform.api import app
from game_data_platform.models import Game


@pytest.mark.integration
def test_game_list_page_from_database(isolated_postgres, monkeypatch):
    monkeypatch.setattr(storage, "SessionLocal", isolated_postgres.sessions)
    with isolated_postgres.sessions.begin() as session:
        session.add(Game(
            steam_app_id=730,
            name="Isolated fixture game",
            created_at=datetime.now(timezone.utc),
        ))

    client = TestClient(app)

    response = client.get("/games")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "Isolated fixture game" in response.text
