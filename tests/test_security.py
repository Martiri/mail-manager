"""tests/test_security.py - Security, chmod 600, ownership, and .gitignore tests."""

from __future__ import annotations

import os
from pathlib import Path
import stat
from unittest.mock import patch

import pytest

from mail_manager.core.security import (
    SecurityOwnershipError,
    SecurityPermissionError,
    audit_gitignore,
    audit_security_compliance,
    enforce_file_permissions,
    secure_write_text,
    verify_file_ownership,
)


def test_secure_write_text_creates_0o600(temp_secrets_dir: Path):
    """SEC-01: Verifies secure_write_text atomically sets 0o600 permissions."""
    test_file = temp_secrets_dir / "secret.txt"
    content = "super_secret_token_value"

    secure_write_text(test_file, content)

    assert test_file.exists()
    assert test_file.read_text() == content
    mode = stat.S_IMODE(test_file.stat().st_mode)
    assert mode == 0o600, f"Expected 0o600, but got octal {oct(mode)}"


def test_enforce_file_permissions_compliant(valid_token_file: Path):
    """SEC-02: Verifies that a valid 0o600 file passes enforcement without changes."""
    result = enforce_file_permissions(valid_token_file, auto_fix=False)
    assert result is True
    mode = stat.S_IMODE(valid_token_file.stat().st_mode)
    assert mode == 0o600


def test_enforce_file_permissions_auto_fix(insecure_token_file: Path):
    """SEC-03: Verifies that an insecure 0o644 file is fixed to 0o600 with auto_fix=True."""
    assert stat.S_IMODE(insecure_token_file.stat().st_mode) == 0o644

    fixed = enforce_file_permissions(insecure_token_file, auto_fix=True)
    assert fixed is True

    mode = stat.S_IMODE(insecure_token_file.stat().st_mode)
    assert mode == 0o600, f"Permissions were not auto-fixed: {oct(mode)}"


def test_enforce_file_permissions_strict_reject(insecure_token_file: Path):
    """SEC-04: Verifies strict mode raises SecurityPermissionError on insecure permissions."""
    with pytest.raises(SecurityPermissionError) as exc_info:
        enforce_file_permissions(insecure_token_file, auto_fix=False)

    assert "Insecure permissions" in str(exc_info.value)
    assert "0o644" in str(exc_info.value) or "644" in str(exc_info.value)


def test_ownership_verification_pass(valid_token_file: Path):
    """SEC-05: Verifies file ownership matches current UID."""
    is_owner = verify_file_ownership(valid_token_file)
    assert is_owner is True


def test_ownership_verification_mismatch(valid_token_file: Path):
    """SEC-06: Verifies ownership mismatch raises SecurityOwnershipError."""
    fake_stat = os.stat_result((
        0o100600,  # mode
        12345,     # ino
        67890,     # dev
        1,         # nlink
        999999,    # foreign UID
        999999,    # foreign GID
        100,       # size
        0, 0, 0,   # times
    ))
    with patch("os.stat", return_value=fake_stat):
        with pytest.raises(SecurityOwnershipError) as exc_info:
            verify_file_ownership(valid_token_file, strict=True)
        assert "Ownership mismatch" in str(exc_info.value)


def test_gitignore_protects_all_secrets(tmp_path: Path):
    """SEC-07: Verifies that .gitignore includes all sensitive secret files."""
    gitignore_path = tmp_path / ".gitignore"
    gitignore_path.write_text(".env\ntoken.json\ncredentials.json\nstate.json\n__pycache__/\n")

    required_secrets = [".env", "token.json", "credentials.json", "state.json"]
    is_protected, missing = audit_gitignore(gitignore_path, required_secrets)

    assert is_protected is True
    assert missing == []


def test_gitignore_detects_missing_secrets(tmp_path: Path):
    """SEC-07b: Verifies audit_gitignore flags unignored secret files."""
    gitignore_path = tmp_path / ".gitignore"
    gitignore_path.write_text(".env\n__pycache__/\n")

    required_secrets = [".env", "token.json", "credentials.json", "state.json"]
    is_protected, missing = audit_gitignore(gitignore_path, required_secrets)

    assert is_protected is False
    assert set(missing) == {"token.json", "credentials.json", "state.json"}


def test_enforce_file_permissions_missing_file(temp_secrets_dir: Path):
    """SEC-08: Verifies non-existent path raises FileNotFoundError."""
    missing_path = temp_secrets_dir / "does_not_exist.json"
    with pytest.raises(FileNotFoundError):
        enforce_file_permissions(missing_path)


def test_audit_security_compliance_clean(valid_credentials_file: Path, valid_token_file: Path, tmp_path: Path):
    """SEC-09: Verifies holistic security compliance audit returns 100% pass."""
    env_file = tmp_path / ".env"
    secure_write_text(env_file, "GMAIL_USER=test@test.com")

    gitignore = tmp_path / ".gitignore"
    gitignore.write_text(".env\ntoken.json\ncredentials.json\nstate.json\n")

    files_to_check = [valid_credentials_file, valid_token_file, env_file]
    audit_res = audit_security_compliance(secret_files=files_to_check, gitignore_path=gitignore)

    assert audit_res["compliant"] is True
    assert len(audit_res["violations"]) == 0
