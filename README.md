# sneak-backend

Backend for **Sneak**, a multiplayer running game played across a real city. Players join a game
with a short code, then stream their GPS position to the server, which applies the game's rules
and pushes positions and events back out in real time.

Rules live behind a pluggable `GameMode` interface. Current modes (`GET /modes` lists them):

- `free_roam`: no rules; everyone sees everyone and the host ends the game.
- `capture_the_flag`: two teams (assigned randomly at start, 2+ players). The play area is split
  down the middle (red west, blue east) with a flag base in each half. Get within
  `capture_radius_m` (25) of the enemy flag to grab it, and carry it back to your base to score.
  An enemy who stays within `tag_radius_m` (20) of you on *your* half for `tag_hold_s` (1) is tagged: they drop the flag and must
  touch their own base to rejoin. First to `points_to_win` (3) wins. All four are game settings.
- `zombie`: one random patient zero; a survivor who stays within `tag_radius_m` (8) of a zombie
  for `tag_hold_s` (1) turns zombie. Zombies win if everyone is infected before `time_limit_s`
  (120); otherwise survivors win.
- `tag`: one random player is it; anyone who stays within `tag_radius_m` (8) of it for
  `tag_hold_s` (1) becomes it. No tag-backs for `no_tag_back_s` (10). Whoever is it when
  `time_limit_s` (120) runs out loses; the result ranks everyone by time spent as it.

Tags in every mode allow for GPS error: reach is stretched by half the combined stated
uncertainty of the two readings (at most 8 m), and contact has to last `tag_hold_s`, so one
stray reading can't tag anyone.

## Stack

FastAPI · native WebSockets · SQLAlchemy 2 (async) + SQLite (aiosqlite) · PyJWT guest tokens ·
pytest · ruff · mypy

Deliberately lightweight: one process, one SQLite file, no Docker. Connections and positions live
in memory and are never written to the database. The rules' state (who is it, scores, teams) is
saved whenever it changes, so a running game survives a restart.

## Setup

```sh
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env
uvicorn sneak.main:app --reload   # creates sneak.db on first start
```

Interactive API docs: http://localhost:8000/docs

`.env.example` sets `ENVIRONMENT=development`, which allows the built-in JWT secret and the
development sign-in codes below. Without it the server assumes it is serving real players and
refuses to start until `JWT_SECRET` is a real secret (32+ bytes) and the `TWILIO_*` values are set.

For the click-to-move test pages in `sneak-app`, add `--env-file test-pages.env` (you still need
`.env`): it turns off
the speed and silent-player checks, which those pages can't satisfy.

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
  game/lifecycle.py       start, end, leave/kick, silent-player watchdog, recovery after a restart
  game/location_checks.py which location readings are refused (mock, too vague, too fast)
  game/modes/             GameMode base class, free_roam, capture_the_flag, zombie, tag
  game/geo.py             haversine distance, play-area check
```

### REST

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/health` | Checks DB connectivity |
| POST | `/auth/phone/start` | `{phone}` (E.164) → texts a 6-digit code. Rate limited per number and per IP. Returns `dev_code` only from the development verifier |
| POST | `/auth/phone/verify` | `{phone, code}` → `{player, token, is_new}`. Signs in, or creates the account. Send a guest token as `Authorization` to keep that guest's player |
| POST | `/players` | `{display_name}` → `{player, token}` (guest account). Development only; 404 in production |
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
| POST | `/games/{id}/leave` | Leave a lobby or a running game. A host who leaves hands over to the earliest joiner |
| POST | `/games/{id}/kick` | `{player_id}`; host only. The player is disconnected and can't rejoin |

Leaving a lobby removes you from the game (you can join again). Leaving or being kicked mid-game
keeps you in `players` with `status: "out"` so the results stay complete, and the mode takes you
out of play: in tag a random player becomes it if it leaves, in capture the flag a carried flag
goes home. The game ends when nobody is left (`everyone_left`), when a running game drops below
the mode's minimum (`not_enough_players`), or when a side has nobody left to play it.

Authenticated routes take `Authorization: Bearer <token>`.

### WebSocket

Connect to `/ws/games/{id}?token=<token>`. Every message is `{"type": ..., "data": {...}}`.

- Client → server: `location.update` `{lat, lng, accuracy?, mocked?}`
- Server → client: `game.state` (on connect; includes `mode_state`, e.g. teams/flags/score;
  `out_of_bounds`, the ids of players outside the play area; `silent`, the ids of players whose
  phones have gone quiet; and `location_min_interval_s`), `player.joined`, `player.left`
  `{player_id, reason: "left" | "kicked", game}`, `player.location`, `player.left_area`
  `{player_id, grace_s}` / `player.returned_to_area` `{player_id}`, `player.went_silent`
  `{player_id, grace_s}` / `player.back` `{player_id}`, `game.started`, `game.ended`
  `{game, result, reason, mode_state}`, `game.event` (mode-specific), `error` `{code, message}`

A location update is accepted only if the game is active and the player hasn't sent one in the
last `LOCATION_MIN_INTERVAL_S` seconds. Leaving the play area isn't blocked: when a player crosses
its edge, everyone gets `player.left_area` or `player.returned_to_area`, and the mode's rules
still apply. A player still outside after the mode's `out_of_bounds_grace_s` (5 s) gets the mode's
penalty via `on_out_of_bounds`: zombie survivors turn, tag runners become it, capture-the-flag
players are tagged, and free roam does nothing. Penalty events carry `reason: "out_of_bounds"`
and `by: null`.

A reading is refused, with an `error` saying why, if the phone marked it as mocked
(`mocked_location`), its accuracy is worse than `MAX_LOCATION_ACCURACY_M` (`poor_accuracy`), or
it is further from the player's last accepted position than anyone could run in the time
between (`too_fast`, `MAX_SPEED_MS`). These stop fake-GPS apps and teleporting, not a modified
app that lies carefully.

A player who sends nothing usable for `SILENT_AFTER_S` (locked phone, closed app, no signal) is
announced with `player.went_silent`, and can't tag or be tagged where they were last seen. Still
quiet `SILENT_GRACE_S` later, they get the mode's penalty via `on_silent` (the same as leaving
the area, with `reason: "silent"`), so going quiet is not a way to hide. A running game nobody
has sent a location to for `ABANDONED_AFTER_S` is ended.

Accepted updates are
kept in memory, passed to the mode, and forwarded to players the mode lets see them. Sends to
each phone run concurrently with a 2 s timeout, so one bad connection can't stall the rest.

### Adding a game mode

Subclass `GameMode` in `game/modes/`, override the hooks you need (`validate_settings`,
`on_start`, `on_location`, `on_out_of_bounds`, `on_silent`, `on_leave`, `visible_to`, `check_win`,
`snapshot`, and `export_state`/`restore_state` so it survives a restart), and register it in
`game/registry.py`. Set `self.teams` in `on_start` to have teams saved on each player.
`game/modes/capture_the_flag.py` is a complete example.

## Running behind a proxy

The limit on sign-in codes per network uses the caller's IP address. Behind a load balancer or
reverse proxy every request arrives from the proxy, so tell uvicorn to trust its
`X-Forwarded-For` header, or all players share one limit:

```sh
uvicorn sneak.main:app --host 0.0.0.0 --forwarded-allow-ips <proxy address>
```

## Known limitations

- Connections and latest positions are in-process memory, so run a single server instance.
  Scaling out needs Postgres + Redis pub/sub.
- After a restart, running games are rebuilt from their saved mode state and their clocks carry
  on, but positions, out-of-bounds countdowns and held contacts start again as phones reconnect.
  A game with no saved state (started before this was added) is ended instead.
- No location history is stored, so there's no post-game replay.
- Tables are created on startup and there are no migrations. Once there's data worth keeping,
  add Alembic before changing the schema (until then, deleting `sneak.db` is fine).
- Lobbies that are never started or closed are kept forever.
- The location checks trust what the phone reports; a modified app can still cheat.

## Open gameplay questions

- Core loop: chase/tag, territory capture, checkpoint race, or something else?
- Roles and teams: assigned by the host, randomly, or by the mode?
- What can each player see of others, and how often (constant, periodic reveals, proximity)?
- How does a game end: time limit, last player standing, score target?
