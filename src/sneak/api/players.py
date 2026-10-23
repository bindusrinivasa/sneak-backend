from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from sneak.auth import current_player, get_app_settings, issue_token
from sneak.config import Settings
from sneak.db import get_session
from sneak.models import Player
from sneak.schemas import PlayerCreate, PlayerOut, PlayerWithToken

router = APIRouter(prefix="/players", tags=["players"])


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_player(
    body: PlayerCreate,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_app_settings),
) -> PlayerWithToken:
    """Create a guest player and return a token for it."""
    player = Player(display_name=body.display_name)
    session.add(player)
    await session.commit()
    return PlayerWithToken(
        player=PlayerOut.model_validate(player), token=issue_token(player.id, settings)
    )


@router.get("/me")
async def me(player: Player = Depends(current_player)) -> PlayerOut:
    return PlayerOut.model_validate(player)
