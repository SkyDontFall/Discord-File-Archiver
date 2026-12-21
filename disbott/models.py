"""Data models and atomic JSON persistence for staging, indexing, and retrieval."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, TypeVar

from .dpapi import VaultLockedError, create_private_file, is_vault_sealed, protect_secret, unprotect_secret
from .exceptions import DisbottError, ManifestError

_LOG = logging.getLogger("disbott.models")
_T = TypeVar("_T")
_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_SNOWFLAKE_RE = re.compile(r"^\d{1,32}$")


def _validate_optional_discord_id(value: Any, field_name: str, *, allow_me: bool = False) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        return ""
    if allow_me and cleaned == "@me":
        return cleaned
    if not _SNOWFLAKE_RE.match(cleaned):
        raise ManifestError(
            f"Invalid Discord {field_name} in manifest: '{cleaned}'",
            code="ERR_MANIFEST_INVALID",
            remediation="Ensure guild_id and channel_id in the manifest are numeric Discord IDs.",
        )
    return cleaned


def _validate_item_label(value: Any, field_name: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned or _CONTROL_CHARS_RE.search(cleaned) or cleaned.startswith("-"):
        raise ManifestError(
            f"Invalid {field_name} in manifest.",
            code="ERR_MANIFEST_INVALID",
        )
    return cleaned[:256]


def validate_safe_filename(value: str, field_name: str = "filename") -> str:
    """Validate that value is a single safe path segment with no traversal or drive prefixes."""
    cleaned = str(value or "")
    if not cleaned or cleaned in (".", ".."):
        raise ManifestError(
            f"Unsafe {field_name}: '{cleaned}'",
            code="ERR_UNSAFE_PATH",
            remediation="Ensure manifest names do not contain empty or traversal segments.",
        )
    if _UNSAFE_FILENAME_RE.search(cleaned) or ".." in Path(cleaned).parts:
        raise ManifestError(
            f"Unsafe characters or path traversal in {field_name}: '{cleaned}'",
            code="ERR_UNSAFE_PATH",
            remediation="Manifest filenames must be plain filenames without slashes or colons.",
        )
    if Path(cleaned).name != cleaned or cleaned.endswith((".", " ")):
        raise ManifestError(
            f"Invalid {field_name}: '{cleaned}'",
            code="ERR_UNSAFE_PATH",
        )
    return cleaned


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# On Windows, replacing or reading a file fails with PermissionError while another handle has it
# open (e.g. the upload server polling tracker_state.json, or antivirus scanning a fresh write).
# Those locks last milliseconds, so retry with backoff instead of losing the write/read.
_WIN_LOCK_RETRY_DELAYS = (0.02, 0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0, 1.0, 1.0)


def _retry_on_windows_lock(action: Callable[[], _T]) -> _T:
    for delay in _WIN_LOCK_RETRY_DELAYS:
        try:
            return action()
        except PermissionError:
            time.sleep(delay)
    return action()


def save_json_atomic(path: Path, payload: dict[str, Any], *, private: bool = False) -> None:
    """Write JSON atomically using a unique temporary file and os.replace (retried on Windows locks).

    ``private=True`` creates the temp file owner-only from the start (``dpapi.create_private_file``),
    so the file never exists with the parent folder's inherited permissions; ``os.replace`` keeps
    that descriptor.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    try:
        if private:
            tmp_path.unlink(missing_ok=True)
            with create_private_file(tmp_path) as fh:
                fh.write(text.encode("utf-8"))
        else:
            tmp_path.write_text(text, encoding="utf-8")
        _retry_on_windows_lock(lambda: os.replace(tmp_path, path))
    finally:
        tmp_path.unlink(missing_ok=True)


def load_json_dict(path: Path) -> dict[str, Any]:
    """Load and validate a JSON object from disk."""
    if not path.exists():
        raise ManifestError(
            f"Manifest file does not exist: {path}",
            code="ERR_MANIFEST_NOT_FOUND",
            remediation="Verify the file path and ensure the manifest has been exported.",
        )
    try:
        data = json.loads(_retry_on_windows_lock(lambda: path.read_text(encoding="utf-8")))
    except json.JSONDecodeError as exc:
        raise ManifestError(
            f"Corrupted JSON manifest '{path}': {exc}",
            code="ERR_MANIFEST_INVALID",
            remediation="Re-export the index file from the Discord bot via /export.",
        ) from exc
    if not isinstance(data, dict):
        raise ManifestError(
            f"Manifest '{path}' must be a JSON object.",
            code="ERR_MANIFEST_INVALID",
        )
    return data


@dataclass
class StagingChunk:
    """Single 7-Zip split volume produced in local staging."""

    index: int
    filename: str
    size: int
    sha256: str


@dataclass
class StagingManifest:
    """Local pre-upload metadata generated after 7-Zip encryption & verification."""

    archive_name: str
    archive_filename: str
    original_name: str
    original_size: int | None  # None when read from Discord in Private Title mode (see public_bytes)
    original_sha256: str | None
    is_directory: bool
    chunk_size_mb: int
    total_chunks: int
    bitwarden_item_name: str
    bitwarden_item_id: str | None
    staging_dir: str = "."
    chunks: list[StagingChunk] = field(default_factory=list)
    private_title: bool = False
    manifest_version: str = "1.0"
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self, *, strip_local_paths: bool = False) -> dict[str, Any]:
        payload = asdict(self)
        if strip_local_paths:
            # Never leak local Windows user paths (C:\Users\...) in uploaded .staging.json
            payload["staging_dir"] = "."
            if self.private_title:
                # Never leak original filename in uploaded .staging.json when Private Title Mode is active
                payload["bitwarden_item_name"] = self.archive_filename
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, base_dir: Path | None = None) -> "StagingManifest":
        try:
            archive_name = validate_safe_filename(str(data["archive_name"]), "archive_name")
            archive_filename = validate_safe_filename(str(data["archive_filename"]), "archive_filename")
            original_name = validate_safe_filename(str(data["original_name"]), "original_name")
            chunks = [StagingChunk(**c) for c in data.get("chunks", [])]
            for c in chunks:
                validate_safe_filename(c.filename, "chunk.filename")
                if int(c.index) < 1 or int(c.size) < 0:
                    raise ValueError("Invalid chunk index or size")
            raw_dir = str(data.get("staging_dir", ".") or ".")
            if base_dir is not None and (raw_dir == "." or not Path(raw_dir).is_absolute()):
                resolved_dir = str((base_dir / raw_dir).resolve())
            else:
                resolved_dir = raw_dir
            return cls(
                manifest_version=str(data.get("manifest_version", "1.0")),
                archive_name=archive_name,
                archive_filename=archive_filename,
                original_name=original_name,
                original_size=_optional_non_negative_int(data.get("original_size")),
                original_sha256=data.get("original_sha256"),
                is_directory=bool(data.get("is_directory", False)),
                chunk_size_mb=int(data["chunk_size_mb"]),
                total_chunks=int(data["total_chunks"]),
                bitwarden_item_name=_validate_item_label(data["bitwarden_item_name"], "bitwarden_item_name"),
                bitwarden_item_id=data.get("bitwarden_item_id"),
                staging_dir=resolved_dir,
                private_title=bool(data.get("private_title", False)),
                created_at=str(data.get("created_at", utc_now_iso())),
                chunks=chunks,
            )
        except ManifestError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise ManifestError(
                f"Invalid staging manifest structure: {exc}",
                code="ERR_MANIFEST_INVALID",
            ) from exc

    def public_bytes(self) -> bytes:
        """The ``.staging.json`` that is posted on Discord (audit L2/A2).

        The hash of a well-known file proves what a backup contains, so it is never posted; in Private
        Title mode neither is the exact source size. The local file and the Bitwarden notes keep both.
        """
        payload = self.to_dict(strip_local_paths=True)
        payload["original_sha256"] = None
        if self.private_title:
            payload["original_size"] = None
        return json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")

    def save(self, path: Path) -> None:
        save_json_atomic(path, self.to_dict(strip_local_paths=True))

    @classmethod
    def load(cls, path: Path) -> "StagingManifest":
        return cls.from_dict(load_json_dict(path), base_dir=path.parent)


@dataclass
class IndexChunk:
    """Single archive segment mapped to its exact Discord message location."""

    index: int
    filename: str
    size: int
    message_id: str
    channel_id: str
    guild_id: str
    message_url: str
    attachment_url: str
    # Hash of the bytes on Discord, set only after Disbott downloaded and hashed them. Index files
    # written before ``expected_sha256`` existed carry the manifest's hash here instead.
    sha256: str | None = None
    uploaded_at: str = field(default_factory=utc_now_iso)
    duplicate_message_urls: list[str] = field(default_factory=list)
    # VERIFIED: the size matches the manifest. UNVERIFIED: no manifest to compare with.
    status: str = "VERIFIED"  # VERIFIED | UNVERIFIED | SIZE_MISMATCH | MISSING
    author_id: str | None = None  # Discord user who posted the chunk (None in older indexes)
    expected_sha256: str | None = None  # what the staging manifest says the chunk should be

    @property
    def wanted_sha256(self) -> str | None:
        """The hash a download of this chunk must have (None when no manifest gave one)."""
        return self.expected_sha256 or self.sha256


def _optional_non_negative_int(value: Any) -> int | None:
    """Parse an optional byte count from JSON (older index files omit it)."""
    if value is None:
        return None
    parsed = int(value)
    if parsed < 0:
        raise ValueError("Byte count must not be negative")
    return parsed


@dataclass
class IndexManifest:
    """Exportable Discord index mapping all archive segments to Discord messages."""

    archive_name: str
    archive_filename: str
    bitwarden_item_name: str
    total_chunks: int | None
    verified_complete: bool
    guild_id: str
    channel_id: str
    original_name: str | None = None
    original_sha256: str | None = None
    original_size: int | None = None
    chunk_size_mb: int = 950
    bitwarden_item_id: str | None = None
    chunks: list[IndexChunk] = field(default_factory=list)
    missing_indices: list[int] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    manifest_version: str = "1.0"
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def public_bytes(self) -> bytes:
        """The index file as attached on Discord: same rule as ``StagingManifest.public_bytes``.

        Restore reads the hash and size from the Bitwarden notes instead.
        """
        payload = self.to_dict()
        payload["original_sha256"] = None
        if self.bitwarden_item_name == self.archive_filename:  # how Private Title backups are recorded
            payload["original_size"] = None
        return json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "IndexManifest":
        try:
            archive_name = validate_safe_filename(str(data["archive_name"]), "archive_name")
            archive_filename = validate_safe_filename(
                str(data.get("archive_filename", f"{archive_name}.7z")),
                "archive_filename",
            )
            orig_raw = data.get("original_name")
            original_name = (
                validate_safe_filename(str(orig_raw), "original_name")
                if orig_raw is not None
                else None
            )
            chunks = [IndexChunk(**c) for c in data.get("chunks", [])]
            for c in chunks:
                validate_safe_filename(c.filename, "chunk.filename")
                if int(c.index) < 1 or int(c.size) < 0:
                    raise ValueError("Invalid chunk index or size")
                if c.author_id is not None:
                    c.author_id = _validate_optional_discord_id(c.author_id, "chunk.author_id") or None
            return cls(
                manifest_version=str(data.get("manifest_version", "1.0")),
                archive_name=archive_name,
                archive_filename=archive_filename,
                original_name=original_name,
                original_sha256=data.get("original_sha256"),
                original_size=_optional_non_negative_int(data.get("original_size")),
                chunk_size_mb=int(data.get("chunk_size_mb", 950)),
                total_chunks=data.get("total_chunks"),
                bitwarden_item_name=_validate_item_label(
                    data.get("bitwarden_item_name", archive_filename),
                    "bitwarden_item_name",
                ),
                bitwarden_item_id=data.get("bitwarden_item_id"),
                verified_complete=bool(data.get("verified_complete", False)),
                created_at=str(data.get("created_at", utc_now_iso())),
                guild_id=_validate_optional_discord_id(data.get("guild_id", ""), "guild_id", allow_me=True),
                channel_id=_validate_optional_discord_id(data.get("channel_id", ""), "channel_id"),
                chunks=sorted(chunks, key=lambda c: c.index),
                missing_indices=[int(i) for i in data.get("missing_indices", [])],
                warnings=[str(w) for w in data.get("warnings", [])],
            )
        except ManifestError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise ManifestError(
                f"Invalid index manifest structure: {exc}",
                code="ERR_MANIFEST_INVALID",
                remediation="Ensure you selected a valid .index.json file generated by the Disbott bot.",
            ) from exc

    def save(self, path: Path) -> None:
        save_json_atomic(path, self.to_dict())

    @classmethod
    def load(cls, path: Path) -> "IndexManifest":
        return cls.from_dict(load_json_dict(path))


@dataclass
class RetrievalState:
    """Persistent state journal enabling resumable chunk downloads & decryption."""

    archive_name: str
    completed_chunks: dict[str, dict[str, Any]] = field(default_factory=dict)
    extracted: bool = False
    verified_output: bool = False
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RetrievalState":
        return cls(
            archive_name=validate_safe_filename(str(data["archive_name"]), "archive_name"),
            completed_chunks=dict(data.get("completed_chunks", {})),
            extracted=bool(data.get("extracted", False)),
            verified_output=bool(data.get("verified_output", False)),
            updated_at=str(data.get("updated_at", utc_now_iso())),
        )

    def save(self, path: Path, *, vault_key: bytes | None = None) -> None:
        """Write the journal, bound to the app password when ``vault_key`` (or the open vault) is there."""
        self.updated_at = utc_now_iso()
        inner = self.to_dict()
        if os.name == "nt":
            sealed = protect_secret(json.dumps(inner, ensure_ascii=False), use_vault=True, vault_key=vault_key)
            payload: dict[str, Any] = {
                "protected": "dpapi+k1" if is_vault_sealed(sealed) else "dpapi",
                "dpapi_state": sealed,
            }
        else:
            payload = inner
        save_json_atomic(path, payload, private=True)

    @classmethod
    def load_or_create(cls, path: Path, archive_name: str, *, vault_key: bytes | None = None) -> "RetrievalState":
        if path.exists():
            raw = load_json_dict(path)
            if "dpapi_state" in raw:
                try:
                    plain = unprotect_secret(str(raw["dpapi_state"]), require_dpapi_on_windows=True, vault_key=vault_key)
                except VaultLockedError:
                    raise
                except DisbottError as exc:
                    # Sealed under an app password that was reset. Nothing is lost: the downloaded chunks
                    # are hashed again before they are reused.
                    _LOG.warning("Starting a new restore journal for '%s': %s", archive_name, exc)
                    return cls(archive_name=archive_name)
                return cls.from_dict(json.loads(plain))
            if os.name == "nt":
                raise ManifestError(
                    "Unprotected retrieval state is not allowed on Windows.",
                    code="ERR_MANIFEST_INVALID",
                )
            return cls.from_dict(raw)
        return cls(archive_name=archive_name)
