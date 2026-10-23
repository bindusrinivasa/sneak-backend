import secrets
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sneak.auth import current_player
from sneak.db import get_session
from sneak.game.lifecycle import end_game, load_game, start_game
from sneak.game.registry import MODES, get_mode
from sneak.models import Game, GamePlayer, GameStatus, Player
from sneak.realtime.manager import ConnectionManager
from sneak.schemas import GameCreate, GameJoin, GameOut, PlayerOut

router = APIRouter(prefix="/games", tags=["games"])

# No 0/O or 1/I so codes are easy to read out loud.
JOIN_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
JOIN_CODE_ATTEMPTS = 10


def get_manager(request: Request) -> ConnectionManager:
    manager: ConnectionManager = request.app.state.manager
    return manager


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

    if any(gp.player_id == player.id for gp in game.players):
        return GameOut.from_model(game)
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
    request: Request,
    player: Player = Depends(current_player),
    session: AsyncSession = Depends(get_session),
    manager: ConnectionManager = Depends(get_manager),
) -> GameOut:
    game = await _game_or_404(session, game_id)
    _require_host(game, player)
    if game.status != GameStatus.LOBBY:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Game is {game.status.value}")
    mode = get_mode(game.mode)
    if len(game.players) < mode.min_players:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"{mode.title} needs at least {mode.min_players} players"
        )
    sessionmaker = request.app.state.sessionmaker
    return GameOut.from_model(await start_game(session, game, manager, sessionmaker))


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
