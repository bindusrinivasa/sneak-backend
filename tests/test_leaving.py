"""Leaving a game, the host removing a player, and the host role moving on."""

from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.conftest import PlayerHandle, new_game, new_player


def join(client: TestClient, game: dict[str, Any], player: PlayerHandle) -> Any:
    return client.post("/games/join", json={"join_code": game["join_code"]}, headers=player.headers)


def leave(client: TestClient, game: dict[str, Any], player: PlayerHandle) -> Any:
    return client.post(f"/games/{game['id']}/leave", headers=player.headers)


def kick(client: TestClient, game: dict[str, Any], host: PlayerHandle, target: str) -> Any:
    return client.post(
        f"/games/{game['id']}/kick", json={"player_id": target}, headers=host.headers
    )


def socket(client: TestClient, game: dict[str, Any], player: PlayerHandle) -> Any:
    return client.websocket_connect(f"/ws/games/{game['id']}?token={player.token}")


def ids(game: dict[str, Any]) -> list[str]:
    return [p["player"]["id"] for p in game["players"]]


def lobby(client: TestClient, mode: str = "free_roam", others: int = 2) -> Any:
    host = new_player(client, "host")
    game = new_game(client, host, mode=mode)
    players = [new_player(client, f"player{i}") for i in range(others)]
    for player in players:
        assert join(client, game, player).status_code == 200
    return game, host, players


def test_leaving_a_lobby_tells_the_others_and_allows_coming_back(client: TestClient) -> None:
    game, host, (alice, bob) = lobby(client)
    with socket(client, game, host) as ws:
        ws.receive_json()  # game.state
        left = leave(client, game, alice)
        assert left.status_code == 200
        assert ids(left.json()) == [host.id, bob.id]

        message = ws.receive_json()
        assert message["type"] == "player.left"
        assert (message["data"]["player_id"], message["data"]["reason"]) == (alice.id, "left")
        assert ids(message["data"]["game"]) == [host.id, bob.id]

    assert leave(client, game, alice).status_code == 404  # not in it any more
    assert client.get(f"/games/{game['id']}", headers=alice.headers).status_code == 403
    assert join(client, game, alice).status_code == 200


def test_host_leaving_a_lobby_hands_over_to_the_earliest_joiner(client: TestClient) -> None:
    game, host, (alice, bob) = lobby(client)
    assert leave(client, game, host).json()["host_id"] == alice.id
    # The new host can start; the old one can't do anything.
    assert client.post(f"/games/{game['id']}/start", headers=host.headers).status_code == 403
    assert client.post(f"/games/{game['id']}/start", headers=alice.headers).status_code == 200


def test_last_player_leaving_a_lobby_closes_it(client: TestClient) -> None:
    game, host, (alice,) = lobby(client, others=1)
    leave(client, game, alice)
    closed = leave(client, game, host).json()
    assert (closed["status"], closed["players"]) == ("finished", [])
    late = new_player(client, "late")
    assert join(client, game, late).status_code == 409


def test_kicked_player_is_disconnected_and_cannot_rejoin(client: TestClient) -> None:
    game, host, (alice, bob) = lobby(client)
    assert kick(client, game, alice, bob.id).status_code == 403  # host only
    assert kick(client, game, host, host.id).status_code == 400

    with socket(client, game, alice) as ws:
        ws.receive_json()
        assert ids(kick(client, game, host, alice.id).json()) == [host.id, bob.id]
        message = ws.receive_json()
        assert (message["type"], message["data"]["reason"]) == ("player.left", "kicked")
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4403

    assert join(client, game, alice).status_code == 403
    assert kick(client, game, host, alice.id).status_code == 404  # already gone


def test_leaving_mid_game_keeps_you_in_the_results_but_out_of_play(client: TestClient) -> None:
    game, host, (alice, bob) = lobby(client, mode="tag")
    client.post(f"/games/{game['id']}/start", headers=host.headers)
    room = client.app.state.manager.get(UUID(game["id"]))  # type: ignore[attr-defined]
    it = next(p for p in (host, alice, bob) if p.id == str(room.mode.it))
    watcher, other = [p for p in (host, alice, bob) if p is not it]

    with socket(client, game, watcher) as ws:
        ws.receive_json()
        after = leave(client, game, it).json()
        statuses = {p["player"]["id"]: p["status"] for p in after["players"]}
        assert statuses == {it.id: "out", watcher.id: "active", other.id: "active"}
        if it is host:
            assert after["host_id"] == alice.id

        assert ws.receive_json()["type"] == "player.left"
        passed = ws.receive_json()["data"]
        assert (passed["kind"], passed["reason"], passed["by"]) == (
            "player_tagged",
            "it_left",
            None,
        )
        assert passed["player_id"] in (watcher.id, other.id)
        assert room.players == {UUID(watcher.id), UUID(other.id)}

        # Out of play: no rejoining, no socket, but the game is still theirs to look at.
        assert join(client, game, it).status_code == 409
        assert client.get(f"/games/{game['id']}", headers=it.headers).status_code == 200
        with socket(client, game, it) as gone_ws:
            assert gone_ws.receive_json()["data"]["code"] == "not_a_member"

        # Tag needs two: when one of the last two goes, the game is over.
        leave(client, game, other)
        messages = [ws.receive_json() for _ in range(3)]
        assert [m["type"] for m in messages] == ["player.left", "game.event", "game.ended"]
        assert messages[2]["data"]["reason"] == "not_enough_players"

    assert leave(client, game, watcher).status_code == 409  # already finished
