# CLAUDE.md

Backend for Sneak, a multiplayer city running game. Python 3.12+, FastAPI, async SQLAlchemy, SQLite.
Keep it lightweight: single process, no Docker, no per-location DB writes.

## Commands
- Install: `python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'`
- Run: `uvicorn sneak.main:app --reload` (creates `sneak.db`; tables via `create_all` on startup)
- Test: `pytest` (throwaway SQLite file per test)
- Lint/types: `ruff check . && ruff format --check . && mypy src`

## Conventions
- Use descriptive module names, not abbreviations (e.g. `realtime/game_socket.py`, not `ws.py`).
- ORM relationships are `lazy="raise"`. Load games with `sneak.game.lifecycle.load_game`.
- App state (`settings`, `sessionmaker`, `manager`) lives on `app.state`; build apps with `create_app(settings)`. Code that runs live games takes the three together as `app.state.games` (a `GameContext`).
- After a mode hook returns events, pass them to `lifecycle.apply_events`: it saves the mode's state, broadcasts, and ends the game if won. A mode with new state must add it to `export_state`/`restore_state`.
- Game rules belong in a `GameMode` subclass (`game/modes/`), not in the API or socket code.
- No migrations yet: schema changes mean deleting `sneak.db`. Add Alembic before there's data worth keeping.
- WebSocket messages are `{"type": "noun.verb", "data": {...}}`; errors are `type: "error"` with a `code`.
