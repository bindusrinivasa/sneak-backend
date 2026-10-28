"""Classic tag across a city.

- At the start one random player is it.
- If it gets within `tag_radius_m` of anyone, that player becomes it.
- No tag-backs: the new it can't tag the player who just tagged them for `no_tag_back_s`.
- Anyone who stays outside the play area past the grace period becomes it.
- Whoever is it when `time_limit_s` runs out loses. Time spent as it is tracked for the ranking.
"""

import random
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from sneak.game.geo import haversine_m
from sneak.game.modes.base import Area, GameMode, ModeEvent, Position


class TagSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    time_limit_s: int = Field(default=120, ge=30, le=3600)
    tag_radius_m: float = Field(default=4, gt=0, le=200)
    no_tag_back_s: float = Field(default=10, ge=0, le=120)


class Tag(GameMode):
    name = "tag"
    title = "Tag"
    description = "One player is it. Tag someone to pass it on. Don't be it at the buzzer."
    min_players = 2

    @classmethod
    def validate_settings(cls, settings: Mapping[str, Any]) -> dict[str, Any]:
        return TagSettings.model_validate(settings).model_dump()

    def __init__(
        self,
        game_id: UUID,
        area: Area,
        settings: Mapping[str, Any],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(game_id, area, settings)
        self.config = TagSettings.model_validate(settings)
        self.clock = clock
        self.it: UUID | None = None
        self.it_since = 0.0
        # The player who last tagged, and when: the new it can't tag them straight back.
        self.last_tagger: UUID | None = None
        self.tagged_at = 0.0
        # Seconds each player has been it, not counting the current it's ongoing stint.
        self.time_as_it: dict[UUID, float] = {}
        self.tag_counts: dict[UUID, int] = {}
        # Set at the buzzer so time as it stops counting.
        self.ended_at: float | None = None

    def on_start(self, player_ids: Sequence[UUID]) -> list[ModeEvent]:
        self.it = random.choice(list(player_ids))
        self.it_since = self.clock()
        self.time_as_it = {pid: 0.0 for pid in player_ids}
        self.tag_counts = {pid: 0 for pid in player_ids}
        return [self._event("first_it", player_id=self.it)]

    def time_limit_s(self) -> float | None:
        return self.config.time_limit_s

    def on_location(
        self, player_id: UUID, position: Position, positions: Mapping[UUID, Position]
    ) -> list[ModeEvent]:
        it = self.it
        if it is None or player_id not in self.tag_counts:
            return []
        if player_id == it:
            distances = {
                other_id: self._distance(position, other)
                for other_id, other in positions.items()
                if other_id != it and other_id in self.tag_counts and self._can_tag(other_id)
            }
            in_reach = [pid for pid, d in distances.items() if d <= self.config.tag_radius_m]
            if not in_reach:
                return []
            # Several in reach at once: the closest one is tagged.
            target = min(in_reach, key=distances.__getitem__)
        else:
            it_position = positions.get(it)
            if (
                it_position is None
                or not self._can_tag(player_id)
                or self._distance(position, it_position) > self.config.tag_radius_m
            ):
                return []
            target = player_id
        return [self._tag(target, by=it)]

    def on_out_of_bounds(self, player_id: UUID) -> list[ModeEvent]:
        if self.it is None or player_id == self.it or player_id not in self.tag_counts:
            return []
        return [self._tag(player_id, by=None)]

    def on_time_up(self) -> dict[str, Any] | None:
        self.ended_at = self.clock()
        totals = self._totals()
        runners = [pid for pid in totals if pid != self.it]
        winner = min(runners, key=lambda pid: totals[pid]) if runners else None
        return {
            "it": str(self.it) if self.it else None,
            "winner": str(winner) if winner else None,
            "time_as_it": {str(pid): round(seconds, 1) for pid, seconds in totals.items()},
            "tags": {str(pid): count for pid, count in self.tag_counts.items()},
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "it": str(self.it) if self.it else None,
            # Players the current it may not tag yet, with seconds of protection left.
            "no_tag_back": (
                {str(self.last_tagger): round(self._protection_left(), 1)}
                if self.last_tagger is not None and self._protection_left() > 0
                else {}
            ),
            "time_as_it": {str(pid): round(seconds, 1) for pid, seconds in self._totals().items()},
            "tags": {str(pid): count for pid, count in self.tag_counts.items()},
            "settings": self.config.model_dump(),
        }

    def _distance(self, a: Position, b: Position) -> float:
        return haversine_m(a.lat, a.lng, b.lat, b.lng)

    def _now(self) -> float:
        return self.ended_at if self.ended_at is not None else self.clock()

    def _protection_left(self) -> float:
        return self.config.no_tag_back_s - (self._now() - self.tagged_at)

    def _can_tag(self, player_id: UUID) -> bool:
        return player_id != self.last_tagger or self._protection_left() <= 0

    def _totals(self) -> dict[UUID, float]:
        totals = dict(self.time_as_it)
        if self.it is not None:
            totals[self.it] = totals.get(self.it, 0.0) + self._now() - self.it_since
        return totals

    def _tag(self, player_id: UUID, by: UUID | None) -> ModeEvent:
        """Make `player_id` it. `by` is the tagger, or None for leaving the area."""
        now = self.clock()
        if self.it is not None:
            self.time_as_it[self.it] = self.time_as_it.get(self.it, 0.0) + now - self.it_since
        self.it, self.it_since = player_id, now
        if by is None:
            # A penalty: nobody earns a tag, and nobody is safe from the new it.
            self.last_tagger = None
            return self._event(
                "player_tagged", player_id=player_id, by=None, reason="out_of_bounds"
            )
        self.tag_counts[by] = self.tag_counts.get(by, 0) + 1
        self.last_tagger, self.tagged_at = by, now
        return self._event("player_tagged", player_id=player_id, by=by)

    def _event(self, kind: str, **data: Any) -> ModeEvent:
        payload = {
            key: str(value) if isinstance(value, UUID) else value for key, value in data.items()
        }
        return ModeEvent(kind, {**payload, "state": self.snapshot()})
