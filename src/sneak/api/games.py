import secrets
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sneak.auth import current_player
from sneak.db import get_session
from sneak.game.lifecycle import (
    GameContext,
    active_players,
    end_game,
    load_game,
    remove_player,
    start_game,
)
from sneak.game.registry import MODES, get_mode
from sneak.models import Game, GamePlayer, GameStatus, Player, PlayerStatus
from sneak.realtime.manager import ConnectionManager
from sneak.schemas import GameCreate, GameJoin, GameKick, GameOut, PlayerOut

router = APIRouter(prefix="/games", tags=["games"])

# No 0/O or 1/I so codes are easy to read out loud.
JOIN_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
JOIN_CODE_ATTEMPTS = 10


def get_manager(request: Request) -> ConnectionManager:
    manager: ConnectionManager = request.app.state.manager
    return manager


def get_context(request: Request) -> GameContext:
    context: GameContext = request.app.state.games
    return context


async def _new_join_code(session: AsyncSession) -> str:
    for _ in range(JOIN_CODE_ATTEMPTS):
        code = "".join(secrets.choice(JOIN_CODE_ALPHABET) for _ in range(6))
        taken = await session.scalar(select(Game.id).where(Game.join_code == code))
        if taken is None:
            return code
    raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Could not allocate a join code")


async def _game_or_404(session: AsyncSession, game_id: UUID) -> Game:
    game = await load_game(session, game_id)
    if game is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Game not found")
    return game


def _require_member(game: Game, player: Player) -> None:
    if not any(gp.player_id == player.id for gp in game.players):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not a member of this game")


def _require_playing(game: Game, player_id: UUID, problem: str) -> None:
    """The player must be a member who hasn't left, in a game that isn't over."""
    if game.status == GameStatus.FINISHED:
        raise HTTPException(status.HTTP_409_CONFLICT, "Game is already finished")
    if not any(gp.player_id == player_id for gp in active_players(game)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, problem)


def _require_host(game: Game, player: Player) -> None:
    if game.host_id != player.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the host can do that")


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_game(
    body: GameCreate,
    player: Player = Depends(current_player),
    session: AsyncSession = Depends(get_session),
) -> GameOut:
    mode = MODES.get(body.mode)
    if mode is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"Unknown mode; choose one of {sorted(MODES)}"
        )
    try:
        settings = mode.validate_settings(body.settings)
    except ValidationError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            exc.errors(include_url=False, include_context=False, include_input=False),
        ) from None
    game = Game(
        join_code=await _new_join_code(session),
        host_id=player.id,
        mode=body.mode,
        status=GameStatus.LOBBY,
        center_lat=body.play_area.center_lat,
        center_lng=body.play_area.center_lng,
        radius_m=body.play_area.radius_m,
        settings=settings,
    )
    session.add(game)
    await session.flush()
    session.add(GamePlayer(game_id=game.id, player_id=player.id))
    await session.commit()
    return GameOut.from_model(await _game_or_404(session, game.id))


@router.post("/join")
async def join_game(
    body: GameJoin,
    player: Player = Depends(current_player),
    session: AsyncSession = Depends(get_session),
    manager: ConnectionManager = Depends(get_manager),
) -> GameOut:
    game_id = await session.scalar(select(Game.id).where(Game.join_code == body.join_code.upper()))
    if game_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No game with that code")
    game = await _game_or_404(session, game_id)

    membership = next((gp for gp in game.players if gp.player_id == player.id), None)
    if membership is not None and membership.status == PlayerStatus.ACTIVE:
        return GameOut.from_model(game)
    if str(player.id) in game.kicked:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "The host removed you from this game")
    if membership is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "You left this game")
    if game.status != GameStatus.LOBBY:
        raise HTTPException(status.HTTP_409_CONFLICT, "Game has already started")

    session.add(GamePlayer(game_id=game.id, player_id=player.id))
    await session.commit()
    game = await _game_or_404(session, game.id)

    room = manager.get(game.id)
    if room is not None:
        await manager.broadcast(
            room,
            "player.joined",
            {"player": PlayerOut.model_validate(player).model_dump(mode="json")},
        )
    return GameOut.from_model(game)


@router.get("/{game_id}")
async def get_game(
    game_id: UUID,
    player: Player = Depends(current_player),
    session: AsyncSession = Depends(get_session),
) -> GameOut:
    game = await _game_or_404(session, game_id)
    _require_member(game, player)
    return GameOut.from_model(game)


@router.post("/{game_id}/start")
async def start(
    game_id: UUID,
    player: Player = Depends(current_player),
    session: AsyncSession = Depends(get_session),
    context: GameContext = Depends(get_context),
) -> GameOut:
    game = await _game_or_404(session, game_id)
    _require_host(game, player)
    if game.status != GameStatus.LOBBY:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Game is {game.status.value}")
    mode = get_mode(game.mode)
    if len(active_players(game)) < mode.min_players:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"{mode.title} needs at least {mode.min_players} players"
        )
    return GameOut.from_model(await start_game(session, game, context))


@router.post("/{game_id}/leave")
async def leave(
    game_id: UUID,
    player: Player = Depends(current_player),
    session: AsyncSession = Depends(get_session),
    context: GameContext = Depends(get_context),
) -> GameOut:
    """Leave a lobby or a running game. If the host leaves, the player who joined earliest
    becomes host; the game ends if nobody (or too few to play) is left."""
    game = await _game_or_404(session, game_id)
    _require_playing(game, player.id, "You're not in this game")
    return GameOut.from_model(await remove_player(session, game, player.id, context, "left"))


@router.post("/{game_id}/kick")
async def kick(
    game_id: UUID,
    body: GameKick,
    player: Player = Depends(current_player),
    session: AsyncSession = Depends(get_session),
    context: GameContext = Depends(get_context),
) -> GameOut:
    """Remove a player from a lobby or a running game. Host only; they can't join again."""
    game = await _game_or_404(session, game_id)
    _require_host(game, player)
    if body.player_id == player.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "You can't remove yourself; leave instead")
    _require_playing(game, body.player_id, "That player isn't in this game")
    return GameOut.from_model(await remove_player(session, game, body.player_id, context, "kicked"))


@router.post("/{game_id}/end")
async def end(
    game_id: UUID,
    player: Player = Depends(current_player),
    session: AsyncSession = Depends(get_session),
    manager: ConnectionManager = Depends(get_manager),
) -> GameOut:
    game = await _game_or_404(session, game_id)
    _require_host(game, player)
    if game.status == GameStatus.FINISHED:
        raise HTTPException(status.HTTP_409_CONFLICT, "Game is already finished")
    return GameOut.from_model(await end_game(session, game, manager))
