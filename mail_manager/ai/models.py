"""Data models and Pydantic V2 schemas for AI email categorization and synthesis."""

from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class PrimaryCategory(str, Enum):
    """Canonical classification categories for incoming emails."""

    PROMOTIONS_DISCOUNTS = "promotions_discounts"
    PERSONAL_CONVERSATIONS = "personal_conversations"
    TRANSACTIONAL_NOTIFICATIONS = "transactional_notifications"
    OTHER = "other"


class EmergingPatternProposal(BaseModel):
    """Structured proposal for a recurring thematic category discovered by the AI.

    Must be explicitly approved by the user via Telegram before any Gmail label
    or automated rule is created.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)

    category_slug: str = Field(
        ...,
        description="Machine-readable snake_case identifier (e.g., 'receipts_invoices', 'travel_bookings').",
    )
    proposed_label_name: str = Field(
        ...,
        description="Human-readable Italian label name for Gmail and Telegram UI (e.g., 'Ricevute e Fatture').",
    )
    description: str = Field(
        ...,
        description="Concise Italian description of the recurring pattern detected in sender, subject, or content.",
    )
    sample_subject: str = Field(
        default="",
        description="Exemplary subject line representing this cluster.",
    )
    suggested_action: str = Field(
        default="apply_label_keep_unread",
        description="Proposed workflow action ('apply_label_keep_unread', 'apply_label_mark_read', 'apply_label_archive').",
    )
    confidence: float = Field(
        default=0.85,
        ge=0.0,
        le=1.0,
        description="Model confidence level for this proposed grouping.",
    )


class EmailClassificationResult(BaseModel):
    """Complete analysis and classification result for a single email message."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    message_id: str = Field(
        ...,
        description="Unique Gmail message ID matching EmailMessage.id.",
    )
    primary_category: PrimaryCategory = Field(
        ...,
        description="Primary assigned category (promotions_discounts, personal_conversations, transactional_notifications, other).",
    )
    confidence: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description="Model confidence score between 0.0 and 1.0.",
    )
    summary: str = Field(
        ...,
        description="Concise 1-2 sentence summary in Italian.",
    )
    reasoning: str = Field(
        default="",
        description="Brief Italian rationale for the classification decision.",
    )
    emerging_proposal: Optional[EmergingPatternProposal] = Field(
        default=None,
        description="Populated only if email belongs to an emerging cluster candidate for human approval.",
    )
    is_personal_urgent: bool = Field(
        default=False,
        description="True if personal email contains time-sensitive matters, social invitations, or urgent requests.",
    )

    @property
    def is_promotional(self) -> bool:
        """Returns True if email is classified as promotional newsletter or commercial discount."""
        return self.primary_category == PrimaryCategory.PROMOTIONS_DISCOUNTS

    @property
    def is_personal(self) -> bool:
        """Returns True if email is classified as direct personal communication."""
        return self.primary_category == PrimaryCategory.PERSONAL_CONVERSATIONS

    @property
    def is_transactional(self) -> bool:
        """Returns True if email is classified as operational or transactional notification."""
        return self.primary_category == PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS


class BatchEmailClassificationResult(BaseModel):
    """Schema for batch email classification requests, enabling multiple emails per API call."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    classifications: list[EmailClassificationResult] = Field(
        default_factory=list,
        description="List of classification results matching the input messages.",
    )

    def by_message_id(self) -> dict[str, EmailClassificationResult]:
        """Convenience dictionary indexed by message_id."""
        return {item.message_id: item for item in self.classifications}
