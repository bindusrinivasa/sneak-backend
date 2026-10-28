"""WebSocket endpoint for a live game: `/ws/games/{game_id}?token=...`.

Messages in both directions are JSON objects of the form `{"type": ..., "data": {...}}`.
"""

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sneak.auth import InvalidTokenError, decode_token
from sneak.config import Settings
from sneak.game.geo import within_radius
from sneak.game.lifecycle import end_game, load_game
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
    settings: Settings = websocket.app.state.settings
    manager: ConnectionManager = websocket.app.state.manager

    await websocket.accept()

    try:
        player_id = decode_token(token, settings)
    except InvalidTokenError:
        await _reject(websocket, CLOSE_UNAUTHORIZED, "unauthorized", "Invalid token")
        return

    async with websocket.app.state.sessionmaker() as session:
        game = await load_game(session, game_id)
        is_member = game is not None and any(gp.player_id == player_id for gp in game.players)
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
                # Clients pace their location updates to this.
                "location_min_interval_s": settings.location_min_interval_s,
            },
        )
        while True:
            raw = await websocket.receive_text()
            await _handle_message(websocket, manager, room, player_id, settings, raw)
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(room, player_id, websocket)


async def _handle_message(
    websocket: WebSocket,
    manager: ConnectionManager,
    room: GameRoom,
    player_id: UUID,
    settings: Settings,
    raw: str,
) -> None:
    try:
        message = json.loads(raw)
        type_ = message["type"]
        data = message.get("data", {})
    except (json.JSONDecodeError, KeyError, TypeError):
        await _error(manager, websocket, "bad_message", 'Expected {"type": ..., "data": {...}}')
        return

    if type_ == "location.update":
        await _handle_location(websocket, manager, room, player_id, settings, data)
    else:
        await _error(manager, websocket, "unknown_type", f"Unknown message type {type_!r}")


async def _handle_location(
    websocket: WebSocket,
    manager: ConnectionManager,
    room: GameRoom,
    player_id: UUID,
    settings: Settings,
    data: Any,
) -> None:
    try:
        update = LocationUpdate.model_validate(data)
    except ValidationError as exc:
        await _error(manager, websocket, "invalid_location", str(exc))
        return
    if room.status != GameStatus.ACTIVE:
        await _error(manager, websocket, "game_not_active", "Game is not running")
        return
    if not manager.allow_update(room, player_id, settings.location_min_interval_s):
        await _error(manager, websocket, "rate_limited", "Location updates are too frequent")
        return

    # Positions live only in memory; nothing is written to the database per update.
    position = Position(update.lat, update.lng, update.accuracy, datetime.now(UTC))
    room.positions[player_id] = position

    sessionmaker = websocket.app.state.sessionmaker
    events = room.mode.on_location(player_id, position, room.positions)
    await manager.broadcast_location(room, player_id)
    await manager.broadcast_events(room, events)
    await _track_bounds(manager, room, player_id, update.lat, update.lng, sessionmaker)
    await _end_if_won(manager, room, sessionmaker)


async def _end_if_won(
    manager: ConnectionManager, room: GameRoom, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    result = room.mode.check_win(room.positions)
    if result is None:
        return
    async with sessionmaker() as session:
        game = await load_game(session, room.game_id)
        if game is not None and game.status == GameStatus.ACTIVE:
            await end_game(session, game, manager, result)


async def _track_bounds(
    manager: ConnectionManager,
    room: GameRoom,
    player_id: UUID,
    lat: float,
    lng: float,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Tell everyone when a player crosses the play-area edge. Leaving isn't blocked, but a
    player still outside after the mode's grace period gets the mode's penalty."""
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
        _penalize_after_grace(manager, room, player_id, grace_s, sessionmaker)
    )


async def _penalize_after_grace(
    manager: ConnectionManager,
    room: GameRoom,
    player_id: UUID,
    grace_s: float,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    await asyncio.sleep(grace_s)
    room.grace_timers.pop(player_id, None)
    if room.status != GameStatus.ACTIVE or player_id not in room.out_of_bounds:
        return
    try:
        await manager.broadcast_events(room, room.mode.on_out_of_bounds(player_id))
        await _end_if_won(manager, room, sessionmaker)
    except Exception:
        logger.exception("failed to apply the out-of-bounds penalty in game %s", room.game_id)


async def _error(manager: ConnectionManager, websocket: WebSocket, code: str, message: str) -> None:
    await manager.send(websocket, "error", {"code": code, "message": message})


async def _reject(websocket: WebSocket, close_code: int, code: str, message: str) -> None:
    await websocket.send_json({"type": "error", "data": {"code": code, "message": message}})
    await websocket.close(code=close_code)
