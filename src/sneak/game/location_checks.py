"""Checks a location reading has to pass before the game acts on it.

These catch the easy ways to cheat (a fake-GPS app, teleporting) and the readings that are too
poor to play on. A modified app can still lie convincingly; nothing here can stop that.
"""

from dataclasses import dataclass
from datetime import datetime

from sneak.config import Settings
from sneak.game.geo import haversine_m
from sneak.game.modes.base import Position
from sneak.schemas import LocationUpdate

# Two readings can arrive almost together; judging speed over less than this exaggerates jitter.
MIN_SPEED_WINDOW_S = 1.0


@dataclass(frozen=True)
class LocationProblem:
    code: str
    message: str


def problem_with(
    update: LocationUpdate, previous: Position | None, now: datetime, settings: Settings
) -> LocationProblem | None:
    """Why `update` can't be used, or None if it's fine. `previous` is the player's last
    accepted position."""
    if update.mocked:
        return LocationProblem("mocked_location", "Turn off mock locations to play.")
    if update.accuracy is not None and update.accuracy > settings.max_location_accuracy_m:
        return LocationProblem("poor_accuracy", "Your GPS signal is too weak right now.")
    if previous is not None and settings.max_speed_ms > 0:
        seconds = max((now - previous.recorded_at).total_seconds(), MIN_SPEED_WINDOW_S)
        # Give both readings the benefit of their stated uncertainty.
        slack = (update.accuracy or 0.0) + (previous.accuracy_m or 0.0)
        meters = haversine_m(update.lat, update.lng, previous.lat, previous.lng) - slack
        if meters > settings.max_speed_ms * seconds:
            # Compared against the last accepted position, so a real jump is accepted once
            # enough time has passed to have covered the distance.
            return LocationProblem("too_fast", "You moved faster than anyone can run.")
    return None
