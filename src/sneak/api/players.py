from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sneak import usernames
from sneak.auth import current_player, get_app_settings, issue_token
from sneak.config import Settings
from sneak.db import get_session
from sneak.models import Player, utcnow
from sneak.schemas import (
    AccountOut,
    AccountUpdate,
    PlayerCreate,
    PlayerOut,
    PlayerWithToken,
    UsernameCheck,
)

router = APIRouter(prefix="/players", tags=["players"])

DELETED_NAME = "Deleted player"


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_player(
    body: PlayerCreate,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_app_settings),
) -> PlayerWithToken:
    """Create a guest player and return a token for it. For the test pages and the tests: real
    players sign in with a phone number, so a production server doesn't offer this."""
    if settings.environment == "production":
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    player = Player(display_name=body.display_name)
    session.add(player)
    await session.commit()
    return PlayerWithToken(
        player=PlayerOut.model_validate(player), token=issue_token(player.id, settings)
    )


@router.get("/me")
async def me(player: Player = Depends(current_player)) -> AccountOut:
    return AccountOut.model_validate(player)


@router.patch("/me")
async def update_me(
    body: AccountUpdate,
    player: Player = Depends(current_player),
    session: AsyncSession = Depends(get_session),
) -> AccountOut:
    """Change the display name and/or username."""
    if body.display_name is not None:
        name = body.display_name.strip()
        if not name:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Enter a name.")
        player.display_name = name
    if body.username is not None:
        username = usernames.normalize(body.username)
        if username != player.username:
            problem = usernames.problem_with(username) or await _taken(session, username)
            if problem:
                raise HTTPException(status.HTTP_409_CONFLICT, problem)
            player.username = username
    await session.commit()
    return AccountOut.model_validate(player)


@router.get("/usernames/{username}")
async def check_username(
    username: str,
    player: Player = Depends(current_player),
    session: AsyncSession = Depends(get_session),
) -> UsernameCheck:
    """Whether the signed-in player could take `username`."""
    name = usernames.normalize(username)
    problem = (
        None
        if name == player.username
        else (usernames.problem_with(name) or await _taken(session, name))
    )
    return UsernameCheck(username=name, available=problem is None, reason=problem)


@router.delete("/me", status_code=status.HTTP_204_NO_CONTENT)
async def delete_me(
    player: Player = Depends(current_player), session: AsyncSession = Depends(get_session)
) -> None:
    """Delete the account. Personal data is wiped right away and every token stops working; the
    row stays (renamed) so games other people played with this player still load."""
    player.display_name = DELETED_NAME
    player.phone = None
    player.username = None
    player.deleted_at = utcnow()
    await session.commit()


async def _taken(session: AsyncSession, username: str) -> str | None:
    exists = await session.scalar(select(Player.id).where(Player.username == username))
    return "That username is taken." if exists else None
