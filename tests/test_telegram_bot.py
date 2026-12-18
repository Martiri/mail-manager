"""Hermetic unit tests for TelegramBotClient, TelegramNotifier, and resilience layer."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from unittest.mock import MagicMock, patch

import httpx
import pytest

from mail_manager.ai.models import (
    EmailClassificationResult,
    EmergingPatternProposal,
    PrimaryCategory,
)
from mail_manager.core.config import Settings, get_settings
from mail_manager.core.security import SecurityError
from mail_manager.core.state import DigestWindowStats
from mail_manager.gmail.models import EmailMessage
from mail_manager.telegram.bot import (
    TelegramApiError,
    TelegramBotClient,
    TelegramNotifier,
    TelegramRateLimitError,
    UnauthorizedChatIdError,
    mask_token,
    ping_telegram_command,
    ping_telegram_connection,
    validate_chat_id,
)

AUTH_CHAT_ID: int = 234474143
MOCK_TOKEN: str = "123456789:ABCdefGHIjklMNOpqrSTUvwxYZ"


@pytest.fixture
def test_settings(monkeypatch) -> Settings:
    """Configures environment settings for hermetic testing."""
    monkeypatch.setenv("GMAIL_USER", "francesco05.martiri@gmail.com")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", MOCK_TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(AUTH_CHAT_ID))
    monkeypatch.setenv("GEMINI_API_KEY", "mock-gemini-key")
    return Settings()


# =====================================================================
# 1. CHAT ID SECURITY GATE & VALIDATION TESTS
# =====================================================================

def test_validate_chat_id_valid_int():
    """Valid integer matching authorized chat ID returns int."""
    assert validate_chat_id(AUTH_CHAT_ID, AUTH_CHAT_ID) == AUTH_CHAT_ID


def test_validate_chat_id_valid_str():
    """String representation matching authorized chat ID returns int."""
    assert validate_chat_id(str(AUTH_CHAT_ID), AUTH_CHAT_ID) == AUTH_CHAT_ID


def test_validate_chat_id_unauthorized_mismatch():
    """Mismatched chat ID raises UnauthorizedChatIdError and SecurityError."""
    with pytest.raises(UnauthorizedChatIdError) as exc_info:
        validate_chat_id(999999, AUTH_CHAT_ID)
    assert issubclass(UnauthorizedChatIdError, SecurityError)
    assert "Security violation" in str(exc_info.value)


def test_validate_chat_id_invalid_format():
    """Non-integer chat ID format raises UnauthorizedChatIdError."""
    with pytest.raises(UnauthorizedChatIdError) as exc_info:
        validate_chat_id("not_a_number", AUTH_CHAT_ID)
    assert "must be an integer" in str(exc_info.value)


def test_mask_token():
    """Masks secret token in URLs and error messages."""
    url = f"https://api.telegram.org/bot{MOCK_TOKEN}/sendMessage"
    masked = mask_token(url, MOCK_TOKEN)
    assert MOCK_TOKEN not in masked
    assert "[BOT_TOKEN_REDACTED]" in masked

    # Handles empty token
    assert mask_token("text", "") == "text"


# =====================================================================
# 2. CLIENT TRANSPORT & NETWORK RESILIENCE TESTS
# =====================================================================

def test_send_message_success():
    """Sends message with parse_mode and reply_markup successfully."""
    recorded_requests = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        recorded_requests.append(request)
        data = json.loads(request.content.decode("utf-8"))
        assert data["chat_id"] == AUTH_CHAT_ID
        assert data["text"] == "Hello Francesco"
        return httpx.Response(
            status_code=200,
            json={"ok": True, "result": {"message_id": 101, "text": "Hello Francesco"}},
        )

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(
        token=MOCK_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        transport=transport,
    )
    res = client.send_message("Hello Francesco")
    assert res["ok"] is True
    assert res["result"]["message_id"] == 101
    assert len(recorded_requests) == 1


def test_send_message_unauthorized_chat_blocks_network():
    """Attempts to send to unauthorized chat ID are blocked prior to HTTP call."""
    request_called = False

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_called
        request_called = True
        return httpx.Response(status_code=200, json={"ok": True})

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(
        token=MOCK_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        transport=transport,
    )
    with pytest.raises(UnauthorizedChatIdError):
        client.send_message("Attack", chat_id=888888)

    assert request_called is False


def test_send_message_dry_run():
    """Dry-run mode returns simulated response without dispatching HTTP request."""
    request_called = False

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_called
        request_called = True
        return httpx.Response(status_code=200, json={"ok": True})

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(
        token=MOCK_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        dry_run=True,
        transport=transport,
    )
    res = client.send_message("Simulated alert")
    assert res["ok"] is True
    assert res.get("dry_run") is True
    assert request_called is False


def test_get_me_success():
    """Retrieves bot info via getMe."""
    def mock_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/getMe")
        return httpx.Response(
            status_code=200,
            json={
                "ok": True,
                "result": {"id": 123456, "is_bot": True, "username": "Maiil78_bot"},
            },
        )

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(token=MOCK_TOKEN, authorized_chat_id=AUTH_CHAT_ID, transport=transport)
    info = client.get_me()
    assert info["ok"] is True
    assert info["result"]["username"] == "Maiil78_bot"


def test_rate_limit_429_backoff_and_retry():
    """Handles HTTP 429 with retry_after header/parameter and retries successfully."""
    attempts = 0

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                status_code=429,
                json={"ok": False, "parameters": {"retry_after": 0.01}},
            )
        return httpx.Response(
            status_code=200,
            json={"ok": True, "result": {"message_id": 102}},
        )

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(
        token=MOCK_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=2,
        transport=transport,
    )
    res = client.send_message("Retry Test")
    assert res["ok"] is True
    assert attempts == 2


def test_rate_limit_429_exhausted():
    """Exhausting HTTP 429 retries raises TelegramRateLimitError."""
    def mock_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=429,
            json={"ok": False, "parameters": {"retry_after": 0.01}},
        )

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(
        token=MOCK_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=2,
        transport=transport,
    )
    with pytest.raises(TelegramRateLimitError) as exc_info:
        client.send_message("Will fail")
    assert exc_info.value.retry_after == 0.01


def test_network_timeout_retry_success():
    """Retries on ConnectTimeout and succeeds on subsequent attempt."""
    attempts = 0

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectTimeout("Connection timed out")
        return httpx.Response(status_code=200, json={"ok": True, "result": {"message_id": 200}})

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(
        token=MOCK_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=2,
        transport=transport,
    )
    res = client.send_message("Timeout retry")
    assert res["ok"] is True
    assert attempts == 2


def test_network_error_exhausted():
    """Continuous network error raises TelegramApiError."""
    def mock_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Network is down")

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(
        token=MOCK_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=1,
        transport=transport,
    )
    with pytest.raises(TelegramApiError) as exc_info:
        client.send_message("Network test")
    assert "network error" in str(exc_info.value).lower()


def test_html_parse_mode_fallback():
    """Automatically falls back to plain text if Telegram rejects HTML entities (HTTP 400)."""
    attempts = 0
    modes_seen = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        data = json.loads(request.content.decode("utf-8"))
        modes_seen.append(data.get("parse_mode"))

        if attempts == 1:
            return httpx.Response(
                status_code=400,
                text="Bad Request: can't parse entities in message text",
            )
        return httpx.Response(
            status_code=200,
            json={"ok": True, "result": {"message_id": 300, "text": data["text"]}},
        )

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(
        token=MOCK_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        transport=transport,
    )
    res = client.send_message("Malformed <b>unclosed tag", parse_mode="HTML")
    assert res["ok"] is True
    assert modes_seen == ["HTML", None]


def test_api_error_non_200():
    """Non-200 response raises TelegramApiError with masked token."""
    def mock_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=403,
            json={"ok": False, "description": "Forbidden: bot was blocked by the user"},
        )

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(token=MOCK_TOKEN, authorized_chat_id=AUTH_CHAT_ID, transport=transport)
    with pytest.raises(TelegramApiError) as exc_info:
        client.send_message("Test")
    assert exc_info.value.status_code == 403
    assert MOCK_TOKEN not in str(exc_info.value)


def test_answer_callback_query():
    """Answers callback query via answerCallbackQuery."""
    def mock_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/answerCallbackQuery")
        data = json.loads(request.content.decode("utf-8"))
        assert data["callback_query_id"] == "cb_123"
        assert data["text"] == "Ricevuto!"
        return httpx.Response(status_code=200, json={"ok": True, "result": True})

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(token=MOCK_TOKEN, authorized_chat_id=AUTH_CHAT_ID, transport=transport)
    ok = client.answer_callback_query(callback_query_id="cb_123", text="Ricevuto!")
    assert ok is True


def test_edit_message_text():
    """Edits text of existing message."""
    def mock_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/editMessageText")
        data = json.loads(request.content.decode("utf-8"))
        assert data["message_id"] == 456
        assert data["text"] == "Nuovo testo"
        return httpx.Response(status_code=200, json={"ok": True, "result": {"message_id": 456}})

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(token=MOCK_TOKEN, authorized_chat_id=AUTH_CHAT_ID, transport=transport)
    res = client.edit_message_text(text="Nuovo testo", message_id=456)
    assert res["ok"] is True


def test_edit_message_reply_markup():
    """Edits inline keyboard markup of existing message."""
    def mock_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/editMessageReplyMarkup")
        data = json.loads(request.content.decode("utf-8"))
        assert data["message_id"] == 789
        return httpx.Response(status_code=200, json={"ok": True, "result": {"message_id": 789}})

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(token=MOCK_TOKEN, authorized_chat_id=AUTH_CHAT_ID, transport=transport)
    res = client.edit_message_reply_markup(message_id=789)
    assert res["ok"] is True


def test_send_message_chunked_long_text():
    """Splits long message and sends sequential chunks."""
    sent_chunks = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        data = json.loads(request.content.decode("utf-8"))
        sent_chunks.append(data["text"])
        return httpx.Response(status_code=200, json={"ok": True, "result": {"message_id": len(sent_chunks)}})

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(token=MOCK_TOKEN, authorized_chat_id=AUTH_CHAT_ID, transport=transport)

    long_body = "Paragrafo importante.\n\n" * 300
    responses = client.send_message_chunked(long_body, max_chunk_chars=2000, delay_between_chunks=0.0)
    assert len(responses) >= 2
    assert len(sent_chunks) == len(responses)


def test_test_ping_success():
    """test_ping returns True when getMe and sendMessage succeed."""
    def mock_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getMe"):
            return httpx.Response(status_code=200, json={"ok": True, "result": {"username": "Maiil78_bot"}})
        if request.url.path.endswith("/sendMessage"):
            return httpx.Response(status_code=200, json={"ok": True, "result": {"message_id": 501}})
        return httpx.Response(status_code=404)

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(token=MOCK_TOKEN, authorized_chat_id=AUTH_CHAT_ID, transport=transport)
    assert client.test_ping() is True


def test_test_ping_failure():
    """test_ping returns False gracefully when getMe fails."""
    def mock_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=401, json={"ok": False, "description": "Unauthorized"})

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(token=MOCK_TOKEN, authorized_chat_id=AUTH_CHAT_ID, transport=transport)
    assert client.test_ping() is False


def test_context_manager_close():
    """Client closes httpx pool when exiting context manager."""
    client = TelegramBotClient(token=MOCK_TOKEN, authorized_chat_id=AUTH_CHAT_ID)
    with client as c:
        _ = c._get_client()
        assert not c._client.is_closed
    assert client._client.is_closed


# =====================================================================
# 3. TELEGRAM NOTIFIER FACADE TESTS
# =====================================================================

def test_notifier_immediate_alert():
    """Notifier formats and dispatches immediate personal alert."""
    mock_client = MagicMock()
    mock_client.send_message_chunked.return_value = [{"ok": True}]

    notifier = TelegramNotifier(bot_client=mock_client)
    now = datetime(2026, 10, 31, 14, 0, tzinfo=timezone.utc)
    email = EmailMessage(
        id="alert_1",
        thread_id="th_1",
        sender="Avvocato <legale@studio.it>",
        recipient="francesco05.martiri@gmail.com",
        subject="Atto di citazione urgente",
        snippet="Snippet",
        body_text="",
        date=now,
        label_ids=["INBOX"],
        headers={},
    )
    clf = EmailClassificationResult(
        message_id="alert_1",
        primary_category=PrimaryCategory.PERSONAL_CONVERSATIONS,
        confidence=0.99,
        summary="Notifica urgente dal legale",
        is_personal_urgent=True,
    )

    success = notifier.send_immediate_alert(email, clf)
    assert success is True
    mock_client.send_message_chunked.assert_called_once()
    args, kwargs = mock_client.send_message_chunked.call_args
    assert "Atto di citazione urgente" in args[0]
    assert "legale@studio.it" in args[0]


def test_notifier_digest_report():
    """Notifier formats and dispatches digest report."""
    mock_client = MagicMock()
    mock_client.send_message_chunked.return_value = [{"ok": True}]

    notifier = TelegramNotifier(bot_client=mock_client)
    stats = DigestWindowStats(
        window_start_timestamp=1761912000,
        window_end_timestamp=1761998400,
        promotions_neutralized=15,
        personal_messages=1,
        transactional_messages=2,
    )
    personal = [{"sender": "Mario <mario@test.com>", "subject": "Ciao"}]
    trans = [{"sender": "Bank <b@test.com>", "subject": "OTP"}]
    proposals = []

    success = notifier.send_digest_report(stats, personal, trans, proposals)
    assert success is True
    mock_client.send_message_chunked.assert_called_once()


def test_notifier_category_proposal():
    """Notifier dispatches category proposal with inline keyboard."""
    mock_client = MagicMock()
    mock_client.send_message.return_value = {"ok": True}

    notifier = TelegramNotifier(bot_client=mock_client)
    proposal = EmergingPatternProposal(
        category_slug="viaggi_lavoro",
        proposed_label_name="Viaggi Lavoro",
        description="Spese e biglietti treno",
    )
    success = notifier.send_category_proposal(proposal)
    assert success is True
    mock_client.send_message.assert_called_once()
    _, kwargs = mock_client.send_message.call_args
    assert "reply_markup" in kwargs
    kb = kwargs["reply_markup"]
    assert kb["inline_keyboard"][0][0]["callback_data"] == "cat:app:viaggi_lavoro"


def test_notifier_test_ping():
    """Notifier delegates test_ping to bot client."""
    mock_client = MagicMock()
    mock_client.test_ping.return_value = True

    notifier = TelegramNotifier(bot_client=mock_client)
    assert notifier.test_ping() is True
    mock_client.test_ping.assert_called_once()


def test_ping_telegram_command(monkeypatch):
    """CLI ping command returns 0 on success and 1 on failure."""
    with patch("mail_manager.telegram.bot.TelegramBotClient") as MockClient:
        instance = MockClient.return_value
        instance.test_ping.return_value = True
        assert ping_telegram_command() == 0

        instance.test_ping.return_value = False
        assert ping_telegram_command() == 1

        instance.test_ping.side_effect = Exception("Fatal connection error")
        assert ping_telegram_command() == 1


def test_telegram_bot_client_default_init(test_settings):
    """Tests initializing client with no parameters pulling from get_settings()."""
    client = TelegramBotClient()
    assert client.token == get_settings().TELEGRAM_BOT_TOKEN
    assert client.authorized_chat_id == get_settings().TELEGRAM_CHAT_ID


def test_telegram_bot_client_dry_run_methods():
    """Tests dry run branches for answer_callback_query, edit_message_text, edit_message_reply_markup, test_ping."""
    client = TelegramBotClient(token=MOCK_TOKEN, authorized_chat_id=AUTH_CHAT_ID, dry_run=True)
    assert client.answer_callback_query("cb_id", text="ok") is True
    res_text = client.edit_message_text("new text", message_id=123)
    assert res_text.get("dry_run") is True
    res_markup = client.edit_message_reply_markup(message_id=123)
    assert res_markup.get("dry_run") is True
    assert client.test_ping() is True


def test_telegram_bot_client_ok_false_raises():
    """Tests that a 200 response with ok=false raises TelegramApiError."""
    def mock_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=200, json={"ok": False, "description": "Unknown error"})

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(token=MOCK_TOKEN, authorized_chat_id=AUTH_CHAT_ID, transport=transport)
    with pytest.raises(TelegramApiError) as exc_info:
        client.send_message("Fail")
    assert "response not ok" in str(exc_info.value)


def test_telegram_bot_client_429_non_json():
    """Tests 429 response when body cannot be parsed as JSON."""
    def mock_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=429, text="Rate limited raw text")

    transport = httpx.MockTransport(mock_handler)
    client = TelegramBotClient(token=MOCK_TOKEN, authorized_chat_id=AUTH_CHAT_ID, max_retries=1, transport=transport)
    with pytest.raises(TelegramRateLimitError) as exc_info:
        client.send_message("Rate limit non json")
    assert exc_info.value.retry_after == 1.0


def test_telegram_notifier_default_init(test_settings):
    """Tests initializing notifier with default parameters."""
    notifier = TelegramNotifier()
    assert notifier.client is not None
    assert notifier.client.authorized_chat_id == get_settings().TELEGRAM_CHAT_ID


def test_telegram_notifier_fallback_formatters():
    """Tests fallback formatting inside notifier when formatter raises exception."""
    mock_client = MagicMock()
    mock_client.send_message_chunked.return_value = [{"ok": True}]
    mock_client.send_message.return_value = {"ok": True}

    notifier = TelegramNotifier(bot_client=mock_client)
    now = datetime(2026, 10, 31, 14, 0, tzinfo=timezone.utc)
    email = EmailMessage(
        id="alert_fb",
        thread_id="th_fb",
        sender="Friend <friend@test.com>",
        recipient="francesco05.martiri@gmail.com",
        subject="Fallback Subject",
        snippet="Snippet",
        body_text="",
        date=now,
        label_ids=["INBOX"],
        headers={},
    )
    clf = EmailClassificationResult(
        message_id="alert_fb",
        primary_category=PrimaryCategory.PERSONAL_CONVERSATIONS,
        confidence=0.9,
        summary="Fallback summary",
        is_personal_urgent=False,
    )

    with patch("mail_manager.telegram.formatter.format_personal_alert", side_effect=ImportError("mock")), \
         patch("mail_manager.telegram.formatter.format_digest_report", side_effect=ImportError("mock")), \
         patch("mail_manager.telegram.formatter.format_category_proposal", side_effect=ImportError("mock")), \
         patch("mail_manager.telegram.callback.build_category_approval_keyboard", side_effect=ImportError("mock")):
        # Immediate alert fallback
        assert notifier.send_immediate_alert(email, clf) is True

        # Digest report fallback
        stats = DigestWindowStats(window_start_timestamp=1000, window_end_timestamp=2000, promotions_neutralized=5)
        assert notifier.send_digest_report(stats, [], [], []) is True

        # Category proposal fallback
        prop = EmergingPatternProposal(
            category_slug="test_slug",
            proposed_label_name="Test Label",
            description="Test Desc",
        )
        assert notifier.send_category_proposal(prop) is True



def test_ping_telegram_connection():
    """ping_telegram_connection helper returns boolean."""
    with patch("mail_manager.telegram.bot.TelegramBotClient") as MockClient:
        instance = MockClient.return_value
        instance.test_ping.return_value = True
        assert ping_telegram_connection() is True


