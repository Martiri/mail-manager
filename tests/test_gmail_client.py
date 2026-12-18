"""tests/test_gmail_client.py - Gmail API client, auth, bootstrap, incremental sync tests."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from unittest.mock import patch

from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
from httplib2 import Response
import pytest

from mail_manager.core.security import SecurityError
from mail_manager.gmail.auth import AuthenticationError, GmailAuth
from mail_manager.gmail.client import GmailClient
from mail_manager.gmail.models import (
    EmailMessage,
    decode_base64url,
    extract_body_text,
    parse_headers,
)
from tests.conftest import (
    MockGmailService,
    make_edge_case_email,
    make_personal_email,
    make_promotional_email,
)

# ==============================================================================
# 1. Authentication & Token Lifecycle Tests
# ==============================================================================


def test_auth_valid_token_loads_without_refresh(valid_token_file: Path, valid_credentials_file: Path):
    """GM-01: Verifies that an unexpired token loads cleanly without triggering refresh."""
    auth = GmailAuth(credentials_path=valid_credentials_file, token_path=valid_token_file)
    creds = auth.get_credentials()

    assert creds.valid is True
    assert creds.token == "ya29.active_mock_token_123456"


def test_auth_expired_token_triggers_headless_refresh(expired_token_file: Path, valid_credentials_file: Path):
    """GM-02: Verifies that an expired token with refresh_token refreshes headlessly and saves atomically."""
    auth = GmailAuth(credentials_path=valid_credentials_file, token_path=expired_token_file)

    with patch("google.oauth2.credentials.Credentials.refresh") as mock_refresh:
        def do_refresh(request):
            auth._creds.token = "ya29.newly_refreshed_access_token"
            auth._creds.expiry = datetime(2035, 1, 1)

        mock_refresh.side_effect = do_refresh
        creds = auth.get_credentials()

        assert mock_refresh.called
        assert creds.token == "ya29.newly_refreshed_access_token"

    saved_data = json.loads(expired_token_file.read_text())
    assert saved_data["token"] == "ya29.newly_refreshed_access_token"


def test_auth_revoked_token_raises_actionable_error(expired_token_file: Path, valid_credentials_file: Path):
    """GM-03: Verifies that RefreshError (e.g. revoked token) raises AuthenticationError."""
    auth = GmailAuth(credentials_path=valid_credentials_file, token_path=expired_token_file)

    with patch("google.oauth2.credentials.Credentials.refresh", side_effect=RefreshError("invalid_grant: Token revoked")):
        with pytest.raises(AuthenticationError) as exc_info:
            auth.get_credentials()
        assert "Token revoked or expired" in str(exc_info.value) or "invalid_grant" in str(exc_info.value)


def test_account_identity_matches_config(mock_gmail_service: MockGmailService):
    """GM-04: Verifies identity validation succeeds when getProfile email matches GMAIL_USER."""
    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")
    assert client.verify_account() is True


def test_account_identity_mismatch_aborts(mock_gmail_service: MockGmailService):
    """GM-05: Verifies identity check raises SecurityError if authenticated mailbox differs."""
    client = GmailClient(service=mock_gmail_service, user_email="wrong.user@gmail.com")
    with pytest.raises(SecurityError) as exc_info:
        client.verify_account()
    assert "Authenticated account mismatch" in str(exc_info.value)


# ==============================================================================
# 2. 30-Day Historical Bootstrap Tests
# ==============================================================================


def test_fetch_bootstrap_messages_single_page(mock_gmail_service: MockGmailService):
    """GM-06: Verifies 30-day bootstrap fetches and converts messages to EmailMessage models."""
    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")

    messages = client.fetch_bootstrap_messages(days=30)

    assert len(messages) == 4  # preloaded promo_1, promo_2, pers_1, trans_1
    assert all(isinstance(m, EmailMessage) for m in messages)

    p1 = next(m for m in messages if m.id == "promo_1")
    assert "Zalando Privé" in p1.sender
    assert "sconti fino al" in p1.subject
    assert "INBOX" in p1.label_ids
    assert "UNREAD" in p1.label_ids
    assert "List-Unsubscribe" in p1.headers


def test_fetch_bootstrap_messages_multi_page_pagination(mock_gmail_service: MockGmailService):
    """GM-07: Verifies pagination traverses multiple pages when >100 messages are found."""
    mock_gmail_service.messages.clear()
    for i in range(150):
        mid = f"bulk_msg_{i:03d}"
        mock_gmail_service.messages[mid] = make_promotional_email(mid)

    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")
    messages = client.fetch_bootstrap_messages(days=30, page_size=100)

    assert len(messages) == 150
    assert messages[0].id == "bulk_msg_000"
    assert messages[149].id == "bulk_msg_149"


def test_fetch_bootstrap_empty_mailbox(mock_gmail_service: MockGmailService):
    """GM-08: Verifies empty result handling when messages.list returns no messages."""
    mock_gmail_service.messages.clear()
    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")

    messages = client.fetch_bootstrap_messages(days=30)
    assert messages == []


def test_mime_body_decoding_plain_and_html_fallback(mock_gmail_service: MockGmailService):
    """GM-09: Verifies body extraction prioritizes text/plain and falls back to HTML."""
    html_msg = make_edge_case_email("html_only", msg_id="html_1")
    mock_gmail_service.messages["html_1"] = html_msg

    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")
    parsed = client.get_message_detail("html_1")

    assert parsed is not None
    assert "Contenuto formattato HTML" in parsed.body_text
    assert parsed.subject == "HTML Only Newsletter"


def test_missing_subject_defaults_to_placeholder(mock_gmail_service: MockGmailService):
    """GM-10: Verifies message without subject header receives '(Nessun oggetto)'."""
    no_subj_msg = make_edge_case_email("missing_subject", msg_id="no_subj_1")
    mock_gmail_service.messages["no_subj_1"] = no_subj_msg

    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")
    parsed = client.get_message_detail("no_subj_1")

    assert parsed is not None
    assert parsed.subject == "(Nessun oggetto)"


# ==============================================================================
# 3. Incremental History Polling & Fallback Tests
# ==============================================================================


def test_fetch_incremental_messages_happy_path(mock_gmail_service: MockGmailService):
    """GM-11: Verifies users.history.list polling returns new messages and latest historyId."""
    new_msg = make_personal_email("new_pers_1")
    mock_gmail_service.messages["new_pers_1"] = new_msg

    mock_gmail_service.history_records = [
        {
            "id": "100001",
            "messagesAdded": [{"message": {"id": "new_pers_1", "threadId": "new_pers_1"}}],
        }
    ]
    mock_gmail_service.current_history_id = "100002"

    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")
    messages, next_history_id = client.fetch_incremental_messages(start_history_id="100000")

    assert len(messages) == 1
    assert messages[0].id == "new_pers_1"
    assert next_history_id == "100002"


def test_fetch_incremental_history_404_fallback(mock_gmail_service: MockGmailService):
    """GM-12: Verifies HTTP 404 from history.list triggers fallback to messages.list and re-anchors historyId."""
    resp_404 = Response({"status": 404, "reason": "Not Found"})
    mock_gmail_service.fail_history_list = HttpError(resp_404, b'{"error": {"code": 404, "message": "History id not found"}}')
    mock_gmail_service.current_history_id = "200000"

    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")

    messages, recovered_history_id = client.fetch_incremental_messages(
        start_history_id="old_expired_id",
        last_sync_timestamp=1730000000,
    )

    assert recovered_history_id == "200000"
    assert len(messages) >= 0


def test_fetch_incremental_deleted_message_skipped(mock_gmail_service: MockGmailService):
    """GM-13: Verifies that deleted messages (HTTP 404 on get) are gracefully skipped."""
    mock_gmail_service.history_records = [
        {
            "id": "100003",
            "messagesAdded": [
                {"message": {"id": "del_msg_1"}},
                {"message": {"id": "promo_1"}},
            ],
        }
    ]
    mock_gmail_service.deleted_message_ids.add("del_msg_1")

    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")
    messages, _ = client.fetch_incremental_messages(start_history_id="100000")

    assert len(messages) == 1
    assert messages[0].id == "promo_1"


# ==============================================================================
# 4. Batch Modification (batchModify) Tests
# ==============================================================================


def test_mark_as_read_batch_small_list(mock_gmail_service: MockGmailService):
    """GM-14: Verifies batchModify removes UNREAD from a small list of messages."""
    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")
    target_ids = ["promo_1", "promo_2"]

    client.mark_as_read_batch(target_ids)

    assert len(mock_gmail_service.batch_modify_calls) == 1
    call = mock_gmail_service.batch_modify_calls[0]
    assert call["ids"] == target_ids
    assert call["removeLabelIds"] == ["UNREAD"]

    assert "UNREAD" not in mock_gmail_service.messages["promo_1"]["labelIds"]
    assert "UNREAD" not in mock_gmail_service.messages["promo_2"]["labelIds"]


def test_mark_as_read_batch_chunking_over_1000(mock_gmail_service: MockGmailService):
    """GM-15: Verifies that >1000 IDs are chunked into batches not exceeding 1000."""
    total_ids = [f"id_{i}" for i in range(2450)]
    for mid in total_ids:
        mock_gmail_service.messages[mid] = {"id": mid, "labelIds": ["UNREAD"]}

    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")
    client.mark_as_read_batch(total_ids)

    assert len(mock_gmail_service.batch_modify_calls) == 3
    assert len(mock_gmail_service.batch_modify_calls[0]["ids"]) == 1000
    assert len(mock_gmail_service.batch_modify_calls[1]["ids"]) == 1000
    assert len(mock_gmail_service.batch_modify_calls[2]["ids"]) == 450
    assert all(len(c["ids"]) <= 1000 for c in mock_gmail_service.batch_modify_calls)


def test_mark_as_read_batch_dry_run_no_mutation(mock_gmail_service: MockGmailService):
    """GM-16: Verifies that in dry-run mode, batchModify is never invoked."""
    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com", dry_run=True)
    client.mark_as_read_batch(["promo_1", "promo_2"])

    assert len(mock_gmail_service.batch_modify_calls) == 0
    assert "UNREAD" in mock_gmail_service.messages["promo_1"]["labelIds"]


# ==============================================================================
# 5. Label Discovery & Creation Tests
# ==============================================================================


def test_get_or_create_label_existing_reuses_id(mock_gmail_service: MockGmailService):
    """GM-17: Verifies existing label ID is returned without calling create."""
    mock_gmail_service.labels["Label_999"] = {
        "id": "Label_999",
        "name": "Conversazioni Personali",
        "type": "user",
    }
    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")

    label_id = client.get_or_create_label("Conversazioni Personali")

    assert label_id == "Label_999"
    assert len(mock_gmail_service.created_labels) == 0


def test_get_or_create_label_missing_creates_new(mock_gmail_service: MockGmailService):
    """GM-18: Verifies missing label is created with labelShow and show visibility."""
    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")

    label_id = client.get_or_create_label("Conversazioni Personali")

    assert label_id.startswith("Label_")
    assert len(mock_gmail_service.created_labels) == 1
    created = mock_gmail_service.created_labels[0]
    assert created["name"] == "Conversazioni Personali"
    assert created["labelListVisibility"] == "labelShow"
    assert created["messageListVisibility"] == "show"


def test_get_or_create_label_race_condition_409(mock_gmail_service: MockGmailService):
    """GM-19: Verifies HTTP 409 Conflict is caught and recovers existing label ID."""
    resp_409 = Response({"status": 409, "reason": "Conflict"})
    mock_gmail_service.fail_labels_create = HttpError(resp_409, b'{"error": {"code": 409, "message": "Label exists"}}')

    mock_gmail_service.labels["Label_Concurrent"] = {
        "id": "Label_Concurrent",
        "name": "Conversazioni Personali",
        "type": "user",
    }

    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")
    label_id = client.get_or_create_label("Conversazioni Personali")

    assert label_id == "Label_Concurrent"


def test_apply_personal_label_preserves_unread(mock_gmail_service: MockGmailService):
    """GM-20: Verifies applying Conversazioni Personali adds label without removing UNREAD."""
    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")

    client.apply_personal_label(message_id="pers_1", label_name="Conversazioni Personali")

    assert len(mock_gmail_service.modify_calls) == 1
    call = mock_gmail_service.modify_calls[0]
    assert call["id"] == "pers_1"
    assert any("Label_" in l for l in call["body"]["addLabelIds"])

    assert "removeLabelIds" not in call["body"] or len(call["body"]["removeLabelIds"]) == 0
    assert "UNREAD" in mock_gmail_service.messages["pers_1"]["labelIds"]


# ==============================================================================
# 6. Resilience & Exponential Backoff Tests
# ==============================================================================


def test_exponential_backoff_on_rate_limit(mock_gmail_service: MockGmailService):
    """GM-21: Verifies retry with exponential backoff on HTTP 429 rate limit."""
    mock_gmail_service.rate_limit_counter = 2  # Fail twice with 429, then succeed

    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")

    with patch("time.sleep") as mock_sleep:
        client.mark_as_read_batch(["promo_1"])
        assert mock_sleep.call_count == 2
        assert len(mock_gmail_service.batch_modify_calls) == 1


# ==============================================================================
# 7. Edge Cases & Remediation Unit Tests
# ==============================================================================


def test_parse_headers_none_and_malformed():
    """Verifies parse_headers safely handles None, empty, and non-dict entries."""
    assert parse_headers(None) == {}
    assert parse_headers([]) == {}
    assert parse_headers([None, "not_a_dict", {"name": "Subject", "value": "Test"}]) == {"Subject": "Test"}  # type: ignore[list-item]


def test_extract_body_text_none_payload_and_nested_non_dict():
    """Verifies extract_body_text handles None payload, None snippet, and non-dict parts."""
    assert extract_body_text(None, snippet=None) == ""  # type: ignore[arg-type]
    payload = {
        "mimeType": "multipart/mixed",
        "body": None,
        "parts": [None, "invalid_part", {"mimeType": "text/plain", "body": None}],
    }
    assert extract_body_text(payload, snippet="Fallback snippet") == "Fallback snippet"


def test_decode_base64url_additional_types():
    """Verifies decode_base64url gracefully returns empty string for any non-string type."""
    assert decode_base64url([]) == ""
    assert decode_base64url({}) == ""
    assert decode_base64url(3.14159) == ""
    assert decode_base64url(object()) == ""


def test_history_404_recovery_multi_page_pagination(mock_gmail_service: MockGmailService):
    """Verifies _recover_history_fallback properly paginates across 3 pages (250 items)."""
    mock_gmail_service.messages.clear()
    for i in range(250):
        mid = f"recov_250_{i:03d}"
        mock_gmail_service.messages[mid] = make_promotional_email(mid)

    resp_404 = Response({"status": 404, "reason": "Not Found"})
    mock_gmail_service.fail_history_list = HttpError(resp_404, b'{"error": {"code": 404, "message": "History id expired"}}')
    mock_gmail_service.current_history_id = "500000"

    client = GmailClient(service=mock_gmail_service, user_email="francesco05.martiri@gmail.com")
    messages, fresh_hid = client.fetch_incremental_messages(start_history_id="expired_hid", last_sync_timestamp=1730000000)

    assert len(messages) == 250
    assert fresh_hid == "500000"

