import time
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from sneak.game.modes.base import Area, Position
from sneak.game.modes.zombie import SURVIVORS, ZOMBIES, Zombie
from tests.conftest import CENTER, new_game, new_player

AREA = Area(CENTER["center_lat"], CENTER["center_lng"], CENTER["radius_m"])


def at(meters_east: float) -> Position:
    # ~88 km per degree of longitude at San Francisco's latitude.
    return Position(
        AREA.center_lat, AREA.center_lng + meters_east / 88_000, None, datetime.now(UTC)
    )


def started(players: int, **settings: float) -> tuple[Zombie, UUID, list[UUID]]:
    """A game whose patient zero is the first player; returns (mode, zombie, survivors)."""
    game = Zombie(uuid4(), AREA, {"tag_hold_s": 0, **settings})
    ids = [uuid4() for _ in range(players)]
    game.on_start(ids)
    game.patient_zero = ids[0]
    game.teams = {pid: SURVIVORS for pid in ids} | {ids[0]: ZOMBIES}
    return game, ids[0], ids[1:]


def move(
    game: Zombie, positions: dict[UUID, Position], player: UUID, position: Position
) -> list[str]:
    positions[player] = position
    return [event.kind for event in game.on_location(player, position, positions)]


def test_one_patient_zero() -> None:
    game = Zombie(uuid4(), AREA, {})
    ids = [uuid4() for _ in range(5)]
    game.on_start(ids)
    assert list(game.teams.values()).count(ZOMBIES) == 1
    assert game.teams[game.patient_zero] == ZOMBIES  # type: ignore[index]


def test_zombie_infects_survivor_in_reach() -> None:
    game, zombie, (alice, bob) = started(3)
    positions: dict[UUID, Position] = {}
    move(game, positions, alice, at(0))
    move(game, positions, bob, at(100))

    assert move(game, positions, zombie, at(2)) == ["player_infected"]
    assert game.teams[alice] == ZOMBIES
    assert game.teams[bob] == SURVIVORS
    assert game.tag_counts[zombie] == 1
    assert game.check_win(positions) is None


def test_survivor_running_into_zombie_is_infected() -> None:
    game, zombie, (alice,) = started(2)
    positions: dict[UUID, Position] = {}
    move(game, positions, zombie, at(0))
    assert move(game, positions, alice, at(3)) == ["player_infected"]
    assert game.check_win(positions) == {
        "winner": ZOMBIES,
        "survivors": [],
        "patient_zero": str(zombie),
        "tags": {str(zombie): 1, str(alice): 0},
    }


def test_new_zombies_can_infect() -> None:
    game, zombie, (alice, bob) = started(3)
    positions: dict[UUID, Position] = {}
    move(game, positions, zombie, at(0))
    move(game, positions, alice, at(1))
    move(game, positions, bob, at(50))
    assert move(game, positions, alice, at(49)) == ["player_infected"]
    assert game.tag_counts[alice] == 1


def test_out_of_reach_does_nothing() -> None:
    game, zombie, (alice,) = started(2)
    positions: dict[UUID, Position] = {}
    move(game, positions, zombie, at(0))
    assert move(game, positions, alice, at(12)) == []


def test_infection_needs_contact_to_be_held() -> None:
    game, zombie, (alice,) = started(2, tag_hold_s=1)
    now = [100.0]
    game.contact.clock = lambda: now[0]
    positions: dict[UUID, Position] = {}
    move(game, positions, zombie, at(0))
    assert move(game, positions, alice, at(3)) == []
    now[0] += 1
    assert move(game, positions, zombie, at(1)) == ["player_infected"]


def test_survivors_win_if_every_zombie_leaves() -> None:
    game, zombie, (alice, bob) = started(3)
    assert [e.kind for e in game.on_leave(zombie)] == ["player_left"]
    result = game.check_win({})
    assert result is not None and result["winner"] == SURVIVORS


def test_survivor_who_leaves_is_not_a_survivor() -> None:
    game, zombie, (alice, bob) = started(3)
    game.on_leave(alice)
    assert game.survivors() == [bob]
    positions: dict[UUID, Position] = {}
    move(game, positions, alice, at(0))
    assert move(game, positions, zombie, at(1)) == []  # can't infect someone who left
    game.on_leave(bob)
    result = game.check_win({})
    assert result is not None and result["winner"] == ZOMBIES


def test_silent_survivor_is_infected() -> None:
    game, zombie, (alice,) = started(2)
    events = game.on_silent(alice)
    assert [(e.kind, e.data["reason"]) for e in events] == [("player_infected", "silent")]
    assert game.on_silent(zombie) == []


def test_state_survives_a_restart() -> None:
    game, zombie, (alice, bob) = started(3)
    positions: dict[UUID, Position] = {}
    move(game, positions, alice, at(0))
    move(game, positions, zombie, at(1))
    game.on_leave(bob)

    restored = Zombie(uuid4(), AREA, {"tag_hold_s": 0})
    restored.restore_state(game.export_state())
    assert restored.snapshot() == game.snapshot()
    assert restored.gone == {bob}
    assert restored.check_win({}) == game.check_win({})


def test_survivors_win_when_time_is_up() -> None:
    game, _, (alice, _bob) = started(3)
    result = game.on_time_up()
    assert result is not None
    assert result["winner"] == SURVIVORS
    assert str(alice) in result["survivors"]


def test_settings_are_validated() -> None:
    assert Zombie.validate_settings({}) == {
        "time_limit_s": 120,
        "tag_radius_m": 8,
        "tag_hold_s": 1,
    }
    with pytest.raises(ValidationError):
        Zombie.validate_settings({"time_limit_s": 5})
    with pytest.raises(ValidationError):
        Zombie.validate_settings({"bogus": 1})


def test_survivor_outside_past_grace_is_infected() -> None:
    game, zombie, (alice,) = started(2)
    events = game.on_out_of_bounds(alice)
    assert [(e.kind, e.data["by"], e.data["reason"]) for e in events] == [
        ("player_infected", None, "out_of_bounds")
    ]
    assert game.teams[alice] == ZOMBIES
    assert game.tag_counts == {zombie: 0, alice: 0}
    assert game.on_out_of_bounds(zombie) == []


# ---------- through the API ----------


def test_game_ends_when_time_is_up(client: TestClient) -> None:
    host = new_player(client, "host")
    other = new_player(client, "other")
    game = new_game(client, host, mode="zombie")
    client.post("/games/join", json={"join_code": game["join_code"]}, headers=other.headers)

    # The minimum limit is 30 s; shorten it on the live mode so the test is quick.
    with client.websocket_connect(f"/ws/games/{game['id']}?token={host.token}") as ws:
        ws.receive_json()  # game.state
        room = client.app.state.manager.get(UUID(game["id"]))  # type: ignore[attr-defined]
        room.mode.config.time_limit_s = 0
        started_game = client.post(f"/games/{game['id']}/start", headers=host.headers).json()
        assert sorted(p["team"] for p in started_game["players"]) == [SURVIVORS, ZOMBIES]

        types = []
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            message = ws.receive_json()
            types.append(message["type"])
            if message["type"] == "game.ended":
                assert message["data"]["result"]["winner"] == SURVIVORS
                break
        assert types == ["game.started", "game.event", "game.ended"]

    assert client.get(f"/games/{game['id']}", headers=host.headers).json()["status"] == "finished"
