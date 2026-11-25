"""WebSocket endpoint for a live game: `/ws/games/{game_id}?token=...`.

Messages in both directions are JSON objects of the form `{"type": ..., "data": {...}}`.
"""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from sneak.auth import InvalidTokenError, decode_token
from sneak.game import location_checks
from sneak.game.geo import within_radius
from sneak.game.lifecycle import GameContext, active_players, apply_events, load_game
from sneak.game.modes.base import Position
from sneak.models import GameStatus
from sneak.realtime.manager import ConnectionManager, GameRoom
from sneak.schemas import GameOut, LocationUpdate

logger = logging.getLogger(__name__)

router = APIRouter()

CLOSE_UNAUTHORIZED = 4401
CLOSE_FORBIDDEN = 4403
CLOSE_NOT_FOUND = 4404


@router.websocket("/ws/games/{game_id}")
async def game_socket(websocket: WebSocket, game_id: UUID, token: str = Query()) -> None:
    context: GameContext = websocket.app.state.games
    settings, manager = context.settings, context.manager

    await websocket.accept()

    try:
        player_id = decode_token(token, settings)
    except InvalidTokenError:
        await _reject(websocket, CLOSE_UNAUTHORIZED, "unauthorized", "Invalid token")
        return

    async with context.sessionmaker() as session:
        game = await load_game(session, game_id)
        # Players who left or were removed mid-game are still listed, but no longer take part.
        is_member = game is not None and any(
            gp.player_id == player_id for gp in active_players(game)
        )
    if game is None:
        await _reject(websocket, CLOSE_NOT_FOUND, "not_found", "Game not found")
        return
    if not is_member:
        await _reject(websocket, CLOSE_FORBIDDEN, "not_a_member", "Join the game first")
        return

    room = manager.room_for(game)
    await manager.connect(room, player_id, websocket)
    try:
        await manager.send(
            websocket,
            "game.state",
            {
                "game": GameOut.from_model(game).model_dump(mode="json"),
                "positions": manager.visible_positions(room, player_id),
                "mode_state": room.mode.snapshot(),
                "out_of_bounds": sorted(str(pid) for pid in room.out_of_bounds),
                # Players whose phones have gone quiet.
                "silent": sorted(str(pid) for pid in room.silent),
                # Clients pace their location updates to this.
                "location_min_interval_s": settings.location_min_interval_s,
            },
        )
        while True:
            raw = await websocket.receive_text()
            await _handle_message(websocket, context, room, player_id, raw)
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(room, player_id, websocket)


async def _handle_message(
    websocket: WebSocket, context: GameContext, room: GameRoom, player_id: UUID, raw: str
) -> None:
    manager = context.manager
    try:
        message = json.loads(raw)
        type_ = message["type"]
        data = message.get("data", {})
    except (json.JSONDecodeError, KeyError, TypeError):
        await _error(manager, websocket, "bad_message", 'Expected {"type": ..., "data": {...}}')
        return

    if type_ == "location.update":
        await _handle_location(websocket, context, room, player_id, data)
    else:
        await _error(manager, websocket, "unknown_type", f"Unknown message type {type_!r}")


async def _handle_location(
    websocket: WebSocket, context: GameContext, room: GameRoom, player_id: UUID, data: Any
) -> None:
    settings, manager = context.settings, context.manager
    try:
        update = LocationUpdate.model_validate(data)
    except ValidationError as exc:
        await _error(manager, websocket, "invalid_location", str(exc))
        return
    if room.status != GameStatus.ACTIVE or player_id not in room.players:
        await _error(manager, websocket, "game_not_active", "Game is not running")
        return
    if not manager.allow_update(room, player_id, settings.location_min_interval_s):
        await _error(manager, websocket, "rate_limited", "Location updates are too frequent")
        return
    now = datetime.now(UTC)
    problem = location_checks.problem_with(update, room.positions.get(player_id), now, settings)
    if problem is not None:
        # Refused readings don't count as hearing from the player, so a phone that only sends
        # these goes silent like one that sends nothing.
        await _error(manager, websocket, problem.code, problem.message)
        return

    # Positions live only in memory; nothing is written to the database per update.
    position = Position(update.lat, update.lng, update.accuracy, now)
    room.positions[player_id] = position
    room.last_seen[player_id] = time.monotonic()
    if player_id in room.silent:
        room.silent.discard(player_id)
        room.silent_penalized.discard(player_id)
        await manager.broadcast(room, "player.back", {"player_id": str(player_id)})

    in_play = manager.fresh_positions(room, settings.silent_after_s)
    events = room.mode.on_location(player_id, position, in_play)
    await manager.broadcast_location(room, player_id)
    await apply_events(room, events, context)
    await _track_bounds(context, room, player_id, update.lat, update.lng)


async def _track_bounds(
    context: GameContext, room: GameRoom, player_id: UUID, lat: float, lng: float
) -> None:
    """Tell everyone when a player crosses the play-area edge. Leaving isn't blocked, but a
    player still outside after the mode's grace period gets the mode's penalty."""
    manager = context.manager
    if room.status != GameStatus.ACTIVE:
        return
    inside = within_radius(lat, lng, room.center_lat, room.center_lng, room.radius_m)
    was_inside = player_id not in room.out_of_bounds
    if inside == was_inside:
        return
    if inside:
        room.out_of_bounds.discard(player_id)
        timer = room.grace_timers.pop(player_id, None)
        if timer is not None:
            timer.cancel()
        await manager.broadcast(room, "player.returned_to_area", {"player_id": str(player_id)})
        return
    room.out_of_bounds.add(player_id)
    grace_s = room.mode.out_of_bounds_grace_s
    # Announce first so the warning always reaches players before any penalty.
    await manager.broadcast(
        room, "player.left_area", {"player_id": str(player_id), "grace_s": grace_s}
    )
    room.grace_timers[player_id] = asyncio.create_task(
        _penalize_after_grace(context, room, player_id, grace_s)
    )


async def _penalize_after_grace(
    context: GameContext, room: GameRoom, player_id: UUID, grace_s: float
) -> None:
    await asyncio.sleep(grace_s)
    room.grace_timers.pop(player_id, None)
    if room.status != GameStatus.ACTIVE or player_id not in room.out_of_bounds:
        return
    try:
        await apply_events(room, room.mode.on_out_of_bounds(player_id), context)
    except Exception:
        logger.exception("failed to apply the out-of-bounds penalty in game %s", room.game_id)


async def _error(manager: ConnectionManager, websocket: WebSocket, code: str, message: str) -> None:
    await manager.send(websocket, "error", {"code": code, "message": message})


async def _reject(websocket: WebSocket, close_code: int, code: str, message: str) -> None:
    await websocket.send_json({"type": "error", "data": {"code": code, "message": message}})
    await websocket.close(code=close_code)
