"""Tests for Gemini AI CategorizationEngine, batching, rate-limiting, and resilient fallback."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from unittest.mock import MagicMock

import pytest

from mail_manager.ai.classifier import CategorizationEngine
from mail_manager.ai.models import (
    BatchEmailClassificationResult,
    EmailClassificationResult,
    EmergingPatternProposal,
    PrimaryCategory,
)
from mail_manager.gmail.models import EmailMessage


class MockResponse:
    """Mock Gemini API response with .text property."""

    def __init__(self, text: str):
        self.text = text


def _create_synthetic_email(msg_id: str, subject: str = "Test Subject") -> EmailMessage:
    return EmailMessage(
        id=msg_id,
        thread_id=f"th_{msg_id}",
        sender="Mittente <mittente@example.com>",
        recipient="francesco05.martiri@gmail.com",
        subject=subject,
        snippet="Snippet di prova",
        body_text="Testo del corpo di prova per la classificazione",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={},
    )


def test_classifier_init_with_valid_api_key():
    """Engine initializes client when GEMINI_API_KEY is provided."""
    engine = CategorizationEngine(api_key="AIzaSyDummyTestKey1234567890")
    assert engine.api_key == "AIzaSyDummyTestKey1234567890"
    assert engine._client is not None
    assert engine._has_gemini is True


def test_classifier_init_without_api_key_defaults_to_heuristic(monkeypatch):
    """Engine defaults to heuristic classification when api_key is None."""
    monkeypatch.setenv("GEMINI_API_KEY", "")
    engine = CategorizationEngine(api_key=None)
    assert engine._client is None
    assert engine._has_gemini is False


def test_classifier_dry_run_mode_skips_gemini(mock_gemini_client, sample_email_promo):
    """Engine uses heuristic classification and makes zero API calls in dry_run mode."""
    engine = CategorizationEngine(client=mock_gemini_client, dry_run=True)
    result = engine.classify_email(sample_email_promo)
    assert result.is_promotional is True
    assert mock_gemini_client.models.generate_content.call_count == 0


def test_classifier_single_email_happy_path(mock_gemini_client, sample_email_personal):
    """Single email classification parses Gemini structured JSON correctly."""
    mock_result = EmailClassificationResult(
        message_id=sample_email_personal.id,
        primary_category=PrimaryCategory.PERSONAL_CONVERSATIONS,
        confidence=0.98,
        summary="Messaggio personale da Mario per la cena di sabato.",
        reasoning="Mittente privato su Gmail, tono amichevole.",
        is_personal_urgent=False,
    )
    batch_resp = BatchEmailClassificationResult(classifications=[mock_result])
    mock_gemini_client.models.generate_content.return_value = MockResponse(batch_resp.model_dump_json())

    engine = CategorizationEngine(client=mock_gemini_client, dry_run=False, min_request_interval=0.0)
    result = engine.classify_email(sample_email_personal)

    assert result.message_id == sample_email_personal.id
    assert result.primary_category == PrimaryCategory.PERSONAL_CONVERSATIONS
    assert result.confidence == 0.98
    assert "Mario" in result.summary
    assert mock_gemini_client.models.generate_content.call_count == 1


def test_classifier_batch_happy_path(mock_gemini_client, sample_email_promo, sample_email_bank):
    """Batch of emails classified in single API call with matched message_ids."""
    r1 = EmailClassificationResult(
        message_id=sample_email_promo.id,
        primary_category=PrimaryCategory.PROMOTIONS_DISCOUNTS,
        confidence=0.99,
        summary="Saldi calzature Zalando.",
    )
    r2 = EmailClassificationResult(
        message_id=sample_email_bank.id,
        primary_category=PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS,
        confidence=0.97,
        summary="Bonifico bancario Fineco.",
    )
    batch_resp = BatchEmailClassificationResult(classifications=[r1, r2])
    mock_gemini_client.models.generate_content.return_value = MockResponse(batch_resp.model_dump_json())

    engine = CategorizationEngine(client=mock_gemini_client, dry_run=False, min_request_interval=0.0)
    results = engine.classify_batch([sample_email_promo, sample_email_bank])

    assert len(results) == 2
    assert results[0].message_id == sample_email_promo.id
    assert results[1].message_id == sample_email_bank.id
    assert mock_gemini_client.models.generate_content.call_count == 1


def test_classifier_batch_chunking_over_size(mock_gemini_client):
    """35 emails chunked into exactly 3 API calls (15, 15, 5)."""
    emails = [_create_synthetic_email(f"msg_{i}") for i in range(35)]

    def side_effect(model, contents, config):
        # Extract message IDs from contents or return mock for that chunk
        chunk_results = []
        for em in emails:
            if f"ID: {em.id}\n" in contents:
                chunk_results.append(
                    EmailClassificationResult(
                        message_id=em.id,
                        primary_category=PrimaryCategory.OTHER,
                        confidence=0.9,
                        summary=f"Sintesi per {em.id}",
                    )
                )
        return MockResponse(BatchEmailClassificationResult(classifications=chunk_results).model_dump_json())

    mock_gemini_client.models.generate_content.side_effect = side_effect

    engine = CategorizationEngine(
        client=mock_gemini_client,
        batch_size=15,
        dry_run=False,
        min_request_interval=0.0,
    )
    results = engine.classify_batch(emails)

    assert len(results) == 35
    assert mock_gemini_client.models.generate_content.call_count == 3


def test_classifier_rate_limit_throttle_delay(mock_gemini_client, monkeypatch):
    """Enforces min_request_interval (4.1s) delay between successive requests."""
    sleep_calls: list[float] = []
    monkeypatch.setattr("time.sleep", lambda s: sleep_calls.append(s))

    emails = [_create_synthetic_email(f"msg_{i}") for i in range(2)]

    def side_effect(model, contents, config):
        return MockResponse(
            BatchEmailClassificationResult(
                classifications=[
                    EmailClassificationResult(
                        message_id="msg_0",
                        primary_category=PrimaryCategory.OTHER,
                        summary="Test",
                    )
                ]
            ).model_dump_json()
        )

    mock_gemini_client.models.generate_content.side_effect = side_effect

    engine = CategorizationEngine(
        client=mock_gemini_client,
        batch_size=1,
        min_request_interval=4.1,
        dry_run=False,
    )
    # First request
    engine.classify_batch([emails[0]])
    # Second request immediately after
    engine.classify_batch([emails[1]])

    assert len(sleep_calls) >= 1
    assert sleep_calls[0] > 0.0


def test_classifier_429_retry_and_success(mock_gemini_client, monkeypatch):
    """API 429 on attempt 1 triggers backoff and succeeds on attempt 2."""
    sleep_calls = []
    monkeypatch.setattr("time.sleep", lambda s: sleep_calls.append(s))

    email = _create_synthetic_email("msg_429")
    success_resp = MockResponse(
        BatchEmailClassificationResult(
            classifications=[
                EmailClassificationResult(
                    message_id="msg_429",
                    primary_category=PrimaryCategory.PERSONAL_CONVERSATIONS,
                    summary="Success after 429",
                )
            ]
        ).model_dump_json()
    )

    # First call raises 429 error, second call succeeds
    mock_gemini_client.models.generate_content.side_effect = [
        RuntimeError("429 ResourceExhausted: Quota exceeded"),
        success_resp,
    ]

    engine = CategorizationEngine(
        client=mock_gemini_client,
        max_retries=2,
        min_request_interval=0.0,
        dry_run=False,
    )
    result = engine.classify_email(email)

    assert result.message_id == "msg_429"
    assert result.summary == "Success after 429"
    assert mock_gemini_client.models.generate_content.call_count == 2
    assert len(sleep_calls) >= 1


def test_classifier_429_max_retries_falls_back_to_heuristic(mock_gemini_client, monkeypatch):
    """Persistent 429 exhausting max_retries falls back to heuristic without exception."""
    monkeypatch.setattr("time.sleep", lambda s: None)
    email = EmailMessage(
        id="msg_fallback",
        thread_id="th_f",
        sender="Newsletter Zalando <promo@zalando.it>",
        recipient="francesco05.martiri@gmail.com",
        subject="Sconto speciale del -40%",
        snippet="Saldi di stagione",
        body_text="Approfitta degli sconti.",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={"List-Unsubscribe": "<https://zalando.it/unsub>"},
    )

    # Always raise 429
    mock_gemini_client.models.generate_content.side_effect = RuntimeError("429 ResourceExhausted")

    engine = CategorizationEngine(
        client=mock_gemini_client,
        max_retries=2,
        min_request_interval=0.0,
        dry_run=False,
    )
    result = engine.classify_email(email)

    # Should not raise, should fall back to heuristic
    assert result.message_id == "msg_fallback"
    assert result.is_promotional is True


def test_classifier_500_server_error_fallback(mock_gemini_client):
    """HTTP 500 error triggers retry and fallback to heuristic classifier."""
    email = EmailMessage(
        id="msg_500",
        thread_id="th_500",
        sender="Luca Rossi <lucarossi@gmail.com>",
        recipient="francesco05.martiri@gmail.com",
        subject="Ci vediamo domani?",
        snippet="Ciao Francesco, ci sei domani?",
        body_text="Ciao Francesco, ci sei domani?",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={},
    )
    mock_gemini_client.models.generate_content.side_effect = RuntimeError("500 Internal Server Error")

    engine = CategorizationEngine(
        client=mock_gemini_client,
        max_retries=1,
        min_request_interval=0.0,
        dry_run=False,
    )
    result = engine.classify_email(email)

    assert result.message_id == "msg_500"
    assert result.is_personal is True


def test_classifier_malformed_json_triggers_heuristic_fallback(mock_gemini_client):
    """Invalid non-JSON response from model falls back safely to heuristic."""
    email = EmailMessage(
        id="msg_malformed",
        thread_id="th_mal",
        sender="FinecoBank <servizi@finecobank.com>",
        recipient="francesco05.martiri@gmail.com",
        subject="Conferma bonifico disposto",
        snippet="Bonifico eseguito con successo",
        body_text="Bonifico di Euro 100 eseguito.",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={"Auto-Submitted": "auto-generated"},
    )
    mock_gemini_client.models.generate_content.return_value = MockResponse("CORRUPTED NON-JSON OUTPUT <<<<>>>>")

    engine = CategorizationEngine(
        client=mock_gemini_client,
        min_request_interval=0.0,
        dry_run=False,
    )
    result = engine.classify_email(email)

    assert result.message_id == "msg_malformed"
    assert result.is_transactional is True


def test_classifier_reconciles_missing_ids_in_batch(mock_gemini_client):
    """If Gemini response omits an email ID, missing item is classified via heuristic."""
    e1 = EmailMessage(
        id="e1",
        thread_id="th_e1",
        sender="Alice <alice@gmail.com>",
        recipient="francesco05.martiri@gmail.com",
        subject="Email 1",
        snippet="Snippet 1",
        body_text="Corpo 1",
        date=datetime.now(timezone.utc),
        label_ids=[],
        headers={},
    )
    e2 = EmailMessage(
        id="e2",
        thread_id="th_e2",
        sender="Zalando <promo@zalando.it>",
        recipient="francesco05.martiri@gmail.com",
        subject="Saldi sconto",
        snippet="Snippet 2",
        body_text="Sconti",
        date=datetime.now(timezone.utc),
        label_ids=[],
        headers={"List-Unsubscribe": "<https://unsub.com>"},
    )

    # Gemini only returns result for e1, forgets e2
    gemini_resp = BatchEmailClassificationResult(
        classifications=[
            EmailClassificationResult(
                message_id="e1",
                primary_category=PrimaryCategory.PERSONAL_CONVERSATIONS,
                summary="Sintesi per Alice",
            )
        ]
    )
    mock_gemini_client.models.generate_content.return_value = MockResponse(gemini_resp.model_dump_json())

    engine = CategorizationEngine(
        client=mock_gemini_client,
        min_request_interval=0.0,
        dry_run=False,
    )
    results = engine.classify_batch([e1, e2])

    assert len(results) == 2
    assert results[0].message_id == "e1"
    assert results[0].summary == "Sintesi per Alice"
    assert results[1].message_id == "e2"
    assert results[1].is_promotional is True  # Reconciled via heuristic!


def test_classifier_system_instruction_and_config(mock_gemini_client):
    """Verify system instruction, temperature=0.1, and JSON schema passed to config."""
    email = _create_synthetic_email("msg_cfg")
    batch_resp = BatchEmailClassificationResult(
        classifications=[
            EmailClassificationResult(
                message_id="msg_cfg",
                primary_category=PrimaryCategory.OTHER,
                summary="Test",
            )
        ]
    )
    mock_gemini_client.models.generate_content.return_value = MockResponse(batch_resp.model_dump_json())

    engine = CategorizationEngine(
        client=mock_gemini_client,
        temperature=0.1,
        min_request_interval=0.0,
        dry_run=False,
    )
    engine.classify_email(email)

    call_args = mock_gemini_client.models.generate_content.call_args
    assert call_args is not None
    kwargs = call_args.kwargs
    config = kwargs.get("config")
    assert config is not None
    assert config.temperature == 0.1
    assert config.response_mime_type == "application/json"
    assert "francesco05.martiri@gmail.com" in config.system_instruction


def test_classifier_with_approved_registry_prompt_injection(mock_gemini_client):
    """Verify registry instructions are injected into system instruction."""
    registry = MagicMock()
    registry.build_prompt_injection.return_value = "CATEGORIE PERSONALIZZATE: Receipts"
    email = _create_synthetic_email("msg_reg")
    batch_resp = BatchEmailClassificationResult(
        classifications=[
            EmailClassificationResult(
                message_id="msg_reg",
                primary_category=PrimaryCategory.OTHER,
                summary="Test",
            )
        ]
    )
    mock_gemini_client.models.generate_content.return_value = MockResponse(batch_resp.model_dump_json())

    engine = CategorizationEngine(
        client=mock_gemini_client,
        registry=registry,
        min_request_interval=0.0,
        dry_run=False,
    )
    engine.classify_email(email)

    call_args = mock_gemini_client.models.generate_content.call_args
    config = call_args.kwargs.get("config")
    assert "CATEGORIE PERSONALIZZATE: Receipts" in config.system_instruction


def test_classifier_api_error_code_429(mock_gemini_client, monkeypatch):
    """Verify google.genai.errors.APIError with code 429 triggers retry."""
    from google.genai import errors

    monkeypatch.setattr("time.sleep", lambda s: None)
    api_err = errors.APIError(429, {"error": {"message": "Rate limit reached"}})
    email = _create_synthetic_email("msg_err_429")
    success_resp = MockResponse(
        BatchEmailClassificationResult(
            classifications=[
                EmailClassificationResult(
                    message_id="msg_err_429",
                    primary_category=PrimaryCategory.OTHER,
                    summary="Success after APIError 429",
                )
            ]
        ).model_dump_json()
    )
    mock_gemini_client.models.generate_content.side_effect = [api_err, success_resp]

    engine = CategorizationEngine(
        client=mock_gemini_client,
        max_retries=2,
        min_request_interval=0.0,
        dry_run=False,
    )
    result = engine.classify_email(email)
    assert result.summary == "Success after APIError 429"


def test_classifier_empty_input_list():
    """Passing empty list returns empty list immediately with zero API calls."""
    mock_client = MagicMock()
    engine = CategorizationEngine(client=mock_client)
    assert engine.classify_batch([]) == []
    assert mock_client.models.generate_content.call_count == 0
