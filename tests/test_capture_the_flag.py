from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from sneak.game.modes.base import Area, Position
from sneak.game.modes.capture_the_flag import BLUE, RED, CaptureTheFlag
from tests.conftest import CENTER, new_game, new_player

AREA = Area(CENTER["center_lat"], CENTER["center_lng"], CENTER["radius_m"])


def at(lat: float, lng: float) -> Position:
    return Position(lat, lng, None, datetime.now(UTC))


def base_of(mode: CaptureTheFlag, team: str) -> Position:
    flag = mode.flags[team]
    return at(flag.base_lat, flag.base_lng)


def nudge(position: Position, meters_east: float) -> Position:
    # ~88 km per degree of longitude at San Francisco's latitude.
    return at(position.lat, position.lng + meters_east / 88_000)


@pytest.fixture
def mode() -> tuple[CaptureTheFlag, UUID, UUID]:
    """A game with one red player and one blue player."""
    game = CaptureTheFlag(uuid4(), AREA, {"tag_hold_s": 0})
    red, blue = uuid4(), uuid4()
    game.on_start([red, blue])
    game.teams = {red: RED, blue: BLUE}
    return game, red, blue


def move(
    game: CaptureTheFlag, positions: dict[UUID, Position], player: UUID, position: Position
) -> list[str]:
    positions[player] = position
    return [event.kind for event in game.on_location(player, position, positions)]


def test_teams_are_balanced() -> None:
    game = CaptureTheFlag(uuid4(), AREA, {})
    players = [uuid4() for _ in range(5)]
    game.on_start(players)
    assert sorted(game.teams) == sorted(players)
    assert sorted(game.teams.values()).count(RED) in (2, 3)


def test_bases_are_inside_the_area_on_their_own_half(mode: Any) -> None:
    game, _, _ = mode
    assert base_of(game, RED).lng < AREA.center_lng < base_of(game, BLUE).lng


def test_grab_and_capture_scores(mode: Any) -> None:
    game, red, _ = mode
    positions: dict[UUID, Position] = {}

    assert move(game, positions, red, base_of(game, BLUE)) == ["flag_taken"]
    assert game.flags[BLUE].carrier == red

    assert move(game, positions, red, nudge(base_of(game, RED), 10)) == ["flag_captured"]
    assert game.score == {RED: 1, BLUE: 0}
    assert game.flags[BLUE].carrier is None
    assert game.check_win(positions) is None


def test_win_at_points_to_win() -> None:
    game = CaptureTheFlag(uuid4(), AREA, {"points_to_win": 1})
    red = uuid4()
    game.teams = {red: RED}
    positions: dict[UUID, Position] = {}
    move(game, positions, red, base_of(game, BLUE))
    move(game, positions, red, base_of(game, RED))
    assert game.check_win(positions) == {"winner": RED, "score": {RED: 1, BLUE: 0}}


def test_defender_tags_flag_carrier_on_their_half(mode: Any) -> None:
    game, red, blue = mode
    positions: dict[UUID, Position] = {}
    move(game, positions, red, base_of(game, BLUE))  # red grabs blue's flag, deep in blue land

    assert move(game, positions, blue, nudge(base_of(game, BLUE), 10)) == ["player_tagged"]
    assert game.tagged == {red}
    assert game.flags[BLUE].carrier is None  # dropped flag goes home


def test_intruder_walking_into_defender_is_tagged(mode: Any) -> None:
    game, red, blue = mode
    positions: dict[UUID, Position] = {}
    move(game, positions, blue, nudge(base_of(game, BLUE), -100))
    move(game, positions, red, nudge(base_of(game, BLUE), -95))
    assert game.tagged == {red}


def test_intruder_on_red_half_is_tagged(mode: Any) -> None:
    game, red, blue = mode
    positions: dict[UUID, Position] = {}
    move(game, positions, red, nudge(base_of(game, RED), 100))
    move(game, positions, blue, nudge(base_of(game, RED), 105))  # blue intrudes on red's half
    assert game.tagged == {blue}


def test_tagged_player_must_return_to_base(mode: Any) -> None:
    game, red, blue = mode
    positions: dict[UUID, Position] = {}
    move(game, positions, blue, nudge(base_of(game, BLUE), 10))
    move(game, positions, red, base_of(game, BLUE))  # walks into the defender: tagged
    assert game.tagged == {red}

    # Still tagged, so standing on the flag does nothing.
    assert move(game, positions, red, base_of(game, BLUE)) == []
    assert game.flags[BLUE].carrier is None

    assert move(game, positions, red, base_of(game, RED)) == ["player_released"]
    assert game.tagged == set()


def test_snapshot_is_json_ready(mode: Any) -> None:
    game, red, _ = mode
    snapshot = game.snapshot()
    assert snapshot["teams"][str(red)] == RED
    assert set(snapshot["flags"]) == {RED, BLUE}
    assert snapshot["settings"] == {
        "points_to_win": 3,
        "tag_radius_m": 20,
        "tag_hold_s": 0,
        "capture_radius_m": 25,
    }
    assert CaptureTheFlag.validate_settings({})["tag_hold_s"] == 1


def test_settings_are_validated() -> None:
    assert CaptureTheFlag.validate_settings({"points_to_win": 5})["points_to_win"] == 5
    with pytest.raises(ValidationError):
        CaptureTheFlag.validate_settings({"points_to_win": 0})
    with pytest.raises(ValidationError):
        CaptureTheFlag.validate_settings({"bogus": 1})


def test_outside_past_grace_is_tagged_and_drops_flag(
    mode: tuple[CaptureTheFlag, UUID, UUID],
) -> None:
    game, red, _ = mode
    game.flags[BLUE].carrier = red
    events = game.on_out_of_bounds(red)
    assert [(e.kind, e.data["reason"]) for e in events] == [("player_tagged", "out_of_bounds")]
    assert red in game.tagged
    assert game.flags[BLUE].carrier is None
    assert game.on_out_of_bounds(red) == []


def test_tag_allows_for_gps_error_and_needs_contact_to_be_held() -> None:
    game = CaptureTheFlag(uuid4(), AREA, {"tag_hold_s": 1})
    red, blue = uuid4(), uuid4()
    game.teams = {red: RED, blue: BLUE}
    now = [100.0]
    game.contact.clock = lambda: now[0]
    home = base_of(game, BLUE)

    def vague(meters_east: float) -> Position:
        spot = nudge(home, meters_east)
        return Position(spot.lat, spot.lng, 10, spot.recorded_at)

    positions: dict[UUID, Position] = {}
    move(game, positions, blue, vague(0))
    # 30 m apart is past the 20 m radius even with the 7 m allowance for two 10 m readings.
    assert move(game, positions, red, vague(-30)) == []
    assert move(game, positions, red, vague(-26)) == []  # in reach, but only just now
    now[0] += 1
    assert move(game, positions, blue, vague(0)) == ["player_tagged"]
    assert game.tagged == {red}


def test_silent_player_is_tagged(mode: tuple[CaptureTheFlag, UUID, UUID]) -> None:
    game, red, _ = mode
    events = game.on_silent(red)
    assert [(e.kind, e.data["reason"]) for e in events] == [("player_tagged", "silent")]


def test_leaving_drops_the_flag_and_a_whole_team_leaving_ends_it(
    mode: tuple[CaptureTheFlag, UUID, UUID],
) -> None:
    game, red, blue = mode
    game.flags[BLUE].carrier = red
    assert game.check_win({}) is None
    assert [e.kind for e in game.on_leave(red)] == ["player_left"]
    assert game.flags[BLUE].carrier is None
    assert game.check_win({}) == {"winner": BLUE, "score": {RED: 0, BLUE: 0}}


def test_state_survives_a_restart(mode: tuple[CaptureTheFlag, UUID, UUID]) -> None:
    game, red, blue = mode
    game.score[RED] = 2
    game.flags[BLUE].carrier = red
    game.tagged.add(blue)

    restored = CaptureTheFlag(uuid4(), AREA, {"tag_hold_s": 0})
    restored.restore_state(game.export_state())
    assert restored.snapshot() == game.snapshot()


# ---------- through the API ----------


def test_modes_endpoint(client: TestClient) -> None:
    modes = {m["name"]: m for m in client.get("/modes").json()}
    assert set(modes) == {"free_roam", "capture_the_flag", "zombie", "tag"}
    assert modes["capture_the_flag"]["min_players"] == 2
    assert modes["capture_the_flag"]["default_settings"]["points_to_win"] == 3


def test_bad_settings_rejected(client: TestClient) -> None:
    host = new_player(client)
    response = client.post(
        "/games",
        json={"mode": "capture_the_flag", "play_area": CENTER, "settings": {"points_to_win": -1}},
        headers=host.headers,
    )
    assert response.status_code == 422


def test_needs_two_players_to_start(client: TestClient) -> None:
    host = new_player(client)
    game = new_game(client, host, mode="capture_the_flag")
    response = client.post(f"/games/{game['id']}/start", headers=host.headers)
    assert response.status_code == 409


def test_full_game_over_sockets(client: TestClient) -> None:
    host = new_player(client, "host")
    other = new_player(client, "other")
    game = new_game(client, host, mode="capture_the_flag", settings={"points_to_win": 1})
    client.post("/games/join", json={"join_code": game["join_code"]}, headers=other.headers)

    started = client.post(f"/games/{game['id']}/start", headers=host.headers).json()
    teams = {p["player"]["id"]: p["team"] for p in started["players"]}
    assert sorted(teams.values()) == [BLUE, RED]

    with client.websocket_connect(f"/ws/games/{game['id']}?token={host.token}") as ws:
        state = ws.receive_json()["data"]["mode_state"]
        assert state["teams"] == teams
        mine, theirs = teams[host.id], teams[other.id]

        def go(base: dict[str, float]) -> None:
            ws.send_json({"type": "location.update", "data": base})

        go(state["flags"][theirs]["base"])
        taken = ws.receive_json()
        assert (taken["type"], taken["data"]["kind"]) == ("game.event", "flag_taken")
        assert taken["data"]["state"]["flags"][theirs]["carrier"] == host.id

        go(state["flags"][mine]["base"])
        captured = ws.receive_json()
        assert captured["data"]["kind"] == "flag_captured"
        ended = ws.receive_json()
        assert ended["type"] == "game.ended"
        assert ended["data"]["result"] == {"winner": mine, "score": {mine: 1, theirs: 0}}
