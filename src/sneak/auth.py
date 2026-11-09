from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from sneak.config import Settings
from sneak.db import get_session
from sneak.models import Player

ALGORITHM = "HS256"

_bearer = HTTPBearer(auto_error=False)


class InvalidTokenError(Exception):
    pass


def issue_token(player_id: UUID, settings: Settings) -> str:
    expires = datetime.now(UTC) + timedelta(hours=settings.jwt_ttl_hours)
    return jwt.encode({"sub": str(player_id), "exp": expires}, settings.jwt_secret, ALGORITHM)


def decode_token(token: str, settings: Settings) -> UUID:
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[ALGORITHM])
        return UUID(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError) as exc:
        raise InvalidTokenError from exc


def get_app_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


async def current_player(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_app_settings),
) -> Player:
    unauthorized = HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or missing token")
    if credentials is None:
        raise unauthorized
    try:
        player_id = decode_token(credentials.credentials, settings)
    except InvalidTokenError:
        raise unauthorized from None
    player = await session.get(Player, player_id)
    if player is None or player.deleted_at is not None:
        raise unauthorized
    return player
