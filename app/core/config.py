"""Application configuration loaded from environment variables / .env.

All secrets are held as ``SecretStr`` so they never leak into logs or reprs.
"""

from __future__ import annotations

from datetime import time
from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---- Application ----
    app_name: str = "HireVoice"
    environment: Literal["development", "test", "staging", "production"] = "development"
    debug: bool = False
    log_level: str = "INFO"
    api_v1_prefix: str = "/api/v1"
    # Comma-separated in the environment; use ``cors_origin_list`` in code.
    cors_origins: str = "http://localhost:3000"

    # ---- Security ----
    secret_key: SecretStr = SecretStr("change-me")
    access_token_expire_minutes: int = 60
    # Lets anyone create an organization + admin via POST /auth/register.
    # Turn off once your organization exists (scripts/create_admin.py bootstraps instead).
    allow_self_registration: bool = True
    # Comma-separated Host header allowlist ("*" = any). Set your domain in production.
    allowed_hosts: str = "*"
    # Bearer token required to scrape /metrics (required in production).
    metrics_token: SecretStr | None = None
    rate_limit_enabled: bool = True
    rate_limit_login_per_minute: int = 10
    rate_limit_register_per_hour: int = 5

    # ---- PostgreSQL ----
    postgres_user: str = "hirevoice"
    postgres_password: SecretStr = SecretStr("hirevoice_dev_password")
    postgres_db: str = "hirevoice"
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    database_url: str | None = None
    test_database_url: str | None = None
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_echo: bool = False

    # ---- Redis ----
    redis_url: str = "redis://localhost:6379/0"

    # ---- OpenAI (ChatGPT Realtime) ----
    openai_api_key: SecretStr | None = None
    openai_realtime_url: str = "wss://api.openai.com/v1/realtime"
    openai_realtime_model: str = "gpt-realtime"
    openai_realtime_voice: str = "marin"
    openai_transcription_model: str = "gpt-4o-transcribe"
    openai_turn_detection: Literal["server_vad", "semantic_vad"] = "server_vad"
    openai_vad_silence_ms: int = 500
    openai_realtime_reconnect_attempts: int = 2

    # ---- Telephony ----
    # "mock" never dials anybody; "exotel" places real calls.
    telephony_provider: Literal["mock", "exotel"] = "mock"
    # Audio rate requested from Exotel AgentStream (8000/16000/24000). 24000
    # matches OpenAI Realtime PCM exactly, so no resampling is needed.
    exotel_stream_sample_rate: int = 24000  # 8000 | 16000 | 24000 (validated below)
    # Outside production, real (Exotel) calls may ONLY go to these numbers
    # (comma-separated E.164). Protects real candidates while you test with
    # development/trial credentials.
    test_phone_allowlist: str = ""

    # ---- LiveKit ----
    livekit_url: str | None = None
    livekit_api_key: SecretStr | None = None
    livekit_api_secret: SecretStr | None = None

    # ---- Exotel ----
    exotel_account_sid: str | None = None
    exotel_api_key: SecretStr | None = None
    exotel_api_token: SecretStr | None = None
    # api.exotel.com (Singapore cluster) or api.in.exotel.com (Mumbai cluster)
    exotel_subdomain: str = "api.exotel.com"
    exotel_caller_id: str | None = None
    # Public HTTPS base URL Exotel can reach (e.g. https://abc.ngrok.app)
    public_base_url: str | None = None

    # ---- Email (interview confirmations) ----
    # "console": log only (nothing is sent) | "smtp": send through SMTP_HOST.
    email_provider: Literal["console", "smtp"] = "console"
    email_from: str = "HireVoice <no-reply@hirevoice.local>"
    email_reply_to: str | None = None
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"
    # Link to the dashboard included in interviewer emails (defaults to PUBLIC_BASE_URL).
    dashboard_url: str | None = None

    # ---- Calling policy ----
    default_timezone: str = "Asia/Kolkata"
    calling_hours_start: time = time(9, 0)
    calling_hours_end: time = time(20, 0)
    default_max_call_duration_seconds: int = 600
    # A call whose state has not changed for this long past its max duration
    # is considered abandoned by the recovery worker.
    stale_call_grace_seconds: int = 300

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def allowed_host_list(self) -> list[str]:
        return [h.strip() for h in self.allowed_hosts.split(",") if h.strip()] or ["*"]

    @property
    def test_phone_allowlist_set(self) -> set[str]:
        from app.utils.phone import normalize_phone

        out = set()
        for raw in self.test_phone_allowlist.split(","):
            if raw.strip():
                out.add(normalize_phone(raw))
        return out

    @field_validator("exotel_stream_sample_rate")
    @classmethod
    def _sample_rate(cls, v: int) -> int:
        if v not in (8000, 16000, 24000):
            raise ValueError("EXOTEL_STREAM_SAMPLE_RATE must be 8000, 16000 or 24000")
        return v

    @field_validator("database_url", "test_database_url", "public_base_url", "smtp_host", "smtp_username",
                     "email_reply_to", "dashboard_url", mode="before")
    @classmethod
    def _empty_to_none(cls, v: object) -> object:
        return None if isinstance(v, str) and not v.strip() else v

    @model_validator(mode="after")
    def _production_guards(self) -> Settings:
        if self.environment == "production":
            if self.secret_key.get_secret_value() in {"change-me", "change-me-to-a-long-random-string"}:
                raise ValueError("SECRET_KEY must be set to a strong random value in production")
            if self.debug:
                raise ValueError("DEBUG must be false in production")
            if "*" in self.cors_origin_list:
                raise ValueError("CORS_ORIGINS must not contain '*' in production")
            if self.allow_self_registration:
                raise ValueError("ALLOW_SELF_REGISTRATION must be false in production (use scripts/create_admin.py)")
            if not self.metrics_token or len(self.metrics_token.get_secret_value()) < 16:
                raise ValueError("METRICS_TOKEN (16+ chars) is required in production")
            if self.email_provider == "smtp" and (not self.smtp_host or self.smtp_host == "mailpit"):
                raise ValueError("SMTP_HOST must point to a real mail server in production (not the dev Mailpit)")
            if self.telephony_provider == "exotel":
                if not (self.public_base_url or "").startswith("https://"):
                    raise ValueError("PUBLIC_BASE_URL must be an https:// URL in production")
                if not self.openai_api_key or not self.openai_api_key.get_secret_value():
                    raise ValueError("OPENAI_API_KEY is required for real calls")
        if self.calling_hours_start >= self.calling_hours_end:
            raise ValueError("CALLING_HOURS_START must be earlier than CALLING_HOURS_END")
        return self

    @property
    def sqlalchemy_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return (
            f"postgresql+asyncpg://{self.postgres_user}:"
            f"{self.postgres_password.get_secret_value()}@"
            f"{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    def integration_status(self) -> dict[str, bool]:
        """Which external integrations have credentials configured (never the values)."""

        def has(v: SecretStr | str | None) -> bool:
            if isinstance(v, SecretStr):
                return bool(v.get_secret_value().strip())
            return bool(v and v.strip())

        return {
            "openai": has(self.openai_api_key),
            "livekit": all(map(has, (self.livekit_url, self.livekit_api_key, self.livekit_api_secret))),
            "exotel": all(map(has, (self.exotel_account_sid, self.exotel_api_key, self.exotel_api_token))),
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()
