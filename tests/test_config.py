"""tests/test_config.py - Configuration loading and Pydantic validation tests."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import ValidationError
import pytest

from mail_manager.core.config import Settings


def test_settings_load_from_dict(tmp_path: Path):
    """Verifies that valid settings load and validate properly."""
    settings = Settings(
        _env_file=None,
        GMAIL_USER="francesco05.martiri@gmail.com",
        TELEGRAM_BOT_TOKEN="123456789:ABCDefGhIjKlMnOpQrStUvWxYz",
        TELEGRAM_CHAT_ID=234474143,
        PROJECT_ROOT=tmp_path,
    )
    assert settings.GMAIL_USER == "francesco05.martiri@gmail.com"
    assert settings.TELEGRAM_CHAT_ID == 234474143
    assert settings.get_credentials_path() == tmp_path / "credentials.json"
    assert settings.get_token_path() == tmp_path / "token.json"
    assert settings.get_state_path() == tmp_path / "data/state.json"
    assert settings.GEMINI_MODEL == "gemini-3.5-flash-lite"
    assert settings.SYNC_INTERVAL_MINUTES == 3
    assert settings.RECURRENCE_THRESHOLD == 2


def test_settings_email_validation():
    """Verifies invalid email format raises ValidationError."""
    with pytest.raises(ValidationError):
        Settings(
            GMAIL_USER="invalid-email-string",
            TELEGRAM_BOT_TOKEN="123456789:ABCDefGhIjKlMnOpQrStUvWxYz",
            TELEGRAM_CHAT_ID=234474143,
        )


def test_settings_telegram_token_validation():
    """Verifies malformed Telegram bot token raises ValidationError."""
    with pytest.raises(ValidationError):
        Settings(
            GMAIL_USER="francesco05.martiri@gmail.com",
            TELEGRAM_BOT_TOKEN="malformed_token_without_colon",
            TELEGRAM_CHAT_ID=234474143,
        )


def test_settings_chat_id_validation():
    """Verifies zero chat ID raises ValidationError."""
    with pytest.raises(ValidationError):
        Settings(
            GMAIL_USER="francesco05.martiri@gmail.com",
            TELEGRAM_BOT_TOKEN="123456789:ABCDefGhIjKlMnOpQrStUvWxYz",
            TELEGRAM_CHAT_ID=0,
        )


def test_settings_raw_token_json_validation():
    """Verifies valid and invalid GMAIL_TOKEN_JSON string handling."""
    valid_json = json.dumps({"token": "abc", "refresh_token": "def"})
    settings = Settings(
        _env_file=None,
        GMAIL_USER="francesco05.martiri@gmail.com",
        TELEGRAM_BOT_TOKEN="123456789:ABCDefGhIjKlMnOpQrStUvWxYz",
        TELEGRAM_CHAT_ID=234474143,
        GMAIL_TOKEN_JSON=valid_json,
    )
    assert settings.get_token_dict() == {"token": "abc", "refresh_token": "def"}

    with pytest.raises(ValidationError):
        Settings(
            GMAIL_USER="francesco05.martiri@gmail.com",
            TELEGRAM_BOT_TOKEN="123456789:ABCDefGhIjKlMnOpQrStUvWxYz",
            TELEGRAM_CHAT_ID=234474143,
            GMAIL_TOKEN_JSON="not-a-valid-json",
        )
