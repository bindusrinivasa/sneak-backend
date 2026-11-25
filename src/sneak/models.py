import enum
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Dialect, Enum, ForeignKey, String, TypeDecorator
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class UTCDateTime(TypeDecorator[datetime]):
    """SQLite has no timezone support: store naive UTC, hand back aware UTC."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return value.astimezone(UTC).replace(tzinfo=None) if value is not None else None

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return value.replace(tzinfo=UTC) if value is not None else None


def utcnow() -> datetime:
    return datetime.now(UTC)


class GameStatus(enum.StrEnum):
    LOBBY = "lobby"
    ACTIVE = "active"
    FINISHED = "finished"


class PlayerStatus(enum.StrEnum):
    ACTIVE = "active"
    # Left or was removed after the game started. Still listed, so the results stay complete.
    OUT = "out"


def _enum_values(enum_cls: type[enum.Enum]) -> list[str]:
    return [member.value for member in enum_cls]


class Player(Base):
    __tablename__ = "players"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    display_name: Mapped[str] = mapped_column(String(32))
    # E.164 (+14155550123). Guests (created without signing in) have none.
    phone: Mapped[str | None] = mapped_column(String(16), unique=True)
    # Lowercase handle friends search for. Set after the first phone sign-in.
    username: Mapped[str | None] = mapped_column(String(20), unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # Deleted accounts keep their row so past games still load, with personal data wiped.
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Game(Base):
    __tablename__ = "games"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    join_code: Mapped[str] = mapped_column(String(6), unique=True)
    host_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("players.id"))
    mode: Mapped[str] = mapped_column(String(32))
    status: Mapped[GameStatus] = mapped_column(
        Enum(GameStatus, values_callable=_enum_values), default=GameStatus.LOBBY
    )
    center_lat: Mapped[float]
    center_lng: Mapped[float]
    radius_m: Mapped[float]
    settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # The mode's `export_state()`, saved when the rules change something (a tag, a score), so a
    # running game survives a server restart. Never written per location update.
    mode_state: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # Ids of players the host removed; they can't join again.
    kicked: Mapped[list[str]] = mapped_column(JSON, default=list)

    # Load explicitly via sneak.game.lifecycle.load_game; lazy loads don't work under asyncio.
    players: Mapped[list["GamePlayer"]] = relationship(
        back_populates="game", lazy="raise", order_by="GamePlayer.joined_at"
    )


class GamePlayer(Base):
    __tablename__ = "game_players"

    game_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("games.id", ondelete="CASCADE"), primary_key=True
    )
    player_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("players.id"), primary_key=True)
    role: Mapped[str | None] = mapped_column(String(32))
    team: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[PlayerStatus] = mapped_column(
        Enum(PlayerStatus, values_callable=_enum_values), default=PlayerStatus.ACTIVE
    )
    joined_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    game: Mapped[Game] = relationship(back_populates="players", lazy="raise")
    player: Mapped[Player] = relationship(lazy="raise")
