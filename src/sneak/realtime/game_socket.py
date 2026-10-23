"""WebSocket endpoint for a live game: `/ws/games/{game_id}?token=...`.

Messages in both directions are JSON objects of the form `{"type": ..., "data": {...}}`.
"""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from sneak.auth import InvalidTokenError, decode_token
from sneak.config import Settings
from sneak.game.geo import within_radius
from sneak.game.lifecycle import end_game, load_game
from sneak.game.modes.base import Position
from sneak.models import GameStatus, LocationPing
from sneak.realtime.manager import ConnectionManager, GameRoom
from sneak.schemas import GameOut, LocationUpdate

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
    if not within_radius(update.lat, update.lng, room.center_lat, room.center_lng, room.radius_m):
        await _error(manager, websocket, "out_of_bounds", "Location is outside the play area")
        return
    if not manager.allow_update(room, player_id, settings.location_min_interval_s):
        await _error(manager, websocket, "rate_limited", "Location updates are too frequent")
        return

    position = Position(update.lat, update.lng, update.accuracy, datetime.now(UTC))
    room.positions[player_id] = position

    async with websocket.app.state.sessionmaker() as session:
        session.add(
            LocationPing(
                game_id=room.game_id,
                player_id=player_id,
                lat=position.lat,
                lng=position.lng,
                accuracy_m=position.accuracy_m,
                recorded_at=position.recorded_at,
            )
        )
        await session.commit()

        events = room.mode.on_location(player_id, position, room.positions)
        await manager.broadcast_location(room, player_id)
        await manager.broadcast_events(room, events)

        result = room.mode.check_win(room.positions)
        if result is not None:
            game = await load_game(session, room.game_id)
            if game is not None and game.status == GameStatus.ACTIVE:
                await end_game(session, game, manager, result)


async def _error(manager: ConnectionManager, websocket: WebSocket, code: str, message: str) -> None:
    await manager.send(websocket, "error", {"code": code, "message": message})


async def _reject(websocket: WebSocket, close_code: int, code: str, message: str) -> None:
    await websocket.send_json({"type": "error", "data": {"code": code, "message": message}})
    await websocket.close(code=close_code)
