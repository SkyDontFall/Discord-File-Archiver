"""Typed exception hierarchy with error codes and user remediation hints."""

from __future__ import annotations

import threading
from typing import Any


class DisbottError(Exception):
    """Base application exception carrying structured diagnostic metadata."""

    code: str = "ERR_GENERAL"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        remediation: str = "",
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.message = message
        self.remediation = remediation
        self.retryable = retryable
        self.details = details or {}

    def format_report(self) -> str:
        """Render a concise multi-line diagnostic report for logs or UI."""
        lines = [f"[{self.code}] {self.message}"]
        if self.remediation:
            lines.append(f"Remediation: {self.remediation}")
        if self.details:
            detail_str = ", ".join(f"{k}={v}" for k, v in self.details.items())
            lines.append(f"Details: {detail_str}")
        return "\n".join(lines)


class PreflightError(DisbottError):
    code = "ERR_PREFLIGHT"


class DiskSpaceError(PreflightError):
    code = "ERR_DISK_FULL"


class MissingDependencyError(PreflightError):
    code = "ERR_MISSING_DEPENDENCY"


class BitwardenError(DisbottError):
    code = "ERR_BITWARDEN"


class BitwardenAuthError(BitwardenError):
    code = "ERR_BW_AUTH"


class BitwardenSyncError(BitwardenError):
    code = "ERR_BW_SYNC"


class SevenZipError(DisbottError):
    code = "ERR_SEVENZIP"

    def __init__(
        self,
        message: str,
        *,
        exit_code: int | None = None,
        code: str | None = None,
        remediation: str = "",
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        merged_details = dict(details or {})
        if exit_code is not None:
            merged_details["exit_code"] = exit_code
        super().__init__(
            message,
            code=code or self.code,
            remediation=remediation,
            retryable=retryable,
            details=merged_details,
        )
        self.exit_code = exit_code


class ArchiveIntegrityError(SevenZipError):
    code = "ERR_7Z_INTEGRITY"


class DiscordAPIError(DisbottError):
    code = "ERR_DISCORD_API"

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
        code: str | None = None,
        remediation: str = "",
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        merged_details = dict(details or {})
        if status_code is not None:
            merged_details["status_code"] = status_code
        if retry_after is not None:
            merged_details["retry_after"] = retry_after
        super().__init__(
            message,
            code=code or self.code,
            remediation=remediation,
            retryable=retryable,
            details=merged_details,
        )
        self.status_code = status_code
        self.retry_after = retry_after


class DiscordAuthError(DiscordAPIError):
    code = "ERR_DISCORD_AUTH"


class DiscordRateLimitError(DiscordAPIError):
    code = "ERR_DISCORD_RATE_LIMIT"


class DiscordNotFoundError(DiscordAPIError):
    code = "ERR_DISCORD_NOT_FOUND"


class ChunkVerificationError(DisbottError):
    code = "ERR_CHUNK_HASH_MISMATCH"


class ManifestError(DisbottError):
    code = "ERR_MANIFEST"


class AuthError(DisbottError):
    code = "ERR_AUTH"


class AuthLockedError(AuthError):
    code = "ERR_AUTH_LOCKED"


class BrowserUploadError(DisbottError):
    code = "ERR_BROWSER_UPLOAD"


class OperationCancelledError(DisbottError):
    """Raised when the user cancels a long-running job (staging, restore) via its cancel event."""

    code = "ERR_CANCELLED"


def raise_if_cancelled(cancel_event: threading.Event | None, what: str = "Operation") -> None:
    """Raise OperationCancelledError when ``cancel_event`` is set; no-op when it is None."""
    if cancel_event is not None and cancel_event.is_set():
        raise OperationCancelledError(f"{what} was cancelled.", remediation="Start it again when ready.")
