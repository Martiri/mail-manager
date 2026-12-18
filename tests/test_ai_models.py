"""Tests for Pydantic V2 AI models and serialization schemas."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from mail_manager.ai.models import (
    BatchEmailClassificationResult,
    EmailClassificationResult,
    EmergingPatternProposal,
    PrimaryCategory,
)


def test_primary_category_enum_values():
    """Verify all 4 canonical values are present and validate string equality."""
    assert PrimaryCategory.PROMOTIONS_DISCOUNTS == "promotions_discounts"
    assert PrimaryCategory.PERSONAL_CONVERSATIONS == "personal_conversations"
    assert PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS == "transactional_notifications"
    assert PrimaryCategory.OTHER == "other"
    assert len(PrimaryCategory) == 4


def test_primary_category_enum_rejects_invalid():
    """Verify ValidationError when instantiating model with invalid category."""
    with pytest.raises(ValidationError):
        EmailClassificationResult(
            message_id="msg_123",
            primary_category="invalid_category",  # type: ignore
            summary="Sintesi test",
        )


def test_emerging_pattern_proposal_valid():
    """Verify valid creation with snake_case slug, label name, and bounds."""
    proposal = EmergingPatternProposal(
        category_slug="receipts_invoices",
        proposed_label_name="Ricevute e Fatture",
        description="Ricevute fiscali e fatture commerciali elettroniche",
        sample_subject="Fattura n. 456 del 2026",
    )
    assert proposal.category_slug == "receipts_invoices"
    assert proposal.proposed_label_name == "Ricevute e Fatture"
    assert proposal.confidence == 0.85
    assert proposal.suggested_action == "apply_label_keep_unread"

    # Verify immutability (frozen=True)
    with pytest.raises(ValidationError):
        proposal.confidence = 0.99  # type: ignore


def test_emerging_pattern_proposal_validation_errors():
    """Verify rejection of confidence < 0.0 or > 1.0."""
    with pytest.raises(ValidationError):
        EmergingPatternProposal(
            category_slug="test_slug",
            proposed_label_name="Test",
            description="Desc",
            confidence=-0.1,
        )
    with pytest.raises(ValidationError):
        EmergingPatternProposal(
            category_slug="test_slug",
            proposed_label_name="Test",
            description="Desc",
            confidence=1.1,
        )


def test_email_classification_result_valid_instantiation():
    """Verify full instantiation, defaults, and helper boolean properties."""
    promo = EmailClassificationResult(
        message_id="msg_promo",
        primary_category=PrimaryCategory.PROMOTIONS_DISCOUNTS,
        confidence=0.95,
        summary="Sconto del 50% su scarpe sportive.",
        reasoning="Header List-Unsubscribe e mittente newsletter.",
    )
    assert promo.is_promotional is True
    assert promo.is_personal is False
    assert promo.is_transactional is False
    assert promo.emerging_proposal is None
    assert promo.is_personal_urgent is False

    pers = EmailClassificationResult(
        message_id="msg_pers",
        primary_category=PrimaryCategory.PERSONAL_CONVERSATIONS,
        confidence=0.90,
        summary="Messaggio personale da Mario Rossi.",
        is_personal_urgent=True,
    )
    assert pers.is_personal is True
    assert pers.is_promotional is False
    assert pers.is_personal_urgent is True

    trans = EmailClassificationResult(
        message_id="msg_trans",
        primary_category=PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS,
        confidence=0.92,
        summary="Notifica bonifico bancario.",
    )
    assert trans.is_transactional is True
    assert trans.is_promotional is False
    assert trans.is_personal is False


def test_email_classification_result_optional_emerging_proposal():
    """Verify emerging_proposal can be populated or defaults to None."""
    proposal = EmergingPatternProposal(
        category_slug="travel_trips",
        proposed_label_name="Viaggi e Voli",
        description="Prenotazioni voli e hotel",
    )
    result = EmailClassificationResult(
        message_id="msg_travel",
        primary_category=PrimaryCategory.OTHER,
        confidence=0.75,
        summary="Conferma prenotazione volo.",
        emerging_proposal=proposal,
    )
    assert result.emerging_proposal is not None
    assert result.emerging_proposal.category_slug == "travel_trips"


def test_email_classification_result_confidence_bounds():
    """Verify rejection of confidence out of [0.0, 1.0] range."""
    with pytest.raises(ValidationError):
        EmailClassificationResult(
            message_id="msg_0",
            primary_category=PrimaryCategory.OTHER,
            confidence=-0.5,
            summary="Test",
        )
    with pytest.raises(ValidationError):
        EmailClassificationResult(
            message_id="msg_0",
            primary_category=PrimaryCategory.OTHER,
            confidence=1.5,
            summary="Test",
        )


def test_batch_email_classification_result_helpers():
    """Verify by_message_id helper correctly maps message IDs."""
    r1 = EmailClassificationResult(
        message_id="msg_1",
        primary_category=PrimaryCategory.PROMOTIONS_DISCOUNTS,
        summary="Promo 1",
    )
    r2 = EmailClassificationResult(
        message_id="msg_2",
        primary_category=PrimaryCategory.PERSONAL_CONVERSATIONS,
        summary="Personal 2",
    )
    batch = BatchEmailClassificationResult(classifications=[r1, r2])
    mapping = batch.by_message_id()
    assert len(mapping) == 2
    assert mapping["msg_1"].primary_category == PrimaryCategory.PROMOTIONS_DISCOUNTS
    assert mapping["msg_2"].primary_category == PrimaryCategory.PERSONAL_CONVERSATIONS


def test_batch_email_classification_empty_list():
    """Verify batch model handles empty list cleanly."""
    batch = BatchEmailClassificationResult()
    assert batch.classifications == []
    assert batch.by_message_id() == {}


def test_model_json_schema_gemini_compatibility():
    """Verify generated JSON schema contains required properties and enum constraints."""
    schema = BatchEmailClassificationResult.model_json_schema()
    assert "properties" in schema
    assert "classifications" in schema["properties"]
    # Verify subschema for EmailClassificationResult
    defs = schema.get("$defs", {})
    assert "EmailClassificationResult" in defs
    result_schema = defs["EmailClassificationResult"]
    assert "message_id" in result_schema["properties"]
    assert "primary_category" in result_schema["properties"]


def test_utf8_italian_character_serialization():
    """Verify accented Italian characters serialize and deserialize losslessly."""
    original = EmailClassificationResult(
        message_id="msg_it",
        primary_category=PrimaryCategory.PERSONAL_CONVERSATIONS,
        confidence=0.88,
        summary="Caffè e tè con papà: perché è così importante vedersi!",
        reasoning="Conversazione amichevole con accenti italiani: à, è, é, ì, ò, ù.",
    )
    json_str = original.model_dump_json()
    assert "Caffè e tè con papà" in json_str
    reloaded = EmailClassificationResult.model_validate_json(json_str)
    assert reloaded == original
