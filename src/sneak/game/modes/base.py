from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar
from uuid import UUID


@dataclass(frozen=True)
class Position:
    lat: float
    lng: float
    accuracy_m: float | None
    recorded_at: datetime


@dataclass(frozen=True)
class Area:
    """The circular play area of a game."""

    center_lat: float
    center_lng: float
    radius_m: float


@dataclass(frozen=True)
class ModeEvent:
    """A mode-specific event, sent to clients as a `game.event` message."""

    kind: str
    data: dict[str, Any]
    # None means every connected player receives it.
    recipients: frozenset[UUID] | None = None


class GameMode:
    """Rules for one kind of game. One instance lives per running game.

    Subclasses override the hooks they need; the defaults describe a game with no rules.
    """

    name: ClassVar[str]
    title: ClassVar[str]
    description: ClassVar[str]
    min_players: ClassVar[int] = 1
    # Seconds a player may stay outside the play area before `on_out_of_bounds` is called.
    out_of_bounds_grace_s: ClassVar[float] = 5.0

    def __init__(self, game_id: UUID, area: Area, settings: Mapping[str, Any]) -> None:
        self.game_id = game_id
        self.area = area
        self.settings = settings
        # Filled in by on_start if the mode has teams; saved onto each GamePlayer.
        self.teams: dict[UUID, str] = {}

    @classmethod
    def validate_settings(cls, settings: Mapping[str, Any]) -> dict[str, Any]:
        """Check host-supplied settings and fill in defaults. Raise pydantic.ValidationError."""
        return dict(settings)

    def on_start(self, player_ids: Sequence[UUID]) -> list[ModeEvent]:
        return []

    def on_location(
        self, player_id: UUID, position: Position, positions: Mapping[UUID, Position]
    ) -> list[ModeEvent]:
        """Called after a valid location update has been recorded in `positions`."""
        return []

    def on_out_of_bounds(self, player_id: UUID) -> list[ModeEvent]:
        """Called once when a player has stayed outside the play area for the grace period."""
        return []

    def visible_to(self, viewer_id: UUID, subject_id: UUID) -> bool:
        """Whether `viewer_id` may see `subject_id`'s live position."""
        return True

    def check_win(self, positions: Mapping[UUID, Position]) -> dict[str, Any] | None:
        """Return a result payload to end the game, or None to keep playing."""
        return None

    def time_limit_s(self) -> float | None:
        """Seconds after the start at which the game ends by itself, or None for no limit."""
        return None

    def on_time_up(self) -> dict[str, Any] | None:
        """The result payload when the time limit runs out."""
        return None

    def snapshot(self) -> dict[str, Any]:
        """Mode state (JSON-ready) sent to players when they connect."""
        return {}
