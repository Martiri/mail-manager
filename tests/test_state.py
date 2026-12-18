"""tests/test_state.py - SyncState and StateManager tests."""

from __future__ import annotations

import json
from pathlib import Path

from mail_manager.core.state import MAX_PROCESSED_HISTORY, StateManager, SyncState


def test_state_initialization():
    """Verifies default values of a freshly initialized SyncState."""
    state = SyncState()
    assert state.last_history_id is None
    assert state.bootstrap_completed is False
    assert state.total_promotions_neutralized == 0
    assert state.total_personal_detected == 0
    assert state.processed_message_ids == []


def test_state_deduplication_fifo_cap():
    """Verifies FIFO ring buffer capping at MAX_PROCESSED_HISTORY."""
    state = SyncState()
    # Add 10,050 IDs
    for i in range(MAX_PROCESSED_HISTORY + 50):
        state.mark_message_processed(f"msg_{i:06d}")

    assert len(state.processed_message_ids) == MAX_PROCESSED_HISTORY
    assert not state.is_message_processed("msg_000000")
    assert state.is_message_processed(f"msg_{MAX_PROCESSED_HISTORY + 49:06d}")


def test_state_digest_window_reset():
    """Verifies recording message metrics and resetting the digest window."""
    state = SyncState()
    state.record_promotions_neutralized(5)
    state.record_personal_message("pers_001")
    state.record_transactional_message("trans_001")
    state.record_other_message("other_001")

    assert state.total_promotions_neutralized == 5
    assert state.total_personal_detected == 1
    assert state.total_transactional_detected == 1
    assert state.total_other_detected == 1

    stats = state.reset_digest_window()
    assert stats.promotions_neutralized == 5
    assert stats.personal_messages == 1
    assert stats.transactional_messages == 1
    assert stats.other_messages == 1

    # Window counters reset
    assert state.digest_promotions_count == 0
    assert state.digest_personal_count == 0
    assert state.digest_transactional_count == 0
    assert state.digest_other_count == 0

    # Cumulative counters remain
    assert state.total_promotions_neutralized == 5
    assert state.total_personal_detected == 1


def test_state_manager_save_and_load(tmp_path: Path):
    """Verifies StateManager persistence and reload from disk."""
    state_file = tmp_path / "state.json"
    manager = StateManager(state_file=state_file)

    state = manager.load()
    state.update_baseline("99999")
    state.record_promotions_neutralized(10)
    manager.save(state)

    # Fresh manager reading saved file
    new_manager = StateManager(state_file=state_file)
    reloaded = new_manager.load()
    assert reloaded.last_history_id == "99999"
    assert reloaded.total_promotions_neutralized == 10


def test_state_corrupt_file_recovery(tmp_path: Path):
    """Verifies StateManager recovers from a corrupted state file."""
    state_file = tmp_path / "corrupt_state.json"
    state_file.write_text("{invalid_json: true, broken")

    manager = StateManager(state_file=state_file)
    recovered = manager.load()

    assert recovered.last_history_id is None
    assert recovered.total_promotions_neutralized == 0
    assert state_file.exists()
    # Ensure backup corrupt file was created
    backups = list(tmp_path.glob("corrupt_state.json.corrupt.*"))
    assert len(backups) == 1


def test_state_report_scheduling_and_marking():
    """Verifies report scheduling detection and marking for morning, evening, and weekly promo."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    rome_tz = ZoneInfo("Europe/Rome")
    state = SyncState()

    # Morning window: 08:30
    dt_morning = datetime(2026, 11, 3, 8, 30, tzinfo=rome_tz)
    assert state.should_send_morning_report(dt_morning) is True
    state.mark_morning_report_sent(dt_morning)
    # Already sent today
    assert state.should_send_morning_report(dt_morning) is False

    # Evening window: 20:15
    dt_evening = datetime(2026, 11, 3, 20, 15, tzinfo=rome_tz)
    assert state.should_send_evening_report(dt_evening) is True
    state.mark_evening_report_sent(dt_evening)
    # Already sent today
    assert state.should_send_evening_report(dt_evening) is False

    # Weekly promo: Sunday 20:05 (weekday 6)
    # 2026-11-08 is a Sunday
    dt_sunday = datetime(2026, 11, 8, 20, 5, tzinfo=rome_tz)
    assert dt_sunday.weekday() == 6
    assert state.should_send_weekly_promo(dt_sunday) is True
    state.mark_weekly_promo_sent(dt_sunday)
    # Already sent this week
    assert state.should_send_weekly_promo(dt_sunday) is False

