"""Application configuration loaded from environment variables."""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class LLMProvider(StrEnum):
    """Supported model API families."""

    OPENAI = "openai"
    CODEX = "codex"
    ANTHROPIC = "anthropic"
    GEMINI = "gemini"
    OPENAI_COMPATIBLE = "openai_compatible"


class Settings(BaseSettings):
    """Runtime settings for the API, GitHub, and model providers."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "Maintainer-Copilot"
    environment: Literal["development", "test", "staging", "production"] = "development"
    host: str = "0.0.0.0"
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: str = "INFO"

    github_webhook_secret: SecretStr
    github_token: SecretStr | None = None
    github_api_url: str = "https://api.github.com"
    github_user_agent: str = "Maintainer-Copilot/0.1.0"
    github_bot_login: str | None = None
    webhook_max_body_bytes: int = Field(default=2_000_000, ge=65_536, le=20_000_000)
    pr_max_files: int = Field(default=100, ge=1, le=1_000)

    llm_primary_provider: LLMProvider = LLMProvider.OPENAI
    llm_fallback_provider: LLMProvider | None = None
    llm_timeout_seconds: float = Field(default=45.0, gt=0, le=300)
    llm_max_retries: int = Field(default=2, ge=0, le=8)
    llm_retry_base_delay_seconds: float = Field(default=0.75, ge=0, le=30)
    llm_temperature: float = Field(default=0.1, ge=0, le=2)
    llm_max_tokens: int = Field(default=4096, ge=128, le=32768)
    pr_diff_max_characters: int = Field(default=45000, ge=5000, le=250000)

    openai_api_key: SecretStr | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"

    codex_api_key: SecretStr | None = None
    codex_base_url: str = "https://api.openai.com/v1"
    codex_model: str = "gpt-4o-mini"

    anthropic_api_key: SecretStr | None = None
    anthropic_base_url: str = "https://api.anthropic.com"
    anthropic_model: str = "claude-3-5-sonnet-latest"

    google_api_key: SecretStr | None = None
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    gemini_model: str = "gemini-1.5-flash"

    openai_compatible_api_key: SecretStr | None = None
    openai_compatible_base_url: str = "http://localhost:8000/v1"
    openai_compatible_model: str = "Qwen/Qwen2.5-7B-Instruct"

    @field_validator(
        "github_api_url",
        "openai_base_url",
        "codex_base_url",
        "anthropic_base_url",
        "gemini_base_url",
        "openai_compatible_base_url",
    )
    @classmethod
    def validate_http_url(cls, value: str) -> str:
        """Reject malformed or non-HTTP provider endpoints early."""

        parsed = urlparse(value.strip().rstrip("/"))
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"Expected an absolute HTTP(S) URL, got: {value!r}")
        return value.strip().rstrip("/")

    @field_validator("github_webhook_secret")
    @classmethod
    def validate_webhook_secret(cls, value: SecretStr) -> SecretStr:
        """Ensure webhook verification cannot be accidentally disabled."""

        if not value.get_secret_value().strip():
            raise ValueError("GITHUB_WEBHOOK_SECRET must not be empty")
        return value

    @field_validator("log_level")
    @classmethod
    def normalize_log_level(cls, value: str) -> str:
        normalized = value.strip().upper()
        allowed = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}
        if normalized not in allowed:
            raise ValueError(f"LOG_LEVEL must be one of: {', '.join(sorted(allowed))}")
        return normalized

    @staticmethod
    def _secret_value(value: SecretStr | None) -> str | None:
        if value is None:
            return None
        secret = value.get_secret_value().strip()
        return secret or None

    def provider_api_key(self, provider: LLMProvider) -> str | None:
        """Return a provider key without exposing SecretStr objects to adapters."""

        values = {
            LLMProvider.OPENAI: self.openai_api_key,
            LLMProvider.CODEX: self.codex_api_key or self.openai_api_key,
            LLMProvider.ANTHROPIC: self.anthropic_api_key,
            LLMProvider.GEMINI: self.google_api_key,
            LLMProvider.OPENAI_COMPATIBLE: self.openai_compatible_api_key,
        }
        return self._secret_value(values[provider])

    def provider_model(self, provider: LLMProvider) -> str:
        """Return the configured model name for a provider."""

        values = {
            LLMProvider.OPENAI: self.openai_model,
            LLMProvider.CODEX: self.codex_model,
            LLMProvider.ANTHROPIC: self.anthropic_model,
            LLMProvider.GEMINI: self.gemini_model,
            LLMProvider.OPENAI_COMPATIBLE: self.openai_compatible_model,
        }
        return values[provider]

    def provider_base_url(self, provider: LLMProvider) -> str:
        """Return the configured API root for a provider."""

        values = {
            LLMProvider.OPENAI: self.openai_base_url,
            LLMProvider.CODEX: self.codex_base_url,
            LLMProvider.ANTHROPIC: self.anthropic_base_url,
            LLMProvider.GEMINI: self.gemini_base_url,
            LLMProvider.OPENAI_COMPATIBLE: self.openai_compatible_base_url,
        }
        return values[provider]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Create one immutable-in-practice settings object per process."""

    return Settings()
