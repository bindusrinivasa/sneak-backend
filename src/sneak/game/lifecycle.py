"""Game state transitions shared by the REST API and the WebSocket handler."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from sneak.models import Game, GamePlayer, GameStatus
from sneak.realtime.manager import ConnectionManager
from sneak.schemas import GameOut


async def load_game(session: AsyncSession, game_id: UUID) -> Game | None:
    result = await session.execute(
        select(Game)
        .where(Game.id == game_id)
        .options(selectinload(Game.players).selectinload(GamePlayer.player))
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def start_game(session: AsyncSession, game: Game, manager: ConnectionManager) -> Game:
    game.status = GameStatus.ACTIVE
    game.started_at = datetime.now(UTC)
    await session.commit()
    loaded = await load_game(session, game.id)
    assert loaded is not None

    room = manager.room_for(loaded)
    room.status = GameStatus.ACTIVE
    events = room.mode.on_start([gp.player_id for gp in loaded.players])
    await manager.broadcast(
        room, "game.started", GameOut.from_model(loaded).model_dump(mode="json")
    )
    await manager.broadcast_events(room, events)
    return loaded


async def end_game(
    session: AsyncSession,
    game: Game,
    manager: ConnectionManager,
    result: dict[str, Any] | None = None,
) -> Game:
    game.status = GameStatus.FINISHED
    game.ended_at = datetime.now(UTC)
    await session.commit()
    loaded = await load_game(session, game.id)
    assert loaded is not None

    room = manager.get(game.id)
    if room is not None:
        room.status = GameStatus.FINISHED
        payload = GameOut.from_model(loaded).model_dump(mode="json")
        await manager.broadcast(room, "game.ended", {"game": payload, "result": result})
    return loaded
