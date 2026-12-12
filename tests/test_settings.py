"""A server set up for real players must not start with development shortcuts."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sneak.config import Settings, UnsafeSettingsError
from sneak.main import create_app

SECRET = "a-real-secret-that-is-at-least-32-bytes"
TWILIO = {
    "twilio_account_sid": "AC123",
    "twilio_auth_token": "token",
    "twilio_verify_service_sid": "VA123",
}


def settings(tmp_path: Path, **overrides: str) -> Settings:
    return Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        **overrides,  # type: ignore[arg-type]
    )


def test_production_is_the_default() -> None:
    assert Settings(_env_file=None).environment == "production"


def test_refuses_to_start_with_the_default_secret(tmp_path: Path) -> None:
    app = create_app(settings(tmp_path, **TWILIO))
    with pytest.raises(UnsafeSettingsError, match="JWT_SECRET"), TestClient(app):
        pass


def test_refuses_to_start_with_a_short_secret(tmp_path: Path) -> None:
    app = create_app(settings(tmp_path, jwt_secret="too-short", **TWILIO))
    with pytest.raises(UnsafeSettingsError, match="shorter"), TestClient(app):
        pass


def test_refuses_to_start_without_twilio(tmp_path: Path) -> None:
    app = create_app(settings(tmp_path, jwt_secret=SECRET))
    with pytest.raises(UnsafeSettingsError, match="TWILIO"), TestClient(app):
        pass


def test_starts_in_production_when_configured(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path, jwt_secret=SECRET, **TWILIO))) as client:
        assert client.get("/health").status_code == 200


def test_production_has_no_guest_accounts(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path, jwt_secret=SECRET, **TWILIO))) as client:
        assert client.post("/players", json={"display_name": "guest"}).status_code == 404


def test_development_allows_the_shortcuts(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path, environment="development"))) as client:
        started = client.post("/auth/phone/start", json={"phone": "+14155550123"})
        assert started.json()["dev_code"]
