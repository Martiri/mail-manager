"""Comprehensive Unit and Integration Tests for Telegram Category Callback Architecture."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from mail_manager.ai.discovery import (
    ApprovedCategoriesRegistry,
    CategoryApprovalRequest,
    CategoryDiscoveryTracker,
    ClusterStatus,
)
from mail_manager.ai.models import EmergingPatternProposal
from mail_manager.core.config import Settings
from mail_manager.core.security import SecurityError
from mail_manager.gmail.models import EmailMessage
from mail_manager.telegram.callback import (
    ACTION_APPROVE,
    ACTION_REJECT,
    MAX_CALLBACK_DATA_BYTES,
    build_category_approval_keyboard,
    build_category_approval_keyboard_from_request,
    decode_callback_data,
    encode_callback_data,
    handle_callback_query,
    process_telegram_callback_update,
    resolve_slug,
    verify_callback_user,
)

AUTH_USER_ID: int = 234474143
ATTACKER_USER_ID: int = 999999999


@pytest.fixture
def test_settings(monkeypatch) -> Settings:
    """Configures application settings with known test values."""
    monkeypatch.setenv("GMAIL_USER", "francesco05.martiri@gmail.com")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:ABCdefGHIjklMNOpqrSTUvwxYZ")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(AUTH_USER_ID))
    monkeypatch.setenv("GEMINI_API_KEY", "mock-test-key")
    return Settings()


@pytest.fixture
def active_tracker(temp_data_dir: Path) -> CategoryDiscoveryTracker:
    """Prepares a tracker populated with candidate clusters."""
    state_file = temp_data_dir / "clusters.json"
    registry_file = temp_data_dir / "approved.json"
    registry = ApprovedCategoriesRegistry(registry_file=registry_file)
    tracker = CategoryDiscoveryTracker(state_file=state_file, registry=registry)

    # Ingest 3 emails to create a PROPOSED cluster
    proposal = EmergingPatternProposal(
        category_slug="viaggi_hotel",
        proposed_label_name="Viaggi e Hotel",
        description="Conferme prenotazioni voli ed hotel",
        sample_subject="Volo Roma-Madrid",
    )
    for i in range(1, 4):
        msg = EmailMessage(
            id=f"msg_travel_{i}",
            thread_id=f"th_{i}",
            sender="Booking <booking@test.com>",
            recipient="francesco05.martiri@gmail.com",
            subject=f"Prenotazione {i}",
            snippet="Dettagli prenotazione",
            body_text="Testo volo",
            date=datetime.now(timezone.utc),
            label_ids=["INBOX"],
            headers={},
        )
        tracker.process_proposal(msg, proposal)

    return tracker


# =====================================================================
# 1. 64-BYTE CALLBACK DATA SAFETY & ENCODING/DECODING TESTS
# =====================================================================

def test_encode_callback_data_short_slug():
    """Short slugs format as direct cat:app:<slug> within 64 bytes."""
    data = encode_callback_data(ACTION_APPROVE, "receipts_invoices")
    assert data == "cat:app:receipts_invoices"
    assert len(data.encode("utf-8")) <= MAX_CALLBACK_DATA_BYTES


def test_encode_callback_data_exact_boundary():
    """56-byte ASCII slug produces exactly 64-byte callback_data."""
    slug_56 = "a" * 56
    data = encode_callback_data(ACTION_APPROVE, slug_56)
    assert data == f"cat:app:{slug_56}"
    assert len(data.encode("utf-8")) == 64


def test_encode_callback_data_long_slug_triggers_hashing():
    """Slugs exceeding direct length limit trigger SHA-256 fallback <= 34 bytes."""
    long_slug = "super_long_thematic_cluster_slug_exceeding_telegram_sixty_four_byte_limit"
    data = encode_callback_data(ACTION_APPROVE, long_slug)
    assert data.startswith("cat:app:h:")
    assert len(data.encode("utf-8")) <= MAX_CALLBACK_DATA_BYTES

    # Check hash token
    expected_hash = hashlib.sha256(long_slug.encode("utf-8")).hexdigest()[:24]
    assert data == f"cat:app:h:{expected_hash}"


def test_encode_callback_data_utf8_multibyte():
    """Multi-byte characters properly trigger hash fallback based on byte length."""
    # 20 emojis (each 4 bytes = 80 bytes)
    emoji_slug = "✈️" * 20
    data = encode_callback_data(ACTION_APPROVE, emoji_slug)
    assert data.startswith("cat:app:h:")
    assert len(data.encode("utf-8")) <= MAX_CALLBACK_DATA_BYTES


def test_encode_callback_data_invalid_action():
    """Invalid action raises ValueError."""
    with pytest.raises(ValueError, match="Unsupported callback action"):
        encode_callback_data("invalid_action", "my_slug")


def test_encode_callback_data_empty_slug():
    """Empty slug raises ValueError."""
    with pytest.raises(ValueError, match="category_slug cannot be empty"):
        encode_callback_data(ACTION_APPROVE, "")


def test_decode_callback_data_direct():
    """Direct format successfully decodes action and slug."""
    action, slug, is_hashed = decode_callback_data("cat:app:viaggi_hotel")
    assert action == ACTION_APPROVE
    assert slug == "viaggi_hotel"
    assert is_hashed is False


def test_decode_callback_data_hashed():
    """Hashed format successfully extracts hash token and is_hashed flag."""
    token = "a" * 24
    action, slug_or_hash, is_hashed = decode_callback_data(f"cat:rej:h:{token}")
    assert action == ACTION_REJECT
    assert slug_or_hash == token
    assert is_hashed is True


def test_decode_callback_data_invalid_prefix():
    """Invalid prefix raises ValueError."""
    with pytest.raises(ValueError, match="Invalid callback data"):
        decode_callback_data("other:app:slug")


def test_decode_callback_data_malformed():
    """Malformed syntax raises ValueError."""
    with pytest.raises(ValueError, match="Malformed callback data"):
        decode_callback_data("cat:singlepart")


def test_decode_callback_data_empty_payload():
    """Empty category payload raises ValueError."""
    with pytest.raises(ValueError, match="Empty category payload"):
        decode_callback_data("cat:app:")


def test_decode_callback_data_unknown_action():
    """Unknown action raises ValueError."""
    with pytest.raises(ValueError, match="Unknown callback action"):
        decode_callback_data("cat:unknown:payload")


# =====================================================================
# 2. INLINE KEYBOARD BUILDER TESTS
# =====================================================================

def test_build_category_approval_keyboard():
    """Constructs valid InlineKeyboardMarkup with side-by-side Approve/Reject buttons."""
    kb = build_category_approval_keyboard("viaggi_hotel")
    assert "inline_keyboard" in kb
    rows = kb["inline_keyboard"]
    assert len(rows) == 1
    buttons = rows[0]
    assert len(buttons) == 2

    btn_app, btn_rej = buttons[0], buttons[1]
    assert btn_app["text"] == "✅ Approva"
    assert btn_app["callback_data"] == "cat:app:viaggi_hotel"
    assert btn_rej["text"] == "❌ Rifiuta"
    assert btn_rej["callback_data"] == "cat:rej:viaggi_hotel"


def test_build_keyboard_from_request():
    """Constructs keyboard from CategoryApprovalRequest DTO."""
    req = CategoryApprovalRequest(
        category_slug="ricevute_utenze",
        proposed_label_name="Ricevute e Utenze",
        description="Bollette Enel e Fastweb",
        occurrence_count=4,
        window_days=7,
        sample_senders=["Enel"],
        sample_subjects=["Bolletta"],
        callback_approve="cat:app:ricevute_utenze",
        callback_reject="cat:rej:ricevute_utenze",
        formatted_html="<p>HTML</p>",
    )
    kb = build_category_approval_keyboard_from_request(req)
    assert kb["inline_keyboard"][0][0]["callback_data"] == "cat:app:ricevute_utenze"


# =====================================================================
# 3. SECURITY GATE & USER AUTHENTICATION TESTS
# =====================================================================

def test_verify_callback_user_matches():
    """Authorized chat ID returns True."""
    assert verify_callback_user(AUTH_USER_ID, authorized_chat_id=AUTH_USER_ID) is True


def test_verify_callback_user_rejects_attacker():
    """Attacker chat ID returns False."""
    assert verify_callback_user(ATTACKER_USER_ID, authorized_chat_id=AUTH_USER_ID) is False


def test_handle_callback_unauthorized_user_raises_security_error(test_settings, active_tracker):
    """Unauthorized user callback raises SecurityError when raise_on_unauthorized=True."""
    with pytest.raises(SecurityError, match="Unauthorized Telegram callback query"):
        handle_callback_query(
            callback_data="cat:app:viaggi_hotel",
            user_id=ATTACKER_USER_ID,
            tracker=active_tracker,
            raise_on_unauthorized=True,
        )


def test_handle_callback_unauthorized_answers_alert_popup(test_settings, active_tracker):
    """Unauthorized user receives Telegram alert popup via bot_client."""
    mock_bot = MagicMock()
    msg = handle_callback_query(
        callback_data="cat:app:viaggi_hotel",
        user_id=ATTACKER_USER_ID,
        tracker=active_tracker,
        bot_client=mock_bot,
        callback_query_id="query_unauth_123",
        raise_on_unauthorized=False,
    )
    assert "Accesso negato" in msg
    mock_bot.answer_callback_query.assert_called_once_with(
        callback_query_id="query_unauth_123",
        text="⛔ Accesso non autorizzato.",
        show_alert=True,
    )


def test_handle_callback_invalid_data(test_settings, active_tracker):
    """Handles malformed callback data gracefully."""
    mock_bot = MagicMock()
    msg = handle_callback_query(
        callback_data="bad_prefix:action:slug",
        user_id=AUTH_USER_ID,
        tracker=active_tracker,
        bot_client=mock_bot,
        callback_query_id="query_invalid_1",
    )
    assert "Errore callback data" in msg
    mock_bot.answer_callback_query.assert_called_once_with(
        callback_query_id="query_invalid_1",
        text="⚠️ Richiesta non valida.",
        show_alert=True,
    )


def test_handle_callback_unresolvable_slug(test_settings, active_tracker):
    """Handles category slug not existing in tracker state."""
    mock_bot = MagicMock()
    # Direct slug that has never been ingested
    msg = handle_callback_query(
        callback_data="cat:app:nonexistent_slug",
        user_id=AUTH_USER_ID,
        tracker=active_tracker,
        bot_client=mock_bot,
        callback_query_id="query_missing",
    )
    assert "non trovata" in msg.lower()


# =====================================================================
# 4. APPROVAL & REJECTION LIFECYCLE TESTS
# =====================================================================

def test_handle_callback_approve_success(test_settings, active_tracker):
    """Approving cluster creates Gmail label, updates registry, labels emails retroactively."""
    mock_gmail = MagicMock()
    mock_gmail.create_label_if_missing.return_value = "Label_Travel_999"
    mock_bot = MagicMock()

    result = handle_callback_query(
        callback_data="cat:app:viaggi_hotel",
        user_id=AUTH_USER_ID,
        gmail_client=mock_gmail,
        tracker=active_tracker,
        bot_client=mock_bot,
        callback_query_id="q_app_1",
    )

    assert "✅ Categoria 'Viaggi e Hotel' approvata e creata su Gmail!" in result

    # 1. Label creation invoked
    mock_gmail.create_label_if_missing.assert_called_once_with("Viaggi e Hotel")

    # 2. Status set to APPROVED
    cluster = active_tracker.load().clusters["viaggi_hotel"]
    assert cluster.status == ClusterStatus.APPROVED

    # 3. Registry updated
    assert active_tracker.registry.is_approved("viaggi_hotel") is True

    # 4. Retroactive labeling called for the 3 occurrences
    assert mock_gmail.apply_personal_label.call_count == 3

    # 5. Telegram callback answered
    mock_bot.answer_callback_query.assert_called_once_with(
        callback_query_id="q_app_1",
        text="✅ 'Viaggi e Hotel' approvata!",
        show_alert=False,
    )


def test_handle_callback_approve_idempotent(test_settings, active_tracker):
    """Approving an already-approved cluster executes idempotently without duplicate label creation."""
    mock_gmail = MagicMock()
    mock_gmail.create_label_if_missing.return_value = "Label_Travel_999"

    # First approval
    handle_callback_query("cat:app:viaggi_hotel", user_id=AUTH_USER_ID, gmail_client=mock_gmail, tracker=active_tracker)

    # Second approval click
    mock_gmail.reset_mock()
    result2 = handle_callback_query("cat:app:viaggi_hotel", user_id=AUTH_USER_ID, gmail_client=mock_gmail, tracker=active_tracker)

    assert "approvata" in result2
    mock_gmail.create_label_if_missing.assert_not_called()


def test_handle_callback_approve_gmail_error(test_settings, active_tracker):
    """Handles Gmail label creation error gracefully without crashing."""
    mock_gmail = MagicMock()
    mock_gmail.create_label_if_missing.side_effect = Exception("Gmail API quota limit")
    mock_bot = MagicMock()

    result = handle_callback_query(
        callback_data="cat:app:viaggi_hotel",
        user_id=AUTH_USER_ID,
        gmail_client=mock_gmail,
        tracker=active_tracker,
        bot_client=mock_bot,
        callback_query_id="q_err",
    )
    assert "Errore" in result
    mock_bot.answer_callback_query.assert_called_once_with(
        callback_query_id="q_err",
        text="⚠️ Errore approvazione.",
        show_alert=True,
    )


def test_handle_callback_reject_mutes_cluster_for_30_days(test_settings, active_tracker):
    """Rejecting category mutes cluster for 30 days and answers callback."""
    mock_bot = MagicMock()

    result = handle_callback_query(
        callback_data="cat:rej:viaggi_hotel",
        user_id=AUTH_USER_ID,
        tracker=active_tracker,
        bot_client=mock_bot,
        callback_query_id="q_rej_1",
    )

    assert "❌ Categoria 'Viaggi e Hotel' rifiutata" in result
    assert "30 giorni" in result

    cluster = active_tracker.load().clusters["viaggi_hotel"]
    assert cluster.status == ClusterStatus.REJECTED
    assert cluster.muted_until is not None

    mock_bot.answer_callback_query.assert_called_once_with(
        callback_query_id="q_rej_1",
        text="❌ 'Viaggi e Hotel' rifiutata.",
        show_alert=False,
    )


def test_handle_callback_reject_nonexistent(test_settings, active_tracker):
    """Rejecting a non-existent category returns error feedback."""
    mock_bot = MagicMock()
    result = handle_callback_query(
        callback_data="cat:rej:nonexistent_slug",
        user_id=AUTH_USER_ID,
        tracker=active_tracker,
        bot_client=mock_bot,
        callback_query_id="q_rej_nonexist",
    )
    assert "non trovata" in result.lower()


def test_handle_callback_hashed_slug_resolution(test_settings, temp_data_dir):
    """Hashed callback data resolves correctly to canonical cluster slug."""
    state_file = temp_data_dir / "clusters_long.json"
    tracker = CategoryDiscoveryTracker(state_file=state_file)

    long_slug = "super_long_thematic_cluster_slug_exceeding_telegram_sixty_four_byte_limit"
    proposal = EmergingPatternProposal(
        category_slug=long_slug,
        proposed_label_name="Long Category Name",
        description="Detailed description",
        sample_subject="Sample",
    )
    for i in range(1, 4):
        msg = EmailMessage(
            id=f"msg_long_{i}",
            thread_id=f"th_{i}",
            sender="Sender <sender@test.com>",
            recipient="francesco05.martiri@gmail.com",
            subject=f"Subj {i}",
            snippet="Snippet",
            body_text="Body",
            date=datetime.now(timezone.utc),
            label_ids=["INBOX"],
            headers={},
        )
        tracker.process_proposal(msg, proposal)

    hashed_cb = encode_callback_data(ACTION_APPROVE, long_slug)
    assert hashed_cb.startswith("cat:app:h:")

    mock_gmail = MagicMock()
    mock_gmail.create_label_if_missing.return_value = "Label_Long_123"
    result = handle_callback_query(
        callback_data=hashed_cb,
        user_id=AUTH_USER_ID,
        gmail_client=mock_gmail,
        tracker=tracker,
    )

    assert "Long Category Name" in result
    assert tracker.registry.is_approved(long_slug) is True


def test_resolve_slug_from_registry(temp_data_dir):
    """Hashed token resolves against approved registry categories if not in emerging clusters."""
    registry_file = temp_data_dir / "reg_test.json"
    registry = ApprovedCategoriesRegistry(registry_file=registry_file)
    registry.register_approval("hashed_in_reg", "Label Reg", "Desc")
    tracker = CategoryDiscoveryTracker(
        state_file=temp_data_dir / "empty_clusters.json",
        registry=registry,
    )
    h = hashlib.sha256("hashed_in_reg".encode("utf-8")).hexdigest()[:24]
    resolved = resolve_slug(h, is_hashed=True, tracker=tracker)
    assert resolved == "hashed_in_reg"


def test_resolve_slug_not_found_raises(temp_data_dir):
    """Unresolvable hash token raises KeyError."""
    tracker = CategoryDiscoveryTracker(state_file=temp_data_dir / "empty_cl.json")
    with pytest.raises(KeyError, match="Unable to resolve hashed category slug"):
        resolve_slug("nonexistent_hash_token_12", is_hashed=True, tracker=tracker)


# =====================================================================
# 5. HIGH-LEVEL TELEGRAM WEBHOOK UPDATE PROCESSING TESTS
# =====================================================================

def test_process_telegram_callback_update_full_flow(test_settings, active_tracker):
    """Processes simulated Telegram webhook POST payload, answers callback, and clears markup."""
    mock_bot = MagicMock()
    mock_gmail = MagicMock()
    mock_gmail.create_label_if_missing.return_value = "Label_Webhook_999"

    webhook_update = {
        "update_id": 9999123,
        "callback_query": {
            "id": "query_id_888",
            "from": {
                "id": AUTH_USER_ID,
                "is_bot": False,
                "first_name": "Francesco",
                "username": "fmartiri",
            },
            "message": {
                "message_id": 777,
                "chat": {"id": AUTH_USER_ID, "type": "private"},
                "text": "Proposta Nuova Categoria",
            },
            "data": "cat:app:viaggi_hotel",
        },
    }

    res = process_telegram_callback_update(
        update=webhook_update,
        gmail_client=mock_gmail,
        tracker=active_tracker,
        bot_client=mock_bot,
    )

    assert "✅ Categoria 'Viaggi e Hotel' approvata" in res
    mock_bot.answer_callback_query.assert_called_once()
    mock_bot.edit_message_reply_markup.assert_called_once_with(
        chat_id=AUTH_USER_ID,
        message_id=777,
        reply_markup=None,
    )


def test_process_telegram_callback_update_keeps_markup_on_error(test_settings, active_tracker):
    """On approval error, inline buttons are preserved so the user can retry."""
    mock_bot = MagicMock()
    mock_gmail = MagicMock()
    mock_gmail.create_label_if_missing.side_effect = RuntimeError("Temporary IMAP error")

    webhook_update = {
        "update_id": 9999124,
        "callback_query": {
            "id": "query_id_889",
            "from": {"id": AUTH_USER_ID, "is_bot": False},
            "message": {"message_id": 778, "chat": {"id": AUTH_USER_ID, "type": "private"}},
            "data": "cat:app:viaggi_hotel",
        },
    }

    res = process_telegram_callback_update(
        update=webhook_update,
        gmail_client=mock_gmail,
        tracker=active_tracker,
        bot_client=mock_bot,
    )

    assert res is not None and res.startswith("⚠️")
    mock_bot.edit_message_reply_markup.assert_not_called()


def test_process_telegram_callback_update_ignores_non_callback():
    """Standard message update without callback_query returns None safely."""
    update = {
        "update_id": 12345,
        "message": {"message_id": 1, "text": "hello bot"},
    }
    assert process_telegram_callback_update(update) is None


def test_process_telegram_callback_update_missing_user_id():
    """Update with callback_query missing from.id returns None safely."""
    update = {
        "update_id": 12345,
        "callback_query": {
            "id": "cb_missing_id",
            "from": {},
            "data": "cat:app:viaggi_hotel",
        },
    }
    assert process_telegram_callback_update(update) is None


def test_handle_callback_unresolvable_slug_with_bot_client(test_settings, active_tracker):
    """Unresolvable slug answers callback query with error toast."""
    mock_bot = MagicMock()
    token = "123456789012345678901234"
    res = handle_callback_query(
        callback_data=f"cat:app:h:{token}",
        user_id=AUTH_USER_ID,
        tracker=active_tracker,
        bot_client=mock_bot,
        callback_query_id="query_unres",
    )
    assert "non trovata" in res.lower()
    mock_bot.answer_callback_query.assert_called_once_with(
        callback_query_id="query_unres",
        text=f"⚠️ Categoria non trovata: {token}",
        show_alert=True,
    )


def test_handle_callback_bot_answer_exception(test_settings, active_tracker):
    """Failure in answer_callback_query is caught and logged without crashing."""
    mock_bot = MagicMock()
    mock_bot.answer_callback_query.side_effect = Exception("Telegram connection timeout")
    mock_gmail = MagicMock()
    mock_gmail.create_label_if_missing.return_value = "Label_1"

    # Unauthorized attempt exception
    res_unauth = handle_callback_query(
        callback_data="cat:app:viaggi_hotel",
        user_id=ATTACKER_USER_ID,
        tracker=active_tracker,
        bot_client=mock_bot,
        callback_query_id="q_unauth",
        raise_on_unauthorized=False,
    )
    assert "Accesso negato" in res_unauth

    # Authorized attempt answer exception
    res_auth = handle_callback_query(
        callback_data="cat:app:viaggi_hotel",
        user_id=AUTH_USER_ID,
        gmail_client=mock_gmail,
        tracker=active_tracker,
        bot_client=mock_bot,
        callback_query_id="q_auth",
    )
    assert "approvata" in res_auth


def test_handle_callback_reject_failure_handled(test_settings):
    """Handles tracker reject_category failure gracefully."""
    mock_tracker = MagicMock()
    mock_tracker.reject_category.return_value = (False, "Corrupted cluster file")
    mock_tracker.load.return_value.clusters = {}
    mock_bot = MagicMock()

    res = handle_callback_query(
        callback_data="cat:rej:some_slug",
        user_id=AUTH_USER_ID,
        tracker=mock_tracker,
        bot_client=mock_bot,
        callback_query_id="q_rej_fail",
    )
    assert "Errore rifiuto categoria" in res
    mock_bot.answer_callback_query.assert_called_once_with(
        callback_query_id="q_rej_fail",
        text="⚠️ Errore rifiuto.",
        show_alert=True,
    )


def test_process_telegram_callback_update_edit_markup_exception(test_settings, active_tracker):
    """Exception in edit_message_reply_markup is caught gracefully."""
    mock_bot = MagicMock()
    mock_bot.edit_message_reply_markup.side_effect = Exception("Message already edited")
    mock_gmail = MagicMock()
    mock_gmail.create_label_if_missing.return_value = "L1"

    update = {
        "update_id": 1,
        "callback_query": {
            "id": "q1",
            "from": {"id": AUTH_USER_ID},
            "message": {"message_id": 10, "chat": {"id": AUTH_USER_ID}},
            "data": "cat:app:viaggi_hotel",
        },
    }
    res = process_telegram_callback_update(
        update=update,
        gmail_client=mock_gmail,
        tracker=active_tracker,
        bot_client=mock_bot,
    )
    assert "approvata" in res


def test_verify_callback_user_fallback(monkeypatch):
    """verify_callback_user uses fallback ID when get_settings() fails."""
    with patch("mail_manager.telegram.callback.get_settings", side_effect=Exception("No settings")):
        assert verify_callback_user(234474143) is True
        assert verify_callback_user(999999) is False


def test_process_callback_msg_read_success(test_settings, active_tracker):
    """Processes msg:read:<msg_id> successfully by marking read in Gmail and updating markup."""
    mock_bot = MagicMock()
    mock_gmail = MagicMock()
    mock_gmail.mark_as_read_batch.return_value = 1

    update = {
        "update_id": 99,
        "callback_query": {
            "id": "query_read_1",
            "from": {"id": AUTH_USER_ID},
            "message": {"message_id": 42, "chat": {"id": AUTH_USER_ID}},
            "data": "msg:read:msg_xyz789",
        },
    }

    res = process_telegram_callback_update(
        update=update,
        gmail_client=mock_gmail,
        tracker=active_tracker,
        bot_client=mock_bot,
    )
    assert "letta" in res
    mock_gmail.mark_as_read_batch.assert_called_once_with(["msg_xyz789"])
    mock_bot.answer_callback_query.assert_called_once_with(
        callback_query_id="query_read_1",
        text="✅ Email segnata come letta!",
        show_alert=False,
    )
    mock_bot.edit_message_reply_markup.assert_called_once()
    called_markup = mock_bot.edit_message_reply_markup.call_args[1]["reply_markup"]
    assert called_markup["inline_keyboard"][0][1]["text"] == "✓ Già Letta"


def test_process_callback_msg_read_unauthorized(test_settings, active_tracker):
    """Rejects unauthorized user attempting msg:read."""
    mock_bot = MagicMock()
    mock_gmail = MagicMock()

    update = {
        "update_id": 100,
        "callback_query": {
            "id": "query_read_bad",
            "from": {"id": ATTACKER_USER_ID},
            "message": {"message_id": 42, "chat": {"id": ATTACKER_USER_ID}},
            "data": "msg:read:msg_xyz789",
        },
    }

    res = process_telegram_callback_update(
        update=update,
        gmail_client=mock_gmail,
        tracker=active_tracker,
        bot_client=mock_bot,
    )
    assert "non autorizzato" in res
    mock_gmail.mark_as_read_batch.assert_not_called()


def test_process_callback_bot_sync_and_noop(test_settings, active_tracker):
    """Handles bot:sync and noop callbacks gracefully."""
    mock_bot = MagicMock()
    mock_gmail = MagicMock()

    # bot:sync
    update_sync = {
        "update_id": 101,
        "callback_query": {
            "id": "query_sync",
            "from": {"id": AUTH_USER_ID},
            "message": {"message_id": 50, "chat": {"id": AUTH_USER_ID}},
            "data": "bot:sync",
        },
    }
    res_sync = process_telegram_callback_update(
        update=update_sync,
        gmail_client=mock_gmail,
        tracker=active_tracker,
        bot_client=mock_bot,
    )
    assert "Sincronizzazione" in res_sync
    mock_bot.answer_callback_query.assert_called_with(
        callback_query_id="query_sync",
        text="🔄 Sincronizzazione avviata...",
        show_alert=False,
    )

    # noop
    update_noop = {
        "update_id": 102,
        "callback_query": {
            "id": "query_noop",
            "from": {"id": AUTH_USER_ID},
            "message": {"message_id": 50, "chat": {"id": AUTH_USER_ID}},
            "data": "noop",
        },
    }
    res_noop = process_telegram_callback_update(
        update=update_noop,
        gmail_client=mock_gmail,
        tracker=active_tracker,
        bot_client=mock_bot,
    )
    assert "elaborata" in res_noop


