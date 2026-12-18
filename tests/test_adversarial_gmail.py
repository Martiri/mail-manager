"""tests/test_adversarial_gmail.py - Empirical Adversarial Stress Test Suite for GmailClient.

Targeting Milestone 1 GmailClient implementation:
1. Chunking boundaries for batchModify (0, 1000, 1001, 2500 IDs, safe chunk limits).
2. Malformed Base64URL payloads (corrupted padding, illegal chars, binary data, None/missing fields).
3. Label creation race condition (HTTP 409 Conflict concurrency, case sensitivity).
4. History list HTTP 404 expiration recovery (pagination completeness, re-anchoring).
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from googleapiclient.errors import HttpError
from httplib2 import Response
import pytest

from mail_manager.gmail.client import GmailClient
from mail_manager.gmail.models import (
    EmailMessage,
    decode_base64url,
    extract_body_text,
    parse_headers,
    parse_rfc2822_date,
)
from tests.conftest import (
    MockGmailService,
    build_gmail_api_message,
    make_promotional_email,
)


# ==============================================================================
# Suite 1: batchModify Chunking Boundary Stress Tests
# ==============================================================================


def test_batch_modify_boundary_zero_ids(mock_gmail_service: MockGmailService):
    """ADV-01: Exactly 0 IDs passed to mark_as_read_batch.
    Must return immediately without executing any API calls.
    """
    client = GmailClient(service=mock_gmail_service)
    client.mark_as_read_batch([])
    assert len(mock_gmail_service.batch_modify_calls) == 0


def test_batch_modify_boundary_exactly_1000_ids(mock_gmail_service: MockGmailService):
    """ADV-02: Exactly 1000 IDs passed to mark_as_read_batch.
    Must execute exactly 1 batchModify request with 1000 IDs (maximum allowed by Gmail API).
    """
    total_ids = [f"id_1000_{i:04d}" for i in range(1000)]
    for mid in total_ids:
        mock_gmail_service.messages[mid] = {"id": mid, "labelIds": ["UNREAD"]}

    client = GmailClient(service=mock_gmail_service)
    client.mark_as_read_batch(total_ids)

    assert len(mock_gmail_service.batch_modify_calls) == 1
    call = mock_gmail_service.batch_modify_calls[0]
    assert len(call["ids"]) == 1000
    assert call["removeLabelIds"] == ["UNREAD"]
    # Verify all messages were updated
    assert all("UNREAD" not in mock_gmail_service.messages[mid]["labelIds"] for mid in total_ids)


def test_batch_modify_boundary_1001_ids(mock_gmail_service: MockGmailService):
    """ADV-03: Boundary 1001 IDs (1000 + 1).
    Must split into exactly 2 chunks: chunk 0 with 1000 IDs, chunk 1 with 1 ID.
    Neither call may exceed 1000 IDs (which would trigger HTTP 400 Bad Request).
    """
    total_ids = [f"id_1001_{i:04d}" for i in range(1001)]
    for mid in total_ids:
        mock_gmail_service.messages[mid] = {"id": mid, "labelIds": ["UNREAD"]}

    client = GmailClient(service=mock_gmail_service)
    client.mark_as_read_batch(total_ids)

    assert len(mock_gmail_service.batch_modify_calls) == 2
    assert len(mock_gmail_service.batch_modify_calls[0]["ids"]) == 1000
    assert len(mock_gmail_service.batch_modify_calls[1]["ids"]) == 1
    assert all("UNREAD" not in mock_gmail_service.messages[mid]["labelIds"] for mid in total_ids)


def test_batch_modify_boundary_2500_ids(mock_gmail_service: MockGmailService):
    """ADV-04: Boundary 2500 IDs.
    Must split into exactly 3 chunks: [1000, 1000, 500].
    """
    total_ids = [f"id_2500_{i:04d}" for i in range(2500)]
    for mid in total_ids:
        mock_gmail_service.messages[mid] = {"id": mid, "labelIds": ["UNREAD"]}

    client = GmailClient(service=mock_gmail_service)
    client.mark_as_read_batch(total_ids)

    assert len(mock_gmail_service.batch_modify_calls) == 3
    assert len(mock_gmail_service.batch_modify_calls[0]["ids"]) == 1000
    assert len(mock_gmail_service.batch_modify_calls[1]["ids"]) == 1000
    assert len(mock_gmail_service.batch_modify_calls[2]["ids"]) == 500
    assert all("UNREAD" not in mock_gmail_service.messages[mid]["labelIds"] for mid in total_ids)


def test_batch_modify_safe_chunk_size_clamping(mock_gmail_service: MockGmailService):
    """ADV-05: chunk_size argument must clamp defensively between 1 and 1000.
    - chunk_size > 1000 must be clamped to 1000.
    - chunk_size <= 0 must be clamped to 1.
    """
    client = GmailClient(service=mock_gmail_service)

    # Test clamping from above (> 1000)
    mock_gmail_service.batch_modify_calls.clear()
    ids_1500 = [f"id_clamped_{i}" for i in range(1500)]
    client.mark_as_read_batch(ids_1500, chunk_size=5000)
    assert len(mock_gmail_service.batch_modify_calls) == 2
    assert len(mock_gmail_service.batch_modify_calls[0]["ids"]) == 1000
    assert len(mock_gmail_service.batch_modify_calls[1]["ids"]) == 500

    # Test clamping from below (<= 0)
    mock_gmail_service.batch_modify_calls.clear()
    ids_3 = ["a", "b", "c"]
    client.mark_as_read_batch(ids_3, chunk_size=0)
    assert len(mock_gmail_service.batch_modify_calls) == 3
    assert all(len(c["ids"]) == 1 for c in mock_gmail_service.batch_modify_calls)


# ==============================================================================
# Suite 2: Malformed Base64URL & Payload Edge Cases
# ==============================================================================


def test_decode_base64url_corrupt_padding_and_illegal_lengths():
    """ADV-06: Base64URL decoder must handle corrupt padding and illegal lengths without throwing."""
    # Length 1 cannot be a valid base64 quantum
    assert decode_base64url("A") == ""
    # Corrupt excessive padding
    res = decode_base64url("===bad===")
    assert isinstance(res, str)
    # Empty string
    assert decode_base64url("") == ""
    # Valid unpadded string
    assert decode_base64url("aGVsbG8") == "hello"


def test_decode_base64url_invalid_and_unicode_characters():
    """ADV-07: Base64URL decoder must handle non-ascii and invalid characters without crashing."""
    assert decode_base64url("!@#$%^&*()") == ""
    assert decode_base64url("Test with emoji \U0001f600") == ""


def test_decode_base64url_non_string_input_resilience():
    """ADV-07b: Base64URL decoder must safely handle non-string inputs (int, bytes, float)
    without crashing with unhandled TypeError.
    """
    assert decode_base64url(12345) == ""  # type: ignore[arg-type]
    assert decode_base64url(b"bytes_input") == ""  # type: ignore[arg-type]
    assert decode_base64url(None) == ""


def test_decode_base64url_raw_binary_with_replacement():
    """ADV-08: Base64URL decoder with raw non-UTF-8 binary bytes must replace invalid bytes."""
    # Binary sequence containing invalid UTF-8 bytes: 0xFF, 0xFE, 0x00, 0x80
    raw_binary = b"\xff\xfe\x00\x80Hello"
    b64_str = base64.urlsafe_b64encode(raw_binary).decode("ascii")
    decoded = decode_base64url(b64_str)
    assert "Hello" in decoded
    assert "\ufffd" in decoded


def test_extract_body_text_robustness_on_none_body_part():
    """ADV-09: extract_body_text must NOT crash when a MIME part has 'body': None.
    In real Gmail API responses, container multipart nodes or malformed messages
    can contain 'body': None or omit 'data'.
    """
    payload = {
        "mimeType": "multipart/alternative",
        "body": None,
        "parts": [
            {
                "mimeType": "text/plain",
                "body": None,  # Explicitly None
            },
            {
                "mimeType": "text/html",
                "body": {"data": base64.urlsafe_b64encode(b"<b>Fallback HTML</b>").decode("ascii")},
            },
        ],
    }
    # This should safely fallback to HTML or snippet without AttributeError
    body = extract_body_text(payload, snippet="Snippet fallback")
    assert "Fallback HTML" in body


def test_extract_body_text_robustness_on_none_parts_field():
    """ADV-10: extract_body_text must NOT crash when payload contains 'parts': None.
    Gmail API parts key may be None instead of list.
    """
    payload = {
        "mimeType": "text/plain",
        "body": {"data": base64.urlsafe_b64encode(b"Direct body").decode("ascii")},
        "parts": None,  # Explicitly None
    }
    body = extract_body_text(payload, snippet="Snippet")
    assert body == "Direct body"


def test_parse_message_robustness_on_missing_or_none_fields():
    """ADV-11: _parse_message must handle raw messages with None values in snippet, labelIds, or headers."""
    client = GmailClient()

    raw_msg_none_snippet = {
        "id": "msg_adv_1",
        "threadId": "thread_adv_1",
        "snippet": None,  # Explicitly None
        "labelIds": None,  # Explicitly None
        "payload": {
            "headers": None,  # Explicitly None
            "body": None,
        },
    }

    parsed = client._parse_message(raw_msg_none_snippet)
    assert parsed.id == "msg_adv_1"
    assert parsed.snippet == "" or parsed.snippet is not None
    assert isinstance(parsed.label_ids, list)
    assert isinstance(parsed.headers, dict)
    assert parsed.subject == "(Nessun oggetto)"


# ==============================================================================
# Suite 3: Label Creation Race Condition (HTTP 409 Conflict)
# ==============================================================================


def test_label_creation_409_concurrency_resolution(mock_gmail_service: MockGmailService):
    """ADV-12: Verifies that HTTP 409 Conflict during label creation triggers list refresh
    and returns existing label ID.
    """
    resp_409 = Response({"status": 409, "reason": "Conflict"})
    mock_gmail_service.fail_labels_create = HttpError(resp_409, b'{"error": {"code": 409, "message": "Label exists"}}')

    mock_gmail_service.labels["Label_Adv_Race"] = {
        "id": "Label_Adv_Race",
        "name": "Conversazioni Personali",
        "type": "user",
    }

    client = GmailClient(service=mock_gmail_service)
    label_id = client.get_or_create_label("Conversazioni Personali")
    assert label_id == "Label_Adv_Race"


def test_label_creation_409_unresolved_reraises_httperror(mock_gmail_service: MockGmailService):
    """ADV-13: Verifies that if 409 Conflict occurs but the label cannot be found even after
    refreshing the list, HttpError is re-raised.
    """
    resp_409 = Response({"status": 409, "reason": "Conflict"})
    mock_gmail_service.fail_labels_create = HttpError(resp_409, b'{"error": {"code": 409, "message": "Label exists"}}')

    client = GmailClient(service=mock_gmail_service)
    with pytest.raises(HttpError) as exc_info:
        client.get_or_create_label("Unknown Concurrent Label")

    assert exc_info.value.resp.status == 409


def test_apply_personal_label_with_409_race_integration(mock_gmail_service: MockGmailService):
    """ADV-14: Full integration: apply_personal_label survives 409 race on label creation,
    resolves label, and applies it to message while preserving UNREAD.
    """
    mock_gmail_service.messages["msg_pers_race"] = {
        "id": "msg_pers_race",
        "labelIds": ["INBOX", "UNREAD"],
    }
    resp_409 = Response({"status": 409, "reason": "Conflict"})
    mock_gmail_service.fail_labels_create = HttpError(resp_409, b'{"error": {"code": 409, "message": "Label exists"}}')
    mock_gmail_service.labels["Label_Pers_Concurrent"] = {
        "id": "Label_Pers_Concurrent",
        "name": "Conversazioni Personali",
        "type": "user",
    }

    client = GmailClient(service=mock_gmail_service)
    client.apply_personal_label("msg_pers_race", label_name="Conversazioni Personali")

    assert len(mock_gmail_service.modify_calls) == 1
    call = mock_gmail_service.modify_calls[0]
    assert call["id"] == "msg_pers_race"
    assert "Label_Pers_Concurrent" in call["body"]["addLabelIds"]
    assert "UNREAD" in mock_gmail_service.messages["msg_pers_race"]["labelIds"]


# ==============================================================================
# Suite 4: History List HTTP 404 Expiration & Recovery
# ==============================================================================


def test_history_404_recovery_with_timestamp(mock_gmail_service: MockGmailService):
    """ADV-15: History 404 triggers timestamp fallback using 'after:<timestamp>'."""
    resp_404 = Response({"status": 404, "reason": "Not Found"})
    mock_gmail_service.fail_history_list = HttpError(resp_404, b'{"error": {"code": 404, "message": "History id expired"}}')
    mock_gmail_service.current_history_id = "300001"

    client = GmailClient(service=mock_gmail_service)
    messages, new_hid = client.fetch_incremental_messages(
        start_history_id="expired_123",
        last_sync_timestamp=1730383200,
    )

    assert new_hid == "300001"
    assert isinstance(messages, list)


def test_history_404_recovery_without_timestamp(mock_gmail_service: MockGmailService):
    """ADV-16: History 404 triggers default fallback using 'newer_than:7d' when timestamp is None."""
    resp_404 = Response({"status": 404, "reason": "Not Found"})
    mock_gmail_service.fail_history_list = HttpError(resp_404, b'{"error": {"code": 404, "message": "History id expired"}}')
    mock_gmail_service.current_history_id = "300002"

    client = GmailClient(service=mock_gmail_service)
    messages, new_hid = client.fetch_incremental_messages(
        start_history_id="expired_123",
        last_sync_timestamp=None,
    )

    assert new_hid == "300002"
    assert isinstance(messages, list)


def test_history_404_recovery_pagination_exhaustion(mock_gmail_service: MockGmailService):
    """ADV-17: Stress test for history recovery with >100 messages.
    If 150 messages arrived during the expiration gap, all 150 MUST be recovered,
    not prematurely truncated at 100 messages.
    """
    mock_gmail_service.messages.clear()
    for i in range(150):
        mid = f"recov_msg_{i:03d}"
        mock_gmail_service.messages[mid] = make_promotional_email(mid)

    resp_404 = Response({"status": 404, "reason": "Not Found"})
    mock_gmail_service.fail_history_list = HttpError(resp_404, b'{"error": {"code": 404, "message": "History id expired"}}')
    mock_gmail_service.current_history_id = "300050"

    client = GmailClient(service=mock_gmail_service)
    messages, new_hid = client.fetch_incremental_messages(
        start_history_id="expired_999",
        last_sync_timestamp=1730383200,
    )

    # If recovery does not paginate, only 100 messages are returned and 50 are lost forever!
    assert len(messages) == 150, (
        f"DATA LOSS DEFECT: Only recovered {len(messages)} messages out of 150! "
        "_recover_history_fallback lacks pagination support."
    )
    assert new_hid == "300050"
