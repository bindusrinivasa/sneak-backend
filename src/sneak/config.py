from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite+aiosqlite:///./sneak.db"
    jwt_secret: str = "dev-only-secret-change-me-in-production"  # HS256 needs >= 32 bytes
    jwt_ttl_hours: int = 24 * 30
    location_min_interval_s: float = 1.0
    # Browser origins allowed to call the REST API (e.g. the sneak-app test page).
    cors_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]


@lru_cache
def get_settings() -> Settings:
    return Settings()
