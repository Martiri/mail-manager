"""Gmail subsystem: authentication, data models, and API client."""

from mail_manager.gmail.models import EmailMessage, extract_body_text, parse_headers, parse_rfc2822_date
from mail_manager.gmail.auth import GmailAuth, authenticate, GmailAuthError, AuthenticationError, TokenRefreshError, AccountMismatchError
from mail_manager.gmail.client import GmailClient, GmailClientError
from mail_manager.gmail.imap_client import ImapGmailClient, ImapClientError, ImapAuthenticationError

__all__ = [
    "EmailMessage",
    "extract_body_text",
    "parse_headers",
    "parse_rfc2822_date",
    "GmailAuth",
    "authenticate",
    "GmailAuthError",
    "AuthenticationError",
    "TokenRefreshError",
    "AccountMismatchError",
    "GmailClient",
    "GmailClientError",
    "ImapGmailClient",
    "ImapClientError",
    "ImapAuthenticationError",
]
