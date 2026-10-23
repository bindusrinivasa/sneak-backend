# sneak-backend

Backend for **Sneak**, a multiplayer running game played across a real city. Players join a game
with a short code, then stream their GPS position to the server, which applies the game's rules
and pushes positions and events back out in real time.

The gameplay rules aren't settled yet, so rules live behind a pluggable `GameMode` interface.
The only mode today is `free_roam` (everyone sees everyone, the host ends the game).

## Stack

FastAPI · native WebSockets · SQLAlchemy 2 (async) + asyncpg · Alembic · PostgreSQL 16 ·
PyJWT guest tokens · pytest · ruff · mypy

## Setup

```sh
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env

docker compose up -d          # Postgres on localhost:5433 (also creates sneak_test)
alembic upgrade head
uvicorn sneak.main:app --reload
```

Interactive API docs: http://localhost:8000/docs

## Checks

```sh
pytest                        # DB tests skip if Postgres isn't running
ruff check . && ruff format --check .
mypy src
```

## How it fits together

```
src/sneak/
  main.py                 create_app(): wires settings, DB engine, routers, ConnectionManager
  config.py               Settings from env / .env
  models.py               Player, Game, GamePlayer, LocationPing
  schemas.py              pydantic request/response models
  auth.py                 guest JWTs and the current_player dependency
  api/                    REST: /health, /players, /games
  realtime/manager.py     live rooms: connections, last positions, rate limits, broadcasts
  realtime/game_socket.py WebSocket endpoint /ws/games/{id}?token=...
  game/lifecycle.py       start/end transitions shared by REST and the socket
  game/modes/             GameMode base class + free_roam
  game/geo.py             haversine distance, play-area check
```

### REST

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/health` | Checks DB connectivity |
| POST | `/players` | `{display_name}` → `{player, token}` (guest account) |
| GET | `/players/me` | |
| POST | `/games` | `{mode, play_area: {center_lat, center_lng, radius_m}, settings}`; caller becomes host |
| POST | `/games/join` | `{join_code}`; only while in the lobby |
| GET | `/games/{id}` | Members only |
| POST | `/games/{id}/start` | Host only |
| POST | `/games/{id}/end` | Host only |

Authenticated routes take `Authorization: Bearer <token>`.

### WebSocket

Connect to `/ws/games/{id}?token=<token>`. Every message is `{"type": ..., "data": {...}}`.

- Client → server: `location.update` `{lat, lng, accuracy?}`
- Server → client: `game.state` (on connect), `player.joined`, `player.location`,
  `game.started`, `game.ended`, `game.event` (mode-specific), `error` `{code, message}`

A location update is accepted only if the game is active, the point is inside the play area and
the player hasn't sent one in the last `LOCATION_MIN_INTERVAL_S` seconds. Accepted updates are
stored in `location_pings`, passed to the mode, and forwarded to players the mode lets see them.

### Adding a game mode

Subclass `GameMode` in `game/modes/`, override the hooks you need (`on_start`, `on_location`,
`visible_to`, `check_win`), and register it in `game/registry.py`.

## Known limitations

- Live state (connections, latest positions, mode state) is in-process memory, so run a single
  server instance. Scaling out needs Redis pub/sub or similar.
- Guest accounts only; no real sign-in.
- No timer/tick loop yet, so modes can't react to the passage of time.

## Open gameplay questions

- Core loop: chase/tag, territory capture, checkpoint race, or something else?
- Roles and teams: assigned by the host, randomly, or by the mode?
- What can each player see of others, and how often (constant, periodic reveals, proximity)?
- How does a game end: time limit, last player standing, score target?
- Anti-cheat: GPS spoofing and speed checks (e.g. reject impossible speeds between pings).
