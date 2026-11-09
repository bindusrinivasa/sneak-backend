import time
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


def test_leaving_play_area_is_allowed_but_announced(
    make_client: Callable[..., TestClient],
) -> None:
    client = make_client(location_min_interval_s=0)
    game, host, runner = setup_game(client)
    client.post(f"/games/{game['id']}/start", headers=host.headers)
    left = {"type": "player.left_area", "data": {"player_id": host.id, "grace_s": 5.0}}
    returned = {"type": "player.returned_to_area", "data": {"player_id": host.id}}

    with socket(client, game, host) as host_ws, socket(client, game, runner) as runner_ws:
        host_ws.receive_json()
        runner_ws.receive_json()

        send_location(host_ws, FAR_AWAY)
        assert runner_ws.receive_json()["type"] == "player.location"
        assert runner_ws.receive_json() == left
        assert host_ws.receive_json() == left

        # Moving while still outside sends no second notice; coming back in does.
        send_location(host_ws, {**FAR_AWAY, "lat": FAR_AWAY["lat"] + 0.001})
        send_location(host_ws, NEAR_CENTER)
        assert [runner_ws.receive_json()["type"] for _ in range(3)] == [
            "player.location",
            "player.location",
            "player.returned_to_area",
        ]
        assert host_ws.receive_json() == returned

        send_location(host_ws, FAR_AWAY)
        assert host_ws.receive_json() == left

    # A reconnecting player learns who is outside.
    with socket(client, game, runner) as runner_ws:
        assert runner_ws.receive_json()["data"]["out_of_bounds"] == [host.id]


def zombie_game_with_survivor(
    client: TestClient,
) -> tuple[dict[str, Any], PlayerHandle, Any]:
    """A started zombie game; returns (game, the survivor, the live room)."""
    host = new_player(client, "host")
    other = new_player(client, "other")
    game = new_game(client, host, mode="zombie")
    client.post("/games/join", json={"join_code": game["join_code"]}, headers=other.headers)
    with socket(client, game, host) as ws:
        ws.receive_json()
        client.post(f"/games/{game['id']}/start", headers=host.headers)
    room = client.app.state.manager.get(UUID(game["id"]))  # type: ignore[attr-defined]
    survivor = other if str(room.mode.patient_zero) == host.id else host
    return game, survivor, room


def test_staying_outside_past_grace_gets_the_mode_penalty(client: TestClient) -> None:
    game, survivor, room = zombie_game_with_survivor(client)
    room.mode.out_of_bounds_grace_s = 0
    with socket(client, game, survivor) as ws:
        ws.receive_json()  # game.state
        send_location(ws, FAR_AWAY)
        assert ws.receive_json()["type"] == "player.left_area"
        infected = ws.receive_json()["data"]
        assert infected["kind"] == "player_infected"
        assert infected["player_id"] == survivor.id
        assert infected["reason"] == "out_of_bounds"
        # The last survivor is gone, so the zombies win.
        ended = ws.receive_json()
        assert ended["type"] == "game.ended"
        assert ended["data"]["result"]["winner"] == "zombies"


def test_returning_in_time_cancels_the_penalty(make_client: Callable[..., TestClient]) -> None:
    client = make_client(location_min_interval_s=0)
    game, survivor, room = zombie_game_with_survivor(client)
    room.mode.out_of_bounds_grace_s = 0.3
    with socket(client, game, survivor) as ws:
        ws.receive_json()
        send_location(ws, FAR_AWAY)
        assert ws.receive_json()["type"] == "player.left_area"
        send_location(ws, NEAR_CENTER)
        assert ws.receive_json()["type"] == "player.returned_to_area"
        time.sleep(0.5)  # past the grace period
        assert room.grace_timers == {}
        assert room.mode.teams[UUID(survivor.id)] == "survivors"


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
        assert ws.receive_json()["data"]["location_min_interval_s"] == 60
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
        assert ended["data"]["result"] is None
        assert "mode_state" in ended["data"]


def test_ended_game_with_no_connections_frees_its_room(client: TestClient) -> None:
    game, host, _ = setup_game(client)
    client.post(f"/games/{game['id']}/start", headers=host.headers)
    with socket(client, game, host) as ws:
        ws.receive_json()
    manager = client.app.state.manager  # type: ignore[attr-defined]
    assert manager.get(UUID(game["id"])) is not None  # active rooms outlive disconnects

    client.post(f"/games/{game['id']}/end", headers=host.headers)
    assert manager.get(UUID(game["id"])) is None
