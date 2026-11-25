import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar
from uuid import UUID

from sneak.game.geo import haversine_m

# Phone GPS is rarely better than a few meters, so two players who are really touching can look
# several meters apart. Reach is stretched by half the combined uncertainty of the two readings,
# up to this many meters, so a tag doesn't depend on who has the luckier signal.
MAX_ACCURACY_ALLOWANCE_M = 8.0
# A pair that hasn't been compared for this long has to start its contact over.
CONTACT_GAP_S = 3.0


@dataclass(frozen=True)
class Position:
    lat: float
    lng: float
    accuracy_m: float | None
    recorded_at: datetime


def distance_m(a: Position, b: Position) -> float:
    return haversine_m(a.lat, a.lng, b.lat, b.lng)


def accuracy_allowance_m(a: Position, b: Position) -> float:
    """Extra reach, in meters, to make up for how uncertain the two readings are."""
    combined = math.hypot(a.accuracy_m or 0.0, b.accuracy_m or 0.0)
    return min(MAX_ACCURACY_ALLOWANCE_M, combined / 2)


def within_reach(a: Position, b: Position, radius_m: float) -> bool:
    return distance_m(a, b) <= radius_m + accuracy_allowance_m(a, b)


class ContactTimer:
    """Tracks how long pairs of players have been within reach of each other.

    A single GPS jump can put two players on top of each other for one reading. Requiring contact
    to last `hold_s` means a tag needs at least two readings that agree.
    """

    def __init__(self, hold_s: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.hold_s = hold_s
        self.clock = clock
        # pair -> (when contact began, when it was last confirmed)
        self._contacts: dict[frozenset[UUID], tuple[float, float]] = {}

    def held(self, a: UUID, b: UUID, touching: bool) -> bool:
        """Record whether `a` and `b` are touching now; True once they have been for `hold_s`."""
        pair = frozenset((a, b))
        if not touching:
            self._contacts.pop(pair, None)
            return False
        now = self.clock()
        began, last = self._contacts.get(pair, (now, now))
        if now - last > CONTACT_GAP_S:
            began = now
        self._contacts[pair] = (began, now)
        return now - began >= self.hold_s

    def clear(self) -> None:
        self._contacts.clear()

    def forget(self, player_id: UUID) -> None:
        self._contacts = {pair: v for pair, v in self._contacts.items() if player_id not in pair}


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

    def on_silent(self, player_id: UUID) -> list[ModeEvent]:
        """Called once when a player has sent no usable location for too long (phone locked,
        app closed, no signal), so nobody can hide by going quiet."""
        return []

    def on_leave(self, player_id: UUID) -> list[ModeEvent]:
        """Called when a player leaves or is removed mid-game. They take no further part."""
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

    def export_state(self) -> dict[str, Any]:
        """Everything needed to carry on after a server restart (JSON-ready). Saved to the
        database whenever the mode reports an event."""
        return {}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        """Load what `export_state` returned into a freshly built mode."""
