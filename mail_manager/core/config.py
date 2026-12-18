"""Pydantic V2 Configuration Management and Validation.

Loads from .env and system environment variables.
"""

from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
import re
from typing import Any, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from mail_manager.core.security import (
    SecurityError,
    audit_security,
    enforce_file_permissions,
)


class Settings(BaseSettings):
    """Application settings with strong validation and security checks."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    # Core required credentials
    GMAIL_USER: str = Field(..., description="Target Gmail address")
    TELEGRAM_BOT_TOKEN: str = Field(..., description="Telegram Bot API Token")
    TELEGRAM_CHAT_ID: int = Field(..., description="Authorized Telegram Chat ID")
    GEMINI_API_KEY: Optional[str] = Field(None, description="Gemini API Key")

    # File paths
    PROJECT_ROOT: Path = Field(default_factory=lambda: Path.cwd())
    CREDENTIALS_FILE: Path = Field(default=Path("./credentials.json"))
    TOKEN_FILE: Path = Field(default=Path("./token.json"))
    STATE_FILE: Path = Field(default=Path("./data/state.json"))

    # Serverless direct JSON injection
    GMAIL_TOKEN_JSON: Optional[str] = Field(None, description="Raw OAuth token JSON string")
    GMAIL_APP_PASSWORD: Optional[str] = Field(None, description="Google App Password (16 caratteri) per accesso IMAP permanente")

    # Operational toggles
    DRY_RUN: bool = Field(False, description="Enable dry-run simulation mode")
    PORT: int = Field(8080, description="Cloud Run HTTP listen port")
    BOOTSTRAP_DAYS: int = Field(30, description="Days of history to scan during bootstrap")
    SYNC_INTERVAL_MINUTES: int = Field(3, description="Frequency of incremental poll")
    RECURRENCE_THRESHOLD: int = Field(2, ge=1, le=10, description="Numero di ricorrenze per proporre nuova categoria")
    BATCH_MODIFY_LIMIT: int = Field(1000, description="Gmail batchModify item limit")
    PERSONAL_LABEL_NAME: str = Field("Conversazioni Personali", description="Gmail label for private emails")
    LOG_LEVEL: str = Field("INFO", description="Standard logging level")

    # Security policies
    AUTO_FIX_PERMISSIONS: bool = Field(True, description="Automatically enforce chmod 600")
    SECURITY_ENFORCE_OWNERSHIP: bool = Field(True, description="Verify franco:franco ownership")

    # Gemini AI configuration
    GEMINI_MODEL: str = Field("gemini-3.5-flash-lite", description="Modello Gemini per classificazione e sintesi")
    GEMINI_BATCH_SIZE: int = Field(15, ge=1, le=50, description="Numero di email elaborate per batch")
    GEMINI_RATE_LIMIT_DELAY: float = Field(4.1, ge=0.0, description="Secondi minimi tra chiamate consecutive")
    GEMINI_MAX_RETRIES: int = Field(4, ge=0, le=10, description="Tentativi massimi su HTTP 429 prima del fallback")
    GEMINI_TEMPERATURE: float = Field(0.1, ge=0.0, le=1.0, description="Temperatura per inferenza deterministica")

    # Validators
    @field_validator("GMAIL_USER")
    @classmethod
    def validate_gmail_user(cls, v: str) -> str:
        clean = v.strip().lower()
        email_pattern = r"^[\w\.-]+@([\w-]+\.)+[\w-]{2,4}$"
        if not re.match(email_pattern, clean):
            raise ValueError(f"Invalid email address format for GMAIL_USER: '{v}'")
        return clean

    @field_validator("TELEGRAM_BOT_TOKEN")
    @classmethod
    def validate_telegram_token(cls, v: str) -> str:
        clean = v.strip()
        token_pattern = r"^\d+:[A-Za-z0-9_-]+$"
        if not re.match(token_pattern, clean):
            raise ValueError(f"Invalid Telegram bot token format: '{v}'")
        return clean

    @field_validator("TELEGRAM_CHAT_ID")
    @classmethod
    def validate_chat_id(cls, v: int) -> int:
        if v == 0:
            raise ValueError("TELEGRAM_CHAT_ID must be a non-zero integer.")
        return v

    @field_validator("GEMINI_API_KEY", mode="before")
    @classmethod
    def sanitize_api_key(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        s = str(v).strip()
        return s if s else None

    @field_validator("GMAIL_TOKEN_JSON", mode="before")
    @classmethod
    def validate_token_json(cls, v: Any) -> Optional[str]:
        if not v:
            return None
        s = str(v).strip()
        try:
            json.loads(s)
            return s
        except json.JSONDecodeError as err:
            raise ValueError(f"Invalid JSON string in GMAIL_TOKEN_JSON: {err}") from err

    # Path resolution helpers
    def resolve_path(self, path: Path | str) -> Path:
        """Resolve path relative to PROJECT_ROOT if not absolute."""
        p = Path(path)
        if p.is_absolute():
            return p
        return (self.PROJECT_ROOT / p).resolve()

    def get_credentials_path(self) -> Path:
        return self.resolve_path(self.CREDENTIALS_FILE)

    def get_token_path(self) -> Path:
        return self.resolve_path(self.TOKEN_FILE)

    def get_state_path(self) -> Path:
        return self.resolve_path(self.STATE_FILE)

    def get_token_dict(self) -> Optional[dict]:
        """Retrieve token dictionary either from GMAIL_TOKEN_JSON env var

        or from TOKEN_FILE on disk with strict 0o600 enforcement.
        """
        if self.GMAIL_TOKEN_JSON:
            return json.loads(self.GMAIL_TOKEN_JSON)

        token_path = self.get_token_path()
        if token_path.exists():
            enforce_file_permissions(token_path, auto_fix=self.AUTO_FIX_PERMISSIONS)
            with open(token_path, "r", encoding="utf-8") as f:
                return json.load(f)

        return None

    @property
    def is_imap_mode(self) -> bool:
        """Determines if the system is configured to use IMAP with App Password."""
        return bool(self.GMAIL_APP_PASSWORD and self.GMAIL_APP_PASSWORD.strip())

    def validate_security(self) -> None:
        """Run complete security audit against the project environment."""
        env_file = self.PROJECT_ROOT / ".env"
        if env_file.exists():
            enforce_file_permissions(env_file, auto_fix=self.AUTO_FIX_PERMISSIONS)

        summary = audit_security(
            project_root=self.PROJECT_ROOT,
            auto_fix_permissions=self.AUTO_FIX_PERMISSIONS,
        )
        if not summary.passed:
            raise SecurityError(
                f"Security audit failed with {len(summary.errors)} error(s): {'; '.join(summary.errors)}"
            )


@lru_cache(maxsize=1)
def get_settings(validate_sec: bool = False, **overrides) -> Settings:
    """Factory function returning cached application settings."""
    settings = Settings(**overrides)
    if validate_sec:
        settings.validate_security()
    return settings
