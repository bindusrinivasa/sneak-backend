"""Refusing location readings that can't be trusted, and noticing players who go quiet."""

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient

from sneak.config import Settings
from sneak.game.location_checks import problem_with
from sneak.game.modes.base import Position
from sneak.schemas import LocationUpdate
from tests.conftest import PlayerHandle, new_game, new_player

SETTINGS = Settings(environment="development", jwt_secret="test-secret-that-is-at-least-32-bytes")
NOW = datetime(2026, 1, 1, tzinfo=UTC)
HERE = {"lat": 37.7885, "lng": -122.4070}


def east(meters: float, **extra: Any) -> LocationUpdate:
    # ~88 km per degree of longitude at San Francisco's latitude.
    return LocationUpdate(lat=HERE["lat"], lng=HERE["lng"] + meters / 88_000, **extra)


def seen(seconds_ago: float, accuracy: float | None = None) -> Position:
    return Position(HERE["lat"], HERE["lng"], accuracy, NOW - timedelta(seconds=seconds_ago))


def code(update: LocationUpdate, previous: Position | None) -> str | None:
    problem = problem_with(update, previous, NOW, SETTINGS)
    return problem.code if problem else None


def test_running_is_fine_teleporting_is_not() -> None:
    assert code(east(500), None) is None  # the first reading can be anywhere
    assert code(east(20), seen(2)) is None  # 10 m/s: a sprint
    assert code(east(100), seen(2)) == "too_fast"
    # The same jump is believed once enough time has passed to have run it.
    assert code(east(100), seen(9)) is None


def test_speed_check_allows_for_gps_uncertainty() -> None:
    assert code(east(40), seen(2)) == "too_fast"
    assert code(east(40, accuracy=10), seen(2, accuracy=10)) is None


def test_two_readings_at_once_are_not_judged_as_a_speed() -> None:
    assert code(east(10), seen(0.01)) is None


def test_mocked_and_vague_readings_are_refused() -> None:
    assert code(east(0, mocked=True), None) == "mocked_location"
    assert code(east(0, accuracy=80), None) == "poor_accuracy"
    assert code(east(0, accuracy=30), None) is None


def socket(client: TestClient, game: dict[str, Any], player: PlayerHandle) -> Any:
    return client.websocket_connect(f"/ws/games/{game['id']}?token={player.token}")


def started(client: TestClient, mode: str) -> tuple[dict[str, Any], PlayerHandle, PlayerHandle]:
    host = new_player(client, "host")
    other = new_player(client, "other")
    game = new_game(client, host, mode=mode)
    client.post("/games/join", json={"join_code": game["join_code"]}, headers=other.headers)
    client.post(f"/games/{game['id']}/start", headers=host.headers)
    return game, host, other


def test_refused_readings_are_not_shown_to_other_players(
    make_client: Callable[..., TestClient],
) -> None:
    client = make_client(max_speed_ms=12)
    game, host, other = started(client, "free_roam")
    with socket(client, game, host) as host_ws, socket(client, game, other) as other_ws:
        host_ws.receive_json()
        other_ws.receive_json()

        def send(data: dict[str, Any]) -> None:
            host_ws.send_json({"type": "location.update", "data": data})

        send(HERE)
        assert other_ws.receive_json()["type"] == "player.location"
        send({"lat": 40.7128, "lng": -74.0060})  # New York, a moment later
        assert host_ws.receive_json()["data"]["code"] == "too_fast"
        send({**HERE, "mocked": True})
        assert host_ws.receive_json()["data"]["code"] == "mocked_location"
        send({**HERE, "accuracy": 200})
        assert host_ws.receive_json()["data"]["code"] == "poor_accuracy"

        send({**HERE, "lat": HERE["lat"] + 0.00001})
        moved = other_ws.receive_json()  # the next thing they hear is the honest move
        assert (moved["type"], moved["data"]["lat"]) == ("player.location", HERE["lat"] + 0.00001)


def test_quiet_player_is_flagged_and_cleared_when_back(
    make_client: Callable[..., TestClient],
) -> None:
    client = make_client(silent_after_s=0.2, silent_grace_s=60, watchdog_interval_s=0.05)
    game, host, other = started(client, "free_roam")
    with socket(client, game, host) as ws:
        assert ws.receive_json()["data"]["silent"] == []
        flagged = [ws.receive_json() for _ in range(2)]
        assert {m["type"] for m in flagged} == {"player.went_silent"}
        assert {m["data"]["player_id"] for m in flagged} == {host.id, other.id}
        assert flagged[0]["data"]["grace_s"] == 60

        ws.send_json({"type": "location.update", "data": HERE})
        assert ws.receive_json() == {"type": "player.back", "data": {"player_id": host.id}}

    with socket(client, game, host) as ws:  # a reconnecting player learns who is quiet
        assert ws.receive_json()["data"]["silent"] == [other.id]


def test_staying_quiet_gets_the_mode_penalty(make_client: Callable[..., TestClient]) -> None:
    client = make_client(silent_after_s=0.2, silent_grace_s=0.2, watchdog_interval_s=0.05)
    game, host, other = started(client, "zombie")
    room = client.app.state.manager.get(UUID(game["id"]))  # type: ignore[attr-defined]
    survivor = other if str(room.mode.patient_zero) == host.id else host
    with socket(client, game, survivor) as ws:
        ws.receive_json()
        messages = []
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            messages.append(ws.receive_json())
            if messages[-1]["type"] == "game.ended":
                break
        infected = next(m["data"] for m in messages if m["type"] == "game.event")
        assert (infected["kind"], infected["player_id"], infected["reason"]) == (
            "player_infected",
            survivor.id,
            "silent",
        )
        assert messages[-1]["data"]["result"]["winner"] == "zombies"
        assert messages[-1]["data"]["reason"] == "won"


def test_quiet_players_cannot_tag_or_be_tagged_where_they_were(
    make_client: Callable[..., TestClient],
) -> None:
    client = make_client(silent_after_s=0.3, silent_grace_s=60, watchdog_interval_s=0.05)
    host = new_player(client, "host")
    other = new_player(client, "other")
    game = new_game(client, host, mode="zombie", settings={"tag_hold_s": 0})
    client.post("/games/join", json={"join_code": game["join_code"]}, headers=other.headers)
    client.post(f"/games/{game['id']}/start", headers=host.headers)
    room = client.app.state.manager.get(UUID(game["id"]))  # type: ignore[attr-defined]
    zombie, survivor = (host, other) if str(room.mode.patient_zero) == host.id else (other, host)

    with socket(client, game, zombie) as zombie_ws, socket(client, game, survivor) as survivor_ws:
        zombie_ws.receive_json()
        survivor_ws.receive_json()
        survivor_ws.send_json({"type": "location.update", "data": HERE})
        assert zombie_ws.receive_json()["type"] == "player.location"
        time.sleep(0.5)  # the survivor's phone goes quiet
        zombie_ws.send_json({"type": "location.update", "data": HERE})
        time.sleep(0.2)
        assert room.mode.teams[UUID(survivor.id)] == "survivors"

        survivor_ws.send_json({"type": "location.update", "data": HERE})  # back, and caught
        time.sleep(0.2)
        assert room.mode.teams[UUID(survivor.id)] == "zombies"


def test_game_nobody_is_playing_is_ended(make_client: Callable[..., TestClient]) -> None:
    client = make_client(abandoned_after_s=0.2, watchdog_interval_s=0.05)
    game, host, _ = started(client, "free_roam")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if client.get(f"/games/{game['id']}", headers=host.headers).json()["status"] == "finished":
            break
        time.sleep(0.05)
    else:
        raise AssertionError("abandoned game was never ended")
    assert client.app.state.manager.get(UUID(game["id"])) is None  # type: ignore[attr-defined]
