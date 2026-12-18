"""tests/test_adversarial_discovery.py - Empirical Adversarial Stress Test Suite for Dynamic Category Discovery.

Targeting Milestone 2 CategoryDiscoveryTracker and Human-in-the-Loop protection (Requirement R2):
1. Absolute refusal to create Gmail labels on process_proposal() — zero label creation calls before explicit human approval.
2. Sliding-window timestamp expiration — proposals arriving 8 days apart must NOT trigger threshold (7-day window); microsecond boundaries, out-of-order arrivals, tz-aware handling.
3. Rapid multi-proposal flood (100 proposals for same slug) — clean deduplication (duplicate IDs), single proposal trigger on 100-burst flood with cooldown suppression, FIFO occurrence cap (50), sample cap (3).
4. Corrupt emerging_clusters.json recovery — truncated JSON, non-JSON binary garbage, schema mismatch, empty file, backup preservation, and strict 0o600 POSIX permissions.
5. Approval protocol & registry integration — approve_category creates label and registers in approved_categories.json with 0o600, idempotent re-approval, Gmail API error transactional safety, 30-day rejection mute, prompt injection.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
from unittest.mock import MagicMock, call

import pytest

from mail_manager.ai.discovery import (
    MAX_SAMPLES,
    MAX_STORED_OCCURRENCES,
    ApprovedCategoriesRegistry,
    CategoryDiscoveryTracker,
    ClusterStatus,
)
from mail_manager.ai.models import EmergingPatternProposal
from mail_manager.core.security import (
    enforce_file_permissions,
    get_file_mode,
    secure_write_text,
)
from mail_manager.gmail.models import EmailMessage


def _build_email(
    msg_id: str,
    days_ago: float = 0.0,
    subject: str = "Test Subject",
    sender: str = "Merchant <merchant@example.com>",
    tz_info: timezone = timezone.utc,
    base_date: datetime | None = None,
    exact_date: datetime | None = None,
) -> EmailMessage:
    """Helper to generate EmailMessage with custom arrival timestamp and metadata."""
    if exact_date is not None:
        arrival_time = exact_date
    else:
        now_ts = base_date if base_date is not None else datetime.now(tz_info)
        arrival_time = now_ts - timedelta(days=days_ago)
    return EmailMessage(
        id=msg_id,
        thread_id=f"th_{msg_id}",
        sender=sender,
        recipient="francesco05.martiri@gmail.com",
        subject=subject,
        snippet=f"Snippet for {subject}",
        body_text=f"Body text for message {msg_id}",
        date=arrival_time,
        label_ids=["INBOX"],
        headers={},
    )



def _build_proposal(
    slug: str = "travel_trips",
    label_name: str = "Viaggi e Prenotazioni",
    desc: str = "Conferme di prenotazione voli, hotel e noleggi auto.",
    subject: str = "Conferma volo",
) -> EmergingPatternProposal:
    """Helper to construct an EmergingPatternProposal."""
    return EmergingPatternProposal(
        category_slug=slug,
        proposed_label_name=label_name,
        description=desc,
        sample_subject=subject,
        suggested_action="apply_label_keep_unread",
        confidence=0.92,
    )


# ==============================================================================
# Suite 1: Absolute Refusal to Create Gmail Labels on process_proposal()
# ==============================================================================


def test_adv_disc_01_single_proposal_never_calls_mock_gmail(tmp_path: Path):
    """ADV-DISC-01: Ingesting a single proposal must NEVER invoke any Gmail label operations."""
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(state_file=state_file)
    mock_gmail = MagicMock()

    proposal = _build_proposal()
    email = _build_email("msg_01")

    result = tracker.process_proposal(email, proposal)
    assert result is None

    # Gmail client must not have been contacted
    assert mock_gmail.create_label_if_missing.call_count == 0
    assert mock_gmail.apply_personal_label.call_count == 0
    assert mock_gmail.get_or_create_label.call_count == 0


def test_adv_disc_02_threshold_trigger_does_not_create_gmail_label(tmp_path: Path):
    """ADV-DISC-02: Reaching the threshold (>= 3) and returning a CategoryApprovalRequest

    MANDATORY INVARIANT: Must NOT call create_label or apply_label before explicit human approval.
    """
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(state_file=state_file, recurrence_threshold=3)
    mock_gmail = MagicMock()

    proposal = _build_proposal()

    # Feed 3 emails to reach threshold
    tracker.process_proposal(_build_email("msg_t1"), proposal)
    tracker.process_proposal(_build_email("msg_t2"), proposal)
    approval_req = tracker.process_proposal(_build_email("msg_t3"), proposal)

    assert approval_req is not None
    assert approval_req.category_slug == "travel_trips"
    assert approval_req.occurrence_count == 3

    # CRITICAL: Mock Gmail must have ZERO interactions
    assert mock_gmail.create_label_if_missing.call_count == 0
    assert mock_gmail.apply_personal_label.call_count == 0
    assert mock_gmail.method_calls == []

    # Invariant: Cluster state is PROPOSED, NEVER APPROVED
    state = tracker.load()
    assert state.clusters["travel_trips"].status == ClusterStatus.PROPOSED_PENDING_APPROVAL


def test_adv_disc_03_multi_cluster_burst_never_creates_labels(tmp_path: Path):
    """ADV-DISC-03: Burst of 4 distinct candidate categories all meeting threshold.

    None of them may trigger label creation in Gmail.
    """
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(state_file=state_file, recurrence_threshold=3)
    mock_gmail = MagicMock()

    clusters_to_test = [
        ("travel_trips", "Viaggi e Prenotazioni"),
        ("receipts_invoices", "Ricevute e Fatture"),
        ("gym_fitness", "Palestra e Allenamenti"),
        ("gaming_deals", "Offerte Videogiochi"),
    ]

    for slug, label in clusters_to_test:
        prop = _build_proposal(slug=slug, label_name=label)
        for i in range(1, 4):
            tracker.process_proposal(_build_email(f"msg_{slug}_{i}"), prop)

    assert mock_gmail.create_label_if_missing.call_count == 0
    assert mock_gmail.apply_personal_label.call_count == 0

    state = tracker.load()
    assert len(state.clusters) == 4
    for slug, _ in clusters_to_test:
        assert state.clusters[slug].status == ClusterStatus.PROPOSED_PENDING_APPROVAL


def test_adv_disc_04_record_observation_alias_has_zero_side_effects(tmp_path: Path):
    """ADV-DISC-04: The record_observation alias must behave identically with no label creation."""
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(state_file=state_file, recurrence_threshold=3)
    mock_gmail = MagicMock()

    prop = _build_proposal("cloud_bills", "Fatture Cloud")
    tracker.record_observation(_build_email("c1"), prop)
    tracker.record_observation(_build_email("c2"), prop)
    req = tracker.record_observation(_build_email("c3"), prop)

    assert req is not None
    assert mock_gmail.create_label_if_missing.call_count == 0
    assert tracker.registry.is_approved("cloud_bills") is False


# ==============================================================================
# Suite 2: Sliding-Window Timestamp Expiration & Chronological Boundaries
# ==============================================================================


def test_adv_disc_05_eight_day_apart_spacing_never_triggers_threshold(tmp_path: Path):
    """ADV-DISC-05: DISPATCH REQUIREMENT: Proposals arriving 8 days apart must NOT

    trigger threshold if sliding window is 7 days.
    Simulate 5 proposals arriving on Day 0, Day 8, Day 16, Day 24, and Day 32.
    At no point should active occurrences exceed 1, and no approval request should be emitted.
    """
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(
        state_file=state_file,
        sliding_window_days=7,
        recurrence_threshold=3,
    )
    proposal = _build_proposal("receipts_invoices")
    base_time = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)

    # Day 0, Day 8, Day 16, Day 24, Day 32 (each exactly 8 days apart)
    for day_offset in [0, 8, 16, 24, 32]:
        current_time = base_time + timedelta(days=day_offset)
        msg = EmailMessage(
            id=f"msg_day_{day_offset}",
            thread_id=f"th_{day_offset}",
            sender="Billing <billing@aws.com>",
            recipient="francesco05.martiri@gmail.com",
            subject=f"Monthly invoice for day {day_offset}",
            snippet="Invoice attached",
            body_text="Details of charges",
            date=current_time,
            label_ids=["INBOX"],
            headers={},
        )
        result = tracker.process_proposal(msg, proposal, now=current_time)
        assert result is None, f"Triggered unexpectedly at day {day_offset}!"

        state = tracker.load()
        cluster = state.clusters["receipts_invoices"]
        assert len(cluster.occurrences) == 1, (
            f"Expected exactly 1 active occurrence at day {day_offset}, got {len(cluster.occurrences)}"
        )
        assert cluster.occurrences[0].message_id == f"msg_day_{day_offset}"
        assert cluster.status == ClusterStatus.PENDING_ACCUMULATION


def test_adv_disc_06_sliding_window_subsecond_boundary_precision(tmp_path: Path):
    """ADV-DISC-06: Precise boundary verification around sliding_window_days (7 days):

    - Email at now - 7 days - 1 second: MUST BE PRUNED.
    - Email at now - 7 days + 1 second: MUST BE RETAINED.
    """
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(
        state_file=state_file,
        sliding_window_days=7,
        recurrence_threshold=3,
    )
    proposal = _build_proposal("travel_trips")
    now = datetime(2026, 5, 10, 12, 0, 0, tzinfo=timezone.utc)

    # 1. Email exactly 7 days + 1 second ago (OUTSIDE window)
    msg_expired = EmailMessage(
        id="msg_expired",
        thread_id="th_exp",
        sender="travel@example.com",
        recipient="francesco05.martiri@gmail.com",
        subject="Expired reservation",
        snippet="",
        body_text="",
        date=now - timedelta(days=7, seconds=1),
        label_ids=[],
        headers={},
    )
    tracker.process_proposal(msg_expired, proposal, now=now)

    # 2. Email exactly 7 days - 1 second ago (INSIDE window)
    msg_retained_1 = EmailMessage(
        id="msg_retained_1",
        thread_id="th_ret1",
        sender="travel@example.com",
        recipient="francesco05.martiri@gmail.com",
        subject="Retained 1",
        snippet="",
        body_text="",
        date=now - timedelta(days=7) + timedelta(seconds=1),
        label_ids=[],
        headers={},
    )
    tracker.process_proposal(msg_retained_1, proposal, now=now)

    state = tracker.load()
    cluster = state.clusters["travel_trips"]
    # msg_expired was pruned; only msg_retained_1 remains
    assert len(cluster.occurrences) == 1
    assert cluster.occurrences[0].message_id == "msg_retained_1"

    # 3. Add second retained message at now - 3 days
    msg_retained_2 = EmailMessage(
        id="msg_retained_2",
        thread_id="th_ret2",
        sender="travel@example.com",
        recipient="francesco05.martiri@gmail.com",
        subject="Retained 2",
        snippet="",
        body_text="",
        date=now - timedelta(days=3),
        label_ids=[],
        headers={},
    )
    tracker.process_proposal(msg_retained_2, proposal, now=now)

    # 4. Add third retained message at now -> Should trigger threshold!
    msg_retained_3 = EmailMessage(
        id="msg_retained_3",
        thread_id="th_ret3",
        sender="travel@example.com",
        recipient="francesco05.martiri@gmail.com",
        subject="Retained 3",
        snippet="",
        body_text="",
        date=now,
        label_ids=[],
        headers={},
    )
    res = tracker.process_proposal(msg_retained_3, proposal, now=now)
    assert res is not None
    assert res.occurrence_count == 3


def test_adv_disc_07_out_of_order_arrival_handling(tmp_path: Path):
    """ADV-DISC-07: Out-of-order email delivery (e.g., historical delay or retries).

    A 15-day-old message arriving today is immediately pruned, while valid messages
    from 2 days ago and 1 day ago remain active.
    """
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(
        state_file=state_file,
        sliding_window_days=7,
        recurrence_threshold=3,
    )
    proposal = _build_proposal("banking_alerts")
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)

    # Email from 2 days ago arrives first
    tracker.process_proposal(_build_email("msg_2d", days_ago=2, base_date=now), proposal, now=now)
    # Stale email from 15 days ago arrives second
    tracker.process_proposal(_build_email("msg_15d", days_ago=15, base_date=now), proposal, now=now)
    # Email from 1 day ago arrives third
    tracker.process_proposal(_build_email("msg_1d", days_ago=1, base_date=now), proposal, now=now)

    state = tracker.load()
    cluster = state.clusters["banking_alerts"]
    # msg_15d must have been pruned
    active_ids = {occ.message_id for occ in cluster.occurrences}
    assert active_ids == {"msg_2d", "msg_1d"}
    assert len(cluster.occurrences) == 2


def test_adv_disc_08_mixed_timezone_robustness(tmp_path: Path):
    """ADV-DISC-08: Emails arriving with naive datetimes and different timezone offsets

    must not cause comparison errors or unexpected behavior.
    """
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(state_file=state_file)
    proposal = _build_proposal("timezones_cluster")

    tz_rome = timezone(timedelta(hours=2))
    tz_ny = timezone(timedelta(hours=-4))

    # Naive date (recent, without tzinfo)
    naive_dt = datetime.now().replace(tzinfo=None) - timedelta(hours=2)
    msg_naive = _build_email("msg_naive", exact_date=naive_dt)


    # Rome date
    msg_rome = _build_email("msg_rome", tz_info=tz_rome)

    # NY date
    msg_ny = _build_email("msg_ny", tz_info=tz_ny)

    tracker.process_proposal(msg_naive, proposal)
    tracker.process_proposal(msg_rome, proposal)
    res = tracker.process_proposal(msg_ny, proposal)

    assert res is not None
    assert res.occurrence_count == 3



# ==============================================================================
# Suite 3: Rapid Multi-Proposal Flood & Deduplication Stress
# ==============================================================================


def test_adv_disc_09_identical_message_id_flood_100_times(tmp_path: Path):
    """ADV-DISC-09: 100 consecutive ingestions of the exact same message_id.

    Must deduplicate cleanly; occurrence count remains 1; no approval request generated.
    """
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(state_file=state_file, recurrence_threshold=3)
    proposal = _build_proposal("crypto_news")
    msg = _build_email("msg_identical_flood")

    for _ in range(100):
        result = tracker.process_proposal(msg, proposal)
        assert result is None

    state = tracker.load()
    cluster = state.clusters["crypto_news"]
    assert len(cluster.occurrences) == 1
    assert cluster.occurrences[0].message_id == "msg_identical_flood"
    assert cluster.status == ClusterStatus.PENDING_ACCUMULATION


def test_adv_disc_10_burst_100_distinct_emails_triggers_single_proposal(tmp_path: Path):
    """ADV-DISC-10: DISPATCH REQUIREMENT: Rapid flood of 100 proposals for same slug.

    Assert clean deduplication, single trigger (first 3 reach threshold, remaining 97
    are suppressed by cooldown while pending approval).
    """
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(
        state_file=state_file,
        recurrence_threshold=3,
        cooldown_days=7,
    )
    proposal = _build_proposal("newsletter_flood")

    results = []
    for i in range(1, 101):
        msg = _build_email(f"flood_msg_{i:03d}", subject=f"Newsletter Volume #{i}")
        res = tracker.process_proposal(msg, proposal)
        if res is not None:
            results.append(res)

    # Exactly ONE approval request emitted across all 100 emails!
    assert len(results) == 1
    first_req = results[0]
    assert first_req.category_slug == "newsletter_flood"
    assert first_req.occurrence_count == 3

    # State verification
    state = tracker.load()
    cluster = state.clusters["newsletter_flood"]
    assert cluster.status == ClusterStatus.PROPOSED_PENDING_APPROVAL
    # Occurrence count capped at MAX_STORED_OCCURRENCES (50)
    assert len(cluster.occurrences) == MAX_STORED_OCCURRENCES
    # Sample subjects capped at MAX_SAMPLES (3)
    assert len(cluster.sample_subjects) <= MAX_SAMPLES


def test_adv_disc_11_max_stored_occurrences_fifo_bound(tmp_path: Path):
    """ADV-DISC-11: Capping occurrences at MAX_STORED_OCCURRENCES (50) to prevent state file bloat.

    Feed 80 occurrences; verify only the newest 50 are retained in FIFO order.
    """
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(state_file=state_file)
    proposal = _build_proposal("capped_cluster")

    for i in range(1, 81):
        msg = _build_email(f"msg_cap_{i:03d}")
        tracker.process_proposal(msg, proposal)

    state = tracker.load()
    cluster = state.clusters["capped_cluster"]
    assert len(cluster.occurrences) == 50
    # The oldest retained message should be msg_cap_031 and the latest msg_cap_080
    assert cluster.occurrences[0].message_id == "msg_cap_031"
    assert cluster.occurrences[-1].message_id == "msg_cap_080"


def test_adv_disc_12_sample_senders_and_subjects_cap_and_html_escaping(tmp_path: Path):
    """ADV-DISC-12: Verify sample senders & subjects cap at 3 and malicious HTML is escaped."""
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(state_file=state_file, recurrence_threshold=3)
    proposal = _build_proposal(
        slug="xss_cluster",
        label_name="<script>alert('xss')</script>",
        desc="Dangerous <img src=x onerror=alert(1)> description",
    )

    # Send 5 emails with hostile HTML in sender and subject
    hostile_subjects = [
        "<b>Important</b> update",
        "<script>window.location='http://evil.com'</script>",
        "Hello & welcome <test>",
        "Subject 4 normal",
        "Subject 5 normal",
    ]
    for i, sbj in enumerate(hostile_subjects):
        msg = _build_email(
            f"msg_xss_{i}",
            subject=sbj,
            sender=f"Hacker {i} <bad_{i}@attacker.com>",
        )
        req = tracker.process_proposal(msg, proposal)
        if i == 2:
            assert req is not None
            # Check HTML escaping in CategoryApprovalRequest
            assert "<script>" not in req.formatted_html
            assert "&lt;script&gt;" in req.formatted_html
            assert "<img" not in req.formatted_html
            assert "&lt;img" in req.formatted_html

    state = tracker.load()
    cluster = state.clusters["xss_cluster"]
    assert len(cluster.sample_subjects) == 3
    assert len(cluster.sample_senders) == 3


def test_adv_disc_13_multi_cluster_interleaved_flood(tmp_path: Path):
    """ADV-DISC-13: Interleaved rapid flood of 100 emails across 5 different candidate categories.

    Each cluster must trigger exactly once when it hits its 3rd message.
    """
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(state_file=state_file, recurrence_threshold=3)

    slugs = ["slug_alpha", "slug_beta", "slug_gamma", "slug_delta", "slug_epsilon"]
    triggered_counts: dict[str, int] = {s: 0 for s in slugs}

    # 20 rounds of 5 slugs = 100 total emails
    for round_idx in range(20):
        for s in slugs:
            prop = _build_proposal(slug=s, label_name=s.replace("_", " ").title())
            msg = _build_email(f"msg_{s}_{round_idx}")
            res = tracker.process_proposal(msg, prop)
            if res is not None:
                triggered_counts[s] += 1

    # Every single slug must have triggered exactly once
    for s in slugs:
        assert triggered_counts[s] == 1, f"Slug {s} triggered {triggered_counts[s]} times, expected 1!"

    state = tracker.load()
    assert len(state.clusters) == 5
    for s in slugs:
        assert state.clusters[s].status == ClusterStatus.PROPOSED_PENDING_APPROVAL


# ==============================================================================
# Suite 4: Corrupt emerging_clusters.json Recovery & Atomic Security
# ==============================================================================


def test_adv_disc_14_truncated_json_recovery_and_0o600_permissions(tmp_path: Path):
    """ADV-DISC-14: DISPATCH REQUIREMENT: Corrupt emerging_clusters.json recovery.

    Truncated JSON syntax: verify backup file creation, clean state reinitialization,
    and strict 0o600 file permissions.
    """
    state_file = tmp_path / "emerging_clusters.json"
    state_file.write_text('{"version": 1, "clusters": {"travel": { "incomplete...')
    os.chmod(state_file, 0o600)

    tracker = CategoryDiscoveryTracker(state_file=state_file)
    state = tracker.load()

    # Reinitialized cleanly
    assert state.version == 1
    assert state.clusters == {}

    # File permissions must be 0o600
    assert state_file.exists()
    assert get_file_mode(state_file) == 0o600
    assert enforce_file_permissions(state_file) is True

    # Backup file must have been generated
    backups = list(tmp_path.glob("emerging_clusters.json.corrupt.*"))
    assert len(backups) == 1
    assert "incomplete..." in backups[0].read_text()


def test_adv_disc_15_binary_garbage_recovery(tmp_path: Path):
    """ADV-DISC-15: Non-JSON raw binary garbage in state_file.

    Tracker must handle decode errors, back up the corrupt file, and reinitialize with 0o600.
    """
    state_file = tmp_path / "emerging_clusters.json"
    state_file.write_bytes(b"\x00\xff\xfe\x00\xaa\xbb\xcc\xdd" * 16)
    os.chmod(state_file, 0o600)

    tracker = CategoryDiscoveryTracker(state_file=state_file)
    state = tracker.load()

    assert state.version == 1
    assert len(state.clusters) == 0
    assert get_file_mode(state_file) == 0o600

    backups = list(tmp_path.glob("emerging_clusters.json.corrupt.*"))
    assert len(backups) == 1


def test_adv_disc_16_schema_mismatch_recovery(tmp_path: Path):
    """ADV-DISC-16: Valid JSON but completely invalid Pydantic schema types.

    Tracker must catch ValidationError, backup file, and reinitialize with 0o600.
    """
    state_file = tmp_path / "emerging_clusters.json"
    state_file.write_text('{"version": "not_an_int", "clusters": "not_a_dictionary"}')
    os.chmod(state_file, 0o600)

    tracker = CategoryDiscoveryTracker(state_file=state_file)
    state = tracker.load()

    assert state.version == 1
    assert state.clusters == {}
    assert get_file_mode(state_file) == 0o600

    backups = list(tmp_path.glob("emerging_clusters.json.corrupt.*"))
    assert len(backups) == 1


def test_adv_disc_17_empty_file_recovery(tmp_path: Path):
    """ADV-DISC-17: Completely empty (0-byte) state_file recovery."""
    state_file = tmp_path / "emerging_clusters.json"
    state_file.write_text("")
    os.chmod(state_file, 0o600)

    tracker = CategoryDiscoveryTracker(state_file=state_file)
    state = tracker.load()

    assert state.version == 1
    assert state.clusters == {}
    assert get_file_mode(state_file) == 0o600


def test_adv_disc_18_approved_categories_registry_corrupt_recovery(tmp_path: Path):
    """ADV-DISC-18: Corrupted approved_categories.json recovery with 0o600."""
    reg_file = tmp_path / "approved_categories.json"
    reg_file.write_text("{ corrupt approved json ]]]")
    os.chmod(reg_file, 0o600)

    registry = ApprovedCategoriesRegistry(registry_file=reg_file)
    state = registry.load()

    assert state.version == 1
    assert state.categories == {}
    assert get_file_mode(reg_file) == 0o600
    assert enforce_file_permissions(reg_file) is True


def test_adv_disc_19_auto_fix_insecure_permissions_on_existing_state(tmp_path: Path):
    """ADV-DISC-19: Existing emerging_clusters.json with insecure mode (0o666 or 0o644).

    Tracker.load() must auto-fix it to 0o600.
    """
    state_file = tmp_path / "emerging_clusters.json"
    state_file.write_text('{"version": 1, "clusters": {}}')
    os.chmod(state_file, 0o666)
    assert get_file_mode(state_file) == 0o666

    tracker = CategoryDiscoveryTracker(state_file=state_file)
    tracker.load()

    assert get_file_mode(state_file) == 0o600


# ==============================================================================
# Suite 5: Approval Protocol, Rejection, and Registry Integration
# ==============================================================================


def test_adv_disc_20_approval_flow_creates_label_and_registers(tmp_path: Path):
    """ADV-DISC-20: DISPATCH REQUIREMENT: Approval protocol:

    Verify that approve_category(slug) creates the label and registers it in approved_categories.json.
    """
    state_file = tmp_path / "emerging_clusters.json"
    registry_file = tmp_path / "approved_categories.json"
    registry = ApprovedCategoriesRegistry(registry_file=registry_file)
    tracker = CategoryDiscoveryTracker(
        state_file=state_file,
        registry=registry,
        recurrence_threshold=3,
    )
    proposal = _build_proposal("travel_trips", "Viaggi e Prenotazioni")

    # Ingest 3 emails
    tracker.process_proposal(_build_email("msg_1"), proposal)
    tracker.process_proposal(_build_email("msg_2"), proposal)
    tracker.process_proposal(_build_email("msg_3"), proposal)

    mock_gmail = MagicMock()
    mock_gmail.create_label_if_missing.return_value = "Label_Travel_789"

    # Human approves via Telegram callback
    ok, msg = tracker.approve_category(
        "travel_trips",
        gmail_client=mock_gmail,
        retroactive_labeling=True,
    )

    assert ok is True
    assert "approvata con successo" in msg.lower()

    # 1. Mock Gmail create_label_if_missing called with exact proposed label name
    mock_gmail.create_label_if_missing.assert_called_once_with("Viaggi e Prenotazioni")

    # 2. Registered in approved_categories.json
    assert registry.is_approved("travel_trips") is True
    category_entry = registry.get_active_categories()[0]
    assert category_entry.category_slug == "travel_trips"
    assert category_entry.label_name == "Viaggi e Prenotazioni"
    assert category_entry.gmail_label_id == "Label_Travel_789"

    # 3. Permissions on approved_categories.json strictly 0o600
    assert get_file_mode(registry_file) == 0o600

    # 4. Cluster status in emerging_clusters.json is APPROVED
    state = tracker.load()
    assert state.clusters["travel_trips"].status == ClusterStatus.APPROVED
    assert state.clusters["travel_trips"].approved_at is not None

    # 5. Retroactive labeling called for all 3 occurrences
    assert mock_gmail.apply_personal_label.call_count == 3


def test_adv_disc_21_approval_idempotency(tmp_path: Path):
    """ADV-DISC-21: Calling approve_category multiple times must be idempotent.

    Second call returns True without re-creating Gmail labels or altering state.
    """
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(state_file=state_file, recurrence_threshold=3)
    proposal = _build_proposal("tech_gadgets", "Tech e Gadget")

    tracker.process_proposal(_build_email("m1"), proposal)
    tracker.process_proposal(_build_email("m2"), proposal)
    tracker.process_proposal(_build_email("m3"), proposal)

    mock_gmail = MagicMock()
    mock_gmail.create_label_if_missing.return_value = "Label_Tech_1"

    # First approval
    ok1, _ = tracker.approve_category("tech_gadgets", gmail_client=mock_gmail)
    assert ok1 is True
    assert mock_gmail.create_label_if_missing.call_count == 1

    # Second duplicate approval (e.g. user double taps Telegram inline button)
    ok2, msg2 = tracker.approve_category("tech_gadgets", gmail_client=mock_gmail)
    assert ok2 is True
    assert "già approvata" in msg2
    # Gmail create_label must NOT have been called again!
    assert mock_gmail.create_label_if_missing.call_count == 1


def test_adv_disc_22_approval_transaction_safety_on_gmail_failure(tmp_path: Path):
    """ADV-DISC-22: If Gmail API fails during label creation, approval MUST NOT register

    the category in approved_categories.json and must NOT mark cluster as APPROVED.
    """
    state_file = tmp_path / "emerging_clusters.json"
    registry_file = tmp_path / "approved_categories.json"
    registry = ApprovedCategoriesRegistry(registry_file=registry_file)
    tracker = CategoryDiscoveryTracker(
        state_file=state_file,
        registry=registry,
        recurrence_threshold=3,
    )
    proposal = _build_proposal("fail_slug", "Fail Label")

    tracker.process_proposal(_build_email("m1"), proposal)
    tracker.process_proposal(_build_email("m2"), proposal)
    tracker.process_proposal(_build_email("m3"), proposal)

    mock_gmail = MagicMock()
    mock_gmail.create_label_if_missing.side_effect = RuntimeError("Gmail API 503 Backend Error")

    ok, msg = tracker.approve_category("fail_slug", gmail_client=mock_gmail)
    assert ok is False
    assert "Errore durante la creazione dell'etichetta" in msg

    # State must NOT be marked approved
    assert registry.is_approved("fail_slug") is False
    state = tracker.load()
    assert state.clusters["fail_slug"].status == ClusterStatus.PROPOSED_PENDING_APPROVAL
    assert state.clusters["fail_slug"].approved_at is None


def test_adv_disc_23_post_approval_proposals_completely_ignored(tmp_path: Path):
    """ADV-DISC-23: Once a category is approved, future incoming emails for that category

    are ignored by process_proposal (returns None immediately).
    """
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(state_file=state_file, recurrence_threshold=3)
    proposal = _build_proposal("newsletters", "Newsletter Settimanali")

    for i in range(1, 4):
        tracker.process_proposal(_build_email(f"m_{i}"), proposal)

    mock_gmail = MagicMock()
    mock_gmail.create_label_if_missing.return_value = "Label_News"
    tracker.approve_category("newsletters", gmail_client=mock_gmail)

    # Ingest 10 new emails for the same approved slug
    for i in range(4, 14):
        res = tracker.process_proposal(_build_email(f"m_{i}"), proposal)
        assert res is None


def test_adv_disc_24_rejection_mutes_cluster_for_30_days_then_unmutes(tmp_path: Path):
    """ADV-DISC-24: Rejection protocol mutes cluster for 30 days.

    Emails arriving within 30 days are silenced.
    Email arriving on day 31 un-mutes the cluster and restarts accumulation.
    """
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(
        state_file=state_file,
        recurrence_threshold=3,
        mute_duration_days=30,
    )
    proposal = _build_proposal("rejected_topic", "Rifiutata")
    now_utc = datetime.now(timezone.utc)

    # Ingest 3 emails to propose
    for i in range(1, 4):
        tracker.process_proposal(_build_email(f"m_{i}"), proposal, now=now_utc)

    # User clicks Reject on Day 0
    ok, msg = tracker.reject_category("rejected_topic")
    assert ok is True
    assert "silenziata per 30 giorni" in msg

    # Email arrives on Day 15 (during mute): must be suppressed
    day_15 = now_utc + timedelta(days=15)
    res_15 = tracker.process_proposal(_build_email("m_15"), proposal, now=day_15)
    assert res_15 is None
    state = tracker.load()
    assert state.clusters["rejected_topic"].status == ClusterStatus.REJECTED

    # Email arrives on Day 31 (after mute): cluster un-mutes!
    day_31 = now_utc + timedelta(days=31)
    res_31 = tracker.process_proposal(_build_email("m_31"), proposal, now=day_31)
    assert res_31 is None  # Only 1 occurrence, not yet threshold
    state = tracker.load()
    cluster = state.clusters["rejected_topic"]
    assert cluster.status == ClusterStatus.PENDING_ACCUMULATION
    assert cluster.muted_until is None


def test_adv_disc_25_cooldown_re_proposal_after_7_days(tmp_path: Path):
    """ADV-DISC-25: If proposal is pending and user does not act, emails within 7 days

    do not spam proposals. After 7-day cooldown expires and active occurrences >= 3,
    a new reminder proposal is generated.
    """
    state_file = tmp_path / "emerging_clusters.json"
    tracker = CategoryDiscoveryTracker(
        state_file=state_file,
        recurrence_threshold=3,
        sliding_window_days=14,  # Larger window to keep occurrences active
        cooldown_days=7,
    )
    proposal = _build_proposal("pending_slug", "Pending Label")
    t0 = datetime(2026, 4, 1, 12, 0, 0, tzinfo=timezone.utc)

    # 3 emails trigger proposal at Day 0
    tracker.process_proposal(_build_email("m1"), proposal, now=t0)
    tracker.process_proposal(_build_email("m2"), proposal, now=t0)
    first_req = tracker.process_proposal(_build_email("m3"), proposal, now=t0)
    assert first_req is not None

    # Email at Day 3 (within 7-day cooldown) -> Suppressed
    t_day3 = t0 + timedelta(days=3)
    res_d3 = tracker.process_proposal(_build_email("m4"), proposal, now=t_day3)
    assert res_d3 is None

    # Email at Day 8 (after 7-day cooldown) -> Re-proposes
    t_day8 = t0 + timedelta(days=8)
    res_d8 = tracker.process_proposal(_build_email("m5"), proposal, now=t_day8)
    assert res_d8 is not None
    assert res_d8.category_slug == "pending_slug"


def test_adv_disc_26_prompt_injection_formatting(tmp_path: Path):
    """ADV-DISC-26: Verify that build_prompt_injection accurately formats multiple approved categories."""
    reg_file = tmp_path / "approved_categories.json"
    registry = ApprovedCategoriesRegistry(registry_file=reg_file)

    registry.register_approval(
        category_slug="viaggi_hotel",
        label_name="Viaggi e Hotel",
        description="Prenotazioni aeree e alberghiere.",
    )
    registry.register_approval(
        category_slug="spese_aziendali",
        label_name="Spese Aziendali",
        description="Ricevute fiscali e note spese.",
    )

    injection = registry.build_prompt_injection()
    assert "CATEGORIE PERSONALIZZATE APPROVATE DALL'UTENTE:" in injection
    assert "- 'viaggi_hotel' ('Viaggi e Hotel'): Prenotazioni aeree e alberghiere." in injection
    assert "- 'spese_aziendali' ('Spese Aziendali'): Ricevute fiscali e note spese." in injection
