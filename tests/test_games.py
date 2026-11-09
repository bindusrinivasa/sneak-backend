from fastapi.testclient import TestClient

from tests.conftest import new_game, new_player


def test_health(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok"}


def test_cors_allows_test_page_origin(client: TestClient) -> None:
    preflight = {"Access-Control-Request-Method": "POST"}
    allowed = client.options("/players", headers={"Origin": "http://localhost:5173", **preflight})
    assert allowed.headers["access-control-allow-origin"] == "http://localhost:5173"
    other = client.options("/players", headers={"Origin": "https://evil.example", **preflight})
    assert "access-control-allow-origin" not in other.headers


def test_create_player_and_me(client: TestClient) -> None:
    player = new_player(client, "Ada")
    response = client.get("/players/me", headers=player.headers)
    body = response.json()
    assert (body["id"], body["display_name"], body["username"], body["phone"]) == (
        player.id,
        "Ada",
        None,
        None,
    )


def test_requires_token(client: TestClient) -> None:
    assert client.get("/players/me").status_code == 401
    bad = {"Authorization": "Bearer nope"}
    assert client.get("/players/me", headers=bad).status_code == 401


def test_game_lifecycle(client: TestClient) -> None:
    host = new_player(client, "host")
    runner = new_player(client, "runner")

    game = new_game(client, host)
    assert game["status"] == "lobby"
    assert len(game["join_code"]) == 6
    assert [p["player"]["id"] for p in game["players"]] == [host.id]

    joined = client.post(
        "/games/join", json={"join_code": game["join_code"].lower()}, headers=runner.headers
    )
    assert joined.status_code == 200
    assert {p["player"]["id"] for p in joined.json()["players"]} == {host.id, runner.id}

    # Joining twice is a no-op.
    again = client.post(
        "/games/join", json={"join_code": game["join_code"]}, headers=runner.headers
    )
    assert len(again.json()["players"]) == 2

    assert client.post(f"/games/{game['id']}/start", headers=runner.headers).status_code == 403
    started = client.post(f"/games/{game['id']}/start", headers=host.headers)
    assert started.json()["status"] == "active"
    assert started.json()["started_at"] is not None
    assert client.post(f"/games/{game['id']}/start", headers=host.headers).status_code == 409

    late = new_player(client, "late")
    response = client.post(
        "/games/join", json={"join_code": game["join_code"]}, headers=late.headers
    )
    assert response.status_code == 409

    ended = client.post(f"/games/{game['id']}/end", headers=host.headers)
    assert ended.json()["status"] == "finished"


def test_get_game_is_members_only(client: TestClient) -> None:
    host = new_player(client, "host")
    outsider = new_player(client, "outsider")
    game = new_game(client, host)
    assert client.get(f"/games/{game['id']}", headers=host.headers).status_code == 200
    assert client.get(f"/games/{game['id']}", headers=outsider.headers).status_code == 403


def test_unknown_mode_rejected(client: TestClient) -> None:
    host = new_player(client)
    response = client.post(
        "/games",
        json={"mode": "nope", "play_area": {"center_lat": 0, "center_lng": 0, "radius_m": 10}},
        headers=host.headers,
    )
    assert response.status_code == 422


def test_unknown_join_code(client: TestClient) -> None:
    player = new_player(client)
    response = client.post("/games/join", json={"join_code": "ZZZZZZ"}, headers=player.headers)
    assert response.status_code == 404
