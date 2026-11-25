"""A game that is running when the server stops carries on when it comes back."""

import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient

from tests.conftest import PlayerHandle, new_game, new_player


def running_game(
    client: TestClient, mode: str, **settings: Any
) -> tuple[dict[str, Any], PlayerHandle, PlayerHandle]:
    host = new_player(client, "host")
    other = new_player(client, "other")
    game = new_game(client, host, mode=mode, settings=settings)
    client.post("/games/join", json={"join_code": game["join_code"]}, headers=other.headers)
    client.post(f"/games/{game['id']}/start", headers=host.headers)
    return game, host, other


def test_scores_and_timer_survive_a_restart(make_client: Callable[..., TestClient]) -> None:
    before = make_client()
    game, host, other = running_game(before, "capture_the_flag", points_to_win=2)
    with before.websocket_connect(f"/ws/games/{game['id']}?token={host.token}") as ws:
        state = ws.receive_json()["data"]["mode_state"]
        mine = state["teams"][host.id]
        theirs = state["teams"][other.id]
        ws.send_json({"type": "location.update", "data": state["flags"][theirs]["base"]})
        assert ws.receive_json()["data"]["kind"] == "flag_taken"
        ws.send_json({"type": "location.update", "data": state["flags"][mine]["base"]})
        assert ws.receive_json()["data"]["kind"] == "flag_captured"

    after = make_client()  # a new server process on the same database
    room = after.app.state.manager.get(UUID(game["id"]))  # type: ignore[attr-defined]
    assert room is not None and room.status == "active"
    assert room.players == {UUID(host.id), UUID(other.id)}
    assert room.watchdog is not None

    with after.websocket_connect(f"/ws/games/{game['id']}?token={host.token}") as ws:
        recovered = ws.receive_json()["data"]["mode_state"]
        assert recovered["score"] == {mine: 1, theirs: 0}
        assert recovered["teams"] == state["teams"]
        # The game plays on to its end.
        ws.send_json({"type": "location.update", "data": state["flags"][theirs]["base"]})
        assert ws.receive_json()["data"]["kind"] == "flag_taken"
        ws.send_json({"type": "location.update", "data": state["flags"][mine]["base"]})
        assert ws.receive_json()["data"]["kind"] == "flag_captured"
        ended = ws.receive_json()
        assert ended["type"] == "game.ended"
        assert ended["data"]["result"] == {"winner": mine, "score": {mine: 2, theirs: 0}}


def test_timed_game_keeps_its_clock_across_a_restart(
    make_client: Callable[..., TestClient], tmp_path: Path
) -> None:
    before = make_client()
    game, host, _ = running_game(before, "tag", time_limit_s=60)
    it = before.app.state.manager.get(UUID(game["id"])).mode.it  # type: ignore[attr-defined]

    after = make_client()
    room = after.app.state.manager.get(UUID(game["id"]))  # type: ignore[attr-defined]
    assert room.mode.it == it
    assert room.timer is not None and not room.timer.done()


def test_game_whose_time_ran_out_while_down_is_ended(
    make_client: Callable[..., TestClient], tmp_path: Path
) -> None:
    before = make_client()
    game, host, _ = running_game(before, "zombie", time_limit_s=60)

    # As if the server had been down for an hour.
    long_ago = (datetime.now(UTC) - timedelta(hours=1)).replace(tzinfo=None)
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE games SET started_at = ? WHERE id = ?",
            (long_ago.isoformat(sep=" "), UUID(game["id"]).hex),
        )

    after = make_client()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        body = after.get(f"/games/{game['id']}", headers=host.headers).json()
        if body["status"] == "finished":
            break
        time.sleep(0.05)
    else:
        raise AssertionError("the overdue game was never ended")
    assert after.app.state.manager.get(UUID(game["id"])) is None  # type: ignore[attr-defined]
