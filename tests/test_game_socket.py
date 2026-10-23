from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocketDisconnect

from tests.conftest import PlayerHandle, new_game, new_player

NEAR_CENTER = {"lat": 37.7885, "lng": -122.4070, "accuracy": 5}
FAR_AWAY = {"lat": 40.7128, "lng": -74.0060}  # New York


def socket(client: TestClient, game: dict[str, Any], player: PlayerHandle) -> Any:
    return client.websocket_connect(f"/ws/games/{game['id']}?token={player.token}")


def send_location(ws: WebSocketTestSession, data: dict[str, Any]) -> None:
    ws.send_json({"type": "location.update", "data": data})


def setup_game(client: TestClient) -> tuple[dict[str, Any], PlayerHandle, PlayerHandle]:
    host = new_player(client, "host")
    runner = new_player(client, "runner")
    game = new_game(client, host)
    client.post("/games/join", json={"join_code": game["join_code"]}, headers=runner.headers)
    return game, host, runner


def test_location_is_broadcast_to_other_players(client: TestClient) -> None:
    game, host, runner = setup_game(client)
    client.post(f"/games/{game['id']}/start", headers=host.headers)

    with socket(client, game, host) as host_ws, socket(client, game, runner) as runner_ws:
        assert host_ws.receive_json()["type"] == "game.state"
        assert runner_ws.receive_json()["type"] == "game.state"

        send_location(host_ws, NEAR_CENTER)
        message = runner_ws.receive_json()
        assert message["type"] == "player.location"
        assert message["data"]["player_id"] == host.id
        assert message["data"]["lat"] == NEAR_CENTER["lat"]

    # A reconnecting player sees the last known positions in the initial state.
    with socket(client, game, runner) as runner_ws:
        state = runner_ws.receive_json()["data"]
        assert [p["player_id"] for p in state["positions"]] == [host.id]


def test_rejects_location_outside_play_area(client: TestClient) -> None:
    game, host, _ = setup_game(client)
    client.post(f"/games/{game['id']}/start", headers=host.headers)
    with socket(client, game, host) as ws:
        ws.receive_json()
        send_location(ws, FAR_AWAY)
        assert ws.receive_json()["data"]["code"] == "out_of_bounds"


def test_rejects_location_before_start(client: TestClient) -> None:
    game, host, _ = setup_game(client)
    with socket(client, game, host) as ws:
        ws.receive_json()
        send_location(ws, NEAR_CENTER)
        assert ws.receive_json()["data"]["code"] == "game_not_active"


def test_rate_limit(make_client: Callable[..., TestClient]) -> None:
    client = make_client(location_min_interval_s=60)
    game, host, _ = setup_game(client)
    client.post(f"/games/{game['id']}/start", headers=host.headers)
    with socket(client, game, host) as ws:
        ws.receive_json()
        send_location(ws, NEAR_CENTER)
        send_location(ws, NEAR_CENTER)
        assert ws.receive_json()["data"]["code"] == "rate_limited"


def test_rejects_bad_messages(client: TestClient) -> None:
    game, host, _ = setup_game(client)
    with socket(client, game, host) as ws:
        ws.receive_json()
        ws.send_text("not json")
        assert ws.receive_json()["data"]["code"] == "bad_message"
        ws.send_json({"type": "teleport"})
        assert ws.receive_json()["data"]["code"] == "unknown_type"


def test_non_member_is_rejected(client: TestClient) -> None:
    game, _, _ = setup_game(client)
    outsider = new_player(client, "outsider")
    with socket(client, game, outsider) as ws:
        assert ws.receive_json()["data"]["code"] == "not_a_member"
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4403


def test_bad_token_is_rejected(client: TestClient) -> None:
    game, _, _ = setup_game(client)
    with client.websocket_connect(f"/ws/games/{game['id']}?token=nope") as ws:
        assert ws.receive_json()["data"]["code"] == "unauthorized"


def test_lobby_and_lifecycle_events_are_pushed(client: TestClient) -> None:
    host = new_player(client, "host")
    game = new_game(client, host)
    with socket(client, game, host) as ws:
        ws.receive_json()

        runner = new_player(client, "runner")
        client.post("/games/join", json={"join_code": game["join_code"]}, headers=runner.headers)
        joined = ws.receive_json()
        assert joined["type"] == "player.joined"
        assert joined["data"]["player"]["id"] == runner.id

        client.post(f"/games/{game['id']}/start", headers=host.headers)
        assert ws.receive_json()["type"] == "game.started"

        client.post(f"/games/{game['id']}/end", headers=host.headers)
        ended = ws.receive_json()
        assert ended["type"] == "game.ended"
        assert ended["data"]["game"]["status"] == "finished"


def test_ended_game_with_no_connections_frees_its_room(client: TestClient) -> None:
    game, host, _ = setup_game(client)
    client.post(f"/games/{game['id']}/start", headers=host.headers)
    with socket(client, game, host) as ws:
        ws.receive_json()
    manager = client.app.state.manager  # type: ignore[attr-defined]
    assert manager.get(UUID(game["id"])) is not None  # active rooms outlive disconnects

    client.post(f"/games/{game['id']}/end", headers=host.headers)
    assert manager.get(UUID(game["id"])) is None
