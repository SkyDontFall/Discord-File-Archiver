"""Bitwarden CLI wrapper using BW_SESSION in process environment and Base64 stdin payloads."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Callable

from .config import DEFAULT_BITWARDEN_ITEM_FORMAT
from .exceptions import BitwardenAuthError, BitwardenError, BitwardenSyncError, MissingDependencyError
from .logging_utils import register_secret, scrub_text
from .hashing import format_bytes
from .retry import RetryPolicy, execute_with_retry

_LOG = logging.getLogger("disbott.bitwarden")
_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,127}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_CMD_META_RE = re.compile(r'[\x00\r\n&|<>^%!"]')
_SAFE_SEARCH_RE = re.compile(r"^[A-Za-z0-9._ \-]{1,256}$")

BITWARDEN_FORMAT_PLACEHOLDERS: tuple[tuple[str, str], ...] = (
    ("{datetime}", "Local date and time (YYYY-MM-DD HH:MM:SS)"),
    ("{date}", "Local date (YYYY-MM-DD)"),
    ("{time}", "Local time (HH:MM:SS)"),
    ("{original_name}", "Original source file or folder name"),
    ("{encrypted_name}", "Encrypted .7z archive filename"),
    ("{archive_name}", "Archive base name without .7z"),
    ("{size}", "Human-readable source size (e.g. 950.00 MiB)"),
)


def format_bitwarden_item_name(
    template: str | None,
    *,
    original_name: str,
    encrypted_name: str,
    archive_name: str = "",
    size_bytes: int | None = None,
    now: datetime | None = None,
) -> str:
    """Format a Bitwarden Login item name from a user-configurable template."""
    fmt = (template or "").strip() or DEFAULT_BITWARDEN_ITEM_FORMAT
    dt = now or datetime.now().astimezone()
    base_archive = archive_name or (
        encrypted_name[:-3] if encrypted_name.lower().endswith(".7z") else encrypted_name
    )
    values: dict[str, str] = {
        "datetime": dt.strftime("%Y-%m-%d %H:%M:%S"),
        "date": dt.strftime("%Y-%m-%d"),
        "time": dt.strftime("%H:%M:%S"),
        "original_name": original_name,
        "encrypted_name": encrypted_name,
        "archive_name": base_archive,
        "size": format_bytes(size_bytes) if size_bytes is not None else "",
    }
    rendered = re.sub(
        r"\{([a-zA-Z0-9_]+)\}",
        lambda m: values.get(m.group(1), m.group(0)),
        fmt,
    ).strip()
    return rendered or encrypted_name


def _validate_bw_item_id(item_id: str) -> str:
    if not _ITEM_ID_RE.match(item_id):
        raise BitwardenError(
            f"Invalid Bitwarden item ID format: '{item_id}'",
            code="ERR_BW_INVALID_ID",
        )
    return item_id


def _validate_search_term(term: str, field_name: str = "search term") -> str:
    cleaned = str(term or "").strip()
    if not cleaned or _CONTROL_CHARS_RE.search(cleaned):
        raise BitwardenError(
            f"Invalid {field_name}.",
            code="ERR_BW_INVALID_QUERY",
        )
    if cleaned.startswith("-"):
        raise BitwardenError(
            f"{field_name} must not start with '-'.",
            code="ERR_BW_INVALID_QUERY",
        )
    return cleaned


@dataclass(frozen=True)
class BitwardenStatus:
    status: str  # "unauthenticated" | "locked" | "unlocked"
    user_email: str | None = None
    server_url: str | None = None


class BitwardenClient:
    """Wrapper around official Bitwarden CLI (bw.exe) for secret generation and storage."""

    def __init__(
        self,
        exe_path: Path | None,
        session_key: str | None = None,
        *,
        verify: Callable[[Path], None] | None = None,
    ) -> None:
        if exe_path is None or not exe_path.is_file():
            raise MissingDependencyError(
                "Bitwarden CLI (bw.exe) was not found.",
                remediation=(
                    "Install Bitwarden CLI via 'winget install Bitwarden.CLI' or place bw.exe "
                    "in ./tools/bw.exe, then log in using 'bw login'."
                ),
            )
        self.exe_path = exe_path
        # Called before every command: this object lives as long as the session, the file on disk may not.
        self._verify = verify
        self.session_key = session_key or os.environ.get("BW_SESSION") or None
        if self.session_key:
            register_secret(self.session_key)

    def _run_bw(
        self,
        args: list[str],
        *,
        stdin_text: str | None = None,
        extra_env: dict[str, str] | None = None,
        timeout: int = 45,
    ) -> subprocess.CompletedProcess[str]:
        if self._verify is not None:
            self._verify(self.exe_path)
        env = os.environ.copy()
        if self.session_key:
            env["BW_SESSION"] = self.session_key
        if extra_env:
            env.update(extra_env)

        if self.exe_path.suffix.lower() in (".cmd", ".bat"):
            for arg in args:
                if _CMD_META_RE.search(arg):
                    raise BitwardenError(
                        "Refusing unsafe characters for Windows batch wrapper argument.",
                        code="ERR_BW_INVALID_QUERY",
                    )
            cmd = ["cmd.exe", "/c", str(self.exe_path), *args]
        else:
            cmd = [str(self.exe_path), *args]

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            return subprocess.run(
                cmd,
                input=stdin_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=timeout,
                creationflags=creationflags,
            )
        except subprocess.TimeoutExpired as exc:
            raise BitwardenSyncError(
                f"Bitwarden CLI command timed out after {timeout}s.",
                retryable=True,
                remediation="Check internet connectivity and Bitwarden server availability.",
            ) from exc

    def status(self) -> BitwardenStatus:
        """Query current Bitwarden CLI login and lock status."""
        res = self._run_bw(["status"], timeout=20)
        if res.returncode != 0:
            raise BitwardenError(
                f"Failed to query Bitwarden status: {scrub_text(res.stderr.strip())}",
                remediation="Verify Bitwarden CLI installation by running 'bw --version'.",
            )
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError as exc:
            raise BitwardenError(
                f"Unexpected non-JSON output from 'bw status': {scrub_text(res.stdout)}",
            ) from exc
        return BitwardenStatus(
            status=str(data.get("status", "unauthenticated")),
            user_email=data.get("userEmail"),
            server_url=data.get("serverUrl"),
        )

    def set_session_key(self, session_key: str) -> BitwardenStatus:
        """Store a user-supplied BW_SESSION key and verify the vault is unlocked."""
        cleaned = session_key.strip()
        if not cleaned:
            raise BitwardenAuthError(
                "Bitwarden session key cannot be empty.",
                remediation="Run 'bw unlock --raw' in your terminal and paste the BW_SESSION key.",
            )
        register_secret(cleaned)
        self.session_key = cleaned
        try:
            return self.ensure_unlocked()
        except Exception:
            self.session_key = None
            raise

    def ensure_unlocked(self) -> BitwardenStatus:
        """Assert the Bitwarden vault is logged in and unlocked before executing operations."""
        st = self.status()
        if st.status == "unauthenticated":
            raise BitwardenAuthError(
                "Bitwarden CLI is not logged in.",
                remediation="Open a terminal and run 'bw login' before using Disbott.",
            )
        if st.status == "locked":
            raise BitwardenAuthError(
                "Bitwarden vault is locked.",
                remediation=(
                    "Unlock your vault with the Bitwarden CLI ('bw unlock --raw') and "
                    "provide BW_SESSION in Settings or your environment."
                ),
            )
        return st

    def sync(self) -> None:
        """Synchronize the local Bitwarden vault with the server using retry policy."""
        self.ensure_unlocked()

        def _do_sync() -> None:
            res = self._run_bw(["sync"], timeout=60)
            if res.returncode != 0:
                err = scrub_text(res.stderr.strip() or res.stdout.strip())
                raise BitwardenSyncError(
                    f"Bitwarden sync failed: {err}",
                    retryable=True,
                    remediation="Check network access and retry 'bw sync'.",
                )

        execute_with_retry(_do_sync, policy=RetryPolicy(max_attempts=3, base_delay=2.0), operation_name="bw sync")

    def generate_password(self, length: int = 32) -> str:
        """Generate a cryptographically strong password via Bitwarden CLI."""
        safe_length = max(12, min(128, int(length)))
        res = self._run_bw(
            [
                "generate",
                "--length",
                str(safe_length),
                "--uppercase",
                "--lowercase",
                "--number",
                "--special",
            ],
            timeout=20,
        )
        if res.returncode != 0:
            err = scrub_text(res.stderr.strip() or res.stdout.strip())
            raise BitwardenError(
                f"Password generation failed: {err}",
                remediation="Verify Bitwarden CLI is accessible and try again.",
            )
        password = res.stdout.strip()
        if len(password) < 12:
            raise BitwardenError("Generated password is unexpectedly short or empty.")
        register_secret(password)
        return password

    def create_archive_item(
        self,
        archive_filename: str,
        password: str,
        notes: str,
        *,
        item_name: str | None = None,
    ) -> dict[str, Any]:
        """Store output filename as login username and generated password in Bitwarden."""
        self.ensure_unlocked()
        register_secret(password)
        target_name = item_name or archive_filename
        payload = {
            "organizationId": None,
            "collectionIds": None,
            "folderId": None,
            "type": 1,
            "name": target_name,
            "notes": notes,
            "favorite": False,
            "login": {
                "username": archive_filename,
                "password": password,
            },
        }
        encoded = self._encode_payload(payload)
        res = self._run_bw(["create", "item"], stdin_text=encoded, timeout=45)
        if res.returncode != 0:
            err = scrub_text(res.stderr.strip() or res.stdout.strip())
            raise BitwardenError(
                f"Failed to create Bitwarden item '{target_name}': {err}",
                remediation="Ensure vault is unlocked and synced, then retry.",
            )
        try:
            created = json.loads(res.stdout)
        except json.JSONDecodeError as exc:
            raise BitwardenError(f"Invalid JSON returned by 'bw create item': {exc}") from exc

        _LOG.info("Created Bitwarden item '%s' (id=%s)", target_name, created.get("id"))
        self.sync()
        return created

    def update_item_notes(self, item_id: str, notes: str) -> dict[str, Any]:
        """Update an existing Bitwarden item's notes field without altering credentials."""
        self.ensure_unlocked()
        safe_id = _validate_bw_item_id(item_id)
        get_res = self._run_bw(["get", "item", safe_id], timeout=30)
        if get_res.returncode != 0:
            raise BitwardenError(
                f"Failed to fetch Bitwarden item {safe_id} for update: {scrub_text(get_res.stderr.strip())}",
            )
        item = json.loads(get_res.stdout)
        item["notes"] = notes
        encoded = self._encode_payload(item)
        edit_res = self._run_bw(["edit", "item", safe_id], stdin_text=encoded, timeout=45)
        if edit_res.returncode != 0:
            raise BitwardenError(
                f"Failed to update Bitwarden item {safe_id}: {scrub_text(edit_res.stderr.strip())}",
            )
        updated = json.loads(edit_res.stdout)
        self.sync()
        return updated

    def delete_item(self, item_id: str) -> None:
        """Delete a Bitwarden item (used when rolling back failed staging jobs)."""
        self.ensure_unlocked()
        safe_id = _validate_bw_item_id(item_id)
        res = self._run_bw(["delete", "item", safe_id], timeout=30)
        if res.returncode != 0:
            raise BitwardenError(
                f"Failed to delete Bitwarden item {safe_id}: {scrub_text(res.stderr.strip())}",
            )
        self.sync()

    def _list_items_matching(self, term: str) -> list[dict[str, Any]]:
        """List Bitwarden items safely, avoiding --search CLI args on .cmd shims or special chars."""
        safe_term = _validate_search_term(term, "Bitwarden search term")
        is_batch = self.exe_path.suffix.lower() in (".cmd", ".bat")
        if is_batch or not _SAFE_SEARCH_RE.match(safe_term):
            res = self._run_bw(["list", "items"], timeout=45)
        else:
            res = self._run_bw(["list", "items", "--search", safe_term], timeout=45)
        if res.returncode != 0:
            raise BitwardenError(
                f"Bitwarden search failed for '{safe_term}': {scrub_text(res.stderr.strip())}",
            )
        return list(json.loads(res.stdout or "[]"))

    def archive_item_exists(self, archive_filename: str) -> bool:
        """Return True if any vault Login item already uses archive_filename as its username or name."""
        self.ensure_unlocked()
        safe_filename = _validate_search_term(archive_filename, "Archive filename")
        try:
            self.sync()
        except BitwardenSyncError as exc:
            _LOG.warning("Bitwarden sync before name check failed, checking local cache: %s", exc)
        target = safe_filename.lower()
        for item in self._list_items_matching(safe_filename):
            username = str((item.get("login") or {}).get("username") or "").lower()
            if username == target or str(item.get("name") or "").lower() == target:
                return True
        return False

    def get_archive_credentials(
        self,
        archive_filename: str,
        *,
        item_name: str | None = None,
        item_id: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Look up the Bitwarden login item by exact ID or archive_filename and return (item, password)."""
        self.ensure_unlocked()
        safe_archive = _validate_search_term(archive_filename, "Archive filename")
        safe_item_name = _validate_search_term(item_name, "Bitwarden item name") if item_name else None
        # Best effort sync so items created on other devices are found
        try:
            self.sync()
        except BitwardenSyncError as exc:
            _LOG.warning("Pre-lookup Bitwarden sync failed, searching local cache: %s", exc)

        if item_id:
            safe_id = _validate_bw_item_id(item_id)
            by_id = self._run_bw(["get", "item", safe_id], timeout=30)
            if by_id.returncode == 0:
                try:
                    found = json.loads(by_id.stdout)
                    pw = (found.get("login") or {}).get("password")
                    if pw:
                        register_secret(pw)
                        return found, pw
                except json.JSONDecodeError:
                    pass
            _LOG.warning("Exact Bitwarden item_id lookup (%s) failed; falling back to username search.", item_id)

        items = self._list_items_matching(safe_archive)

        matches: list[dict[str, Any]] = []
        for item in items:
            login = item.get("login") or {}
            username = login.get("username")
            name = item.get("name")
            if username == safe_archive or (safe_item_name and name == safe_item_name):
                matches.append(item)

        if not matches and safe_item_name and safe_item_name != safe_archive:
            for item in self._list_items_matching(safe_item_name):
                login = item.get("login") or {}
                if item.get("name") == safe_item_name or login.get("username") == safe_archive:
                    matches.append(item)

        if not matches:
            raise BitwardenError(
                f"No Bitwarden vault entry found for archive '{archive_filename}'.",
                code="ERR_BW_ITEM_NOT_FOUND",
                remediation=(
                    f"Ensure a Login item exists in Bitwarden with Username '{archive_filename}' "
                    "and run 'bw sync'."
                ),
            )

        selected = matches[-1]
        password = (selected.get("login") or {}).get("password")
        if not password:
            raise BitwardenError(
                f"Bitwarden item '{selected.get('name')}' does not contain a password.",
                code="ERR_BW_EMPTY_PASSWORD",
            )
        register_secret(password)
        return selected, password

    @staticmethod
    def _encode_payload(payload: dict[str, Any]) -> str:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return base64.b64encode(raw).decode("ascii")
