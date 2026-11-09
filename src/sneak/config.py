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


@lru_cache
def get_settings() -> Settings:
    return Settings()
