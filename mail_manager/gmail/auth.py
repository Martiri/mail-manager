"""OAuth 2.0 authentication and token management for Gmail API."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Optional

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from mail_manager.core.security import (
    SecurityError,
    enforce_file_permissions,
    secure_write_text,
)

logger = logging.getLogger(__name__)

GMAIL_SCOPES: list[str] = ["https://www.googleapis.com/auth/gmail.modify"]


class GmailAuthError(Exception):
    """Base exception for Gmail authentication failures."""
    pass


# Alias for test suite compatibility
AuthenticationError = GmailAuthError


class CredentialsNotFoundError(GmailAuthError):
    """Raised when OAuth credentials or token files cannot be found."""
    pass


class TokenRefreshError(GmailAuthError):
    """Raised when refreshing an expired OAuth access token fails."""
    pass


class AccountMismatchError(GmailAuthError, SecurityError):
    """Raised when authenticated mailbox does not match configured target user."""
    pass


def save_token_atomic(token_path: Path | str, creds: Credentials) -> None:
    """Atomically writes OAuth credentials to disk with strict POSIX 0o600 permissions.

    Args:
        token_path: Destination path for token.json.
        creds: Google OAuth Credentials instance.
    """
    path = Path(token_path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    secure_write_text(path, creds.to_json())
    logger.debug(f"Saved credentials atomically to {path} with permissions 0o600")


def load_token_from_env() -> Optional[Credentials]:
    """Attempts to load OAuth credentials from the GMAIL_TOKEN_JSON environment variable.

    Returns:
        Credentials instance if env var exists and is valid, None otherwise.
    """
    raw_json = os.getenv("GMAIL_TOKEN_JSON")
    if not raw_json:
        return None

    try:
        data = json.loads(raw_json)
        return Credentials.from_authorized_user_info(data, scopes=GMAIL_SCOPES)
    except Exception as err:
        logger.warning(f"Failed to load credentials from GMAIL_TOKEN_JSON: {err}")
        return None


def refresh_credentials(creds: Credentials, token_path: Optional[Path | str] = None) -> Credentials:
    """Refreshes expired credentials using the refresh_token.

    Args:
        creds: Credentials instance to refresh.
        token_path: Optional path to persist refreshed tokens with 0o600 permissions.

    Returns:
        Refreshed Credentials instance.

    Raises:
        TokenRefreshError: If the refresh token was revoked or has expired.
    """
    if creds.valid:
        return creds

    if not creds.refresh_token:
        raise TokenRefreshError("Credentials expired and no refresh_token is available.")

    try:
        creds.refresh(Request())
        logger.info("Successfully refreshed Gmail OAuth access token headless.")
        if token_path:
            save_token_atomic(token_path, creds)
        return creds
    except RefreshError as err:
        logger.error(f"Failed to refresh OAuth token: {err}")
        raise TokenRefreshError(
            f"Token revoked or expired: {err}. If the OAuth Consent Screen is in 'Testing' mode, "
            "tokens expire after 7 days. Ensure status is set to 'In Production' or run "
            "local re-authentication with 'main.py --bootstrap'."
        ) from err


class GmailAuth:
    """Authentication manager class handling token lifecycle and interactive setup."""

    def __init__(
        self,
        credentials_path: Path | str,
        token_path: Path | str,
        scopes: Optional[list[str]] = None,
    ) -> None:
        self.credentials_path = Path(credentials_path)
        self.token_path = Path(token_path)
        self.scopes = scopes or GMAIL_SCOPES
        self._creds: Optional[Credentials] = None

    def get_credentials(self) -> Credentials:
        """Loads valid credentials from environment, token file, or starts browser flow."""
        # 1. Environment variable injection
        env_creds = load_token_from_env()
        if env_creds:
            self._creds = env_creds
            if not self._creds.valid:
                self._creds = refresh_credentials(self._creds, token_path=None)
            return self._creds

        # 2. Local token file on disk
        if self.token_path.exists():
            enforce_file_permissions(self.token_path, auto_fix=True)
            try:
                self._creds = Credentials.from_authorized_user_file(
                    str(self.token_path),
                    scopes=self.scopes,
                )
            except Exception as err:
                logger.warning(
                    f"Existing token at {self.token_path} could not be parsed: {err}. Re-authenticating."
                )
                self._creds = None

            if self._creds is not None:
                if not self._creds.valid:
                    self._creds = refresh_credentials(self._creds, token_path=self.token_path)
                return self._creds

        # 3. Local InstalledAppFlow
        if not self.credentials_path.exists():
            raise CredentialsNotFoundError(
                f"Client credentials file not found at {self.credentials_path}. Download OAuth 2.0 Client ID "
                "(Desktop Application) from Google Cloud Console and save it as credentials.json."
            )

        enforce_file_permissions(self.credentials_path, auto_fix=True)
        logger.info("Starting local interactive OAuth 2.0 InstalledAppFlow...")
        flow = InstalledAppFlow.from_client_secrets_file(
            str(self.credentials_path),
            scopes=self.scopes,
        )
        self._creds = flow.run_local_server(
            port=0,
            prompt="consent",
            access_type="offline",
        )
        save_token_atomic(self.token_path, self._creds)
        return self._creds


def authenticate(
    credentials_file: Path | str,
    token_file: Path | str,
    scopes: Optional[list[str]] = None,
) -> Credentials:
    """Convenience functional wrapper for GmailAuth.get_credentials()."""
    auth = GmailAuth(credentials_path=credentials_file, token_path=token_file, scopes=scopes)
    return auth.get_credentials()
