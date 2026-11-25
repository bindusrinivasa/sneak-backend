"""Classic tag across a city.

- At the start one random player is it.
- If it stays within `tag_radius_m` of anyone for `tag_hold_s`, that player becomes it.
- No tag-backs: the new it can't tag the player who just tagged them for `no_tag_back_s`.
- Anyone who stays outside the play area past the grace period, or whose phone goes quiet for
  too long, becomes it.
- If it leaves the game, a random remaining player becomes it.
- Whoever is it when `time_limit_s` runs out loses. Time spent as it is tracked for the ranking.
"""

import random
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from sneak.game.modes.base import (
    Area,
    ContactTimer,
    GameMode,
    ModeEvent,
    Position,
    distance_m,
    within_reach,
)


class TagSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    time_limit_s: int = Field(default=120, ge=30, le=3600)
    tag_radius_m: float = Field(default=8, gt=0, le=200)
    # How long the two players must stay in reach before the tag counts.
    tag_hold_s: float = Field(default=1, ge=0, le=10)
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
        # Wall-clock time, so the times saved for a restart still mean something afterwards.
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(game_id, area, settings)
        self.config = TagSettings.model_validate(settings)
        self.clock = clock
        self.contact = ContactTimer(self.config.tag_hold_s, clock)
        self.it: UUID | None = None
        self.it_since = 0.0
        # The player who last tagged, and when: the new it can't tag them straight back.
        self.last_tagger: UUID | None = None
        self.tagged_at = 0.0
        # Seconds each player has been it, not counting the current it's ongoing stint.
        self.time_as_it: dict[UUID, float] = {}
        self.tag_counts: dict[UUID, int] = {}
        # Players who left mid-game: still in the stats, no longer in play.
        self.gone: set[UUID] = set()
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
        if it is None or not self._playing(player_id):
            return []
        it_position = positions.get(it)
        if it_position is None:
            return []
        # It moving is checked against every runner; a runner moving only against it.
        runners = (
            {pid: pos for pid, pos in positions.items() if pid != it and self._playing(pid)}
            if player_id == it
            else {player_id: position}
        )
        caught: dict[UUID, float] = {}
        for runner_id, runner_position in runners.items():
            touching = self._can_tag(runner_id) and within_reach(
                it_position, runner_position, self.config.tag_radius_m
            )
            if self.contact.held(it, runner_id, touching):
                caught[runner_id] = distance_m(it_position, runner_position)
        if not caught:
            return []
        # Several in reach at once: the closest one is tagged.
        return [self._tag(min(caught, key=caught.__getitem__), by=it)]

    def on_out_of_bounds(self, player_id: UUID) -> list[ModeEvent]:
        return self._penalize(player_id, "out_of_bounds")

    def on_silent(self, player_id: UUID) -> list[ModeEvent]:
        return self._penalize(player_id, "silent")

    def on_leave(self, player_id: UUID) -> list[ModeEvent]:
        if not self._playing(player_id):
            return []
        self.gone.add(player_id)
        self.contact.forget(player_id)
        if player_id == self.last_tagger:
            self.last_tagger = None
        if player_id != self.it:
            return [self._event("player_left", player_id=player_id)]
        remaining = sorted(pid for pid in self.tag_counts if self._playing(pid))
        if remaining:
            return [self._tag(random.choice(remaining), by=None, reason="it_left")]
        self._bank_time_as_it()
        self.it = None
        return [self._event("player_left", player_id=player_id)]

    def on_time_up(self) -> dict[str, Any] | None:
        self.ended_at = self.clock()
        totals = self._totals()
        runners = [pid for pid in totals if pid != self.it and self._playing(pid)]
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

    def export_state(self) -> dict[str, Any]:
        return {
            "it": str(self.it) if self.it else None,
            "it_since": self.it_since,
            "last_tagger": str(self.last_tagger) if self.last_tagger else None,
            "tagged_at": self.tagged_at,
            "time_as_it": {str(pid): seconds for pid, seconds in self.time_as_it.items()},
            "tag_counts": {str(pid): count for pid, count in self.tag_counts.items()},
            "gone": sorted(str(pid) for pid in self.gone),
            "ended_at": self.ended_at,
        }

    def restore_state(self, state: Mapping[str, Any]) -> None:
        self.it = UUID(state["it"]) if state["it"] else None
        self.it_since = state["it_since"]
        self.last_tagger = UUID(state["last_tagger"]) if state["last_tagger"] else None
        self.tagged_at = state["tagged_at"]
        self.time_as_it = {UUID(pid): seconds for pid, seconds in state["time_as_it"].items()}
        self.tag_counts = {UUID(pid): count for pid, count in state["tag_counts"].items()}
        self.gone = {UUID(pid) for pid in state["gone"]}
        self.ended_at = state["ended_at"]

    def _playing(self, player_id: UUID) -> bool:
        return player_id in self.tag_counts and player_id not in self.gone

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

    def _bank_time_as_it(self) -> None:
        if self.it is not None:
            stint = self.clock() - self.it_since
            self.time_as_it[self.it] = self.time_as_it.get(self.it, 0.0) + stint

    def _penalize(self, player_id: UUID, reason: str) -> list[ModeEvent]:
        if self.it is None or player_id == self.it or not self._playing(player_id):
            return []
        return [self._tag(player_id, by=None, reason=reason)]

    def _tag(self, player_id: UUID, by: UUID | None, reason: str | None = None) -> ModeEvent:
        """Make `player_id` it. `by` is the tagger, or None when `reason` says why instead."""
        self._bank_time_as_it()
        now = self.clock()
        self.it, self.it_since = player_id, now
        # Whoever is it next has to earn their own contact.
        self.contact.clear()
        if by is None:
            # Not a real tag: nobody earns one, and nobody is safe from the new it.
            self.last_tagger = None
            return self._event("player_tagged", player_id=player_id, by=None, reason=reason)
        self.tag_counts[by] = self.tag_counts.get(by, 0) + 1
        self.last_tagger, self.tagged_at = by, now
        return self._event("player_tagged", player_id=player_id, by=by)

    def _event(self, kind: str, **data: Any) -> ModeEvent:
        payload = {
            key: str(value) if isinstance(value, UUID) else value for key, value in data.items()
        }
        return ModeEvent(kind, {**payload, "state": self.snapshot()})
