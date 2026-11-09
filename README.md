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
- `zombie`: one random patient zero; a survivor within `tag_radius_m` (4) of a zombie turns
  zombie. Zombies win if everyone is infected before `time_limit_s` (120); otherwise survivors win.
- `tag`: one random player is it; it tags anyone within `tag_radius_m` (4) and they become it.
  No tag-backs for `no_tag_back_s` (10). Whoever is it when `time_limit_s` (120) runs out loses;
  the result ranks everyone by time spent as it.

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

### Phone sign-in codes

Without Twilio settings, sign-in uses a development verifier: no SMS is sent, the code is printed in
the server log and returned to the app (which shows it on the code screen). To send real texts, create
a [Twilio Verify](https://www.twilio.com/docs/verify) service and set `TWILIO_ACCOUNT_SID`,
`TWILIO_AUTH_TOKEN` and `TWILIO_VERIFY_SERVICE_SID` in `.env`.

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
  phone_verification.py   sign-in codes (Twilio Verify, or a development verifier) and send limits
  usernames.py            username rules
  schemas.py              pydantic request/response models
  auth.py                 JWTs and the current_player dependency
  api/                    REST: /health, /auth/phone, /players, /games
  realtime/manager.py     live rooms: connections, last positions, rate limits, broadcasts
  realtime/game_socket.py WebSocket endpoint /ws/games/{id}?token=...
  game/lifecycle.py       start/end transitions shared by REST and the socket
  game/modes/             GameMode base class, free_roam, capture_the_flag, zombie, tag
  game/geo.py             haversine distance, play-area check
```

### REST

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/health` | Checks DB connectivity |
| POST | `/auth/phone/start` | `{phone}` (E.164) → texts a 6-digit code. Rate limited per number and per IP. Returns `dev_code` only from the development verifier |
| POST | `/auth/phone/verify` | `{phone, code}` → `{player, token, is_new}`. Signs in, or creates the account. Send a guest token as `Authorization` to keep that guest's player |
| POST | `/players` | `{display_name}` → `{player, token}` (guest account) |
| GET | `/players/me` | Your account, including `phone` |
| PATCH | `/players/me` | `{display_name?, username?}`; 409 if the username is taken or breaks the rules |
| GET | `/players/usernames/{username}` | `{username, available, reason}` for the username field |
| DELETE | `/players/me` | Deletes the account: wipes name, username and phone, invalidates tokens; past games show "Deleted player" |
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
- Server → client: `game.state` (on connect; includes `mode_state`, e.g. teams/flags/score;
  `out_of_bounds`, the ids of players outside the play area; and `location_min_interval_s`),
  `player.joined`, `player.location`, `player.left_area` `{player_id, grace_s}` /
  `player.returned_to_area` `{player_id}`, `game.started`, `game.ended`, `game.event`
  (mode-specific), `error` `{code, message}`

A location update is accepted only if the game is active and the player hasn't sent one in the
last `LOCATION_MIN_INTERVAL_S` seconds. Leaving the play area isn't blocked: when a player crosses
its edge, everyone gets `player.left_area` or `player.returned_to_area`, and the mode's rules
still apply. A player still outside after the mode's `out_of_bounds_grace_s` (5 s) gets the mode's
penalty via `on_out_of_bounds`: zombie survivors turn, tag runners become it, capture-the-flag
players are tagged, and free roam does nothing. Penalty events carry `reason: "out_of_bounds"`
and `by: null`. Accepted updates are
kept in memory, passed to the mode, and forwarded to players the mode lets see them. Sends to
each phone run concurrently with a 2 s timeout, so one bad connection can't stall the rest.

### Adding a game mode

Subclass `GameMode` in `game/modes/`, override the hooks you need (`validate_settings`,
`on_start`, `on_location`, `on_out_of_bounds`, `visible_to`, `check_win`, `snapshot`), and register it in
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
