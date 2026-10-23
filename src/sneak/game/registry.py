from sneak.game.modes.base import GameMode
from sneak.game.modes.capture_the_flag import CaptureTheFlag
from sneak.game.modes.free_roam import FreeRoam

MODES: dict[str, type[GameMode]] = {mode.name: mode for mode in (FreeRoam, CaptureTheFlag)}


def get_mode(name: str) -> type[GameMode]:
    return MODES[name]
