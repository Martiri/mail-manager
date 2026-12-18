"""Dynamic Category Discovery, Recurrence Tracking & Approval Engine.

Enforces strict Human-in-the-Loop constraints (Requirement R2):
- Prohibits automatic Gmail label creation without explicit human consent.
- Accumulates emerging pattern proposals in ./data/emerging_clusters.json (0o600 POSIX security).
- Evaluates a 7-day sliding window threshold (>= 3 occurrences).
- Generates compact Telegram inline approval requests (cat:app:<slug>).
- Maintains the approved categories registry in ./data/approved_categories.json.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from enum import Enum
import html
import json
import logging
from pathlib import Path
from typing import Any, List, Optional, Tuple

from pydantic import BaseModel, Field

from mail_manager.ai.models import EmergingPatternProposal
from mail_manager.core.security import (
    enforce_file_permissions,
    secure_read_text,
    secure_write_text,
)
from mail_manager.gmail.models import EmailMessage

logger = logging.getLogger("mail_manager.ai.discovery")

DEFAULT_RECURRENCE_THRESHOLD: int = 3
DEFAULT_SLIDING_WINDOW_DAYS: int = 7
DEFAULT_MUTE_DURATION_DAYS: int = 30
DEFAULT_COOLDOWN_DAYS: int = 7
MAX_STORED_OCCURRENCES: int = 50
MAX_SAMPLES: int = 3


class ClusterStatus(str, Enum):
    """Lifecycle statuses for an emerging thematic cluster."""

    PENDING_ACCUMULATION = "pending_accumulation"
    PROPOSED_PENDING_APPROVAL = "proposed"
    APPROVED = "approved"
    REJECTED = "rejected"
    MUTED = "muted"


class ClusterOccurrence(BaseModel):
    """Metadata of an individual email matching a candidate cluster."""

    message_id: str
    sender: str
    subject: str
    received_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class EmergingCluster(BaseModel):
    """Persistent tracking state for a thematic cluster."""

    category_slug: str
    proposed_label_name: str
    description: str
    status: ClusterStatus = ClusterStatus.PENDING_ACCUMULATION
    first_seen_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    last_seen_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    occurrences: List[ClusterOccurrence] = Field(default_factory=list)
    proposed_at: Optional[datetime] = None
    approved_at: Optional[datetime] = None
    rejected_at: Optional[datetime] = None
    muted_until: Optional[datetime] = None
    sample_subjects: List[str] = Field(default_factory=list)
    sample_senders: List[str] = Field(default_factory=list)


class EmergingClustersState(BaseModel):
    """Root container schema for ./data/emerging_clusters.json."""

    version: int = 1
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    clusters: dict[str, EmergingCluster] = Field(default_factory=dict)


class ApprovedCategory(BaseModel):
    """Metadata for an active user-approved category."""

    category_slug: str
    label_name: str
    description: str
    gmail_label_id: Optional[str] = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    auto_mark_as_read: bool = False
    keep_unread: bool = True
    notify_telegram: bool = False
    digest_include: bool = True


class ApprovedCategoriesState(BaseModel):
    """Root container schema for ./data/approved_categories.json."""

    version: int = 1
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    categories: dict[str, ApprovedCategory] = Field(default_factory=dict)


class CategoryApprovalRequest(BaseModel):
    """DTO representing a proposal packaged for Telegram notification."""

    category_slug: str
    proposed_label_name: str
    description: str
    occurrence_count: int
    window_days: int
    sample_senders: list[str]
    sample_subjects: list[str]
    callback_approve: str
    callback_reject: str
    formatted_html: str


class ApprovedCategoriesRegistry:
    """Manages the persistent registry of user-approved custom categories."""

    def __init__(self, registry_file: Optional[Path] = None, in_memory: bool = False):
        self.registry_file = registry_file or Path("./data/approved_categories.json")
        self.in_memory = in_memory
        self._state: Optional[ApprovedCategoriesState] = None

    def load(self) -> ApprovedCategoriesState:
        """Load approved categories from disk with 0o600 permissions."""
        if self._state is not None:
            return self._state

        if self.in_memory or not self.registry_file.exists():
            self._state = ApprovedCategoriesState()
            if not self.in_memory:
                self.save(self._state)
            return self._state

        try:
            enforce_file_permissions(self.registry_file, auto_fix=True)
            content = secure_read_text(self.registry_file)
            data = json.loads(content)
            self._state = ApprovedCategoriesState.model_validate(data)
            return self._state
        except Exception as err:
            logger.error("Error loading %s: %s. Resetting to fresh state.", self.registry_file, err)
            self._state = ApprovedCategoriesState()
            self.save(self._state)
            return self._state

    def save(self, state: ApprovedCategoriesState) -> None:
        """Persist state atomically with 0o600 permissions."""
        self._state = state
        if self.in_memory:
            return
        json_str = state.model_dump_json(indent=2)
        secure_write_text(self.registry_file, json_str)

    def is_approved(self, category_slug: str) -> bool:
        """Check if category is currently approved."""
        state = self.load()
        return category_slug in state.categories

    def get_category(self, category_slug: str) -> Optional[ApprovedCategory]:
        """Return an approved category by slug, or None if not approved."""
        state = self.load()
        return state.categories.get(category_slug)

    def get_active_categories(self) -> list[ApprovedCategory]:
        """Return list of all approved categories."""
        state = self.load()
        return list(state.categories.values())

    def register_approval(
        self,
        category_slug: str,
        label_name: str,
        description: str,
        gmail_label_id: Optional[str] = None,
    ) -> ApprovedCategory:
        """Register a new approved category."""
        state = self.load()
        category = ApprovedCategory(
            category_slug=category_slug,
            label_name=label_name,
            description=description,
            gmail_label_id=gmail_label_id,
        )
        state.categories[category_slug] = category
        state.updated_at = datetime.now(timezone.utc)
        self.save(state)
        return category

    def build_prompt_injection(self) -> str:
        """Generate instructions snippet for Gemini system prompt."""
        active = self.get_active_categories()
        if not active:
            return ""
        lines = [
            "\nCATEGORIE PERSONALIZZATE APPROVATE DALL'UTENTE:",
            "Oltre alle tre categorie predefinite, l'utente ha esplicitamente approvato le seguenti etichette:",
        ]
        for cat in active:
            lines.append(f"- '{cat.category_slug}' ('{cat.label_name}'): {cat.description}")
        lines.append(
            "Se un'email corrisponde chiaramente a una di queste, mantieni una 'primary_category' valida "
            "e imposta il relativo 'category_slug' nel campo 'emerging_proposal'."
        )
        return "\n".join(lines)


class CategoryDiscoveryTracker:
    """Stateful engine for detecting recurring thematic clusters and managing approval workflows."""

    def __init__(
        self,
        state_file: Optional[Path] = None,
        registry: Optional[ApprovedCategoriesRegistry] = None,
        recurrence_threshold: int = DEFAULT_RECURRENCE_THRESHOLD,
        sliding_window_days: int = DEFAULT_SLIDING_WINDOW_DAYS,
        mute_duration_days: int = DEFAULT_MUTE_DURATION_DAYS,
        cooldown_days: int = DEFAULT_COOLDOWN_DAYS,
        in_memory: bool = False,
    ):
        self.state_file = state_file or Path("./data/emerging_clusters.json")
        self.in_memory = in_memory
        self.registry = registry or ApprovedCategoriesRegistry(
            registry_file=self.state_file.parent / "approved_categories.json" if not in_memory else None,
            in_memory=in_memory,
        )
        self.recurrence_threshold = recurrence_threshold
        self.sliding_window_days = sliding_window_days
        self.mute_duration_days = mute_duration_days
        self.cooldown_days = cooldown_days
        self._state: Optional[EmergingClustersState] = None

    def load(self) -> EmergingClustersState:
        """Load state from disk with 0o600 permissions."""
        if self._state is not None:
            return self._state

        if self.in_memory or not self.state_file.exists():
            self._state = EmergingClustersState()
            if not self.in_memory:
                self.save(self._state)
            return self._state

        try:
            enforce_file_permissions(self.state_file, auto_fix=True)
            content = secure_read_text(self.state_file)
            data = json.loads(content)
            self._state = EmergingClustersState.model_validate(data)
            return self._state
        except Exception as err:
            logger.error("Error loading %s: %s. Resetting to fresh state.", self.state_file, err)
            try:
                # Backup corrupted file
                backup_path = self.state_file.with_name(
                    f"{self.state_file.name}.corrupt.{int(datetime.now(timezone.utc).timestamp())}"
                )
                self.state_file.rename(backup_path)
            except Exception:
                pass
            self._state = EmergingClustersState()
            self.save(self._state)
            return self._state

    def save(self, state: EmergingClustersState) -> None:
        """Save state atomically with 0o600 permissions."""
        self._state = state
        if self.in_memory:
            return
        json_str = state.model_dump_json(indent=2)
        secure_write_text(self.state_file, json_str)

    def process_proposal(
        self,
        email_msg: EmailMessage,
        proposal: Optional[EmergingPatternProposal],
        now: Optional[datetime] = None,
    ) -> Optional[CategoryApprovalRequest]:
        """Ingest a proposal from an email classification and evaluate recurrence threshold.

        Returns a CategoryApprovalRequest if threshold is met and proposal is eligible, else None.
        """
        if proposal is None:
            return None

        current_time = now or datetime.now(timezone.utc)
        if current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=timezone.utc)

        slug = proposal.category_slug.strip().lower()

        # Check if already approved
        if self.registry.is_approved(slug):
            logger.debug("Category '%s' is already approved. Skipping proposal.", slug)
            return None

        state = self.load()
        cluster = state.clusters.get(slug)

        if not cluster:
            cluster = EmergingCluster(
                category_slug=slug,
                proposed_label_name=proposal.proposed_label_name.strip(),
                description=proposal.description.strip(),
                first_seen_at=current_time,
                last_seen_at=current_time,
            )
            state.clusters[slug] = cluster
        else:
            cluster.last_seen_at = current_time
            if proposal.proposed_label_name:
                cluster.proposed_label_name = proposal.proposed_label_name.strip()
            if proposal.description:
                cluster.description = proposal.description.strip()

        # Deduplicate message ID
        existing_msg_ids = {occ.message_id for occ in cluster.occurrences}
        if email_msg.id not in existing_msg_ids:
            msg_date = email_msg.date
            if msg_date.tzinfo is None:
                msg_date = msg_date.replace(tzinfo=timezone.utc)
            cluster.occurrences.append(
                ClusterOccurrence(
                    message_id=email_msg.id,
                    sender=email_msg.sender,
                    subject=email_msg.subject,
                    received_at=msg_date,
                )
            )

        # Update deduplicated samples
        if email_msg.subject and email_msg.subject not in cluster.sample_subjects:
            cluster.sample_subjects.append(email_msg.subject)
            if len(cluster.sample_subjects) > MAX_SAMPLES:
                cluster.sample_subjects.pop(0)

        clean_sender = email_msg.sender.split("<")[0].strip() or email_msg.sender
        if clean_sender and clean_sender not in cluster.sample_senders:
            cluster.sample_senders.append(clean_sender)
            if len(cluster.sample_senders) > MAX_SAMPLES:
                cluster.sample_senders.pop(0)

        # Cap stored occurrences
        if len(cluster.occurrences) > MAX_STORED_OCCURRENCES:
            cluster.occurrences = cluster.occurrences[-MAX_STORED_OCCURRENCES:]

        # Prune occurrences outside the sliding window
        window_cutoff = current_time - timedelta(days=self.sliding_window_days)
        active_occurrences = [
            occ for occ in cluster.occurrences if occ.received_at >= window_cutoff
        ]
        cluster.occurrences = active_occurrences

        # Evaluate status and gating rules
        if cluster.status == ClusterStatus.APPROVED:
            self.save(state)
            return None

        if cluster.status in (ClusterStatus.MUTED, ClusterStatus.REJECTED):
            if cluster.muted_until and current_time < cluster.muted_until:
                self.save(state)
                return None
            cluster.status = ClusterStatus.PENDING_ACCUMULATION
            cluster.muted_until = None

        if cluster.status == ClusterStatus.PROPOSED_PENDING_APPROVAL:
            if cluster.proposed_at and (current_time - cluster.proposed_at).days < self.cooldown_days:
                self.save(state)
                return None

        # Threshold evaluation
        if len(active_occurrences) >= self.recurrence_threshold:
            cluster.status = ClusterStatus.PROPOSED_PENDING_APPROVAL
            cluster.proposed_at = current_time
            self.save(state)
            return self._build_approval_request(cluster)

        self.save(state)
        return None

    # Alias for contract flexibility
    record_observation = process_proposal

    def approve_category(
        self,
        category_slug: str,
        gmail_client: Optional[Any] = None,
        retroactive_labeling: bool = True,
    ) -> Tuple[bool, str]:
        """Human-in-the-Loop approval execution.

        Strict constraint: Gmail label is created ONLY HERE upon explicit user consent.
        """
        slug = category_slug.strip().lower()
        state = self.load()
        cluster = state.clusters.get(slug)

        if not cluster:
            return False, f"Categoria '{slug}' non trovata tra i cluster rilevati."

        if cluster.status == ClusterStatus.APPROVED:
            return True, f"La categoria '{cluster.proposed_label_name}' è già approvata."

        gmail_label_id = None
        # 1. Create label in Gmail via official client if provided
        if gmail_client:
            create_fn = getattr(gmail_client, "create_label_if_missing", None) or getattr(
                gmail_client, "get_or_create_label", None
            )
            if create_fn is None:
                return (
                    False,
                    "Errore durante la creazione dell'etichetta Gmail: "
                    "client non supporta la creazione di etichette.",
                )
            try:
                gmail_label_id = create_fn(cluster.proposed_label_name)
                logger.info("Created Gmail label '%s' (ID: %s)", cluster.proposed_label_name, gmail_label_id)
            except Exception as err:
                logger.error("Failed to create Gmail label: %s", err)
                return False, f"Errore durante la creazione dell'etichetta Gmail: {err}"

        # 2. Register in ApprovedCategoriesRegistry
        self.registry.register_approval(
            category_slug=slug,
            label_name=cluster.proposed_label_name,
            description=cluster.description,
            gmail_label_id=gmail_label_id,
        )

        # 3. Update cluster state
        now = datetime.now(timezone.utc)
        cluster.status = ClusterStatus.APPROVED
        cluster.approved_at = now
        self.save(state)

        # 4. Optional retroactive labeling
        retroactive_count = 0
        if retroactive_labeling and gmail_client:
            for occ in cluster.occurrences[-20:]:
                try:
                    if hasattr(gmail_client, "apply_personal_label"):
                        gmail_client.apply_personal_label(occ.message_id, cluster.proposed_label_name)
                    elif hasattr(gmail_client, "apply_label"):
                        gmail_client.apply_label(occ.message_id, cluster.proposed_label_name)
                    retroactive_count += 1
                except Exception as err:
                    logger.warning("Could not retroactively label message %s: %s", occ.message_id, err)

        msg = (
            f"✅ Categoria <b>{cluster.proposed_label_name}</b> approvata con successo!\n"
            f"Etichetta Gmail creata. {retroactive_count} messaggi recenti etichettati."
        )
        return True, msg

    def reject_category(self, category_slug: str) -> Tuple[bool, str]:
        """Human-in-the-Loop rejection execution: mutes proposal for mute_duration_days."""
        slug = category_slug.strip().lower()
        state = self.load()
        cluster = state.clusters.get(slug)

        if not cluster:
            return False, f"Categoria '{slug}' non trovata."

        now = datetime.now(timezone.utc)
        cluster.status = ClusterStatus.REJECTED
        cluster.rejected_at = now
        cluster.muted_until = now + timedelta(days=self.mute_duration_days)
        self.save(state)

        msg = (
            f"❌ Proposta per <b>{cluster.proposed_label_name}</b> rifiutata.\n"
            f"La proposta è stata silenziata per {self.mute_duration_days} giorni."
        )
        return True, msg

    def _build_approval_request(self, cluster: EmergingCluster) -> CategoryApprovalRequest:
        """Constructs safe, HTML-formatted proposal request."""
        slug = cluster.category_slug
        label = html.escape(cluster.proposed_label_name)
        desc = html.escape(cluster.description)
        count = len(cluster.occurrences)

        samples_lines = []
        for snd, sbj in zip(cluster.sample_senders, cluster.sample_subjects):
            samples_lines.append(f"• <i>{html.escape(snd)}</i>: {html.escape(sbj)}")

        if not samples_lines and cluster.sample_subjects:
            for sbj in cluster.sample_subjects:
                samples_lines.append(f"• {html.escape(sbj)}")

        samples_block = "\n".join(samples_lines) if samples_lines else "• Nessun campione disponibile"

        formatted_html = (
            f"💡 <b>PROPOSTA NUOVA CATEGORIA AI</b>\n\n"
            f"L'assistente ha rilevato <b>{count} email ricorrenti</b> negli ultimi {self.sliding_window_days} giorni per:\n"
            f"📂 <b>{label}</b> (<code>{slug}</code>)\n\n"
            f"📝 <b>Descrizione:</b> {desc}\n\n"
            f"🔍 <b>Esempi rilevati:</b>\n{samples_block}\n\n"
            f"⚙️ <b>Azione proposta:</b> Creazione etichetta Gmail <i>\"{label}\"</i>.\n\n"
            f"<i>Vuoi abilitare questa nuova categoria?</i>"
        )

        return CategoryApprovalRequest(
            category_slug=slug,
            proposed_label_name=cluster.proposed_label_name,
            description=cluster.description,
            occurrence_count=count,
            window_days=self.sliding_window_days,
            sample_senders=cluster.sample_senders,
            sample_subjects=cluster.sample_subjects,
            callback_approve=f"cat:app:{slug}",
            callback_reject=f"cat:rej:{slug}",
            formatted_html=formatted_html,
        )
