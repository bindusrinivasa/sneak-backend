"""Zombie (infection) across a city.

- At the start one random player is patient zero; everyone else is a survivor.
- A survivor who stays within `tag_radius_m` of a zombie for `tag_hold_s` is infected and
  becomes a zombie too.
- A survivor who stays outside the play area past the grace period, or whose phone goes quiet
  for too long, is infected too.
- Zombies win if everyone is infected before the buzzer; whoever is still a survivor when
  `time_limit_s` runs out wins. If every zombie leaves the game, the survivors win.
"""

import random
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from sneak.game.modes.base import Area, ContactTimer, GameMode, ModeEvent, Position, within_reach

ZOMBIES = "zombies"
SURVIVORS = "survivors"


class ZombieSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    time_limit_s: int = Field(default=120, ge=30, le=3600)
    tag_radius_m: float = Field(default=8, gt=0, le=200)
    # How long a zombie and a survivor must stay in reach before the infection counts.
    tag_hold_s: float = Field(default=1, ge=0, le=10)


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
        self.contact = ContactTimer(self.config.tag_hold_s)
        self.patient_zero: UUID | None = None
        # Survivors and zombies are saved as teams, so `teams` holds everyone's side.
        self.tag_counts: dict[UUID, int] = {}
        # Players who left mid-game: they keep their side for the results but are out of play.
        self.gone: set[UUID] = set()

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
        side = self._side(player_id)
        if side is None:
            return []
        events: list[ModeEvent] = []
        for other_id, other in positions.items():
            other_side = self._side(other_id)
            if other_side is None or other_side == side:
                continue
            touching = within_reach(position, other, self.config.tag_radius_m)
            if not self.contact.held(player_id, other_id, touching):
                continue
            if side == ZOMBIES:
                events.append(self._infect(other_id, by=player_id))
            else:
                # A survivor who runs into a zombie is caught; nobody else can tag them now.
                events.append(self._infect(player_id, by=other_id))
                break
        return events

    def on_out_of_bounds(self, player_id: UUID) -> list[ModeEvent]:
        return self._penalize(player_id, "out_of_bounds")

    def on_silent(self, player_id: UUID) -> list[ModeEvent]:
        return self._penalize(player_id, "silent")

    def on_leave(self, player_id: UUID) -> list[ModeEvent]:
        if self._side(player_id) is None:
            return []
        self.gone.add(player_id)
        self.contact.forget(player_id)
        return [self._event("player_left", player_id=player_id)]

    def check_win(self, positions: Mapping[UUID, Position]) -> dict[str, Any] | None:
        if not self.teams:
            return None
        if not self.survivors():
            return self._result(ZOMBIES)
        if not any(self._side(pid) == ZOMBIES for pid in self.teams):
            return self._result(SURVIVORS)  # every zombie left the game
        return None

    def on_time_up(self) -> dict[str, Any] | None:
        return self._result(SURVIVORS if self.survivors() else ZOMBIES)

    def survivors(self) -> list[UUID]:
        return [pid for pid in self.teams if self._side(pid) == SURVIVORS]

    def snapshot(self) -> dict[str, Any]:
        return {
            "teams": {str(pid): side for pid, side in self.teams.items()},
            "patient_zero": str(self.patient_zero) if self.patient_zero else None,
            "tags": {str(pid): count for pid, count in self.tag_counts.items()},
            "settings": self.config.model_dump(),
        }

    def export_state(self) -> dict[str, Any]:
        return {
            "teams": {str(pid): side for pid, side in self.teams.items()},
            "patient_zero": str(self.patient_zero) if self.patient_zero else None,
            "tag_counts": {str(pid): count for pid, count in self.tag_counts.items()},
            "gone": sorted(str(pid) for pid in self.gone),
        }

    def restore_state(self, state: Mapping[str, Any]) -> None:
        self.teams = {UUID(pid): side for pid, side in state["teams"].items()}
        self.patient_zero = UUID(state["patient_zero"]) if state["patient_zero"] else None
        self.tag_counts = {UUID(pid): count for pid, count in state["tag_counts"].items()}
        self.gone = {UUID(pid) for pid in state["gone"]}

    def _side(self, player_id: UUID) -> str | None:
        """The side of a player who is still in the game."""
        return None if player_id in self.gone else self.teams.get(player_id)

    def _penalize(self, player_id: UUID, reason: str) -> list[ModeEvent]:
        if self._side(player_id) != SURVIVORS:
            return []
        return [self._infect(player_id, by=None, reason=reason)]

    def _infect(self, player_id: UUID, by: UUID | None, reason: str | None = None) -> ModeEvent:
        """Turn `player_id`. `by` is the zombie who tagged them, or None when `reason` says why."""
        self.teams[player_id] = ZOMBIES
        self.contact.forget(player_id)
        if by is None:
            return self._event("player_infected", player_id=player_id, by=None, reason=reason)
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
