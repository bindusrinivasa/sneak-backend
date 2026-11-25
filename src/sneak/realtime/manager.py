"""In-process registry of live game rooms and their WebSocket connections.

State here is per-process: running more than one server instance will need a shared
broker (e.g. Redis pub/sub) for broadcasts and a shared store for live positions.
"""

import asyncio
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import WebSocket

from sneak.game.modes.base import Area, GameMode, ModeEvent, Position
from sneak.game.registry import get_mode
from sneak.models import Game, GameStatus, PlayerStatus

logger = logging.getLogger(__name__)

# A phone on a bad connection shouldn't hold up messages to everyone else.
SEND_TIMEOUT_S = 2.0

# WebSocket close codes the app shouldn't reconnect after.
CLOSE_REPLACED = 4000
CLOSE_REMOVED = 4403


@dataclass
class GameRoom:
    game_id: UUID
    mode: GameMode
    status: GameStatus
    center_lat: float
    center_lng: float
    radius_m: float
    connections: dict[UUID, WebSocket] = field(default_factory=dict)
    positions: dict[UUID, Position] = field(default_factory=dict)
    last_update_at: dict[UUID, float] = field(default_factory=dict)
    # Players whose latest position is outside the play area, and the timers that apply the
    # mode's penalty if they're still out when the grace period ends.
    out_of_bounds: set[UUID] = field(default_factory=set)
    grace_timers: dict[UUID, asyncio.Task[None]] = field(default_factory=dict)
    # Ends the game when the mode's time limit runs out.
    timer: asyncio.Task[None] | None = None
    # Players taking part in the running game (not those who left).
    players: set[UUID] = field(default_factory=set)
    # When the game started running in this process, and when each player's last usable location
    # arrived (monotonic seconds). Players quiet for too long are in `silent`; those already
    # given the mode's penalty for it are in `silent_penalized`.
    active_since: float = 0.0
    last_seen: dict[UUID, float] = field(default_factory=dict)
    silent: set[UUID] = field(default_factory=set)
    silent_penalized: set[UUID] = field(default_factory=set)
    # Checks for silent players while the game runs.
    watchdog: asyncio.Task[None] | None = None

    def tasks(self) -> list[asyncio.Task[None]]:
        tasks = [self.timer, self.watchdog, *self.grace_timers.values()]
        return [task for task in tasks if task is not None]


class ConnectionManager:
    def __init__(self) -> None:
        self._rooms: dict[UUID, GameRoom] = {}

    def get(self, game_id: UUID) -> GameRoom | None:
        return self._rooms.get(game_id)

    def room_for(self, game: Game) -> GameRoom:
        room = self._rooms.get(game.id)
        if room is None:
            room = GameRoom(
                game_id=game.id,
                mode=get_mode(game.mode)(
                    game.id,
                    Area(game.center_lat, game.center_lng, game.radius_m),
                    game.settings,
                ),
                status=game.status,
                center_lat=game.center_lat,
                center_lng=game.center_lng,
                radius_m=game.radius_m,
                players={gp.player_id for gp in game.players if gp.status == PlayerStatus.ACTIVE},
            )
            self._rooms[game.id] = room
        return room

    async def connect(self, room: GameRoom, player_id: UUID, websocket: WebSocket) -> None:
        previous = room.connections.get(player_id)
        room.connections[player_id] = websocket
        if previous is not None:
            # A player reconnecting (new device, flaky network) replaces their old socket.
            await self._close_quietly(previous, CLOSE_REPLACED, "replaced by a newer connection")

    def disconnect(self, room: GameRoom, player_id: UUID, websocket: WebSocket) -> None:
        if room.connections.get(player_id) is websocket:
            del room.connections[player_id]
        # Active games keep their room so mode state and positions survive everyone dropping.
        if not room.connections and room.status != GameStatus.ACTIVE:
            self.discard(room.game_id)

    def discard(self, game_id: UUID) -> None:
        room = self._rooms.pop(game_id, None)
        if room is not None:
            self._cancel_tasks(room)

    def close(self) -> None:
        """Stop every room's timers. For server shutdown."""
        for room in self._rooms.values():
            self._cancel_tasks(room)
        self._rooms.clear()

    @staticmethod
    def _cancel_tasks(room: GameRoom) -> None:
        # A room is often discarded from inside one of its own tasks (the timer ending the
        # game); that task finishes by itself.
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        for task in room.tasks():
            if task is not current:
                task.cancel()

    async def remove_player(self, room: GameRoom, player_id: UUID) -> None:
        """Forget a player who left or was removed, and close their connection."""
        room.players.discard(player_id)
        room.positions.pop(player_id, None)
        room.last_update_at.pop(player_id, None)
        room.last_seen.pop(player_id, None)
        room.out_of_bounds.discard(player_id)
        room.silent.discard(player_id)
        room.silent_penalized.discard(player_id)
        timer = room.grace_timers.pop(player_id, None)
        if timer is not None:
            timer.cancel()
        websocket = room.connections.pop(player_id, None)
        if websocket is not None:
            await self._close_quietly(websocket, CLOSE_REMOVED, "no longer in this game")

    def fresh_positions(self, room: GameRoom, max_age_s: float) -> dict[UUID, Position]:
        """Positions recent enough for the rules to act on. A player whose phone has gone quiet
        can't tag or be tagged where they were last seen. `max_age_s` of 0 means no limit."""
        if max_age_s <= 0:
            return room.positions
        now = datetime.now(UTC)
        return {
            player_id: position
            for player_id, position in room.positions.items()
            if (now - position.recorded_at).total_seconds() <= max_age_s
        }

    def allow_update(self, room: GameRoom, player_id: UUID, min_interval_s: float) -> bool:
        now = time.monotonic()
        last = room.last_update_at.get(player_id)
        if last is not None and now - last < min_interval_s:
            return False
        room.last_update_at[player_id] = now
        return True

    async def send(self, websocket: WebSocket, type_: str, data: dict[str, Any]) -> None:
        try:
            async with asyncio.timeout(SEND_TIMEOUT_S):
                await websocket.send_json({"type": type_, "data": data})
        except Exception:
            logger.debug("dropping message to slow or closed websocket", exc_info=True)

    async def broadcast(
        self,
        room: GameRoom,
        type_: str,
        data: dict[str, Any],
        recipients: Iterable[UUID] | None = None,
    ) -> None:
        targets = room.connections.keys() if recipients is None else recipients
        sockets = [ws for pid in list(targets) if (ws := room.connections.get(pid)) is not None]
        await asyncio.gather(*(self.send(ws, type_, data) for ws in sockets))

    async def broadcast_location(self, room: GameRoom, player_id: UUID) -> None:
        position = room.positions[player_id]
        viewers = [
            viewer
            for viewer in room.connections
            if viewer != player_id and room.mode.visible_to(viewer, player_id)
        ]
        await self.broadcast(
            room, "player.location", location_payload(player_id, position), viewers
        )

    async def broadcast_events(self, room: GameRoom, events: Iterable[ModeEvent]) -> None:
        for event in events:
            await self.broadcast(
                room, "game.event", {"kind": event.kind, **event.data}, event.recipients
            )

    def visible_positions(self, room: GameRoom, viewer_id: UUID) -> list[dict[str, Any]]:
        return [
            location_payload(player_id, position)
            for player_id, position in room.positions.items()
            if player_id == viewer_id or room.mode.visible_to(viewer_id, player_id)
        ]

    @staticmethod
    async def _close_quietly(websocket: WebSocket, code: int, reason: str) -> None:
        try:
            await websocket.close(code=code, reason=reason)
        except Exception:
            logger.debug("old websocket already closed", exc_info=True)


def location_payload(player_id: UUID, position: Position) -> dict[str, Any]:
    return {
        "player_id": str(player_id),
        "lat": position.lat,
        "lng": position.lng,
        "accuracy": position.accuracy_m,
        "recorded_at": position.recorded_at.isoformat(),
    }
