"""Gmail API v1 client for message fetching, synchronization, and label operations."""

from __future__ import annotations

import logging
from pathlib import Path
import random
import time
from typing import Any, Optional

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import Resource, build
from googleapiclient.errors import HttpError

from mail_manager.gmail.auth import (
    AccountMismatchError,
    authenticate,
)
from mail_manager.gmail.models import (
    EmailMessage,
    extract_body_text,
    parse_headers,
    parse_rfc2822_date,
)

logger = logging.getLogger(__name__)


class GmailClientError(Exception):
    """Base exception for GmailClient API failures."""
    pass


class GmailClient:
    """High-level client for interacting with Gmail API v1."""

    def __init__(
        self,
        credentials: Optional[Credentials] = None,
        service: Optional[Resource] = None,
        user_id: str = "me",
        user_email: Optional[str] = None,
        dry_run: bool = False,
        max_retries: int = 5,
    ) -> None:
        """Initializes GmailClient.

        Args:
            credentials: Active Google OAuth Credentials.
            service: Optional pre-constructed googleapiclient Resource (used for mocking).
            user_id: Target user email or 'me'.
            user_email: Target user email address for identity validation.
            dry_run: If True, mutative operations are logged but not executed.
            max_retries: Maximum attempts for transient HTTP backoff.
        """
        self.user_id = user_id
        self.user_email = user_email or "francesco05.martiri@gmail.com"
        self.dry_run = dry_run
        self.max_retries = max_retries
        self._label_cache: dict[str, str] = {}  # name -> label_id

        if service is not None:
            self.service = service
        elif credentials is not None:
            self.service = build("gmail", "v1", credentials=credentials, cache_discovery=False)
        else:
            self.service = None

    def authenticate(self, credentials_path: Path | str, token_path: Path | str) -> Credentials:
        """Authenticates and initializes the underlying Gmail API Resource.

        Args:
            credentials_path: Path to credentials.json.
            token_path: Path to token.json.

        Returns:
            Authenticated Credentials object.
        """
        creds = authenticate(credentials_file=credentials_path, token_file=token_path)
        self.service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        return creds

    def execute_with_retry(self, request: Any) -> Any:
        """Executes an API request with exponential backoff and jitter for transient errors."""
        for attempt in range(self.max_retries):
            try:
                return request.execute()
            except HttpError as err:
                status = getattr(err.resp, "status", None)
                is_rate_limit = status == 429 or (status == 403 and ("rateLimit" in str(err) or "Quota exceeded" in str(err)))
                is_server_error = status in (500, 502, 503, 504)

                if (is_rate_limit or is_server_error) and attempt < self.max_retries - 1:
                    if is_rate_limit:
                        delay = (10 * (attempt + 1)) + random.uniform(0.5, 2.0)
                    else:
                        delay = (2 ** attempt) + random.uniform(0.1, 1.0)
                    logger.warning(
                        f"Gmail API HTTP {status} transient error (attempt {attempt + 1}/{self.max_retries}). "
                        f"Retrying in {delay:.2f}s... Error: {err}"
                    )
                    time.sleep(delay)
                else:
                    raise

    # Internal alias
    _execute = execute_with_retry

    def get_profile(self) -> dict[str, Any]:
        """Fetches the user profile and current historyId baseline.

        Returns:
            Dict containing 'emailAddress', 'messagesTotal', 'threadsTotal', 'historyId'.
        """
        if not self.service:
            raise GmailClientError("GmailClient is not authenticated. Call authenticate() first.")
        req = self.service.users().getProfile(userId=self.user_id)
        return self._execute(req)

    def verify_account(self, expected_email: Optional[str] = None) -> bool:
        """Verifies that the authenticated mailbox matches expected email address.

        Args:
            expected_email: Expected email. If None, uses self.user_email.

        Returns:
            True if account matches.

        Raises:
            AccountMismatchError: If mailbox email does not match expected_email.
        """
        target = expected_email or self.user_email
        profile = self.get_profile()
        actual_email = profile.get("emailAddress", "")
        if actual_email.lower() != target.lower():
            raise AccountMismatchError(
                f"Authenticated account mismatch: profile email '{actual_email}' "
                f"does not match expected user '{target}'."
            )
        return True

    def get_message(self, message_id: str, format: str = "full") -> Optional[EmailMessage]:
        """Fetches and parses a single email message.

        Args:
            message_id: Gmail message ID.
            format: Gmail API message format ('full' or 'metadata').

        Returns:
            Parsed EmailMessage, or None if message was deleted (HTTP 404).
        """
        if not self.service:
            raise GmailClientError("GmailClient is not authenticated.")

        req = self.service.users().messages().get(
            userId=self.user_id,
            id=message_id,
            format=format,
        )
        try:
            raw_msg = self._execute(req)
            return self._parse_message(raw_msg)
        except HttpError as err:
            if getattr(err.resp, "status", None) == 404:
                logger.debug(f"Message {message_id} not found (deleted by user). Skipping.")
                return None
            raise

    # Alias for test suite compatibility
    get_message_detail = get_message

    def _parse_message(self, raw_msg: dict[str, Any]) -> EmailMessage:
        """Transforms a raw Gmail API message dictionary into an EmailMessage model."""
        msg_id = raw_msg["id"]
        thread_id = raw_msg.get("threadId") or msg_id
        history_id = raw_msg.get("historyId")
        snippet = raw_msg.get("snippet") or ""
        label_ids = raw_msg.get("labelIds") or []
        payload = raw_msg.get("payload") or {}

        headers = parse_headers(payload.get("headers") or [])
        subject = headers.get("Subject") or headers.get("subject") or "(Nessun oggetto)"
        sender = headers.get("From") or headers.get("from") or ""
        recipient = headers.get("To") or headers.get("to") or ""

        date_hdr = headers.get("Date") or headers.get("date")
        internal_date = raw_msg.get("internalDate")
        msg_date = parse_rfc2822_date(date_hdr, internal_date)

        body_text = extract_body_text(payload, snippet=snippet)

        return EmailMessage(
            id=msg_id,
            thread_id=thread_id,
            history_id=history_id,
            sender=sender,
            recipient=recipient,
            subject=subject,
            snippet=snippet,
            body_text=body_text,
            date=msg_date,
            label_ids=label_ids,
            headers=headers,
        )

    def fetch_bootstrap_messages(self, days: int = 30, page_size: int = 100) -> list[EmailMessage]:
        """Fetches all emails received within the last N days for historical bootstrap.

        Args:
            days: Lookback window in days (default: 30).
            page_size: Maximum results per page.

        Returns:
            List of parsed EmailMessage objects.
        """
        if not self.service:
            raise GmailClientError("GmailClient is not authenticated.")

        query = f"newer_than:{days}d"
        logger.info(f"Starting historical bootstrap query with q='{query}'...")

        message_summaries: list[dict[str, str]] = []
        page_token: Optional[str] = None

        while True:
            req = self.service.users().messages().list(
                userId=self.user_id,
                q=query,
                includeSpamTrash=False,
                maxResults=page_size,
                pageToken=page_token,
            )
            response = self._execute(req)
            messages = response.get("messages") or []
            message_summaries.extend(messages)

            page_token = response.get("nextPageToken")
            if not page_token:
                break

        logger.info(f"Discovered {len(message_summaries)} messages in {days}-day window. Fetching contents...")

        parsed_messages: list[EmailMessage] = []
        for summary in message_summaries:
            msg = self.get_message(summary["id"])
            if msg is not None:
                parsed_messages.append(msg)

        logger.info(f"Successfully parsed {len(parsed_messages)} bootstrap messages.")
        return parsed_messages

    def fetch_incremental_messages(
        self,
        last_history_id: Optional[str] = None,
        last_sync_timestamp: Optional[int] = None,
        start_history_id: Optional[str] = None,
    ) -> tuple[list[EmailMessage], str]:
        """Fetches newly arrived messages since last_history_id using users.history.list.

        If history ID is missing or returns 404 (expired), falls back to timestamp querying
        and obtains a fresh baseline historyId.

        Args:
            last_history_id: Previous synchronization history ID.
            last_sync_timestamp: Unix epoch timestamp of last successful sync.
            start_history_id: Alias for last_history_id.

        Returns:
            Tuple of (list_of_new_EmailMessages, latest_history_id).
        """
        if not self.service:
            raise GmailClientError("GmailClient is not authenticated.")

        start_id = start_history_id or last_history_id
        if not start_id:
            logger.info("No last_history_id provided. Fetching baseline profile historyId...")
            profile = self.get_profile()
            return [], str(profile["historyId"])

        new_message_ids: list[str] = []
        seen_ids: set[str] = set()
        page_token: Optional[str] = None
        current_history_id: str = str(start_id)

        try:
            # Check history
            history_req = self.service.users().history()
            # Handle mock list vs list_history
            list_fn = getattr(history_req, "list_history", getattr(history_req, "list", None))
            while True:
                req = list_fn(
                    userId=self.user_id,
                    startHistoryId=start_id,
                    historyTypes=["messageAdded"],
                    pageToken=page_token,
                )
                response = self._execute(req)
                history_records = response.get("history", [])

                for record in history_records:
                    for added in record.get("messagesAdded", []):
                        msg_ref = added.get("message")
                        if msg_ref and "id" in msg_ref and msg_ref["id"] not in seen_ids:
                            seen_ids.add(msg_ref["id"])
                            new_message_ids.append(msg_ref["id"])

                if "historyId" in response:
                    current_history_id = str(response["historyId"])

                page_token = response.get("nextPageToken")
                if not page_token:
                    break

        except HttpError as err:
            if getattr(err.resp, "status", None) == 404:
                logger.warning(
                    f"startHistoryId '{start_id}' expired (HTTP 404). "
                    "Initiating fallback timestamp recovery..."
                )
                return self._recover_history_fallback(last_sync_timestamp)
            raise

        logger.info(f"Discovered {len(new_message_ids)} new messages via History API.")

        messages: list[EmailMessage] = []
        for msg_id in new_message_ids:
            msg = self.get_message(msg_id)
            if msg is not None:
                messages.append(msg)

        return messages, current_history_id

    def _recover_history_fallback(
        self,
        last_sync_timestamp: Optional[int],
    ) -> tuple[list[EmailMessage], str]:
        """Recovers from 404 history expiration using timestamp search."""
        fallback_query = f"after:{last_sync_timestamp}" if last_sync_timestamp else "newer_than:7d"
        logger.info(f"Executing history recovery search with q='{fallback_query}'...")

        messages_meta: list[dict[str, str]] = []
        page_token: Optional[str] = None
        while True:
            req = self.service.users().messages().list(
                userId=self.user_id,
                q=fallback_query,
                includeSpamTrash=False,
                maxResults=100,
                pageToken=page_token,
            )
            response = self._execute(req)
            messages = response.get("messages") or []
            messages_meta.extend(messages)
            page_token = response.get("nextPageToken")
            if not page_token:
                break

        recovered_messages: list[EmailMessage] = []
        for meta in messages_meta:
            mid = meta.get("id") if isinstance(meta, dict) else None
            if mid:
                msg = self.get_message(mid)
                if msg is not None:
                    recovered_messages.append(msg)

        profile = self.get_profile()
        fresh_history_id = str(profile["historyId"])
        logger.info(
            f"Recovery complete. Recovered {len(recovered_messages)} messages. "
            f"New baseline historyId: {fresh_history_id}"
        )
        return recovered_messages, fresh_history_id

    def get_or_create_label(self, label_name: str) -> str:
        """Finds or creates a Gmail user label, returning its immutable ID.

        Utilizes an in-memory cache to eliminate redundant API requests.

        Args:
            label_name: Display name of the label (e.g. 'Conversazioni Personali').

        Returns:
            The Gmail label ID string.
        """
        if not self.service:
            raise GmailClientError("GmailClient is not authenticated.")

        if label_name in self._label_cache:
            return self._label_cache[label_name]

        # 1. Check existing labels
        labels_res = self.service.users().labels()
        list_fn = getattr(labels_res, "list_labels", getattr(labels_res, "list", None))
        req = list_fn(userId=self.user_id)
        resp = self._execute(req)
        for lbl in resp.get("labels", []):
            self._label_cache[lbl["name"]] = lbl["id"]

        if label_name in self._label_cache:
            return self._label_cache[label_name]

        # 2. In dry-run mode, simulate creation
        if self.dry_run:
            simulated_id = f"Label_Simulated_{random.randint(1000, 9999)}"
            logger.info(f"[DRY RUN] Would create label '{label_name}'. Assigned {simulated_id}")
            self._label_cache[label_name] = simulated_id
            return simulated_id

        # 3. Create label
        body = {
            "name": label_name,
            "labelListVisibility": "labelShow",
            "messageListVisibility": "show",
        }
        create_req = self.service.users().labels().create(userId=self.user_id, body=body)
        try:
            created = self._execute(create_req)
            label_id = created["id"]
            self._label_cache[label_name] = label_id
            logger.info(f"Created label '{label_name}' with ID '{label_id}'")
            return label_id
        except HttpError as err:
            if getattr(err.resp, "status", None) == 409:
                logger.info(f"Label '{label_name}' created concurrently. Refreshing list...")
                refresh_resp = self._execute(list_fn(userId=self.user_id))
                for lbl in refresh_resp.get("labels", []):
                    self._label_cache[lbl["name"]] = lbl["id"]
                if label_name in self._label_cache:
                    return self._label_cache[label_name]
            raise

    # Interface alias
    create_label_if_missing = get_or_create_label

    def apply_personal_label(
        self,
        message_id: str,
        label_name: str = "Conversazioni Personali",
    ) -> None:
        """Applies the personal conversation label to a message while leaving UNREAD intact.

        Args:
            message_id: Target Gmail message ID.
            label_name: Name of label to apply (default: 'Conversazioni Personali').
        """
        if not self.service:
            raise GmailClientError("GmailClient is not authenticated.")

        label_id = self.get_or_create_label(label_name)

        if self.dry_run:
            logger.info(f"[DRY RUN] Would apply label '{label_name}' ({label_id}) to message {message_id}")
            return

        body = {"addLabelIds": [label_id]}
        req = self.service.users().messages().modify(userId=self.user_id, id=message_id, body=body)
        try:
            self._execute(req)
            logger.debug(f"Applied label '{label_name}' to message {message_id}")
        except HttpError as err:
            if getattr(err.resp, "status", None) == 404:
                logger.warning(f"Could not apply label to message {message_id}: not found (deleted).")
                return
            raise

    def mark_as_read_batch(self, message_ids: list[str], chunk_size: int = 1000) -> None:
        """Removes the UNREAD label from a list of messages using batchModify.

        Automatically chunks large lists to stay within Gmail's 1,000 ID limit per request.

        Args:
            message_ids: List of Gmail message IDs to mark as read.
            chunk_size: Maximum messages per API request (max 1000).
        """
        if not self.service:
            raise GmailClientError("GmailClient is not authenticated.")

        if not message_ids:
            return

        safe_chunk_size = min(max(1, chunk_size), 1000)
        chunks = [
            message_ids[i : i + safe_chunk_size]
            for i in range(0, len(message_ids), safe_chunk_size)
        ]

        logger.info(f"Marking {len(message_ids)} messages as read in {len(chunks)} batchModify chunk(s)...")

        for idx, chunk in enumerate(chunks, start=1):
            if self.dry_run:
                sample = chunk[:3]
                logger.info(
                    f"[DRY RUN] Chunk {idx}/{len(chunks)}: Would remove 'UNREAD' from {len(chunk)} messages "
                    f"(sample: {sample}...)"
                )
                continue

            body = {
                "ids": chunk,
                "removeLabelIds": ["UNREAD"],
            }
            req = self.service.users().messages().batchModify(userId=self.user_id, body=body)
            self._execute(req)
            logger.info(f"Chunk {idx}/{len(chunks)}: Successfully removed 'UNREAD' from {len(chunk)} messages.")

    def archive_and_label_batch(
        self,
        message_ids: list[str],
        label_name: str = "Promozioni & Sconti",
        chunk_size: int = 1000,
    ) -> None:
        """Removes UNREAD and INBOX and applies destination label in batchModify."""
        if not self.service:
            raise GmailClientError("GmailClient is not authenticated.")

        if not message_ids:
            return

        target_label_id = self.get_or_create_label(label_name)
        safe_chunk_size = min(max(1, chunk_size), 1000)
        chunks = [
            message_ids[i : i + safe_chunk_size]
            for i in range(0, len(message_ids), safe_chunk_size)
        ]

        logger.info(
            "Archiving and labeling %d messages into '%s' in %d chunk(s)...",
            len(message_ids),
            label_name,
            len(chunks),
        )

        for idx, chunk in enumerate(chunks, start=1):
            if self.dry_run:
                logger.info(
                    "[DRY RUN] Chunk %d/%d: Would archive & label %d messages into '%s'",
                    idx,
                    len(chunks),
                    len(chunk),
                    label_name,
                )
                continue

            body = {
                "ids": chunk,
                "addLabelIds": [target_label_id],
                "removeLabelIds": ["UNREAD", "INBOX"],
            }
            req = self.service.users().messages().batchModify(userId=self.user_id, body=body)
            self._execute(req)
            logger.info(
                "Chunk %d/%d: Archived & labeled %d messages into '%s'.",
                idx,
                len(chunks),
                len(chunk),
                label_name,
            )

    # Backward compatibility alias
    archive_and_label_promotions_batch = archive_and_label_batch

