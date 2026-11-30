from __future__ import annotations

from datetime import time

import pytest
from pydantic import ValidationError

from app.core.config import Settings


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real credentials in the environment must not influence these tests."""
    import os

    for key in list(os.environ):
        if key.startswith(("OPENAI_", "LIVEKIT_", "EXOTEL_", "POSTGRES_", "CALLING_HOURS_")) or key in {
            "DATABASE_URL", "SECRET_KEY", "CORS_ORIGINS", "DEBUG",
        }:
            monkeypatch.delenv(key, raising=False)


def make(**kw) -> Settings:
    # _env_file=None: ignore any local .env so tests are deterministic.
    return Settings(_env_file=None, **kw)


def test_database_url_built_from_parts() -> None:
    s = make(
        database_url=None,
        postgres_user="u",
        postgres_password="p",
        postgres_host="h",
        postgres_port=6543,
        postgres_db="d",
    )
    assert s.sqlalchemy_database_url == "postgresql+asyncpg://u:p@h:6543/d"


def test_explicit_database_url_wins() -> None:
    s = make(database_url="postgresql+asyncpg://x:y@z:1/w")
    assert s.sqlalchemy_database_url == "postgresql+asyncpg://x:y@z:1/w"


def test_cors_origins_comma_separated() -> None:
    s = make(cors_origins="http://a.com, http://b.com")
    assert s.cors_origin_list == ["http://a.com", "http://b.com"]


def test_production_rejects_default_secret() -> None:
    with pytest.raises(ValidationError, match="SECRET_KEY"):
        make(environment="production")


def test_production_rejects_wildcard_cors() -> None:
    with pytest.raises(ValidationError, match="CORS"):
        make(environment="production", secret_key="x" * 64, cors_origins="*")


def test_calling_hours_must_be_ordered() -> None:
    with pytest.raises(ValidationError, match="CALLING_HOURS"):
        make(calling_hours_start=time(21, 0), calling_hours_end=time(9, 0))


def test_secrets_not_in_repr_and_integration_status_is_boolean() -> None:
    s = make(openai_api_key="sk-supersecret", exotel_account_sid="sid", exotel_api_key="k", exotel_api_token="t")
    assert "sk-supersecret" not in repr(s)
    status = s.integration_status()
    assert status == {"openai": True, "livekit": False, "exotel": True}


def test_sample_rate_from_environment_string(monkeypatch) -> None:
    """Values from .env arrive as strings ("24000"); they must be accepted."""
    monkeypatch.setenv("EXOTEL_STREAM_SAMPLE_RATE", "16000")
    assert make().exotel_stream_sample_rate == 16000
    monkeypatch.setenv("EXOTEL_STREAM_SAMPLE_RATE", "11025")
    with pytest.raises(ValidationError, match="EXOTEL_STREAM_SAMPLE_RATE"):
        make()


def test_empty_secrets_count_as_unconfigured() -> None:
    s = make(openai_api_key="", livekit_url="wss://x", livekit_api_key="k", livekit_api_secret="")
    assert s.integration_status() == {"openai": False, "livekit": False, "exotel": False}
