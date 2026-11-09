"""Game state transitions shared by the REST API and the WebSocket handler."""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from sneak.models import Game, GamePlayer, GameStatus
from sneak.realtime.manager import ConnectionManager
from sneak.schemas import GameOut

logger = logging.getLogger(__name__)


async def load_game(session: AsyncSession, game_id: UUID) -> Game | None:
    result = await session.execute(
        select(Game)
        .where(Game.id == game_id)
        .options(selectinload(Game.players).selectinload(GamePlayer.player))
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def start_game(
    session: AsyncSession,
    game: Game,
    manager: ConnectionManager,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> Game:
    """Start a game loaded with `load_game`. `sessionmaker` is for ending it when time is up."""
    room = manager.room_for(game)
    events = room.mode.on_start([gp.player_id for gp in game.players])
    for gp in game.players:
        gp.team = room.mode.teams.get(gp.player_id)
    game.status = GameStatus.ACTIVE
    game.started_at = datetime.now(UTC)
    await session.commit()

    room.status = GameStatus.ACTIVE
    limit = room.mode.time_limit_s()
    if limit is not None:
        room.timer = asyncio.create_task(
            _end_when_time_is_up(game.id, limit, manager, sessionmaker)
        )
    await manager.broadcast(room, "game.started", GameOut.from_model(game).model_dump(mode="json"))
    await manager.broadcast_events(room, events)
    return game


async def end_game(
    session: AsyncSession,
    game: Game,
    manager: ConnectionManager,
    result: dict[str, Any] | None = None,
) -> Game:
    """End a game loaded with `load_game`."""
    game.status = GameStatus.FINISHED
    game.ended_at = datetime.now(UTC)
    await session.commit()

    room = manager.get(game.id)
    if room is not None:
        room.status = GameStatus.FINISHED
        if room.timer is not None and room.timer is not asyncio.current_task():
            room.timer.cancel()
        payload = GameOut.from_model(game).model_dump(mode="json")
        # The final mode state, so scores are complete even when the host ends the game early
        # (no `result` then) and nothing has changed since the last event.
        await manager.broadcast(
            room,
            "game.ended",
            {"game": payload, "result": result, "mode_state": room.mode.snapshot()},
        )
        if not room.connections:
            manager.discard(game.id)
    return game


async def _end_when_time_is_up(
    game_id: UUID,
    delay_s: float,
    manager: ConnectionManager,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    await asyncio.sleep(delay_s)
    room = manager.get(game_id)
    if room is None:
        return
    try:
        async with sessionmaker() as session:
            game = await load_game(session, game_id)
            if game is not None and game.status == GameStatus.ACTIVE:
                await end_game(session, game, manager, room.mode.on_time_up())
    except Exception:
        logger.exception("failed to end game %s when its time ran out", game_id)
