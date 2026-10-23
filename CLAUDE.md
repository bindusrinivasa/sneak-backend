# CLAUDE.md

Backend for Sneak, a multiplayer city running game. Python 3.12+, FastAPI, async SQLAlchemy, Postgres.

## Commands
- Install: `python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'`
- DB: `docker compose up -d` (Postgres on host port **5433**; 5432 is taken locally), then `alembic upgrade head`
- Run: `uvicorn sneak.main:app --reload`
- Test: `pytest` (DB-backed tests skip when Postgres is down)
- Lint/types: `ruff check . && ruff format --check . && mypy src`

## Conventions
- Use descriptive module names, not abbreviations (e.g. `realtime/game_socket.py`, not `ws.py`).
- ORM relationships are `lazy="raise"`. Load games with `sneak.game.lifecycle.load_game`.
- App state (`settings`, `sessionmaker`, `manager`) lives on `app.state`; build apps with `create_app(settings)`.
- Game rules belong in a `GameMode` subclass (`game/modes/`), not in the API or socket code.
- Schema changes need a new Alembic revision in `alembic/versions/`.
- WebSocket messages are `{"type": "noun.verb", "data": {...}}`; errors are `type: "error"` with a `code`.
