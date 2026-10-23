import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Enum, ForeignKey, Index, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class GameStatus(enum.StrEnum):
    LOBBY = "lobby"
    ACTIVE = "active"
    FINISHED = "finished"


class PlayerStatus(enum.StrEnum):
    ACTIVE = "active"
    OUT = "out"


def _enum_values(enum_cls: type[enum.Enum]) -> list[str]:
    return [member.value for member in enum_cls]


class Player(Base):
    __tablename__ = "players"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    display_name: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Game(Base):
    __tablename__ = "games"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    join_code: Mapped[str] = mapped_column(String(6), unique=True)
    host_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("players.id"))
    mode: Mapped[str] = mapped_column(String(32))
    status: Mapped[GameStatus] = mapped_column(
        Enum(GameStatus, name="game_status", values_callable=_enum_values),
        default=GameStatus.LOBBY,
    )
    center_lat: Mapped[float]
    center_lng: Mapped[float]
    radius_m: Mapped[float]
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Load explicitly via sneak.game.lifecycle.load_game; lazy loads don't work under asyncio.
    players: Mapped[list["GamePlayer"]] = relationship(back_populates="game", lazy="raise")


class GamePlayer(Base):
    __tablename__ = "game_players"

    game_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("games.id", ondelete="CASCADE"), primary_key=True
    )
    player_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("players.id"), primary_key=True)
    role: Mapped[str | None] = mapped_column(String(32))
    team: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[PlayerStatus] = mapped_column(
        Enum(PlayerStatus, name="player_status", values_callable=_enum_values),
        default=PlayerStatus.ACTIVE,
    )
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    game: Mapped[Game] = relationship(back_populates="players", lazy="raise")
    player: Mapped[Player] = relationship(lazy="raise")


class LocationPing(Base):
    __tablename__ = "location_pings"
    __table_args__ = (Index("ix_location_pings_game_recorded", "game_id", "recorded_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    game_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("games.id", ondelete="CASCADE"))
    player_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("players.id"))
    lat: Mapped[float]
    lng: Mapped[float]
    accuracy_m: Mapped[float | None]
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
