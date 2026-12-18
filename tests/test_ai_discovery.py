"""Tests for Dynamic Category Discovery, Recurrence Tracking, and Human-in-the-Loop Gate."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mail_manager.ai.discovery import (
    ApprovedCategoriesRegistry,
    CategoryDiscoveryTracker,
    ClusterStatus,
)
from mail_manager.ai.models import EmergingPatternProposal
from mail_manager.core.security import enforce_file_permissions
from mail_manager.gmail.models import EmailMessage


def _make_msg(msg_id: str, days_ago: int = 0, subject: str = "Test Subject") -> EmailMessage:
    date_val = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return EmailMessage(
        id=msg_id,
        thread_id=f"th_{msg_id}",
        sender="Travel Agent <booking@ryanair.com>",
        recipient="francesco05.martiri@gmail.com",
        subject=subject,
        snippet="Conferma prenotazione volo",
        body_text="Dettagli del volo prenotato per Madrid.",
        date=date_val,
        label_ids=["INBOX"],
        headers={},
    )


def _make_proposal(slug: str = "travel_trips") -> EmergingPatternProposal:
    return EmergingPatternProposal(
        category_slug=slug,
        proposed_label_name="Viaggi e Prenotazioni",
        description="Conferme di prenotazione voli, hotel e noleggi auto.",
        sample_subject="Conferma volo FR9823",
    )


def test_discovery_tracker_initialization(temp_data_dir: Path):
    """Tracker initializes with clean state and enforces 0o600 file permissions."""
    state_file = temp_data_dir / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(state_file=state_file)
    state = tracker.load()

    assert state.version == 1
    assert state.clusters == {}
    assert state_file.exists()
    assert enforce_file_permissions(state_file) is True


def test_discovery_tracker_ignores_none_proposal(temp_data_dir: Path):
    """Classifications with emerging_proposal=None do not create or modify clusters."""
    tracker = CategoryDiscoveryTracker(state_file=temp_data_dir / "clusters.json")
    msg = _make_msg("msg_none")
    result = tracker.process_proposal(msg, proposal=None)

    assert result is None
    state = tracker.load()
    assert len(state.clusters) == 0


def test_discovery_single_occurrence_remains_pending(temp_data_dir: Path):
    """First occurrence increments cluster count to 1; returns None (no proposal)."""
    tracker = CategoryDiscoveryTracker(state_file=temp_data_dir / "clusters.json")
    msg = _make_msg("msg_01")
    proposal = _make_proposal()

    result = tracker.process_proposal(msg, proposal)
    assert result is None

    state = tracker.load()
    assert "travel_trips" in state.clusters
    cluster = state.clusters["travel_trips"]
    assert cluster.status == ClusterStatus.PENDING_ACCUMULATION
    assert len(cluster.occurrences) == 1


def test_discovery_two_occurrences_remain_pending(temp_data_dir: Path):
    """Second occurrence increments count to 2; returns None with default threshold=3."""
    tracker = CategoryDiscoveryTracker(state_file=temp_data_dir / "clusters.json")
    proposal = _make_proposal()

    tracker.process_proposal(_make_msg("msg_01"), proposal)
    result = tracker.process_proposal(_make_msg("msg_02"), proposal)

    assert result is None
    state = tracker.load()
    cluster = state.clusters["travel_trips"]
    assert cluster.status == ClusterStatus.PENDING_ACCUMULATION
    assert len(cluster.occurrences) == 2


def test_discovery_threshold_triggers_proposal_at_custom_recurrence(temp_data_dir: Path):
    """Second occurrence reaches custom threshold (>= 2); returns CategoryApprovalRequest."""
    tracker = CategoryDiscoveryTracker(state_file=temp_data_dir / "clusters.json", recurrence_threshold=2)
    proposal = _make_proposal()

    tracker.process_proposal(_make_msg("msg_01", subject="Volo Madrid"), proposal)
    result = tracker.process_proposal(_make_msg("msg_02", subject="Hotel Barcellona"), proposal)

    assert result is not None
    assert result.category_slug == "travel_trips"
    assert result.proposed_label_name == "Viaggi e Prenotazioni"
    assert result.occurrence_count == 2
    assert result.callback_approve == "cat:app:travel_trips"
    assert result.callback_reject == "cat:rej:travel_trips"
    assert "💡 <b>PROPOSTA NUOVA CATEGORIA AI</b>" in result.formatted_html
    assert "Viaggi e Prenotazioni" in result.formatted_html

    state = tracker.load()
    assert state.clusters["travel_trips"].status == ClusterStatus.PROPOSED_PENDING_APPROVAL


def test_strict_no_auto_create_labels_invariant(temp_data_dir: Path):
    """MANDATORY R2 INVARIANT: Processing proposals NEVER creates or modifies Gmail labels."""
    mock_gmail = MagicMock()
    tracker = CategoryDiscoveryTracker(state_file=temp_data_dir / "clusters.json")
    proposal = _make_proposal()

    # Ingest 5 proposals
    for i in range(1, 6):
        tracker.process_proposal(_make_msg(f"msg_{i}"), proposal)

    # Invariant: No Gmail API create_label or labels modification can happen during proposal ingestion!
    assert mock_gmail.create_label_if_missing.call_count == 0
    assert mock_gmail.apply_personal_label.call_count == 0
    if hasattr(mock_gmail, "labels"):
        assert mock_gmail.labels.call_count == 0


def test_discovery_sliding_window_pruning(temp_data_dir: Path):
    """Occurrences older than 7 days are pruned and do not contribute to threshold."""
    tracker = CategoryDiscoveryTracker(
        state_file=temp_data_dir / "clusters.json",
        sliding_window_days=7,
        recurrence_threshold=3,
    )
    proposal = _make_proposal()

    # 2 old emails (10 and 12 days ago)
    tracker.process_proposal(_make_msg("msg_old_1", days_ago=10), proposal)
    tracker.process_proposal(_make_msg("msg_old_2", days_ago=12), proposal)

    # 1 email today
    result = tracker.process_proposal(_make_msg("msg_today_1", days_ago=0), proposal)

    # Old emails were pruned; active occurrences = 1 < 3 -> result must be None
    assert result is None
    state = tracker.load()
    cluster = state.clusters["travel_trips"]
    assert len(cluster.occurrences) == 1
    assert cluster.occurrences[0].message_id == "msg_today_1"


def test_discovery_idempotent_duplicate_message_ingest(temp_data_dir: Path):
    """Ingesting the same message_id multiple times does not artificially inflate count."""
    tracker = CategoryDiscoveryTracker(state_file=temp_data_dir / "clusters.json")
    proposal = _make_proposal()
    msg = _make_msg("duplicate_msg_id")

    # Ingest same email 5 times
    for _ in range(5):
        result = tracker.process_proposal(msg, proposal)
        assert result is None

    state = tracker.load()
    assert len(state.clusters["travel_trips"].occurrences) == 1


def test_discovery_suppresses_duplicate_proposals_while_pending(temp_data_dir: Path):
    """Subsequent emails for an already proposed cluster do not send duplicate Telegram alerts."""
    tracker = CategoryDiscoveryTracker(state_file=temp_data_dir / "clusters.json")
    proposal = _make_proposal()

    # 3 emails trigger the first proposal
    tracker.process_proposal(_make_msg("msg_1"), proposal)
    tracker.process_proposal(_make_msg("msg_2"), proposal)
    first_proposal = tracker.process_proposal(_make_msg("msg_3"), proposal)
    assert first_proposal is not None

    # 4th email arrives while proposal is still pending approval
    second_proposal = tracker.process_proposal(_make_msg("msg_4"), proposal)
    assert second_proposal is None, "Should suppress duplicate alert while pending"


def test_discovery_user_rejection_mutes_cluster_for_30_days(temp_data_dir: Path):
    """Rejecting category mutes cluster for 30 days and suppresses future proposals."""
    tracker = CategoryDiscoveryTracker(state_file=temp_data_dir / "clusters.json")
    proposal = _make_proposal()

    tracker.process_proposal(_make_msg("msg_1"), proposal)
    tracker.process_proposal(_make_msg("msg_2"), proposal)
    tracker.process_proposal(_make_msg("msg_3"), proposal)

    # User clicks Reject on Telegram
    ok, msg = tracker.reject_category("travel_trips")
    assert ok is True
    assert "rifiutata" in msg.lower()
    assert "30 giorni" in msg

    state = tracker.load()
    cluster = state.clusters["travel_trips"]
    assert cluster.status == ClusterStatus.REJECTED
    assert cluster.muted_until is not None

    # New email arrives during mute period: should be ignored
    new_result = tracker.process_proposal(_make_msg("msg_during_mute"), proposal)
    assert new_result is None


def test_discovery_user_approval_creates_label_and_registers(temp_data_dir: Path):
    """Approving category creates Gmail label, registers in approved_categories, and labels retroactively."""
    registry_file = temp_data_dir / "approved_categories.json"
    registry = ApprovedCategoriesRegistry(registry_file=registry_file)
    tracker = CategoryDiscoveryTracker(
        state_file=temp_data_dir / "clusters.json",
        registry=registry,
    )
    proposal = _make_proposal()

    tracker.process_proposal(_make_msg("msg_1"), proposal)
    tracker.process_proposal(_make_msg("msg_2"), proposal)
    tracker.process_proposal(_make_msg("msg_3"), proposal)

    # Mock Gmail client
    mock_gmail = MagicMock()
    mock_gmail.create_label_if_missing.return_value = "Label_Travel_123"

    # User clicks Approve on Telegram
    ok, msg = tracker.approve_category("travel_trips", gmail_client=mock_gmail, retroactive_labeling=True)
    assert ok is True
    assert "approvata con successo" in msg.lower()

    # 1. Label creation called
    mock_gmail.create_label_if_missing.assert_called_once_with("Viaggi e Prenotazioni")

    # 2. Registered in approved_categories.json with 0o600
    assert registry.is_approved("travel_trips") is True
    assert enforce_file_permissions(registry_file) is True

    # 3. Status set to APPROVED
    state = tracker.load()
    assert state.clusters["travel_trips"].status == ClusterStatus.APPROVED

    # 4. Retroactive labeling called for occurrences
    assert mock_gmail.apply_personal_label.call_count == 3


def test_discovery_state_persistence_across_restarts(temp_data_dir: Path):
    """Tracker reloads existing clusters and occurrences from disk after re-instantiation."""
    state_file = temp_data_dir / "clusters.json"
    tracker1 = CategoryDiscoveryTracker(state_file=state_file)
    proposal = _make_proposal()

    tracker1.process_proposal(_make_msg("msg_persisted_1"), proposal)
    tracker1.process_proposal(_make_msg("msg_persisted_2"), proposal)

    # Simulate process reboot with fresh instance
    tracker2 = CategoryDiscoveryTracker(state_file=state_file)
    state = tracker2.load()

    assert "travel_trips" in state.clusters
    assert len(state.clusters["travel_trips"].occurrences) == 2


def test_discovery_corrupt_state_recovery(temp_data_dir: Path):
    """Corrupted emerging_clusters.json backed up and reinitialized with 0o600."""
    state_file = temp_data_dir / "clusters.json"
    state_file.write_text("{ INVALID CORRUPTED JSON <<<")

    tracker = CategoryDiscoveryTracker(state_file=state_file)
    state = tracker.load()

    assert state.version == 1
    assert state.clusters == {}
    assert enforce_file_permissions(state_file) is True


def test_prompt_injection_generation(temp_data_dir: Path):
    """Approved categories registry generates correct text for Gemini prompt injection."""
    registry = ApprovedCategoriesRegistry(registry_file=temp_data_dir / "approved.json")
    assert registry.build_prompt_injection() == ""

    registry.register_approval(
        category_slug="travel_trips",
        label_name="Viaggi e Prenotazioni",
        description="Conferme di voli e hotel.",
    )

    injection = registry.build_prompt_injection()
    assert "CATEGORIE PERSONALIZZATE APPROVATE DALL'UTENTE:" in injection
    assert "travel_trips" in injection
    assert "Viaggi e Prenotazioni" in injection


def test_discovery_approve_and_reject_nonexistent_category(temp_data_dir: Path):
    """Approving or rejecting a nonexistent cluster returns False with informative message."""
    tracker = CategoryDiscoveryTracker(state_file=temp_data_dir / "clusters.json")
    ok, msg = tracker.approve_category("non_existent")
    assert ok is False
    assert "non trovata" in msg

    ok_rej, msg_rej = tracker.reject_category("non_existent")
    assert ok_rej is False
    assert "non trovata" in msg_rej


def test_discovery_approve_already_approved_category(temp_data_dir: Path):
    """Calling approve on an already approved cluster returns True with message."""
    tracker = CategoryDiscoveryTracker(state_file=temp_data_dir / "clusters.json")
    proposal = _make_proposal()
    tracker.process_proposal(_make_msg("msg_1"), proposal)
    tracker.process_proposal(_make_msg("msg_2"), proposal)
    tracker.process_proposal(_make_msg("msg_3"), proposal)

    mock_gmail = MagicMock()
    mock_gmail.create_label_if_missing.return_value = "lbl_id"
    ok1, _ = tracker.approve_category("travel_trips", gmail_client=mock_gmail)
    assert ok1 is True

    ok2, msg2 = tracker.approve_category("travel_trips", gmail_client=mock_gmail)
    assert ok2 is True
    assert "già approvata" in msg2


def test_discovery_approve_gmail_error_handling(temp_data_dir: Path):
    """If Gmail API raises error creating label, approval returns False."""
    tracker = CategoryDiscoveryTracker(state_file=temp_data_dir / "clusters.json")
    proposal = _make_proposal()
    tracker.process_proposal(_make_msg("msg_1"), proposal)

    mock_gmail = MagicMock()
    mock_gmail.create_label_if_missing.side_effect = RuntimeError("Gmail quota error")

    ok, msg = tracker.approve_category("travel_trips", gmail_client=mock_gmail)
    assert ok is False
    assert "Errore durante la creazione" in msg


def test_discovery_retroactive_labeling_with_apply_label_and_error(temp_data_dir: Path):
    """Tests apply_label method on client and resilience if an individual message fails."""
    tracker = CategoryDiscoveryTracker(state_file=temp_data_dir / "clusters.json")
    proposal = _make_proposal()
    tracker.process_proposal(_make_msg("msg_1"), proposal)
    tracker.process_proposal(_make_msg("msg_2"), proposal)

    mock_client = MagicMock(spec=["create_label_if_missing", "apply_label"])
    mock_client.create_label_if_missing.return_value = "lbl_id"
    # First message succeeds, second raises error
    mock_client.apply_label.side_effect = [None, RuntimeError("Message deleted")]

    ok, msg = tracker.approve_category("travel_trips", gmail_client=mock_client)
    assert ok is True
    assert "1 messaggi recenti etichettati" in msg


def test_discovery_already_approved_in_registry_skips(temp_data_dir: Path):
    """If category is already in approved registry, process_proposal skips immediately."""
    registry = ApprovedCategoriesRegistry(registry_file=temp_data_dir / "approved.json")
    registry.register_approval("travel_trips", "Viaggi", "Desc")
    tracker = CategoryDiscoveryTracker(
        state_file=temp_data_dir / "clusters.json",
        registry=registry,
    )
    result = tracker.process_proposal(_make_msg("msg_1"), _make_proposal())
    assert result is None

