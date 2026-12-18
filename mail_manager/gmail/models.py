"""Data models for Gmail messages and synchronization results."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import email.utils
from html.parser import HTMLParser
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field


class HTMLTextExtractor(HTMLParser):
    """Simple, robust HTML stripper to convert HTML email bodies into plain text."""

    def __init__(self) -> None:
        super().__init__()
        self._fragments: list[str] = []

    def handle_data(self, data: str) -> None:
        self._fragments.append(data)

    def get_text(self) -> str:
        raw_text = "".join(self._fragments)
        return " ".join(raw_text.split())


class EmailMessage(BaseModel):
    """Canonical representation of an email message extracted from Gmail API."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    id: str = Field(..., description="Unique Gmail message ID.")
    thread_id: str = Field(..., description="Gmail thread ID.")
    history_id: Optional[str] = Field(None, description="History ID associated with the message.")
    sender: str = Field(..., description="Sender display name and email (From header).")
    recipient: str = Field(..., description="Recipient email (To header).")
    subject: str = Field(..., description="Email subject line.")
    snippet: str = Field(..., description="Gmail generated snippet excerpt.")
    body_text: str = Field(..., description="Extracted plaintext body content.")
    date: datetime = Field(..., description="Message creation/received timestamp in UTC.")
    label_ids: list[str] = Field(default_factory=list, description="List of Gmail label IDs applied.")
    headers: dict[str, str] = Field(default_factory=dict, description="Normalized RFC 2822 headers.")


def decode_base64url(data: Any) -> str:
    """Safely decode RFC 4648 base64url encoded string with missing padding handling.

    Args:
        data: Base64URL encoded string.

    Returns:
        Decoded UTF-8 string with invalid characters safely replaced.
    """
    if not isinstance(data, str) or not data:
        return ""
    try:
        padded = data + "=" * (-len(data) % 4)
        raw_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
        return raw_bytes.decode("utf-8", errors="replace")
    except Exception:
        return ""


def extract_body_text(payload: Optional[dict[str, Any]], snippet: str = "", max_chars: int = 2000) -> str:
    """Recursively walks Gmail MIME payload parts to extract plain text body.

    Priority order:
    1. text/plain part(s)
    2. text/html part(s) stripped of HTML tags
    3. Gmail snippet fallback

    Args:
        payload: The 'payload' dictionary from a Gmail messages.get response.
        snippet: Pre-computed Gmail snippet string.
        max_chars: Maximum character length for extracted body (to stay within AI prompt budgets).

    Returns:
        Sanitized plaintext string.
    """
    plain_texts: list[str] = []
    html_texts: list[str] = []

    def _walk(part: Optional[dict[str, Any]]) -> None:
        if not part or not isinstance(part, dict):
            return
        mime_type = (part.get("mimeType") or "").lower()
        body_dict = part.get("body") or {}
        data = body_dict.get("data") if isinstance(body_dict, dict) else None

        if mime_type == "text/plain" and data:
            decoded = decode_base64url(data)
            if decoded:
                plain_texts.append(decoded)
        elif mime_type == "text/html" and data:
            decoded = decode_base64url(data)
            if decoded:
                html_texts.append(decoded)

        for subpart in (part.get("parts") or []):
            _walk(subpart)

    if payload and isinstance(payload, dict):
        _walk(payload)

    if plain_texts:
        combined = "\n".join(plain_texts).strip()
    elif html_texts:
        parser = HTMLTextExtractor()
        parser.feed("\n".join(html_texts))
        combined = parser.get_text().strip()
    else:
        combined = (snippet or "").strip()

    if len(combined) > max_chars:
        return combined[:max_chars] + "... [troncato]"
    return combined


def parse_rfc2822_date(date_str: Optional[str], internal_date_ms: Optional[str] = None) -> datetime:
    """Parses RFC 2822 Date header string, falling back to Gmail internalDate epoch milliseconds.

    Args:
        date_str: Value of 'Date' header.
        internal_date_ms: Value of 'internalDate' field (epoch ms string).

    Returns:
        Timezone-aware datetime in UTC.
    """
    if date_str:
        try:
            dt = email.utils.parsedate_to_datetime(date_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            pass

    if internal_date_ms:
        try:
            epoch_sec = int(internal_date_ms) / 1000.0
            return datetime.fromtimestamp(epoch_sec, tz=timezone.utc)
        except Exception:
            pass

    return datetime.now(timezone.utc)


def parse_headers(header_list: Optional[list[dict[str, str]]]) -> dict[str, str]:
    """Converts Gmail payload header list to a clean dictionary.

    Args:
        header_list: List of dicts with 'name' and 'value'.

    Returns:
        Dictionary mapping header names to values.
    """
    headers: dict[str, str] = {}
    for item in (header_list or []):
        if not item or not isinstance(item, dict):
            continue
        name = item.get("name")
        value = item.get("value", "")
        if name:
            headers[name] = value
    return headers
