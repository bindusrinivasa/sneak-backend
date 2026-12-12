from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from sneak.api import games, health, modes, phone_sign_in, players
from sneak.config import Settings, UnsafeSettingsError, get_settings
from sneak.db import make_engine, make_sessionmaker
from sneak.game.lifecycle import GameContext, recover_running_games
from sneak.models import Base
from sneak.phone_verification import SendLimiter, make_verifier
from sneak.realtime import game_socket
from sneak.realtime.manager import ConnectionManager


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        problems = settings.production_problems()
        if problems:
            raise UnsafeSettingsError(
                "Refusing to start: "
                + "; ".join(problems)
                + ". Fix these in .env, or set ENVIRONMENT=development for local work."
            )
        engine = make_engine(settings.database_url)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        app.state.sessionmaker = make_sessionmaker(engine)
        app.state.games = GameContext(app.state.manager, app.state.sessionmaker, settings)
        await recover_running_games(app.state.games)
        yield
        app.state.manager.close()
        await engine.dispose()

    app = FastAPI(title="Sneak", lifespan=lifespan)
    app.state.settings = settings
    app.state.manager = ConnectionManager()
    app.state.phone_verifier = make_verifier(settings)
    app.state.send_limiter = SendLimiter(settings)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(health.router)
    app.include_router(phone_sign_in.router)
    app.include_router(players.router)
    app.include_router(games.router)
    app.include_router(modes.router)
    app.include_router(game_socket.router)
    return app


app = create_app()
