"""Empirical Adversarial Stress Tests for TelegramBotClient, TelegramNotifier, and Transport Resilience.

Covers:
1. Chat ID security gate & unauthorized target rejection.
2. HTTP 429 rate limit backoff loops, retry_after extraction, and exhaustion.
3. HTTP 400 Bad Request HTML parse entity error fallback without parse_mode.
4. Bot token redaction in URLs, exception strings, and logger outputs (including httpx client logs).
5. Network resilience: ConnectTimeout, ReadTimeout, ConnectError, NetworkError, backoff multiplier.
6. Telegram ping connectivity verification and CLI command handling.
7. TelegramNotifier facade under adversarial payloads and chunk failures.
8. Transport lifecycle, connection pooling, and context manager semantics.
9. Empirical boundary testing for malformed 429 payloads and edge cases.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from unittest.mock import MagicMock, patch

import httpx
import pytest

from mail_manager.ai.models import (
    EmailClassificationResult,
    EmergingPatternProposal,
    PrimaryCategory,
)
from mail_manager.core.config import Settings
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
MOCK_BOT_TOKEN: str = "123456789:AAFlkjw908u234jlkjsdf098234-ADF"


@pytest.fixture
def test_settings(monkeypatch) -> Settings:
    """Configures isolated test settings."""
    monkeypatch.setenv("GMAIL_USER", "francesco05.martiri@gmail.com")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", MOCK_BOT_TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(AUTH_CHAT_ID))
    monkeypatch.setenv("GEMINI_API_KEY", "mock-gemini-key")
    return Settings()


# =====================================================================
# 1. CHAT ID SECURITY GATE & ADVERSARIAL REJECTION
# =====================================================================

@pytest.mark.parametrize(
    "adversarial_chat_id",
    [
        999999999,                    # Unauthorized positive int
        123456789,                    # Foreign user int
        -AUTH_CHAT_ID,                # Negative of authorized ID
        -1001234567890,               # Telegram Supergroup ID format
        0,                            # Zero ID
        "attacker",                   # Non-numeric string
        "",                           # Empty string
        "   ",                        # Whitespace-only string
        "999999999",                  # Unauthorized int as string
        "-234474143",                 # Negative authorized as string
        "234474143; DROP TABLE users;", # SQL injection payload
        "234474143\x00",              # Null byte suffix
        "234474143.0",                # Float string
        "nan",                        # NaN string
        "inf",                        # Infinity string
        None,                         # NoneType
        [],                           # Empty list
        [AUTH_CHAT_ID],               # List wrapping authorized ID
        {"chat_id": AUTH_CHAT_ID},    # Dict wrapping authorized ID
        object(),                     # Arbitrary object
    ],
)
def test_validate_chat_id_adversarial_rejections(adversarial_chat_id):
    """Asserts validate_chat_id strictly rejects unauthorized or malformed chat IDs."""
    with pytest.raises(UnauthorizedChatIdError) as exc_info:
        validate_chat_id(adversarial_chat_id, AUTH_CHAT_ID)

    assert issubclass(UnauthorizedChatIdError, SecurityError)
    assert issubclass(UnauthorizedChatIdError, ValueError)
    assert issubclass(UnauthorizedChatIdError, Exception)


def test_validate_chat_id_valid_variants():
    """Asserts validate_chat_id accepts canonical int and whitespace-padded valid string."""
    assert validate_chat_id(AUTH_CHAT_ID, AUTH_CHAT_ID) == AUTH_CHAT_ID
    assert validate_chat_id(str(AUTH_CHAT_ID), AUTH_CHAT_ID) == AUTH_CHAT_ID
    assert validate_chat_id(f"  {AUTH_CHAT_ID}\n", AUTH_CHAT_ID) == AUTH_CHAT_ID


@pytest.mark.parametrize(
    "method_name,args,kwargs",
    [
        ("send_message", ("Test message",), {"chat_id": 999999}),
        ("send_message_chunked", ("Test chunked message",), {"chat_id": 999999}),
        ("edit_message_text", ("New text", 100), {"chat_id": 999999}),
        ("edit_message_reply_markup", (100,), {"chat_id": 999999}),
    ],
)
def test_client_methods_enforce_chat_id_security_gate_zero_network(method_name, args, kwargs):
    """Asserts all TelegramBotClient endpoints enforce chat_id gate before any network dispatch."""
    network_dispatched = False

    def mock_transport_handler(request: httpx.Request) -> httpx.Response:
        nonlocal network_dispatched
        network_dispatched = True
        return httpx.Response(status_code=200, json={"ok": True})

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        transport=httpx.MockTransport(mock_transport_handler),
    )

    method = getattr(client, method_name)
    with pytest.raises(UnauthorizedChatIdError):
        method(*args, **kwargs)

    assert network_dispatched is False, f"Security violation: {method_name} issued HTTP request before validating chat_id!"


# =====================================================================
# 2. HTTP 429 RATE LIMIT BACKOFF & RETRY LOOPS
# =====================================================================

def test_rate_limit_429_single_retry_success(monkeypatch):
    """Asserts HTTP 429 with retry_after backs off and succeeds on retry."""
    recorded_sleeps = []
    monkeypatch.setattr("time.sleep", lambda s: recorded_sleeps.append(s))

    attempts = 0

    def mock_transport(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                status_code=429,
                json={"ok": False, "parameters": {"retry_after": 2.5}},
            )
        return httpx.Response(
            status_code=200,
            json={"ok": True, "result": {"message_id": 1001}},
        )

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=2,
        transport=httpx.MockTransport(mock_transport),
    )

    res = client.send_message("Test 429 backoff")
    assert res["ok"] is True
    assert attempts == 2
    assert len(recorded_sleeps) == 1
    assert round(recorded_sleeps[0], 2) == 2.70


def test_rate_limit_429_multiple_retries_loop(monkeypatch):
    """Asserts client loops through multiple 429 backoffs before succeeding."""
    recorded_sleeps = []
    monkeypatch.setattr("time.sleep", lambda s: recorded_sleeps.append(s))

    attempts = 0

    def mock_transport(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts in (1, 2, 3):
            return httpx.Response(
                status_code=429,
                json={"ok": False, "parameters": {"retry_after": float(attempts)}},
            )
        return httpx.Response(
            status_code=200,
            json={"ok": True, "result": {"message_id": 1002}},
        )

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=3,
        transport=httpx.MockTransport(mock_transport),
    )

    res = client.send_message("Test multi 429")
    assert res["ok"] is True
    assert attempts == 4
    assert len(recorded_sleeps) == 3
    assert [round(s, 2) for s in recorded_sleeps] == [1.2, 2.2, 3.2]


def test_rate_limit_429_exhaustion_raises_rate_limit_error(monkeypatch):
    """Asserts client exhausts retries on persistent 429 and raises TelegramRateLimitError."""
    monkeypatch.setattr("time.sleep", lambda s: None)

    attempts = 0

    def mock_transport(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            status_code=429,
            json={"ok": False, "parameters": {"retry_after": 5.0}},
        )

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=2,
        transport=httpx.MockTransport(mock_transport),
    )

    with pytest.raises(TelegramRateLimitError) as exc_info:
        client.send_message("Exhaust retries")

    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after == 5.0
    assert attempts == 3


def test_rate_limit_429_large_retry_after_capped_at_60s(monkeypatch):
    """Asserts client caps huge retry_after values at 60.0s to prevent hanging worker."""
    recorded_sleeps = []
    monkeypatch.setattr("time.sleep", lambda s: recorded_sleeps.append(s))

    attempts = 0

    def mock_transport(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                status_code=429,
                json={"ok": False, "parameters": {"retry_after": 3600.0}},
            )
        return httpx.Response(status_code=200, json={"ok": True, "result": {}})

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=1,
        transport=httpx.MockTransport(mock_transport),
    )

    client.send_message("Huge retry_after")
    assert len(recorded_sleeps) == 1
    assert recorded_sleeps[0] == 60.0


def test_rate_limit_429_string_retry_after_parsed(monkeypatch):
    """Asserts client handles string-encoded retry_after (e.g. '3')."""
    recorded_sleeps = []
    monkeypatch.setattr("time.sleep", lambda s: recorded_sleeps.append(s))

    attempts = 0

    def mock_transport(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                status_code=429,
                json={"ok": False, "parameters": {"retry_after": "3"}},
            )
        return httpx.Response(status_code=200, json={"ok": True, "result": {}})

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=1,
        transport=httpx.MockTransport(mock_transport),
    )

    client.send_message("String retry_after")
    assert len(recorded_sleeps) == 1
    assert round(recorded_sleeps[0], 2) == 3.20


# =====================================================================
# 3. HTTP 400 BAD REQUEST HTML PARSE FALLBACK
# =====================================================================

def test_html_parse_error_transparent_plain_text_fallback():
    """Asserts client automatically drops parse_mode and retries on 400 'can't parse entities'."""
    received_requests = []

    def mock_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        received_requests.append(body)

        if len(received_requests) == 1:
            return httpx.Response(
                status_code=400,
                text="Bad Request: can't parse entities: Character '<' is reserved and must be escaped",
            )
        return httpx.Response(
            status_code=200,
            json={"ok": True, "result": {"message_id": 777, "text": body["text"]}},
        )

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        transport=httpx.MockTransport(mock_transport),
    )

    malformed_msg = "Attenzione: <tag_non_chiuso e testo & non sanitizzato"
    res = client.send_message(text=malformed_msg, parse_mode="HTML")

    assert res["ok"] is True
    assert len(received_requests) == 2
    assert received_requests[0].get("parse_mode") == "HTML"
    assert "parse_mode" not in received_requests[1]
    assert received_requests[1]["text"] == malformed_msg


def test_html_parse_error_case_insensitivity_and_json_response():
    """Asserts fallback triggers when error text is embedded inside a JSON body with varied casing."""
    received_requests = []

    def mock_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        received_requests.append(body)

        if len(received_requests) == 1:
            return httpx.Response(
                status_code=400,
                json={
                    "ok": False,
                    "error_code": 400,
                    "description": "Bad Request: CAN'T PARSE ENTITIES: unclosed tag",
                },
            )
        return httpx.Response(status_code=200, json={"ok": True, "result": {}})

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        transport=httpx.MockTransport(mock_transport),
    )

    res = client.send_message("<b>unclosed", parse_mode="HTML")
    assert res["ok"] is True
    assert len(received_requests) == 2
    assert "parse_mode" not in received_requests[1]


def test_http_400_non_entity_error_does_not_trigger_fallback():
    """Asserts non-entity 400 errors (e.g. empty text or message too long) raise TelegramApiError immediately."""
    received_requests = []

    def mock_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        received_requests.append(body)
        return httpx.Response(
            status_code=400,
            json={"ok": False, "description": "Bad Request: message is too long"},
        )

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        transport=httpx.MockTransport(mock_transport),
    )

    with pytest.raises(TelegramApiError) as exc_info:
        client.send_message("Too long" * 5000, parse_mode="HTML")

    assert exc_info.value.status_code == 400
    assert "message is too long" in str(exc_info.value)
    assert len(received_requests) == 1


def test_html_parse_fallback_also_fails_propagates_cleanly():
    """Asserts when the fallback attempt itself fails, TelegramApiError is raised cleanly."""
    attempts = 0

    def mock_transport(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(status_code=400, text="Bad Request: can't parse entities")
        return httpx.Response(status_code=500, text="Internal Server Error")

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        transport=httpx.MockTransport(mock_transport),
    )

    with pytest.raises(TelegramApiError) as exc_info:
        client.send_message("Crash test", parse_mode="HTML")

    assert exc_info.value.status_code == 400
    assert attempts == 2


# =====================================================================
# 4. TOKEN MASKING & SECRET LEAKAGE PREVENTION
# =====================================================================

def test_mask_token_helper():
    """Asserts mask_token replaces the secret token with [BOT_TOKEN_REDACTED]."""
    raw_url = f"https://api.telegram.org/bot{MOCK_BOT_TOKEN}/sendMessage"
    masked = mask_token(raw_url, MOCK_BOT_TOKEN)
    assert MOCK_BOT_TOKEN not in masked
    assert "[BOT_TOKEN_REDACTED]" in masked

    assert mask_token("no secrets here", MOCK_BOT_TOKEN) == "no secrets here"
    assert mask_token("url", "") == "url"


def test_token_masked_in_bot_logger_and_api_exceptions(caplog):
    """Asserts bot token is masked in mail_manager.telegram.bot logger and TelegramApiError string."""
    def mock_transport(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=401,
            json={"ok": False, "description": f"Unauthorized token {MOCK_BOT_TOKEN}"},
        )

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        transport=httpx.MockTransport(mock_transport),
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(TelegramApiError) as exc_info:
            client.send_message("Test token leak")

    exc_str = str(exc_info.value)
    assert MOCK_BOT_TOKEN not in exc_str, "CRITICAL: Bot token was exposed in TelegramApiError string!"
    assert "[BOT_TOKEN_REDACTED]" in exc_str

    bot_records = [r for r in caplog.records if r.name == "mail_manager.telegram.bot"]
    for record in bot_records:
        assert MOCK_BOT_TOKEN not in record.message, f"CRITICAL: Bot token leaked in bot log record: {record.message}"


def test_token_masked_in_bot_429_logs(caplog, monkeypatch):
    """Asserts bot token is masked in mail_manager.telegram.bot warning logs during 429 backoff."""
    monkeypatch.setattr("time.sleep", lambda s: None)

    attempts = 0

    def mock_transport(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(status_code=429, json={"parameters": {"retry_after": 0.01}})
        return httpx.Response(status_code=200, json={"ok": True, "result": {}})

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=1,
        transport=httpx.MockTransport(mock_transport),
    )

    with caplog.at_level(logging.DEBUG):
        client.send_message("Test 429 log masking")

    bot_records = [r for r in caplog.records if r.name == "mail_manager.telegram.bot"]
    for record in bot_records:
        assert MOCK_BOT_TOKEN not in record.message, f"CRITICAL: Bot token leaked in 429 log: {record.message}"


# =====================================================================
# 5. NETWORK RESILIENCE, TIMEOUTS & RETRIES
# =====================================================================

def test_network_connect_timeout_retry_loop(monkeypatch):
    """Asserts client retries on httpx.ConnectTimeout with exponential backoff."""
    recorded_sleeps = []
    monkeypatch.setattr("time.sleep", lambda s: recorded_sleeps.append(s))

    attempts = 0

    def mock_transport(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise httpx.ConnectTimeout("Connect timeout to gateway")
        return httpx.Response(status_code=200, json={"ok": True, "result": {}})

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=3,
        transport=httpx.MockTransport(mock_transport),
    )

    res = client.send_message("Timeout recovery")
    assert res["ok"] is True
    assert attempts == 3
    assert len(recorded_sleeps) == 2
    assert recorded_sleeps == [0.5, 1.0]


def test_network_read_timeout_retry_success(monkeypatch):
    """Asserts client retries on httpx.ReadTimeout and recovers."""
    monkeypatch.setattr("time.sleep", lambda s: None)

    attempts = 0

    def mock_transport(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("Server took too long to send response headers")
        return httpx.Response(status_code=200, json={"ok": True, "result": {}})

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=2,
        transport=httpx.MockTransport(mock_transport),
    )

    res = client.send_message("Read timeout recovery")
    assert res["ok"] is True
    assert attempts == 2


def test_network_error_exhaustion_raises_api_error(monkeypatch):
    """Asserts continuous network failure raises TelegramApiError when max_retries is reached."""
    monkeypatch.setattr("time.sleep", lambda s: None)

    def mock_transport(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("DNS resolution failed")

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=2,
        transport=httpx.MockTransport(mock_transport),
    )

    with pytest.raises(TelegramApiError) as exc_info:
        client.send_message("Network exhaustion")

    assert "network error" in str(exc_info.value).lower()


# =====================================================================
# 6. PING CONNECTIVITY TEST & CLI RUNNER
# =====================================================================

def test_ping_connectivity_success():
    """Asserts test_ping verifies getMe and sends confirmation to authorized chat."""
    sent_endpoints = []

    def mock_transport(request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.split("/")[-1]
        sent_endpoints.append(endpoint)

        if endpoint == "getMe":
            return httpx.Response(
                status_code=200,
                json={"ok": True, "result": {"id": 12345, "is_bot": True, "username": "Maiil78_bot"}},
            )
        if endpoint == "sendMessage":
            data = json.loads(request.content.decode("utf-8"))
            assert data["chat_id"] == AUTH_CHAT_ID
            assert "@Maiil78_bot" in data["text"]
            assert str(AUTH_CHAT_ID) in data["text"]
            return httpx.Response(status_code=200, json={"ok": True, "result": {"message_id": 999}})

        return httpx.Response(status_code=404)

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        transport=httpx.MockTransport(mock_transport),
    )

    assert client.test_ping() is True
    assert sent_endpoints == ["getMe", "sendMessage"]


def test_ping_connectivity_fails_gracefully_on_auth_error():
    """Asserts test_ping returns False without throwing unhandled exceptions when getMe fails."""
    def mock_transport(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=401, json={"ok": False, "description": "Invalid token"})

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        transport=httpx.MockTransport(mock_transport),
    )

    assert client.test_ping() is False


def test_ping_connectivity_dry_run_no_http():
    """Asserts test_ping in dry-run mode returns True without any HTTP requests."""
    called = False

    def mock_transport(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(status_code=200, json={"ok": True})

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        dry_run=True,
        transport=httpx.MockTransport(mock_transport),
    )

    assert client.test_ping() is True
    assert called is False


def test_ping_telegram_command_cli_runner(monkeypatch):
    """Asserts ping_telegram_command returns 0 on success and 1 on error."""
    with patch("mail_manager.telegram.bot.TelegramBotClient") as MockClient:
        instance = MockClient.return_value

        instance.test_ping.return_value = True
        assert ping_telegram_command() == 0

        instance.test_ping.return_value = False
        assert ping_telegram_command() == 1

        instance.test_ping.side_effect = RuntimeError("Fatal crash")
        assert ping_telegram_command() == 1


# =====================================================================
# 7. TELEGRAM NOTIFIER FACADE STRESS & RESILIENCE
# =====================================================================

def test_notifier_immediate_alert_chunk_failure_returns_false():
    """Asserts send_immediate_alert returns False if any chunk fails to dispatch."""
    mock_client = MagicMock()
    mock_client.send_message_chunked.return_value = [{"ok": True}, {"ok": False}]

    notifier = TelegramNotifier(bot_client=mock_client)
    email = EmailMessage(
        id="stress_1",
        thread_id="th_1",
        sender="Vittorio <vittorio@example.com>",
        recipient="francesco05.martiri@gmail.com",
        subject="Important notice",
        snippet="Snippet text",
        body_text="Body text",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={},
    )
    clf = EmailClassificationResult(
        message_id="stress_1",
        primary_category=PrimaryCategory.PERSONAL_CONVERSATIONS,
        confidence=0.98,
        summary="Sintesi",
    )

    success = notifier.send_immediate_alert(email, clf)
    assert success is False


def test_notifier_digest_report_handles_empty_stats_and_proposals():
    """Asserts send_digest_report handles zeroed and boundary statistics gracefully."""
    mock_client = MagicMock()
    mock_client.send_message_chunked.return_value = [{"ok": True}]

    notifier = TelegramNotifier(bot_client=mock_client)
    stats = DigestWindowStats(
        window_start_timestamp=0,
        window_end_timestamp=0,
        promotions_neutralized=0,
        personal_messages=0,
        transactional_messages=0,
    )

    success = notifier.send_digest_report(
        stats=stats,
        personal_summaries=[],
        transactional_summaries=[],
        proposals=[],
    )
    assert success is True
    mock_client.send_message_chunked.assert_called_once()
    msg_text = mock_client.send_message_chunked.call_args[0][0]
    assert "Promozioni Neutralizzate:</b> <b>0</b>" in msg_text
    assert "Nessuna nuova comunicazione personale" in msg_text


def test_notifier_category_proposal_callback_payload_structure():
    """Asserts send_category_proposal formats buttons and callback data correctly."""
    mock_client = MagicMock()
    mock_client.send_message.return_value = {"ok": True}

    notifier = TelegramNotifier(bot_client=mock_client)
    proposal = EmergingPatternProposal(
        category_slug="fatture_luce_gas",
        proposed_label_name="Bollette Energia",
        description="Fatture Enel ed Eni",
        sample_subject="Bolletta Bimestre",
    )

    assert notifier.send_category_proposal(proposal) is True
    _, kwargs = mock_client.send_message.call_args
    assert "reply_markup" in kwargs
    keyboard = kwargs["reply_markup"]["inline_keyboard"]
    assert keyboard[0][0]["callback_data"] == "cat:app:fatture_luce_gas"
    assert keyboard[0][1]["callback_data"] == "cat:rej:fatture_luce_gas"


# =====================================================================
# 8. CONNECTION POOLING & LIFECYCLE MANAGEMENT
# =====================================================================

def test_client_connection_reuse_and_close():
    """Asserts TelegramBotClient reuses the underlying httpx client and closes properly."""
    client = TelegramBotClient(token=MOCK_BOT_TOKEN, authorized_chat_id=AUTH_CHAT_ID)
    c1 = client._get_client()
    c2 = client._get_client()
    assert c1 is c2
    assert not c1.is_closed

    client.close()
    assert c1.is_closed

    c3 = client._get_client()
    assert c3 is not c1
    assert not c3.is_closed
    client.close()


def test_client_context_manager():
    """Asserts context manager safely releases resources upon exit."""
    with TelegramBotClient(token=MOCK_BOT_TOKEN, authorized_chat_id=AUTH_CHAT_ID) as client:
        c = client._get_client()
        assert not c.is_closed
    assert c.is_closed


# =====================================================================
# 9. ADVERSARIAL DEFECT DETECTION SUITE (EMPIRICAL ORACLES)
# =====================================================================

def test_oracle_token_leak_in_httpx_logger(caplog):
    """ORACLE DEFECT 1: Asserts that httpx INFO logger does NOT leak the bot token.

    FAILURE DEMONSTRATES: When httpx logs requests at INFO level (the default for httpx),
    the Telegram Bot API token embedded in the request URL is written to logging output.
    """
    def mock_transport(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=200, json={"ok": True, "result": {}})

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        transport=httpx.MockTransport(mock_transport),
    )

    # Force httpx logger to INFO
    httpx_logger = logging.getLogger("httpx")
    httpx_logger.setLevel(logging.INFO)

    with caplog.at_level(logging.INFO):
        client.send_message("Test httpx logging")

    httpx_records = [r for r in caplog.records if r.name.startswith("httpx")]
    for record in httpx_records:
        assert MOCK_BOT_TOKEN not in record.message, (
            f"SECURITY DEFECT: Bot token leaked in httpx logger output: '{record.message}'! "
            f"TelegramBotClient._get_client() must silence httpx logger."
        )


def test_oracle_token_leak_in_network_error_exception_string(caplog):
    """ORACLE DEFECT 2: Asserts bot token is masked when a network exception contains the request URL.

    FAILURE DEMONSTRATES: bot.py:291-292 formats net_err directly into logger.error and TelegramApiError
    without passing it through mask_token. If the network error contains the URL, the token is leaked.
    """
    def mock_transport(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Connection failed for url: {request.url}")

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=0,
        transport=httpx.MockTransport(mock_transport),
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(TelegramApiError) as exc_info:
            client.send_message("Test net error token leak")

    assert MOCK_BOT_TOKEN not in str(exc_info.value), (
        f"SECURITY DEFECT: Bot token leaked in TelegramApiError string: {exc_info.value}! "
        f"bot.py:292 must mask net_err with mask_token."
    )


def test_oracle_429_null_parameters_crash():
    """ORACLE DEFECT 3A: Asserts client handles 429 response when 'parameters' is null (None).

    FAILURE DEMONSTRATES: bot.py:214 crashes with AttributeError ('NoneType' object has no attribute 'get')
    when Telegram or proxy returns `{'parameters': null}`.
    """
    def mock_transport(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=429, json={"parameters": None})

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=0,
        transport=httpx.MockTransport(mock_transport),
    )

    # Must raise TelegramRateLimitError or TelegramApiError, NOT AttributeError
    try:
        client.send_message("Test null parameters")
    except (TelegramRateLimitError, TelegramApiError):
        pass  # Expected graceful error handling
    except AttributeError as err:
        pytest.fail(f"RESILIENCE DEFECT: 429 response with null parameters crashed with AttributeError: {err}")


def test_oracle_429_null_retry_after_crash():
    """ORACLE DEFECT 3B: Asserts client handles 429 response when 'retry_after' is null (None).

    FAILURE DEMONSTRATES: bot.py:213-215 crashes with TypeError ('float() argument must be string or number, not NoneType')
    when Telegram or proxy returns `{'parameters': {'retry_after': null}}`.
    """
    def mock_transport(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=429, json={"parameters": {"retry_after": None}})

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=0,
        transport=httpx.MockTransport(mock_transport),
    )

    try:
        client.send_message("Test null retry_after")
    except (TelegramRateLimitError, TelegramApiError):
        pass  # Expected graceful error handling
    except TypeError as err:
        pytest.fail(f"RESILIENCE DEFECT: 429 response with null retry_after crashed with TypeError: {err}")


def test_oracle_429_negative_retry_after_sleep_crash(monkeypatch):
    """ORACLE DEFECT 3C: Asserts client clamps negative retry_after to prevent ValueError in time.sleep.

    FAILURE DEMONSTRATES: bot.py:217 calculates sleep_sec = min(-5 + 0.2, 60.0) = -4.8s,
    causing time.sleep(-4.8) to crash with ValueError ('sleep length must be non-negative').
    """
    attempts = 0

    def mock_transport(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(status_code=429, json={"parameters": {"retry_after": -5.0}})
        return httpx.Response(status_code=200, json={"ok": True, "result": {}})

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        max_retries=1,
        transport=httpx.MockTransport(mock_transport),
    )

    try:
        res = client.send_message("Test negative retry_after")
        assert res["ok"] is True
    except ValueError as err:
        pytest.fail(f"RESILIENCE DEFECT: Negative retry_after crashed time.sleep with ValueError: {err}")


def test_oracle_html_fallback_200_ok_false_raises_api_error():
    """ORACLE DEFECT 4: Asserts fallback response with HTTP 200 and ok=False raises TelegramApiError.

    FAILURE DEMONSTRATES: bot.py:245-246 returns fb_resp.json() directly when fb_resp.is_success is True,
    without checking `if not data.get('ok'): raise TelegramApiError(...)`.
    """
    attempts = 0

    def mock_transport(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(status_code=400, text="Bad Request: can't parse entities")
        # Second attempt (fallback): Returns 200 OK but body is ok=False
        return httpx.Response(
            status_code=200,
            json={"ok": False, "description": "Unknown downstream Telegram error"},
        )

    client = TelegramBotClient(
        token=MOCK_BOT_TOKEN,
        authorized_chat_id=AUTH_CHAT_ID,
        transport=httpx.MockTransport(mock_transport),
    )

    with pytest.raises(TelegramApiError) as exc_info:
        client.send_message("Test fallback ok false", parse_mode="HTML")

    assert "response not ok" in str(exc_info.value).lower()
