"""tests/test_adversarial_security_state.py - Adversarial Stress Suite for Security, Permissions, and State Manager.

M1 Challenger 2 Empirical Stress Test Harness:
1. File permission hardening across extreme umasks (0o000, 0o022, 0o027, 0o077, 0o777).
2. Atomic write integrity and tempfile cleanup on failure.
3. StateManager corrupt file recovery (truncated JSON, malformed syntax, wrong types, non-UTF8 binary garbage).
4. FIFO deduplication buffer boundary (10,000 limit, 10,001 insertion eviction, 20,000 bulk overflow).
5. StateManager transaction rollback on failure.
6. Config validation adversarial inputs (email formats, telegram tokens, chat IDs, missing env).
7. Ownership verification in host vs container environments.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import time
from unittest.mock import patch

from pydantic import ValidationError
import pytest

from mail_manager.core.config import Settings
from mail_manager.core.security import (
    InsecurePermissionsError,
    SecurityError,
    SecurityOwnershipError,
    SecurityPermissionError,
    audit_gitignore,
    audit_security_compliance,
    enforce_file_permissions,
    get_file_mode,
    secure_open,
    secure_read_text,
    secure_write_text,
    verify_file_ownership,
)
from mail_manager.core.state import (
    MAX_PROCESSED_HISTORY,
    StateManager,
    SyncState,
)


# =====================================================================
# 1. File Permission Hardening & Umask Stress Tests
# =====================================================================

@pytest.mark.parametrize("test_umask", [0o000, 0o022, 0o027, 0o077, 0o777])
def test_secure_write_text_under_various_umasks(tmp_path: Path, test_umask: int):
    """ADV-SEC-01: Verifies secure_write_text guarantees 0o600 regardless of system umask."""
    old_umask = os.umask(test_umask)
    try:
        target_file = tmp_path / f"secret_umask_{oct(test_umask)}.txt"
        secure_write_text(target_file, "secret payload under hostile umask")

        assert target_file.exists(), f"Target file was not created under umask {oct(test_umask)}"
        mode = stat.S_IMODE(target_file.stat().st_mode)
        assert mode == 0o600, (
            f"FAIL: File created under umask {oct(test_umask)} has mode {oct(mode)}, expected 0o600!"
        )
        assert target_file.read_text(encoding="utf-8") == "secret payload under hostile umask"
    finally:
        os.umask(old_umask)


@pytest.mark.parametrize("test_umask", [0o000, 0o022, 0o077])
def test_secure_open_creates_parent_directory_with_0o700(tmp_path: Path, test_umask: int):
    """ADV-SEC-02: Verifies nested directory creation sets 0o700 permissions."""
    old_umask = os.umask(test_umask)
    try:
        nested_dir = tmp_path / f"nested_{oct(test_umask)}" / "sub"
        target_file = nested_dir / "state.json"

        secure_write_text(target_file, '{"test": 1}')

        assert target_file.exists()
        file_mode = stat.S_IMODE(target_file.stat().st_mode)
        assert file_mode == 0o600

        dir_mode = stat.S_IMODE(nested_dir.stat().st_mode)
        assert dir_mode == 0o700, (
            f"Parent directory has mode {oct(dir_mode)}, expected 0o700!"
        )
    finally:
        os.umask(old_umask)


def test_secure_write_overwrites_existing_insecure_file_with_0o600(tmp_path: Path):
    """ADV-SEC-03: Verifies secure_write_text replaces an existing insecure 0o666/0o644 file with 0o600."""
    target_file = tmp_path / "initially_insecure.txt"
    target_file.write_text("old content")
    os.chmod(target_file, 0o666)
    assert stat.S_IMODE(target_file.stat().st_mode) == 0o666

    secure_write_text(target_file, "new secure content")

    assert target_file.read_text() == "new secure content"
    mode = stat.S_IMODE(target_file.stat().st_mode)
    assert mode == 0o600, f"Overwritten file did not reset to 0o600, got {oct(mode)}"


def test_secure_open_atomic_cleanup_on_write_failure(tmp_path: Path):
    """ADV-SEC-04: Verifies temp file is cleaned up and original file preserved if write crashes."""
    target_file = tmp_path / "atomic_target.txt"
    target_file.write_text("original pristine content")
    os.chmod(target_file, 0o600)

    class SimulatedDiskCrash(Exception):
        pass

    with pytest.raises(SimulatedDiskCrash):
        with secure_open(target_file, "w") as f:
            f.write("partial corrupt content")
            raise SimulatedDiskCrash("Simulated disk error during streaming write")

    # Original content MUST remain intact
    assert target_file.read_text() == "original pristine content"
    # No dangling .tmp files should exist in directory
    temp_files = list(tmp_path.glob(".*.tmp.*"))
    assert len(temp_files) == 0, f"Dangling temporary files found: {temp_files}"


@pytest.mark.parametrize("bad_mode", [0o644, 0o666, 0o777, 0o000, 0o400, 0o700, 0o640])
def test_enforce_file_permissions_all_modes_remediation(tmp_path: Path, bad_mode: int):
    """ADV-SEC-05: Verifies enforce_file_permissions rejects or auto-fixes all non-0o600 modes."""
    target = tmp_path / f"perm_test_{oct(bad_mode)}.txt"
    target.write_text("content")
    os.chmod(target, bad_mode)

    # 1. With auto_fix=False, must raise InsecurePermissionsError
    with pytest.raises(InsecurePermissionsError) as exc_info:
        enforce_file_permissions(target, auto_fix=False)
    assert "Insecure permissions" in str(exc_info.value)

    # 2. With auto_fix=True, must remediate to 0o600
    fixed = enforce_file_permissions(target, auto_fix=True)
    assert fixed is True
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_enforce_file_permissions_nonexistent_file(tmp_path: Path):
    """ADV-SEC-06: Verifies FileNotFoundError when enforcing on non-existent file."""
    non_existent = tmp_path / "does_not_exist.txt"
    with pytest.raises(FileNotFoundError):
        enforce_file_permissions(non_existent)


# =====================================================================
# 2. Corrupt State File Recovery Stress Tests
# =====================================================================

def test_corrupt_state_recovery_truncated_json(tmp_path: Path):
    """ADV-STATE-01: Verifies recovery from truncated JSON (e.g. power cut mid-write)."""
    state_file = tmp_path / "state_truncated.json"
    state_file.write_text('{"last_history_id": "12345", "total_promotions":')
    os.chmod(state_file, 0o600)

    mgr = StateManager(state_file=state_file)
    recovered = mgr.load()

    assert isinstance(recovered, SyncState)
    assert recovered.last_history_id is None
    assert recovered.total_promotions_neutralized == 0

    # Ensure backup of corrupt file was archived
    backups = list(tmp_path.glob("state_truncated.json.corrupt.*"))
    assert len(backups) == 1, "Corrupt file was not backed up!"

    # Ensure fresh file on disk is valid 0o600
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
    fresh_disk_state = json.loads(state_file.read_text())
    assert fresh_disk_state["bootstrap_completed"] is False


def test_corrupt_state_recovery_empty_file(tmp_path: Path):
    """ADV-STATE-02: Verifies recovery from 0-byte state file."""
    state_file = tmp_path / "state_empty.json"
    state_file.write_text("")
    os.chmod(state_file, 0o600)

    mgr = StateManager(state_file=state_file)
    recovered = mgr.load()

    assert isinstance(recovered, SyncState)
    assert recovered.last_history_id is None
    backups = list(tmp_path.glob("state_empty.json.corrupt.*"))
    assert len(backups) == 1


def test_corrupt_state_recovery_malformed_syntax(tmp_path: Path):
    """ADV-STATE-03: Verifies recovery from syntax error / garbage text."""
    state_file = tmp_path / "state_syntax.json"
    state_file.write_text("<<<MALFORMED XML OR RANDOM TEXT IN JSON FILE>>>")
    os.chmod(state_file, 0o600)

    mgr = StateManager(state_file=state_file)
    recovered = mgr.load()

    assert isinstance(recovered, SyncState)
    backups = list(tmp_path.glob("state_syntax.json.corrupt.*"))
    assert len(backups) == 1


@pytest.mark.parametrize(
    "corrupt_payload",
    [
        '{"total_promotions_neutralized": "not_an_integer_string"}',
        '{"processed_message_ids": "not_a_list"}',
        '{"pending_category_proposals": "not_a_dict"}',
        '"just a plain string, not a json object"',
        '[1, 2, 3, 4]',
        'null',
        'true',
        '12345',
    ],
)
def test_corrupt_state_recovery_schema_mismatch(tmp_path: Path, corrupt_payload: str):
    """ADV-STATE-04: Verifies recovery from invalid schemas / wrong types."""
    state_file = tmp_path / f"state_mismatch_{abs(hash(corrupt_payload))}.json"
    state_file.write_text(corrupt_payload)
    os.chmod(state_file, 0o600)

    mgr = StateManager(state_file=state_file)
    recovered = mgr.load()

    assert isinstance(recovered, SyncState)
    assert recovered.total_promotions_neutralized == 0
    assert isinstance(recovered.processed_message_ids, list)


def test_corrupt_state_recovery_binary_non_utf8(tmp_path: Path):
    """ADV-STATE-05: Verifies recovery from non-UTF8 binary data in state file."""
    state_file = tmp_path / "state_binary.bin"
    # Write arbitrary invalid UTF-8 bytes
    state_file.write_bytes(b"\x80\xFF\xFE\x00\x01\x02\xFA\xFB\xFC")
    os.chmod(state_file, 0o600)

    mgr = StateManager(state_file=state_file)
    recovered = mgr.load()

    assert isinstance(recovered, SyncState)
    assert recovered.last_history_id is None
    backups = list(tmp_path.glob("state_binary.bin.corrupt.*"))
    assert len(backups) == 1


def test_state_manager_transaction_atomic_rollback(tmp_path: Path):
    """ADV-STATE-06: Verifies transaction rolls back changes when exception is raised."""
    state_file = tmp_path / "state_tx.json"
    mgr = StateManager(state_file=state_file)

    initial_state = mgr.load()
    initial_state.update_baseline("baseline_100")
    initial_state.record_promotions_neutralized(5)
    mgr.save(initial_state)

    class AbortProcessingError(Exception):
        pass

    with pytest.raises(AbortProcessingError):
        with mgr.transaction() as state:
            state.update_baseline("corrupted_baseline_999")
            state.record_promotions_neutralized(9999)
            raise AbortProcessingError("Pipeline failed midway!")

    # Reload from disk using fresh manager instance
    fresh_mgr = StateManager(state_file=state_file)
    reloaded = fresh_mgr.load()
    assert reloaded.last_history_id == "baseline_100"
    assert reloaded.total_promotions_neutralized == 5


# =====================================================================
# 3. FIFO Deduplication Buffer Boundary & Memory Safety Tests
# =====================================================================

def test_fifo_buffer_exact_boundary_10000():
    """ADV-FIFO-01: Verifies buffer capacity exactly at 10,000 items."""
    state = SyncState()
    for i in range(MAX_PROCESSED_HISTORY):
        state.mark_message_processed(f"id_{i:06d}")

    assert len(state.processed_message_ids) == MAX_PROCESSED_HISTORY
    assert state.is_message_processed("id_000000") is True
    assert state.is_message_processed(f"id_{MAX_PROCESSED_HISTORY - 1:06d}") is True


def test_fifo_buffer_10001_single_item_eviction():
    """ADV-FIFO-02: Verifies that inserting the 10,001st item evicts the oldest item."""
    state = SyncState()
    for i in range(MAX_PROCESSED_HISTORY):
        state.mark_message_processed(f"id_{i:06d}")

    assert state.is_message_processed("id_000000") is True

    # Insert 10,001st item
    state.mark_message_processed("id_010000")

    assert len(state.processed_message_ids) == MAX_PROCESSED_HISTORY
    # id_000000 MUST be evicted
    assert state.is_message_processed("id_000000") is False, (
        "FAIL: id_000000 was not evicted after 10,001st insertion!"
    )
    # id_000001 (second oldest) must still be present
    assert state.is_message_processed("id_000001") is True
    # id_010000 (newest) must be present
    assert state.is_message_processed("id_010000") is True


def test_fifo_buffer_bulk_overflow_20000():
    """ADV-FIFO-03: Verifies bulk insertion of 20,000 items maintains 10,000 cap."""
    state = SyncState()
    # Batch add 20,000
    for i in range(20_000):
        state.mark_message_processed(f"bulk_{i:06d}")

    assert len(state.processed_message_ids) == MAX_PROCESSED_HISTORY
    # Items 0..9999 must be evicted
    assert state.is_message_processed("bulk_000000") is False
    assert state.is_message_processed("bulk_009999") is False
    # Items 10000..19999 must remain
    assert state.is_message_processed("bulk_010000") is True
    assert state.is_message_processed("bulk_019999") is True
    assert state.processed_message_ids[0] == "bulk_010000"
    assert state.processed_message_ids[-1] == "bulk_019999"


def test_fifo_buffer_preexisting_oversized_list_resilient_trim():
    """ADV-FIFO-04: Verifies trimming if loaded state already exceeds 10,000 items."""
    oversized_list = [f"legacy_{i:06d}" for i in range(15_000)]
    state = SyncState(processed_message_ids=oversized_list)
    assert len(state.processed_message_ids) == 15_000

    # Next insertion triggers trimming
    state.mark_message_processed("new_trigger_id")

    assert len(state.processed_message_ids) == MAX_PROCESSED_HISTORY
    assert state.processed_message_ids[-1] == "new_trigger_id"
    assert state.processed_message_ids[0] == "legacy_005001"


def test_fifo_buffer_duplicate_insertion_idempotent():
    """ADV-FIFO-05: Verifies duplicate additions do not duplicate entries or displace buffer."""
    state = SyncState()
    for i in range(100):
        state.mark_message_processed(f"msg_{i}")

    initial_len = len(state.processed_message_ids)
    # Re-insert existing
    state.mark_message_processed("msg_0")
    state.mark_message_processed("msg_50")
    state.mark_message_processed("msg_99")

    assert len(state.processed_message_ids) == initial_len


def test_fifo_buffer_disk_persistence_and_reload(tmp_path: Path):
    """ADV-FIFO-06: Verifies 10,000 IDs serialize to disk and reload accurately."""
    state_file = tmp_path / "state_10k.json"
    mgr = StateManager(state_file=state_file)

    state = mgr.load()
    for i in range(MAX_PROCESSED_HISTORY):
        state.mark_message_processed(f"persist_{i:05d}")

    mgr.save(state)

    assert state_file.exists()
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600

    # Reload from disk with clean StateManager
    fresh_mgr = StateManager(state_file=state_file)
    reloaded = fresh_mgr.load()

    assert len(reloaded.processed_message_ids) == MAX_PROCESSED_HISTORY
    assert reloaded.processed_message_ids[0] == "persist_00000"
    assert reloaded.processed_message_ids[-1] == f"persist_{MAX_PROCESSED_HISTORY - 1:05d}"


# =====================================================================
# 4. Config & Environment Validation Adversarial Tests
# =====================================================================

@pytest.mark.parametrize(
    "invalid_email",
    [
        "",
        "   ",
        "plainaddress",
        "@missingusername.com",
        "username@.com",
        "username@com",
        "username@domain..com",
        "user name@gmail.com",
        "user@domain@domain.com",
        "<script>alert(1)</script>@gmail.com",
    ],
)
def test_config_rejects_invalid_email_addresses(invalid_email: str):
    """ADV-CFG-01: Verifies Settings rejects malformed email strings."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            GMAIL_USER=invalid_email,
            TELEGRAM_BOT_TOKEN="123456789:ABCDefGhIjKlMnOpQrStUvWxYz",
            TELEGRAM_CHAT_ID=12345678,
        )
    assert "GMAIL_USER" in str(exc_info.value)


@pytest.mark.parametrize(
    "valid_email, expected_clean",
    [
        ("FRANCESCO05.MARTIRI@GMAIL.COM", "francesco05.martiri@gmail.com"),
        ("  franco.popos@sub.domain.org  ", "franco.popos@sub.domain.org"),
        ("test-account_1@gmail.com", "test-account_1@gmail.com"),
    ],
)
def test_config_normalizes_valid_email_addresses(valid_email: str, expected_clean: str):
    """ADV-CFG-02: Verifies valid emails are trimmed and lowercased."""
    settings = Settings(
        GMAIL_USER=valid_email,
        TELEGRAM_BOT_TOKEN="123456789:ABCDefGhIjKlMnOpQrStUvWxYz",
        TELEGRAM_CHAT_ID=12345678,
    )
    assert settings.GMAIL_USER == expected_clean


@pytest.mark.parametrize(
    "invalid_token",
    [
        "",
        "   ",
        "123456789",                     # No colon
        "ABC:DEF",                       # Non-numeric bot ID
        ":token_without_id",             # Missing bot ID
        "123456789:",                    # Missing secret token
        "123456789:token with spaces",   # Whitespace inside secret
        "123456789:token$with!symbols",  # Invalid symbols
    ],
)
def test_config_rejects_malformed_telegram_bot_token(invalid_token: str):
    """ADV-CFG-03: Verifies Settings rejects invalid Telegram bot token patterns."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            GMAIL_USER="francesco05.martiri@gmail.com",
            TELEGRAM_BOT_TOKEN=invalid_token,
            TELEGRAM_CHAT_ID=12345678,
        )
    assert "TELEGRAM_BOT_TOKEN" in str(exc_info.value)


def test_config_chat_id_allows_negative_supergroups():
    """ADV-CFG-04: Verifies negative chat IDs (Telegram supergroups) are supported, but 0 is rejected."""
    # Negative ID (standard Telegram supergroup/channel format)
    settings = Settings(
        GMAIL_USER="francesco05.martiri@gmail.com",
        TELEGRAM_BOT_TOKEN="123456789:ABCDefGhIjKlMnOpQrStUvWxYz",
        TELEGRAM_CHAT_ID=-1001234567890,
    )
    assert settings.TELEGRAM_CHAT_ID == -1001234567890

    # 0 must be rejected
    with pytest.raises(ValidationError):
        Settings(
            GMAIL_USER="francesco05.martiri@gmail.com",
            TELEGRAM_BOT_TOKEN="123456789:ABCDefGhIjKlMnOpQrStUvWxYz",
            TELEGRAM_CHAT_ID=0,
        )


def test_config_rejects_missing_mandatory_fields():
    """ADV-CFG-05: Verifies clear validation errors when required env vars are omitted."""
    # Missing all
    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None)
    err_str = str(exc_info.value)
    assert "GMAIL_USER" in err_str
    assert "TELEGRAM_BOT_TOKEN" in err_str
    assert "TELEGRAM_CHAT_ID" in err_str


# =====================================================================
# 5. GitIgnore & Ownership Adversarial Edge Cases
# =====================================================================

def test_gitignore_handles_comments_empty_lines_and_trailing_slashes(tmp_path: Path):
    """ADV-GIT-01: Verifies static gitignore parser handles whitespace, comments, trailing slashes."""
    gitignore = tmp_path / ".gitignore"
    gitignore.write_text("""
    # Comments should be ignored
    
       .env   
    token.json/
    credentials.json
    *.state.json
    data/
    """)

    sensitive = [".env", "token.json", "credentials.json", "data/state.json", "test.state.json"]
    is_protected, missing = audit_gitignore(gitignore, sensitive)

    assert is_protected is True, f"Failed to protect: {missing}"
    assert missing == []


def test_ownership_verification_bypassed_in_cloud_run_container(tmp_path: Path):
    """ADV-OWN-01: Verifies ownership check gracefully permits non-franco UID in Cloud Run container."""
    test_file = tmp_path / "container_secret.txt"
    test_file.write_text("secret")
    os.chmod(test_file, 0o600)

    # In local mode, mismatching user name raises SecurityOwnershipError
    with pytest.raises(SecurityOwnershipError):
        verify_file_ownership(test_file, expected_user="non_existent_user_99999", strict=False)

    # In Cloud Run container (K_SERVICE is set)
    with patch.dict(os.environ, {"K_SERVICE": "mail-manager-service"}):
        # Should not raise
        result = verify_file_ownership(test_file, expected_user="non_existent_user_99999", strict=False)
        assert result is True


def test_validate_security_audit_failure_and_pass(tmp_path: Path):
    """ADV-SEC-07: Verifies Settings.validate_security enforces full audit check."""
    # 1. Missing .gitignore entries should fail validate_security
    gi = tmp_path / ".gitignore"
    gi.write_text(".env\n")  # Missing token.json, credentials.json, state.json
    env_file = tmp_path / ".env"
    env_file.write_text("GMAIL_USER=franco@gmail.com\n")
    os.chmod(env_file, 0o600)

    settings = Settings(
        GMAIL_USER="franco@gmail.com",
        TELEGRAM_BOT_TOKEN="123456789:ABCDefGhIjKlMnOpQrStUvWxYz",
        TELEGRAM_CHAT_ID=12345678,
        PROJECT_ROOT=tmp_path,
        AUTO_FIX_PERMISSIONS=False,
    )

    with pytest.raises(SecurityError) as exc_info:
        settings.validate_security()
    assert "Security audit failed" in str(exc_info.value)

    # 2. Add full .gitignore protection -> validate_security passes
    gi.write_text(".env\ntoken.json\ncredentials.json\nstate.json\ndata/\n")
    settings.validate_security()


def test_sync_state_complete_bootstrap():
    """ADV-STATE-07: Verifies complete_bootstrap sets timestamp and history ID."""
    state = SyncState()
    assert state.bootstrap_completed is False
    assert state.bootstrap_timestamp is None

    state.complete_bootstrap(history_id="hist_998877")
    assert state.bootstrap_completed is True
    assert state.last_history_id == "hist_998877"
    assert state.bootstrap_timestamp is not None

