from sneak.game.modes.base import GameMode


class FreeRoam(GameMode):
    """Placeholder mode: everyone sees everyone, and the game ends only when the host ends it."""

    name = "free_roam"
    title = "Free roam"
    description = "No rules: everyone sees everyone, and the host ends the game."
