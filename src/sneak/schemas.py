from datetime import datetime
from typing import Any, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from sneak.models import Game, GameStatus, PlayerStatus


class PlayerCreate(BaseModel):
    display_name: str = Field(min_length=1, max_length=32)


class PlayerOut(BaseModel):
    """What other players see."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    display_name: str
    username: str | None = None


class AccountOut(PlayerOut):
    """The signed-in player's own account, including private fields."""

    phone: str | None
    created_at: datetime


class PlayerWithToken(BaseModel):
    player: PlayerOut
    token: str


# E.164: a plus, a country code that doesn't start with 0, up to 15 digits in all.
E164 = r"^\+[1-9]\d{6,14}$"


class PhoneStart(BaseModel):
    phone: str = Field(pattern=E164)


class PhoneStartOut(BaseModel):
    # Seconds before the app may ask for another code.
    resend_after_s: int
    # Only from the development verifier, so the code can be typed in without a real SMS.
    dev_code: str | None = None


class PhoneVerify(BaseModel):
    phone: str = Field(pattern=E164)
    code: str = Field(pattern=r"^\d{6}$")


class SignedIn(BaseModel):
    player: AccountOut
    token: str
    # True when this phone number has never signed in before.
    is_new: bool


class AccountUpdate(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=32)
    username: str | None = None


class UsernameCheck(BaseModel):
    username: str
    available: bool
    # Why it can't be used, ready to show, when it can't.
    reason: str | None = None


class PlayArea(BaseModel):
    center_lat: float = Field(ge=-90, le=90)
    center_lng: float = Field(ge=-180, le=180)
    radius_m: float = Field(gt=0, le=50_000)


class GameCreate(BaseModel):
    mode: str = "free_roam"
    play_area: PlayArea
    settings: dict[str, Any] = Field(default_factory=dict)


class GameJoin(BaseModel):
    join_code: str = Field(min_length=6, max_length=6)


class GameKick(BaseModel):
    player_id: UUID


class GamePlayerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    player: PlayerOut
    role: str | None
    team: str | None
    status: PlayerStatus
    joined_at: datetime


class GameOut(BaseModel):
    id: UUID
    join_code: str
    host_id: UUID
    mode: str
    status: GameStatus
    play_area: PlayArea
    settings: dict[str, Any]
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    players: list[GamePlayerOut]

    @classmethod
    def from_model(cls, game: Game) -> Self:
        return cls(
            id=game.id,
            join_code=game.join_code,
            host_id=game.host_id,
            mode=game.mode,
            status=game.status,
            play_area=PlayArea(
                center_lat=game.center_lat, center_lng=game.center_lng, radius_m=game.radius_m
            ),
            settings=game.settings,
            created_at=game.created_at,
            started_at=game.started_at,
            ended_at=game.ended_at,
            players=[GamePlayerOut.model_validate(gp) for gp in game.players],
        )


class ModeOut(BaseModel):
    name: str
    title: str
    description: str
    min_players: int
    default_settings: dict[str, Any]


class LocationUpdate(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    accuracy: float | None = Field(default=None, ge=0)
    # Set by the app when the phone says the reading came from a mock-location provider.
    mocked: bool = False
