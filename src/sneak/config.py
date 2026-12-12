from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_JWT_SECRET = "dev-only-secret-change-me-in-production"
MIN_JWT_SECRET_BYTES = 32  # HS256


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # "production" unless told otherwise, so a server set up without a `.env` refuses to start
    # (see `production_problems`) instead of running with the shortcuts development allows.
    environment: Literal["development", "production"] = "production"
    database_url: str = "sqlite+aiosqlite:///./sneak.db"
    jwt_secret: str = DEFAULT_JWT_SECRET
    jwt_ttl_hours: int = 24 * 30
    location_min_interval_s: float = 1.0
    # Location readings less accurate than this (meters) are refused: too vague to play on.
    max_location_accuracy_m: float = 50.0
    # Fastest a player may move between two readings (m/s; 12 is a world-class sprint). Anything
    # faster is a GPS jump or a faked location and is refused. 0 turns the check off.
    max_speed_ms: float = 12.0
    # A player who sends no usable location for `silent_after_s` is flagged to everyone, and
    # gets the mode's penalty `silent_grace_s` later. 0 turns the check off.
    silent_after_s: float = 15.0
    silent_grace_s: float = 30.0
    # A running game nobody has sent a location to for this long is ended.
    abandoned_after_s: float = 900.0
    # How often running games are checked for silent players.
    watchdog_interval_s: float = 1.0
    # Browser origins allowed to call the REST API (e.g. the sneak-app test page).
    cors_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]

    # Phone sign-in. With all three Twilio values set, codes go out by SMS through Twilio Verify.
    # Without them, a development verifier logs each code and returns it to the app instead.
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_verify_service_sid: str = ""
    phone_code_ttl_s: int = 600
    phone_code_max_attempts: int = 5
    phone_resend_after_s: int = 30
    phone_codes_per_hour: int = 5
    phone_codes_per_ip_per_hour: int = 20

    @property
    def uses_twilio(self) -> bool:
        return bool(
            self.twilio_account_sid and self.twilio_auth_token and self.twilio_verify_service_sid
        )

    def production_problems(self) -> list[str]:
        """What makes these settings unsafe for real players. Empty in development."""
        if self.environment != "production":
            return []
        problems = []
        if self.jwt_secret == DEFAULT_JWT_SECRET:
            problems.append("JWT_SECRET is the built-in default, so anyone could forge tokens")
        elif len(self.jwt_secret.encode()) < MIN_JWT_SECRET_BYTES:
            problems.append(f"JWT_SECRET is shorter than {MIN_JWT_SECRET_BYTES} bytes")
        if not self.uses_twilio:
            problems.append(
                "the TWILIO_* settings are missing, so sign-in codes would be handed to "
                "whoever asks instead of texted"
            )
        return problems


class UnsafeSettingsError(RuntimeError):
    pass


@lru_cache
def get_settings() -> Settings:
    return Settings()
