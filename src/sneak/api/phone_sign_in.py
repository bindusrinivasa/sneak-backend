"""Sign in with a phone number: ask for a code, then trade the code for a token.

The same two calls cover signing up and signing back in. A guest who verifies a phone keeps their
player (and their game history) when they send their guest token along.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sneak.auth import InvalidTokenError, decode_token, get_app_settings, issue_token
from sneak.config import Settings
from sneak.db import get_session
from sneak.models import Player
from sneak.phone_verification import PhoneVerifier, RateLimited, SendLimiter, VerificationError
from sneak.schemas import AccountOut, PhoneStart, PhoneStartOut, PhoneVerify, SignedIn

router = APIRouter(prefix="/auth/phone", tags=["auth"])

_optional_bearer = HTTPBearer(auto_error=False)

# Placeholder until the player picks a name on the profile screen.
NEW_PLAYER_NAME = "New player"


def _verifier(request: Request) -> PhoneVerifier:
    verifier: PhoneVerifier = request.app.state.phone_verifier
    return verifier


def _limiter(request: Request) -> SendLimiter:
    limiter: SendLimiter = request.app.state.send_limiter
    return limiter


@router.post("/start", status_code=status.HTTP_202_ACCEPTED)
async def start(
    body: PhoneStart,
    request: Request,
    settings: Settings = Depends(get_app_settings),
    verifier: PhoneVerifier = Depends(_verifier),
    limiter: SendLimiter = Depends(_limiter),
) -> PhoneStartOut:
    """Text a 6-digit code to `phone`."""
    try:
        limiter.check(body.phone, request.client.host if request.client else "unknown")
        dev_code = await verifier.send_code(body.phone)
    except RateLimited as exc:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            str(exc),
            headers={"Retry-After": str(exc.retry_after_s)},
        ) from None
    except VerificationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    return PhoneStartOut(resend_after_s=settings.phone_resend_after_s, dev_code=dev_code)


@router.post("/verify")
async def verify(
    body: PhoneVerify,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_app_settings),
    verifier: PhoneVerifier = Depends(_verifier),
    guest: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> SignedIn:
    """Check the code. Signs in the player with this phone, or creates one."""
    try:
        approved = await verifier.check_code(body.phone, body.code)
    except VerificationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    if not approved:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "That code isn't right. Try again.")

    player = await session.scalar(select(Player).where(Player.phone == body.phone))
    is_new = player is None
    if player is None:
        player = await _upgradable_guest(session, guest, settings)
        if player is None:
            player = Player(display_name=NEW_PLAYER_NAME)
            session.add(player)
        player.phone = body.phone
    await session.commit()
    return SignedIn(
        player=AccountOut.model_validate(player),
        token=issue_token(player.id, settings),
        is_new=is_new,
    )


async def _upgradable_guest(
    session: AsyncSession, guest: HTTPAuthorizationCredentials | None, settings: Settings
) -> Player | None:
    """The guest player behind `guest`, if it's a live guest without a phone yet."""
    if guest is None:
        return None
    try:
        player_id = decode_token(guest.credentials, settings)
    except InvalidTokenError:
        return None
    player = await session.get(Player, player_id)
    if player is None or player.phone is not None or player.deleted_at is not None:
        return None
    return player
