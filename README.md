# sneak-backend

Backend for **Sneak**, a multiplayer running game played across a real city. Players join a game
with a short code, then stream their GPS position to the server, which applies the game's rules
and pushes positions and events back out in real time.

Rules live behind a pluggable `GameMode` interface. Current modes (`GET /modes` lists them):

- `free_roam`: no rules; everyone sees everyone and the host ends the game.
- `capture_the_flag`: two teams (assigned randomly at start, 2+ players). The play area is split
  down the middle (red west, blue east) with a flag base in each half. Get within
  `capture_radius_m` (25) of the enemy flag to grab it, and carry it back to your base to score.
  An enemy within `tag_radius_m` (20) of you on *your* half is tagged: they drop the flag and must
  touch their own base to rejoin. First to `points_to_win` (3) wins. All three are game settings.

## Stack

FastAPI · native WebSockets · SQLAlchemy 2 (async) + SQLite (aiosqlite) · PyJWT guest tokens ·
pytest · ruff · mypy

Deliberately lightweight: one process, one SQLite file, no Docker. Live game state (connections,
positions) lives in memory and is never written to the database.

## Setup

```sh
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env
uvicorn sneak.main:app --reload   # creates sneak.db on first start
```

Interactive API docs: http://localhost:8000/docs

## Checks

```sh
pytest                        # each test uses a throwaway SQLite file
ruff check . && ruff format --check .
mypy src
```

## How it fits together

```
src/sneak/
  main.py                 create_app(): wires settings, DB engine, routers, ConnectionManager
  config.py               Settings from env / .env
  models.py               Player, Game, GamePlayer
  schemas.py              pydantic request/response models
  auth.py                 guest JWTs and the current_player dependency
  api/                    REST: /health, /players, /games
  realtime/manager.py     live rooms: connections, last positions, rate limits, broadcasts
  realtime/game_socket.py WebSocket endpoint /ws/games/{id}?token=...
  game/lifecycle.py       start/end transitions shared by REST and the socket
  game/modes/             GameMode base class, free_roam, capture_the_flag
  game/geo.py             haversine distance, play-area check
```

### REST

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/health` | Checks DB connectivity |
| POST | `/players` | `{display_name}` → `{player, token}` (guest account) |
| GET | `/players/me` | |
| GET | `/modes` | Game modes with descriptions and default settings |
| POST | `/games` | `{mode, play_area: {center_lat, center_lng, radius_m}, settings}`; settings are validated by the mode; caller becomes host |
| POST | `/games/join` | `{join_code}`; only while in the lobby |
| GET | `/games/{id}` | Members only |
| POST | `/games/{id}/start` | Host only |
| POST | `/games/{id}/end` | Host only |

Authenticated routes take `Authorization: Bearer <token>`.

### WebSocket

Connect to `/ws/games/{id}?token=<token>`. Every message is `{"type": ..., "data": {...}}`.

- Client → server: `location.update` `{lat, lng, accuracy?}`
- Server → client: `game.state` (on connect; includes `mode_state`, e.g. teams/flags/score), `player.joined`, `player.location`,
  `game.started`, `game.ended`, `game.event` (mode-specific), `error` `{code, message}`

A location update is accepted only if the game is active, the point is inside the play area and
the player hasn't sent one in the last `LOCATION_MIN_INTERVAL_S` seconds. Accepted updates are
kept in memory, passed to the mode, and forwarded to players the mode lets see them. Sends to
each phone run concurrently with a 2 s timeout, so one bad connection can't stall the rest.

### Adding a game mode

Subclass `GameMode` in `game/modes/`, override the hooks you need (`validate_settings`,
`on_start`, `on_location`, `visible_to`, `check_win`, `snapshot`), and register it in
`game/registry.py`. Set `self.teams` in `on_start` to have teams saved on each player.
`game/modes/capture_the_flag.py` is a complete example.

## Known limitations

- Live state (connections, latest positions, mode state) is in-process memory, so run a single
  server instance, and a restart forgets positions. Scaling out needs Postgres + Redis pub/sub.
- No location history is stored, so there's no post-game replay.
- Tables are created on startup and there are no migrations. Once there's data worth keeping,
  add Alembic before changing the schema (until then, deleting `sneak.db` is fine).
- Rooms for games that are started but never ended stay in memory until restart.
- A server restart mid-game loses mode state (e.g. capture-the-flag score and flag carriers).
- Guest accounts only; no real sign-in.
- No timer/tick loop yet, so modes can't react to the passage of time.

## Open gameplay questions

- Core loop: chase/tag, territory capture, checkpoint race, or something else?
- Roles and teams: assigned by the host, randomly, or by the mode?
- What can each player see of others, and how often (constant, periodic reveals, proximity)?
- How does a game end: time limit, last player standing, score target?
- Anti-cheat: GPS spoofing and speed checks (e.g. reject impossible speeds between pings).
