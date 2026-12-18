"""Synchronization State and Counter Persistence Manager.

Atomic POSIX storage with strict 0o600 permissions in ./data/state.json.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import time
from typing import Generator, Optional

from pydantic import BaseModel, Field

from mail_manager.core.security import (
    enforce_file_permissions,
    secure_read_text,
    secure_write_text,
)

logger = logging.getLogger("mail_manager.core.state")

MAX_PROCESSED_HISTORY: int = 10_000


class DigestWindowStats(BaseModel):
    """Aggregated counters for a single reporting window."""
    promotions_neutralized: int = 0
    personal_messages: int = 0
    transactional_messages: int = 0
    other_messages: int = 0
    window_start_timestamp: float
    window_end_timestamp: float


class SyncState(BaseModel):
    """Pydantic V2 state schema for mailbox tracking and metrics."""
    last_history_id: Optional[str] = None
    last_sync_timestamp: Optional[float] = None
    conversazioni_personali_label_id: Optional[str] = None

    bootstrap_completed: bool = False
    bootstrap_timestamp: Optional[str] = None

    # Cumulative lifetime counters
    total_promotions_neutralized: int = 0
    total_personal_detected: int = 0
    total_transactional_detected: int = 0
    total_other_detected: int = 0

    # Digest window metrics
    last_digest_timestamp: Optional[float] = None
    digest_promotions_count: int = 0
    digest_personal_count: int = 0
    digest_transactional_count: int = 0
    digest_other_count: int = 0

    # Deduplication ring buffer
    processed_message_ids: list[str] = Field(default_factory=list)

    # Dynamic emerging category proposals: slug -> dict
    pending_category_proposals: dict[str, dict] = Field(default_factory=dict)

    # Persistent report scheduling & catch-up tracking
    last_morning_report_date: Optional[str] = None
    last_evening_report_date: Optional[str] = None
    last_weekly_promo_week: Optional[str] = None

    def should_send_morning_report(self, now_rome: datetime) -> bool:
        """Determines if the morning briefing (08:00-13:59) should be dispatched."""
        today_str = now_rome.strftime("%Y-%m-%d")
        return 8 <= now_rome.hour < 14 and self.last_morning_report_date != today_str

    def mark_morning_report_sent(self, now_rome: datetime) -> None:
        """Records today's morning report as completed."""
        self.last_morning_report_date = now_rome.strftime("%Y-%m-%d")

    def should_send_evening_report(self, now_rome: datetime) -> bool:
        """Determines if the evening report (>= 20:00) should be dispatched."""
        today_str = now_rome.strftime("%Y-%m-%d")
        return now_rome.hour >= 20 and self.last_evening_report_date != today_str

    def mark_evening_report_sent(self, now_rome: datetime) -> None:
        """Records today's evening report as completed."""
        self.last_evening_report_date = now_rome.strftime("%Y-%m-%d")

    def should_send_weekly_promo(self, now_rome: datetime) -> bool:
        """Determines if the Sunday 20:00 weekly promo recap should be dispatched."""
        current_week_str = now_rome.strftime("%Y-W%W")
        return (
            now_rome.weekday() == 6
            and now_rome.hour >= 20
            and self.last_weekly_promo_week != current_week_str
        )

    def mark_weekly_promo_sent(self, now_rome: datetime) -> None:
        """Records this week's promo recap as completed."""
        self.last_weekly_promo_week = now_rome.strftime("%Y-W%W")

    def is_message_processed(self, message_id: str) -> bool:
        """Check if message_id has already been processed."""
        return message_id in self.processed_message_ids

    def mark_message_processed(self, message_id: str) -> None:
        """Add message_id to history, maintaining FIFO limit."""
        if message_id not in self.processed_message_ids:
            self.processed_message_ids.append(message_id)
            if len(self.processed_message_ids) > MAX_PROCESSED_HISTORY:
                discard_count = len(self.processed_message_ids) - MAX_PROCESSED_HISTORY
                self.processed_message_ids = self.processed_message_ids[discard_count:]

    def record_promotions_neutralized(self, count: int = 1) -> None:
        """Increment promotion neutralization counters."""
        self.total_promotions_neutralized += count
        self.digest_promotions_count += count

    def record_personal_message(self, message_id: str) -> None:
        """Record a personal email arrival."""
        self.total_personal_detected += 1
        self.digest_personal_count += 1
        self.mark_message_processed(message_id)

    def record_transactional_message(self, message_id: str) -> None:
        """Record a transactional email arrival."""
        self.total_transactional_detected += 1
        self.digest_transactional_count += 1
        self.mark_message_processed(message_id)

    def record_other_message(self, message_id: str) -> None:
        """Record an unclassified email arrival."""
        self.total_other_detected += 1
        self.digest_other_count += 1
        self.mark_message_processed(message_id)

    def update_baseline(self, history_id: str, timestamp: Optional[float] = None) -> None:
        """Update synchronization anchors."""
        self.last_history_id = str(history_id)
        self.last_sync_timestamp = timestamp or time.time()

    def complete_bootstrap(self, history_id: str) -> None:
        """Mark bootstrap scan completed."""
        self.bootstrap_completed = True
        self.bootstrap_timestamp = datetime.now(timezone.utc).isoformat()
        self.update_baseline(history_id)

    def reset_digest_window(self) -> DigestWindowStats:
        """Capture current digest metrics, reset window counters,

        and update last_digest_timestamp.
        """
        now = time.time()
        start = self.last_digest_timestamp or (now - 86400)
        stats = DigestWindowStats(
            promotions_neutralized=self.digest_promotions_count,
            personal_messages=self.digest_personal_count,
            transactional_messages=self.digest_transactional_count,
            other_messages=self.digest_other_count,
            window_start_timestamp=start,
            window_end_timestamp=now,
        )
        self.last_digest_timestamp = now
        self.digest_promotions_count = 0
        self.digest_personal_count = 0
        self.digest_transactional_count = 0
        self.digest_other_count = 0
        return stats


class StateManager:
    """Manages loading, mutating, and saving SyncState securely to disk."""

    def __init__(self, state_file: Optional[Path] = None, in_memory: bool = False):
        self.state_file = state_file or Path("./data/state.json")
        self.in_memory = in_memory
        self._cached_state: Optional[SyncState] = None

    def load(self) -> SyncState:
        """Load state from disk, or initialize fresh state if missing or corrupt."""
        if self._cached_state is not None:
            return self._cached_state

        if self.in_memory or not self.state_file.exists():
            fresh_state = SyncState()
            if not self.in_memory:
                self.save(fresh_state)
            self._cached_state = fresh_state
            return fresh_state

        try:
            enforce_file_permissions(self.state_file, auto_fix=True)
            content = secure_read_text(self.state_file)
            data = json.loads(content)
            self._cached_state = SyncState.model_validate(data)
            return self._cached_state
        except (json.JSONDecodeError, ValueError, OSError) as err:
            logger.error(
                f"State file '{self.state_file}' corrupted ({err}). Creating backup and reinitializing."
            )
            corrupt_backup = self.state_file.with_name(
                f"{self.state_file.name}.corrupt.{int(time.time())}"
            )
            with contextlib.suppress(OSError):
                self.state_file.rename(corrupt_backup)
            fresh_state = SyncState()
            self.save(fresh_state)
            self._cached_state = fresh_state
            return fresh_state

    def save(self, state: SyncState) -> None:
        """Persist state to disk atomically with 0o600 permissions."""
        self._cached_state = state
        if self.in_memory:
            return

        json_str = state.model_dump_json(indent=2)
        secure_write_text(self.state_file, json_str)

    @contextlib.contextmanager
    def transaction(self) -> Generator[SyncState, None, None]:
        """Context manager for safe state mutation.

        Automatically commits changes on successful exit.
        """
        state = self.load()
        state_copy = state.model_copy(deep=True)
        yield state_copy
        self.save(state_copy)
