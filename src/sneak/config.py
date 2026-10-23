from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://sneak:sneak@localhost:5433/sneak"
    jwt_secret: str = "dev-secret-change-me"
    jwt_ttl_hours: int = 24 * 30
    location_min_interval_s: float = 1.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
