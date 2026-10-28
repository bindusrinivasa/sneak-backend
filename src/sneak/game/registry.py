from sneak.game.modes.base import GameMode
from sneak.game.modes.capture_the_flag import CaptureTheFlag
from sneak.game.modes.free_roam import FreeRoam
from sneak.game.modes.tag import Tag
from sneak.game.modes.zombie import Zombie

MODES: dict[str, type[GameMode]] = {
    mode.name: mode for mode in (FreeRoam, CaptureTheFlag, Zombie, Tag)
}


def get_mode(name: str) -> type[GameMode]:
    return MODES[name]
