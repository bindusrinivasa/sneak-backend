from fastapi import APIRouter

from sneak.game.registry import MODES
from sneak.schemas import ModeOut

router = APIRouter(tags=["modes"])


@router.get("/modes")
async def list_modes() -> list[ModeOut]:
    """Game modes a host can pick, with their default settings."""
    return [
        ModeOut(
            name=mode.name,
            title=mode.title,
            description=mode.description,
            min_players=mode.min_players,
            default_settings=mode.validate_settings({}),
        )
        for mode in MODES.values()
    ]
