import asyncio
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from sneak.config import Settings
from sneak.main import create_app
from sneak.models import Base

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://sneak:sneak@localhost:5433/sneak_test"
)

# A play area around Union Square, San Francisco.
CENTER = {"center_lat": 37.7880, "center_lng": -122.4075, "radius_m": 2000}


async def _reset_schema() -> None:
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
    finally:
        await engine.dispose()


async def _truncate() -> None:
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.begin() as conn:
            tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
            await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    finally:
        await engine.dispose()


@pytest.fixture(scope="session")
def database() -> None:
    try:
        asyncio.run(_reset_schema())
    except OSError as exc:
        pytest.skip(f"test database unavailable ({exc}); run `docker compose up -d`")


@pytest.fixture
def make_client(database: None) -> Iterator[Callable[..., TestClient]]:
    asyncio.run(_truncate())
    clients: list[TestClient] = []

    def factory(**overrides: Any) -> TestClient:
        settings = Settings(
            database_url=TEST_DATABASE_URL,
            jwt_secret="test-secret",
            **{"location_min_interval_s": 0.0, **overrides},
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
