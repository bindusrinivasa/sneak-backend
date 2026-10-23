from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from sneak.api import games, health, players
from sneak.config import Settings, get_settings
from sneak.db import make_engine, make_sessionmaker
from sneak.models import Base
from sneak.realtime import game_socket
from sneak.realtime.manager import ConnectionManager


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        engine = make_engine(settings.database_url)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        app.state.sessionmaker = make_sessionmaker(engine)
        yield
        await engine.dispose()

    app = FastAPI(title="Sneak", lifespan=lifespan)
    app.state.settings = settings
    app.state.manager = ConnectionManager()

    app.include_router(health.router)
    app.include_router(players.router)
    app.include_router(games.router)
    app.include_router(game_socket.router)
    return app


app = create_app()
