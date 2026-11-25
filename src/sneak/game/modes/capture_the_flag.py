"""Capture the flag across a city.

- Players are split into red and blue at the start.
- The play area is cut in half north-south: red owns the west half, blue the east. Each flag's
  base sits in its team's half.
- Get within `capture_radius_m` of the enemy flag to pick it up; carry it back within
  `capture_radius_m` of your own base to score.
- An enemy who stays within `tag_radius_m` of you on your half for `tag_hold_s` is tagged (reach
  allows for GPS error, as in tag and zombie). Tagged players drop any flag
  they carry (it returns to its base) and must touch their own base before playing again.
- A player who stays outside the play area past the grace period, or whose phone goes quiet for
  too long, is tagged.
- First team to `points_to_win` wins. If a whole team leaves the game, the other team wins.
"""

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from sneak.game.geo import haversine_m
from sneak.game.modes.base import Area, ContactTimer, GameMode, ModeEvent, Position, within_reach

RED = "red"
BLUE = "blue"
METERS_PER_DEGREE = 111_320.0
# How far from the center each base sits, as a fraction of the play-area radius.
BASE_OFFSET = 0.6


class CaptureTheFlagSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    points_to_win: int = Field(default=3, ge=1, le=20)
    tag_radius_m: float = Field(default=20, gt=0, le=200)
    # How long two opponents must stay in reach before the tag counts.
    tag_hold_s: float = Field(default=1, ge=0, le=10)
    capture_radius_m: float = Field(default=25, gt=0, le=200)


@dataclass
class Flag:
    base_lat: float
    base_lng: float
    carrier: UUID | None = None


def _enemy(team: str) -> str:
    return BLUE if team == RED else RED


class CaptureTheFlag(GameMode):
    name = "capture_the_flag"
    title = "Capture the flag"
    description = (
        "Two teams, two flags. Grab the enemy flag and run it home; "
        "tag intruders on your half of the map."
    )
    min_players = 2

    @classmethod
    def validate_settings(cls, settings: Mapping[str, Any]) -> dict[str, Any]:
        return CaptureTheFlagSettings.model_validate(settings).model_dump()

    def __init__(self, game_id: UUID, area: Area, settings: Mapping[str, Any]) -> None:
        super().__init__(game_id, area, settings)
        self.config = CaptureTheFlagSettings.model_validate(settings)
        self.contact = ContactTimer(self.config.tag_hold_s)
        offset = (
            BASE_OFFSET
            * area.radius_m
            / (METERS_PER_DEGREE * math.cos(math.radians(area.center_lat)))
        )
        self.flags = {
            RED: Flag(area.center_lat, area.center_lng - offset),
            BLUE: Flag(area.center_lat, area.center_lng + offset),
        }
        self.score = {RED: 0, BLUE: 0}
        self.tagged: set[UUID] = set()
        # Players who left mid-game: they keep their team for the results but are out of play.
        self.gone: set[UUID] = set()

    def on_start(self, player_ids: Sequence[UUID]) -> list[ModeEvent]:
        shuffled = list(player_ids)
        random.shuffle(shuffled)
        self.teams = {pid: (RED, BLUE)[i % 2] for i, pid in enumerate(shuffled)}
        return [self._event("teams_assigned")]

    def on_location(
        self, player_id: UUID, position: Position, positions: Mapping[UUID, Position]
    ) -> list[ModeEvent]:
        team = self.teams.get(player_id)
        if team is None or player_id in self.gone:
            return []

        if player_id in self.tagged:
            if self._at_base(position, team):
                self.tagged.discard(player_id)
                return [self._event("player_released", player_id=player_id)]
            return []

        events = self._resolve_tags(player_id, team, position, positions)
        if player_id in self.tagged:
            return events

        enemy_flag = self.flags[_enemy(team)]
        if enemy_flag.carrier is None and self._at_base(position, _enemy(team)):
            enemy_flag.carrier = player_id
            events.append(self._event("flag_taken", player_id=player_id, flag=_enemy(team)))
        elif enemy_flag.carrier == player_id and self._at_base(position, team):
            enemy_flag.carrier = None
            self.score[team] += 1
            events.append(self._event("flag_captured", player_id=player_id, team=team))
        return events

    def on_out_of_bounds(self, player_id: UUID) -> list[ModeEvent]:
        return self._penalize(player_id, "out_of_bounds")

    def on_silent(self, player_id: UUID) -> list[ModeEvent]:
        return self._penalize(player_id, "silent")

    def on_leave(self, player_id: UUID) -> list[ModeEvent]:
        if player_id not in self.teams or player_id in self.gone:
            return []
        self._tag(player_id)  # drops any flag they carry
        self.tagged.discard(player_id)
        self.gone.add(player_id)
        return [self._event("player_left", player_id=player_id)]

    def check_win(self, positions: Mapping[UUID, Position]) -> dict[str, Any] | None:
        for team, points in self.score.items():
            if points >= self.config.points_to_win:
                return {"winner": team, "score": dict(self.score)}
        if self.gone:
            playing = {team for pid, team in self.teams.items() if pid not in self.gone}
            if len(playing) == 1:  # the other team all left
                return {"winner": playing.pop(), "score": dict(self.score)}
        return None

    def snapshot(self) -> dict[str, Any]:
        return {
            "teams": {str(pid): team for pid, team in self.teams.items()},
            "score": dict(self.score),
            "tagged": sorted(str(pid) for pid in self.tagged),
            "flags": {
                team: {
                    "base": {"lat": flag.base_lat, "lng": flag.base_lng},
                    "carrier": str(flag.carrier) if flag.carrier else None,
                }
                for team, flag in self.flags.items()
            },
            # Red owns everything west of this longitude, blue everything east.
            "split_lng": self.area.center_lng,
            "settings": self.config.model_dump(),
        }

    def export_state(self) -> dict[str, Any]:
        return {
            "teams": {str(pid): team for pid, team in self.teams.items()},
            "score": dict(self.score),
            "tagged": sorted(str(pid) for pid in self.tagged),
            "carriers": {
                team: str(flag.carrier) if flag.carrier else None
                for team, flag in self.flags.items()
            },
            "gone": sorted(str(pid) for pid in self.gone),
        }

    def restore_state(self, state: Mapping[str, Any]) -> None:
        self.teams = {UUID(pid): team for pid, team in state["teams"].items()}
        self.score = dict(state["score"])
        self.tagged = {UUID(pid) for pid in state["tagged"]}
        for team, carrier in state["carriers"].items():
            self.flags[team].carrier = UUID(carrier) if carrier else None
        self.gone = {UUID(pid) for pid in state["gone"]}

    def _penalize(self, player_id: UUID, reason: str) -> list[ModeEvent]:
        if player_id not in self.teams or player_id in self.tagged or player_id in self.gone:
            return []
        self._tag(player_id)
        return [self._event("player_tagged", player_id=player_id, by=None, reason=reason)]

    def _territory(self, position: Position) -> str:
        return RED if position.lng < self.area.center_lng else BLUE

    def _at_base(self, position: Position, team: str) -> bool:
        flag = self.flags[team]
        distance = haversine_m(position.lat, position.lng, flag.base_lat, flag.base_lng)
        return distance <= self.config.capture_radius_m

    def _resolve_tags(
        self,
        player_id: UUID,
        team: str,
        position: Position,
        positions: Mapping[UUID, Position],
    ) -> list[ModeEvent]:
        events: list[ModeEvent] = []
        defending = self._territory(position) == team
        for other_id, other in positions.items():
            if self.teams.get(other_id) != _enemy(team):
                continue
            if other_id in self.tagged or other_id in self.gone:
                continue
            touching = within_reach(position, other, self.config.tag_radius_m)
            if not self.contact.held(player_id, other_id, touching):
                continue
            # Whoever is on the other team's half is the one who gets tagged.
            tagged, tagger = (other_id, player_id) if defending else (player_id, other_id)
            self._tag(tagged)
            events.append(self._event("player_tagged", player_id=tagged, by=tagger))
            if tagged == player_id:
                break
        return events

    def _tag(self, player_id: UUID) -> None:
        self.tagged.add(player_id)
        self.contact.forget(player_id)
        for flag in self.flags.values():
            if flag.carrier == player_id:
                flag.carrier = None

    def _event(self, kind: str, **data: Any) -> ModeEvent:
        payload = {
            key: str(value) if isinstance(value, UUID) else value for key, value in data.items()
        }
        return ModeEvent(kind, {**payload, "state": self.snapshot()})
