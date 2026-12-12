from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sneak.config import Settings
from sneak.main import create_app

# A play area around Union Square, San Francisco.
CENTER = {"center_lat": 37.7880, "center_lng": -122.4075, "radius_m": 2000}


@pytest.fixture
def make_client(tmp_path: Path) -> Iterator[Callable[..., TestClient]]:
    """Each test gets a fresh SQLite file; the app creates its tables on startup."""
    clients: list[TestClient] = []

    def factory(**overrides: Any) -> TestClient:
        settings = Settings(
            environment="development",
            database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
            jwt_secret="test-secret-that-is-at-least-32-bytes",
            # Tests move players instantly, so the speed check is off unless a test asks for it.
            **{"location_min_interval_s": 0.0, "max_speed_ms": 0.0, **overrides},
        )
        client = TestClient(create_app(settings))
        client.__enter__()
        clients.append(client)
        return client

    yield factory
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def client(make_client: Callable[..., TestClient]) -> TestClient:
    return make_client()


@dataclass
class PlayerHandle:
    id: str
    token: str

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


def new_player(client: TestClient, name: str = "runner") -> PlayerHandle:
    response = client.post("/players", json={"display_name": name})
    assert response.status_code == 201, response.text
    body = response.json()
    return PlayerHandle(id=body["player"]["id"], token=body["token"])


def new_game(client: TestClient, host: PlayerHandle, **overrides: Any) -> dict[str, Any]:
    response = client.post("/games", json={"play_area": CENTER, **overrides}, headers=host.headers)
    assert response.status_code == 201, response.text
    game: dict[str, Any] = response.json()
    return game
