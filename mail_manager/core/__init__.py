"""Core subsystem: security, configuration, and state management."""

from mail_manager.core.security import (
    enforce_file_permissions,
    check_file_ownership,
    verify_file_ownership,
    secure_open,
    secure_write_text,
    secure_read_text,
    audit_gitignore,
    audit_security,
    audit_security_compliance,
    SecurityError,
    InsecurePermissionsError,
    SecurityPermissionError,
    InvalidOwnershipError,
    SecurityOwnershipError,
    GitIgnoreMissingError,
)
from mail_manager.core.config import Settings, get_settings
from mail_manager.core.state import SyncState, StateManager, DigestWindowStats

__all__ = [
    "enforce_file_permissions",
    "check_file_ownership",
    "verify_file_ownership",
    "secure_open",
    "secure_write_text",
    "secure_read_text",
    "audit_gitignore",
    "audit_security",
    "audit_security_compliance",
    "SecurityError",
    "InsecurePermissionsError",
    "SecurityPermissionError",
    "InvalidOwnershipError",
    "SecurityOwnershipError",
    "GitIgnoreMissingError",
    "Settings",
    "get_settings",
    "SyncState",
    "StateManager",
    "DigestWindowStats",
]
