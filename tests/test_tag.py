import time
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from sneak.game.modes.base import Area, Position
from sneak.game.modes.tag import Tag
from tests.conftest import CENTER, new_game, new_player

AREA = Area(CENTER["center_lat"], CENTER["center_lng"], CENTER["radius_m"])


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def at(meters_east: float, accuracy: float | None = None) -> Position:
    # ~88 km per degree of longitude at San Francisco's latitude.
    return Position(
        AREA.center_lat, AREA.center_lng + meters_east / 88_000, accuracy, datetime.now(UTC)
    )


def started(players: int, **settings: float) -> tuple[Tag, FakeClock, UUID, list[UUID]]:
    """A game where the first player is it; returns (mode, clock, it, runners)."""
    clock = FakeClock()
    game = Tag(uuid4(), AREA, {"tag_hold_s": 0, **settings}, clock=clock)
    ids = [uuid4() for _ in range(players)]
    game.on_start(ids)
    game.it = ids[0]
    return game, clock, ids[0], ids[1:]


def move(game: Tag, positions: dict[UUID, Position], player: UUID, position: Position) -> list[str]:
    positions[player] = position
    return [event.kind for event in game.on_location(player, position, positions)]


def test_one_player_starts_it() -> None:
    game = Tag(uuid4(), AREA, {})
    ids = [uuid4() for _ in range(4)]
    events = game.on_start(ids)
    assert game.it in ids
    assert [e.kind for e in events] == ["first_it"]
    assert events[0].data["player_id"] == str(game.it)


def test_it_tags_closest_runner_in_reach() -> None:
    game, _, it, (alice, bob, carol) = started(4)
    positions: dict[UUID, Position] = {}
    move(game, positions, alice, at(3))
    move(game, positions, bob, at(1))
    move(game, positions, carol, at(100))

    assert move(game, positions, it, at(0)) == ["player_tagged"]
    assert game.it == bob
    assert game.tag_counts[it] == 1


def test_runner_running_into_it_is_tagged() -> None:
    game, _, it, (alice,) = started(2)
    positions: dict[UUID, Position] = {}
    move(game, positions, it, at(0))
    assert move(game, positions, alice, at(3)) == ["player_tagged"]
    assert game.it == alice


def test_out_of_reach_does_nothing() -> None:
    game, _, it, (alice,) = started(2)
    positions: dict[UUID, Position] = {}
    move(game, positions, it, at(0))
    assert move(game, positions, alice, at(12)) == []
    assert game.it == it


def test_poor_gps_stretches_reach_but_only_so_far() -> None:
    game, _, it, (alice,) = started(2)
    positions: dict[UUID, Position] = {}
    move(game, positions, it, at(0, accuracy=10))
    # 8 m radius + half of the combined 14 m uncertainty = 15 m of reach.
    assert move(game, positions, alice, at(16, accuracy=10)) == []
    assert move(game, positions, alice, at(14, accuracy=10)) == ["player_tagged"]

    game, _, it, (alice,) = started(2)
    positions = {}
    move(game, positions, it, at(0, accuracy=45))
    # However bad the signal, the allowance stops at 8 m.
    assert move(game, positions, alice, at(17, accuracy=45)) == []


def test_tag_needs_contact_to_be_held() -> None:
    game, clock, it, (alice,) = started(2, tag_hold_s=1)
    positions: dict[UUID, Position] = {}
    move(game, positions, it, at(0))
    assert move(game, positions, alice, at(3)) == []  # first reading in reach
    clock.now += 0.5
    assert move(game, positions, alice, at(40)) == []  # it was a GPS jump: contact broken
    clock.now += 0.5
    assert move(game, positions, alice, at(3)) == []  # starts over
    clock.now += 1
    assert move(game, positions, it, at(1)) == ["player_tagged"]
    assert game.it == alice


def test_it_leaving_passes_it_on() -> None:
    game, clock, it, (alice, bob) = started(3)
    clock.now += 7
    events = game.on_leave(it)
    assert [(e.kind, e.data["by"], e.data["reason"]) for e in events] == [
        ("player_tagged", None, "it_left")
    ]
    assert game.it in (alice, bob)
    assert game.snapshot()["time_as_it"][str(it)] == 7.0
    # The player who left can't be tagged or made it again.
    positions: dict[UUID, Position] = {}
    move(game, positions, it, at(0))
    assert move(game, positions, game.it, at(1)) == []
    assert game.on_out_of_bounds(it) == []


def test_runner_leaving_cannot_win() -> None:
    game, clock, it, (alice, bob) = started(3)
    assert [e.kind for e in game.on_leave(alice)] == ["player_left"]
    clock.now += 10
    result = game.on_time_up()
    assert result is not None and result["winner"] == str(bob)


def test_silent_runner_becomes_it() -> None:
    game, _, it, (alice,) = started(2)
    events = game.on_silent(alice)
    assert [(e.kind, e.data["reason"]) for e in events] == [("player_tagged", "silent")]
    assert game.it == alice
    assert game.on_silent(alice) == []  # it going quiet changes nothing


def test_state_survives_a_restart() -> None:
    game, clock, it, (alice, bob) = started(3)
    positions: dict[UUID, Position] = {}
    move(game, positions, alice, at(0))
    clock.now += 30
    move(game, positions, it, at(2))  # it tags alice after 30 s
    game.on_leave(bob)
    saved = game.export_state()

    restored = Tag(uuid4(), AREA, {"tag_hold_s": 0}, clock=clock)
    restored.restore_state(saved)
    clock.now += 4
    assert restored.snapshot() == game.snapshot()
    assert restored.it == alice
    assert restored.snapshot()["no_tag_back"] == {str(it): 6.0}
    assert restored.gone == {bob}


def test_no_tag_backs_until_protection_runs_out() -> None:
    game, clock, it, (alice,) = started(2)
    positions: dict[UUID, Position] = {}
    move(game, positions, it, at(0))
    move(game, positions, alice, at(2))
    assert game.it == alice

    clock.now += 5
    assert move(game, positions, alice, at(1)) == []
    assert move(game, positions, it, at(0)) == []
    assert game.snapshot()["no_tag_back"] == {str(it): 5.0}

    clock.now += 5
    assert move(game, positions, alice, at(1)) == ["player_tagged"]
    assert game.it == it


def test_time_as_it_and_loser_at_the_buzzer() -> None:
    game, clock, it, (alice, bob) = started(3)
    positions: dict[UUID, Position] = {}
    move(game, positions, bob, at(500))
    move(game, positions, alice, at(0))
    clock.now += 30
    move(game, positions, it, at(2))  # it tags alice after 30 s
    clock.now += 12

    result = game.on_time_up()
    assert result == {
        "it": str(alice),
        "winner": str(bob),
        "time_as_it": {str(it): 30.0, str(alice): 12.0, str(bob): 0.0},
        "tags": {str(it): 1, str(alice): 0, str(bob): 0},
    }
    clock.now += 60  # time as it stops at the buzzer
    assert game.snapshot()["time_as_it"][str(alice)] == 12.0


def test_settings_are_validated() -> None:
    assert Tag.validate_settings({}) == {
        "time_limit_s": 120,
        "tag_radius_m": 8,
        "tag_hold_s": 1,
        "no_tag_back_s": 10,
    }
    with pytest.raises(ValidationError):
        Tag.validate_settings({"no_tag_back_s": -1})
    with pytest.raises(ValidationError):
        Tag.validate_settings({"bogus": 1})


def test_runner_outside_past_grace_becomes_it() -> None:
    game, clock, it, (alice,) = started(2)
    clock.now += 20
    events = game.on_out_of_bounds(alice)
    assert [(e.kind, e.data["by"], e.data["reason"]) for e in events] == [
        ("player_tagged", None, "out_of_bounds")
    ]
    assert game.it == alice
    # Nobody earns a tag, and the old it has no tag-back protection.
    assert game.tag_counts == {it: 0, alice: 0}
    assert game.snapshot()["no_tag_back"] == {}
    assert game.snapshot()["time_as_it"][str(it)] == 20.0
    assert game.on_out_of_bounds(alice) == []


# ---------- through the API ----------


def test_game_ends_when_time_is_up(client: TestClient) -> None:
    host = new_player(client, "host")
    other = new_player(client, "other")
    game = new_game(client, host, mode="tag")
    client.post("/games/join", json={"join_code": game["join_code"]}, headers=other.headers)

    with client.websocket_connect(f"/ws/games/{game['id']}?token={host.token}") as ws:
        ws.receive_json()  # game.state
        room = client.app.state.manager.get(UUID(game["id"]))  # type: ignore[attr-defined]
        room.mode.config.time_limit_s = 0
        client.post(f"/games/{game['id']}/start", headers=host.headers)

        messages = []
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            message = ws.receive_json()
            messages.append(message)
            if message["type"] == "game.ended":
                break
        assert [m["type"] for m in messages] == ["game.started", "game.event", "game.ended"]
        first_it = messages[1]["data"]["player_id"]
        assert messages[1]["data"]["kind"] == "first_it"
        result = messages[2]["data"]["result"]
        assert result["it"] == first_it
        assert result["winner"] == ({host.id, other.id} - {first_it}).pop()
