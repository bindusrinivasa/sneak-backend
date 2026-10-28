"""Zombie (infection) across a city.

- At the start one random player is patient zero; everyone else is a survivor.
- A survivor within `tag_radius_m` of a zombie is infected and becomes a zombie too.
- A survivor who stays outside the play area past the grace period is infected too.
- Zombies win if everyone is infected before the buzzer; whoever is still a survivor when
  `time_limit_s` runs out wins.
"""

import random
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from sneak.game.geo import haversine_m
from sneak.game.modes.base import Area, GameMode, ModeEvent, Position

ZOMBIES = "zombies"
SURVIVORS = "survivors"


class ZombieSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    time_limit_s: int = Field(default=120, ge=30, le=3600)
    tag_radius_m: float = Field(default=4, gt=0, le=200)


class Zombie(GameMode):
    name = "zombie"
    title = "Zombie"
    description = (
        "One patient zero. Every tag turns a survivor into a zombie. Last until the buzzer."
    )
    min_players = 2

    @classmethod
    def validate_settings(cls, settings: Mapping[str, Any]) -> dict[str, Any]:
        return ZombieSettings.model_validate(settings).model_dump()

    def __init__(self, game_id: UUID, area: Area, settings: Mapping[str, Any]) -> None:
        super().__init__(game_id, area, settings)
        self.config = ZombieSettings.model_validate(settings)
        self.patient_zero: UUID | None = None
        # Survivors and zombies are saved as teams, so `teams` holds everyone's side.
        self.tag_counts: dict[UUID, int] = {}

    def on_start(self, player_ids: Sequence[UUID]) -> list[ModeEvent]:
        self.patient_zero = random.choice(list(player_ids))
        self.teams = {pid: SURVIVORS for pid in player_ids}
        self.teams[self.patient_zero] = ZOMBIES
        self.tag_counts = {pid: 0 for pid in player_ids}
        return [self._event("patient_zero", player_id=self.patient_zero)]

    def time_limit_s(self) -> float | None:
        return self.config.time_limit_s

    def on_location(
        self, player_id: UUID, position: Position, positions: Mapping[UUID, Position]
    ) -> list[ModeEvent]:
        side = self.teams.get(player_id)
        if side is None:
            return []
        events: list[ModeEvent] = []
        for other_id, other in positions.items():
            other_side = self.teams.get(other_id)
            if other_side is None or other_side == side or not self._in_reach(position, other):
                continue
            if side == ZOMBIES:
                events.append(self._infect(other_id, by=player_id))
            else:
                # A survivor who runs into a zombie is caught; nobody else can tag them now.
                events.append(self._infect(player_id, by=other_id))
                break
        return events

    def on_out_of_bounds(self, player_id: UUID) -> list[ModeEvent]:
        if self.teams.get(player_id) != SURVIVORS:
            return []
        return [self._infect(player_id, by=None)]

    def check_win(self, positions: Mapping[UUID, Position]) -> dict[str, Any] | None:
        if self.teams and not self.survivors():
            return self._result(ZOMBIES)
        return None

    def on_time_up(self) -> dict[str, Any] | None:
        return self._result(SURVIVORS if self.survivors() else ZOMBIES)

    def survivors(self) -> list[UUID]:
        return [pid for pid, side in self.teams.items() if side == SURVIVORS]

    def snapshot(self) -> dict[str, Any]:
        return {
            "teams": {str(pid): side for pid, side in self.teams.items()},
            "patient_zero": str(self.patient_zero) if self.patient_zero else None,
            "tags": {str(pid): count for pid, count in self.tag_counts.items()},
            "settings": self.config.model_dump(),
        }

    def _in_reach(self, a: Position, b: Position) -> bool:
        return haversine_m(a.lat, a.lng, b.lat, b.lng) <= self.config.tag_radius_m

    def _infect(self, player_id: UUID, by: UUID | None) -> ModeEvent:
        """Turn `player_id`. `by` is the zombie who tagged them, or None for leaving the area."""
        self.teams[player_id] = ZOMBIES
        if by is None:
            return self._event(
                "player_infected", player_id=player_id, by=None, reason="out_of_bounds"
            )
        self.tag_counts[by] = self.tag_counts.get(by, 0) + 1
        return self._event("player_infected", player_id=player_id, by=by)

    def _result(self, winner: str) -> dict[str, Any]:
        return {
            "winner": winner,
            "survivors": sorted(str(pid) for pid in self.survivors()),
            "patient_zero": str(self.patient_zero) if self.patient_zero else None,
            "tags": {str(pid): count for pid, count in self.tag_counts.items()},
        }

    def _event(self, kind: str, **data: Any) -> ModeEvent:
        payload = {
            key: str(value) if isinstance(value, UUID) else value for key, value in data.items()
        }
        return ModeEvent(kind, {**payload, "state": self.snapshot()})
