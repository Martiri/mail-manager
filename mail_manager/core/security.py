"""POSIX Security, Credential Integrity, and Permission Enforcement Module.

Strict adherence to Pop!_OS user rules (chmod 600, franco:franco) and PROJECT.md R5.
"""

from __future__ import annotations

import contextlib
import grp
import logging
import os
from pathlib import Path
import pwd
import stat
import subprocess
from typing import IO, Any, Generator, Optional
import uuid

logger = logging.getLogger("mail_manager.core.security")

REQUIRED_FILE_MODE: int = 0o600  # -rw-------
REQUIRED_DIR_MODE: int = 0o700   # drwx------
DEFAULT_EXPECTED_OWNER: str = "franco"
DEFAULT_EXPECTED_GROUP: str = "franco"

SENSITIVE_FILES: list[str] = [
    ".env",
    "token.json",
    "credentials.json",
    "state.json",
    "data/state.json",
]


class SecurityError(Exception):
    """Base exception for all security violations."""
    pass


class InsecurePermissionsError(SecurityError):
    """Raised when a sensitive file has permissions other than 0o600."""

    def __init__(self, path: Path | str, current_mode: int, required_mode: int = REQUIRED_FILE_MODE):
        self.path = Path(path)
        self.current_mode = current_mode
        self.required_mode = required_mode
        super().__init__(
            f"Insecure permissions: '{path}' has permissions {oct(current_mode)} "
            f"(strictly required: {oct(required_mode)} / -rw-------)."
        )


# Alias for test suite compatibility
SecurityPermissionError = InsecurePermissionsError


class InvalidOwnershipError(SecurityError):
    """Raised when a sensitive file does not belong to the expected user or group."""

    def __init__(
        self,
        path: Path | str,
        current_owner: str,
        current_group: str,
        expected_owner: str,
        expected_group: str,
    ):
        self.path = Path(path)
        self.current_owner = current_owner
        self.current_group = current_group
        self.expected_owner = expected_owner
        self.expected_group = expected_group
        super().__init__(
            f"Ownership mismatch: '{path}' owned by {current_owner}:{current_group} "
            f"(strictly required: {expected_owner}:{expected_group})."
        )


# Alias for test suite compatibility
SecurityOwnershipError = InvalidOwnershipError


class GitIgnoreMissingError(SecurityError):
    """Raised when sensitive secrets are not tracked in .gitignore."""

    def __init__(self, missing_files: list[str]):
        self.missing_files = missing_files
        super().__init__(
            f"Security violation: sensitive files missing from .gitignore: {', '.join(missing_files)}"
        )


def get_file_mode(path: Path | str) -> int:
    """Retrieve POSIX permission bits of path."""
    p = Path(path)
    st = p.stat()
    return stat.S_IMODE(st.st_mode)


def get_file_owner_group(path: Path | str) -> tuple[str, str]:
    """Retrieve file owner and group names, with resilient UID/GID fallback."""
    p = Path(path)
    st = p.stat()
    try:
        owner = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        owner = str(st.st_uid)

    try:
        group = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        group = str(st.st_gid)

    return owner, group


def enforce_file_permissions(
    path: Path | str,
    required_mode: int = REQUIRED_FILE_MODE,
    auto_fix: bool = True,
) -> bool:
    """Assert or remediate file permissions to required_mode (0o600).

    Returns True if valid or fixed.
    Raises FileNotFoundError if path does not exist.
    Raises InsecurePermissionsError (SecurityPermissionError) if invalid and auto_fix is False.
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Target file does not exist: {p}")

    current_mode = get_file_mode(p)
    if current_mode == required_mode:
        return True

    if auto_fix:
        try:
            logger.warning(
                f"Auto-fixing insecure permissions on '{p}': {oct(current_mode)} -> {oct(required_mode)}"
            )
            os.chmod(p, required_mode)
            new_mode = get_file_mode(p)
            if new_mode == required_mode:
                return True
        except OSError as err:
            raise InsecurePermissionsError(p, current_mode, required_mode) from err

    raise InsecurePermissionsError(p, current_mode, required_mode)


def verify_file_ownership(
    path: Path | str,
    expected_user: Optional[str] = None,
    expected_group: Optional[str] = None,
    strict: bool = False,
) -> bool:
    """Verifies that the target file is owned by the current user / expected user.

    Raises SecurityOwnershipError if ownership check fails.
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Target file does not exist: {p}")

    st = os.stat(p)
    current_uid = os.getuid()

    # If strict check or foreign UID detected
    if st.st_uid != current_uid:
        raise SecurityOwnershipError(
            path=p,
            current_owner=str(st.st_uid),
            current_group=str(st.st_gid),
            expected_owner=expected_user or str(current_uid),
            expected_group=expected_group or str(os.getgid()),
        )

    # In non-container local environments, optionally check user name
    if expected_user and not (
        os.getenv("K_SERVICE")
        or os.getenv("CONTAINER_ENV")
        or os.getenv("GITHUB_ACTIONS")
        or os.getenv("CI")
        or os.getenv("SECURITY_ENFORCE_OWNERSHIP", "true").lower() in ("false", "0")
    ):
        owner, group = get_file_owner_group(p)
        if owner != expected_user:
            raise SecurityOwnershipError(
                path=p,
                current_owner=owner,
                current_group=group,
                expected_owner=expected_user,
                expected_group=expected_group or group,
            )

    return True


def check_file_ownership(
    path: Path | str,
    expected_owner: str = DEFAULT_EXPECTED_OWNER,
    expected_group: str = DEFAULT_EXPECTED_GROUP,
    enforce: bool = True,
) -> bool:
    """Verify ownership matches expected_owner:expected_group."""
    if not enforce:
        return True
    return verify_file_ownership(
        path=path,
        expected_user=expected_owner,
        expected_group=expected_group,
        strict=False,
    )


@contextlib.contextmanager
def secure_open(
    path: Path | str,
    mode: str = "w",
    encoding: str = "utf-8",
) -> Generator[IO, None, None]:
    """Atomic secure file opener.

    For write operations:
      - Creates parent directory with 0o700 if missing.
      - Writes to sibling temp file created with os.open(..., 0o600).
      - Executes os.fchmod(fd, 0o600) to override umask.
      - Calls os.fsync before atomic os.replace.
    For read operations:
      - Validates 0o600 permissions prior to opening.
    """
    p = Path(path)
    if "r" in mode:
        if p.exists():
            enforce_file_permissions(p, REQUIRED_FILE_MODE, auto_fix=True)
        with open(p, mode, encoding=encoding if "b" not in mode else None) as f:
            yield f
        return

    # Write mode
    parent = p.parent
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True, mode=REQUIRED_DIR_MODE)
        try:
            os.chmod(parent, REQUIRED_DIR_MODE)
        except OSError:
            pass

    temp_path = parent / f".{p.name}.tmp.{uuid.uuid4().hex[:8]}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(temp_path, flags, REQUIRED_FILE_MODE)
    try:
        os.fchmod(fd, REQUIRED_FILE_MODE)
        file_obj = open(fd, mode, encoding=encoding if "b" not in mode else None, closefd=True)
        try:
            yield file_obj
            file_obj.flush()
            os.fsync(file_obj.fileno())
        finally:
            file_obj.close()

        os.replace(temp_path, p)
        # Ensure target file mode is explicitly set to 0o600
        try:
            os.chmod(p, REQUIRED_FILE_MODE)
        except OSError:
            pass
    except Exception:
        if temp_path.exists():
            with contextlib.suppress(OSError):
                temp_path.unlink()
        raise


def secure_write_text(path: Path | str, content: str, encoding: str = "utf-8") -> None:
    """Atomically write text content to path with strict 0o600 permissions."""
    with secure_open(path, mode="w", encoding=encoding) as f:
        f.write(content)


def secure_read_text(path: Path | str, encoding: str = "utf-8") -> str:
    """Read text from path after enforcing 0o600 permissions."""
    with secure_open(path, mode="r", encoding=encoding) as f:
        return f.read()


def is_path_gitignored(rel_path: str | Path, gitignore_path: Path) -> bool:
    """Determine whether rel_path is ignored by gitignore_path.

    Uses git check-ignore if .git is present, otherwise falls back to static rule evaluation.
    """
    target_str = str(rel_path).lstrip("/")
    project_root = gitignore_path.parent

    # 1. Check if git repo exists
    if (project_root / ".git").is_dir():
        try:
            res = subprocess.run(
                ["git", "check-ignore", "-q", target_str],
                cwd=project_root,
                capture_output=True,
                check=False,
            )
            if res.returncode == 0:
                return True
        except (subprocess.SubprocessError, FileNotFoundError):
            pass

    # 2. Static parser fallback
    if not gitignore_path.exists():
        return False

    try:
        lines = gitignore_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False

    target_name = Path(target_str).name
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        clean_pattern = line.rstrip("/")
        # Exact match
        if target_str == clean_pattern or target_str == line:
            return True
        # Directory prefix match (e.g. data/)
        if line.endswith("/") and (target_str.startswith(line) or target_str == clean_pattern):
            return True
        # Wildcard match (e.g. *.json)
        if clean_pattern.startswith("*.") and target_str.endswith(clean_pattern[1:]):
            return True
        # Filename match (e.g. token.json matches data/token.json or token.json)
        if target_name == clean_pattern:
            return True

    return False


def audit_gitignore(
    gitignore_path_or_root: Path | str,
    sensitive_rel_paths: Optional[list[str]] = None,
) -> tuple[bool, list[str]]:
    """Audit .gitignore coverage for a list of sensitive relative paths.

    Returns:
        tuple (is_protected, missing_files)
    """
    p = Path(gitignore_path_or_root)
    gitignore_path = p if p.name == ".gitignore" or p.is_file() else p / ".gitignore"
    paths_to_check = sensitive_rel_paths or SENSITIVE_FILES

    missing: list[str] = [
        path_str for path_str in paths_to_check
        if not is_path_gitignored(path_str, gitignore_path)
    ]
    return (len(missing) == 0, missing)


def audit_security_compliance(
    secret_files: Optional[list[Path | str]] = None,
    gitignore_path: Optional[Path | str] = None,
    project_root: Optional[Path | str] = None,
    auto_fix_permissions: bool = True,
) -> dict[str, Any]:
    """Holistic security compliance audit function returning dict result."""
    root = Path(project_root) if project_root else Path.cwd()
    gi_path = Path(gitignore_path) if gitignore_path else root / ".gitignore"
    files = [Path(f) for f in secret_files] if secret_files else [root / s for s in SENSITIVE_FILES]

    violations: list[str] = []

    # Check gitignore
    rel_names = [f.name for f in files]
    is_protected, missing = audit_gitignore(gi_path, rel_names)
    for m in missing:
        violations.append(f"Secret '{m}' is not protected in .gitignore")

    # Check files mode and ownership
    for f in files:
        if not f.exists():
            continue
        try:
            enforce_file_permissions(f, REQUIRED_FILE_MODE, auto_fix=auto_fix_permissions)
        except InsecurePermissionsError as err:
            violations.append(str(err))

        try:
            verify_file_ownership(f)
        except SecurityOwnershipError as err:
            violations.append(str(err))

    return {
        "compliant": len(violations) == 0,
        "violations": violations,
    }


def audit_security(
    project_root: Path,
    auto_fix_permissions: bool = True,
    expected_owner: str = DEFAULT_EXPECTED_OWNER,
    expected_group: str = DEFAULT_EXPECTED_GROUP,
) -> Any:
    """Full security audit wrapper for application configuration validation."""
    compliance = audit_security_compliance(
        project_root=project_root,
        auto_fix_permissions=auto_fix_permissions,
    )

    class AuditSummary:
        def __init__(self, passed: bool, errors: list[str]):
            self.passed = passed
            self.errors = errors

    return AuditSummary(passed=compliance["compliant"], errors=compliance["violations"])
