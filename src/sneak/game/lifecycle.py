"""Game state transitions shared by the REST API, the WebSocket handler and the timers that run
while a game is live: starting, ending, players leaving, silent players, and picking running
games back up after a server restart."""

import asyncio
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from sneak.config import Settings
from sneak.game.modes.base import ModeEvent
from sneak.models import Game, GamePlayer, GameStatus, PlayerStatus
from sneak.realtime.manager import ConnectionManager, GameRoom
from sneak.schemas import GameOut

logger = logging.getLogger(__name__)

# Why a game ended, sent to players as `reason` in `game.ended`.
EndReason = Literal[
    "won", "time_up", "host_ended", "not_enough_players", "everyone_left", "abandoned"
]


@dataclass(frozen=True)
class GameContext:
    """What the code that runs live games needs. Lives on `app.state.games`."""

    manager: ConnectionManager
    sessionmaker: async_sessionmaker[AsyncSession]
    settings: Settings


async def load_game(session: AsyncSession, game_id: UUID) -> Game | None:
    result = await session.execute(
        select(Game)
        .where(Game.id == game_id)
        .options(selectinload(Game.players).selectinload(GamePlayer.player))
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


def active_players(game: Game) -> list[GamePlayer]:
    """Players still in a game loaded with `load_game` (not those who left mid-game)."""
    return [gp for gp in game.players if gp.status == PlayerStatus.ACTIVE]


async def start_game(session: AsyncSession, game: Game, context: GameContext) -> Game:
    """Start a game loaded with `load_game`."""
    manager = context.manager
    room = manager.room_for(game)
    player_ids = [gp.player_id for gp in active_players(game)]
    events = room.mode.on_start(player_ids)
    for gp in game.players:
        gp.team = room.mode.teams.get(gp.player_id)
    game.status = GameStatus.ACTIVE
    game.started_at = datetime.now(UTC)
    game.mode_state = room.mode.export_state()
    await session.commit()

    _run(room, player_ids, room.mode.time_limit_s(), context)
    await manager.broadcast(room, "game.started", GameOut.from_model(game).model_dump(mode="json"))
    await manager.broadcast_events(room, events)
    return game


def _run(
    room: GameRoom, player_ids: Iterable[UUID], time_left_s: float | None, context: GameContext
) -> None:
    """Mark a room as running and start its timers."""
    room.status = GameStatus.ACTIVE
    room.players = set(player_ids)
    room.active_since = time.monotonic()
    if time_left_s is not None:
        room.timer = asyncio.create_task(_end_when_time_is_up(room.game_id, time_left_s, context))
    room.watchdog = asyncio.create_task(_watch(room, context))


async def end_game(
    session: AsyncSession,
    game: Game,
    manager: ConnectionManager,
    result: dict[str, Any] | None = None,
    reason: EndReason = "host_ended",
) -> Game:
    """End a game loaded with `load_game`."""
    room = manager.get(game.id)
    game.status = GameStatus.FINISHED
    game.ended_at = datetime.now(UTC)
    if room is not None and game.started_at is not None:
        game.mode_state = room.mode.export_state()
    await session.commit()

    if room is not None:
        room.status = GameStatus.FINISHED
        current = asyncio.current_task()
        for task in room.tasks():
            if task is not current:
                task.cancel()
        payload = GameOut.from_model(game).model_dump(mode="json")
        # The final mode state, so scores are complete even when the host ends the game early
        # (no `result` then) and nothing has changed since the last event.
        await manager.broadcast(
            room,
            "game.ended",
            {
                "game": payload,
                "result": result,
                "reason": reason,
                "mode_state": room.mode.snapshot(),
            },
        )
        if not room.connections:
            manager.discard(game.id)
    return game


async def remove_player(
    session: AsyncSession,
    game: Game,
    player_id: UUID,
    context: GameContext,
    reason: Literal["left", "kicked"],
) -> Game:
    """Take an active member out of a lobby or a running game loaded with `load_game`.

    In the lobby they simply stop being a member. Mid-game they stay listed (marked out) so the
    results are complete, and the mode drops them from play. If they were the host, the player
    who joined earliest takes over. The game ends when nobody is left, or when a running game
    drops below the mode's minimum.
    """
    manager = context.manager
    was_running = game.status == GameStatus.ACTIVE
    membership = next(gp for gp in active_players(game) if gp.player_id == player_id)
    remaining = [gp for gp in active_players(game) if gp.player_id != player_id]

    if was_running:
        membership.status = PlayerStatus.OUT
    else:
        await session.delete(membership)
    if reason == "kicked":
        game.kicked = [*game.kicked, str(player_id)]
    if game.host_id == player_id and remaining:
        game.host_id = min(remaining, key=lambda gp: gp.joined_at).player_id
    await session.commit()
    game = await _reload(session, game.id)

    room = manager.get(game.id)
    events: list[ModeEvent] = []
    if room is not None:
        if was_running:
            events = room.mode.on_leave(player_id)
        # Tell everyone, the leaver included, before their connection is closed.
        await manager.broadcast(
            room,
            "player.left",
            {
                "player_id": str(player_id),
                "reason": reason,
                "game": GameOut.from_model(game).model_dump(mode="json"),
            },
        )
        await manager.remove_player(room, player_id)

    if not remaining:
        return await end_game(session, game, manager, reason="everyone_left")
    if was_running and room is not None:
        await apply_events(room, events, context)
        game = await _reload(session, game.id)
        if game.status == GameStatus.ACTIVE and len(remaining) < room.mode.min_players:
            return await end_game(session, game, manager, reason="not_enough_players")
    return game


async def apply_events(room: GameRoom, events: Iterable[ModeEvent], context: GameContext) -> None:
    """Save the mode's state, send out what it reported, and end the game if that won it."""
    events = list(events)
    if events:
        # Saved before anyone is told, so a restart can't undo something players have seen.
        await _save_mode_state(room, context)
        await context.manager.broadcast_events(room, events)
    await end_if_won(room, context)


async def end_if_won(room: GameRoom, context: GameContext) -> None:
    if room.status != GameStatus.ACTIVE:
        return
    result = room.mode.check_win(room.positions)
    if result is None:
        return
    async with context.sessionmaker() as session:
        game = await load_game(session, room.game_id)
        if game is not None and game.status == GameStatus.ACTIVE:
            await end_game(session, game, context.manager, result, reason="won")


async def recover_running_games(context: GameContext) -> None:
    """Pick up games that were running when the server last stopped: rebuild each room from the
    saved mode state and restart its timers with whatever time is left. Players' phones reconnect
    by themselves and send their positions again."""
    async with context.sessionmaker() as session:
        game_ids = await session.scalars(select(Game.id).where(Game.status == GameStatus.ACTIVE))
        for game_id in game_ids.all():
            game = await load_game(session, game_id)
            if game is None:
                continue
            try:
                await _recover(session, game, context)
            except Exception:
                logger.exception("could not recover game %s; ending it", game_id)
                context.manager.discard(game_id)
                game.status = GameStatus.FINISHED
                game.ended_at = datetime.now(UTC)
                await session.commit()


async def _recover(session: AsyncSession, game: Game, context: GameContext) -> None:
    if game.mode_state is None or game.started_at is None:
        raise ValueError("no saved mode state")
    room = context.manager.room_for(game)
    room.mode.restore_state(game.mode_state)
    limit = room.mode.time_limit_s()
    time_left = None
    if limit is not None:
        elapsed = (datetime.now(UTC) - game.started_at).total_seconds()
        time_left = max(0.0, limit - elapsed)  # 0: the buzzer went while we were down
    _run(room, (gp.player_id for gp in active_players(game)), time_left, context)
    logger.info("recovered running game %s", game.id)


async def _reload(session: AsyncSession, game_id: UUID) -> Game:
    game = await load_game(session, game_id)
    assert game is not None
    return game


async def _save_mode_state(room: GameRoom, context: GameContext) -> None:
    async with context.sessionmaker() as session:
        await session.execute(
            update(Game).where(Game.id == room.game_id).values(mode_state=room.mode.export_state())
        )
        await session.commit()


async def _end_when_time_is_up(game_id: UUID, delay_s: float, context: GameContext) -> None:
    await asyncio.sleep(delay_s)
    room = context.manager.get(game_id)
    if room is None:
        return
    try:
        async with context.sessionmaker() as session:
            game = await load_game(session, game_id)
            if game is not None and game.status == GameStatus.ACTIVE:
                await end_game(
                    session, game, context.manager, room.mode.on_time_up(), reason="time_up"
                )
    except Exception:
        logger.exception("failed to end game %s when its time ran out", game_id)


async def _watch(room: GameRoom, context: GameContext) -> None:
    """While a game runs, keep checking for players whose phones have gone quiet."""
    while room.status == GameStatus.ACTIVE:
        await asyncio.sleep(context.settings.watchdog_interval_s)
        try:
            await _check_silence(room, context)
        except Exception:
            logger.exception("silence check failed in game %s", room.game_id)


async def _check_silence(room: GameRoom, context: GameContext) -> None:
    settings, manager = context.settings, context.manager
    if room.status != GameStatus.ACTIVE or not room.players:
        return
    now = time.monotonic()
    quiet_for = {pid: now - room.last_seen.get(pid, room.active_since) for pid in room.players}

    if min(quiet_for.values()) > settings.abandoned_after_s:
        async with context.sessionmaker() as session:
            game = await load_game(session, room.game_id)
            if game is not None and game.status == GameStatus.ACTIVE:
                await end_game(session, game, manager, reason="abandoned")
        return

    if settings.silent_after_s <= 0:
        return
    for player_id, quiet in quiet_for.items():
        if quiet <= settings.silent_after_s or player_id not in room.players:
            continue
        if player_id not in room.silent:
            room.silent.add(player_id)
            await manager.broadcast(
                room,
                "player.went_silent",
                {"player_id": str(player_id), "grace_s": settings.silent_grace_s},
            )
        elif (
            quiet > settings.silent_after_s + settings.silent_grace_s
            and player_id not in room.silent_penalized
        ):
            room.silent_penalized.add(player_id)
            await apply_events(room, room.mode.on_silent(player_id), context)
            if room.status != GameStatus.ACTIVE:
                return
