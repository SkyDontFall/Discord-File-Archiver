"""Pure tracking, gap detection, duplicate handling, and index export logic for the Discord Bot."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import logging
from pathlib import Path
import re
import sys
from typing import Any, Iterable

from .. import vault
from ..dpapi import is_vault_sealed, protect_secret, unprotect_secret
from ..exceptions import ManifestError
from ..models import (
    IndexChunk,
    IndexManifest,
    StagingManifest,
    load_json_dict,
    save_json_atomic,
    utc_now_iso,
    validate_safe_filename,
)

_LOG = logging.getLogger("disbott.tracker")

# Matches filenames such as 'backup.7z.001' or 'my.archive.7z.042'
CHUNK_FILENAME_RE = re.compile(r"^(?P<archive>.+?)\.7z\.(?P<part>\d{3,})$", re.IGNORECASE)


def _normalize_archive_key(archive_name: str) -> str:
    """Normalize an archive name the same way Discord CDN sanitizes attachment filenames."""
    return re.sub(r"[^a-z0-9._-]+", "", archive_name.lower())


def parse_chunk_filename(filename: str) -> tuple[str, int] | None:
    """Extract (archive_name, part_index) from a safe split 7z chunk filename, or None."""
    cleaned = filename.strip()
    match = CHUNK_FILENAME_RE.match(cleaned)
    if not match:
        return None
    try:
        validate_safe_filename(cleaned, "chunk filename")
        archive_name = validate_safe_filename(match.group("archive"), "archive_name")
    except Exception:
        return None
    return archive_name, int(match.group("part"))


def build_message_url(guild_id: str, channel_id: str, message_id: str) -> str:
    """Build standard clickable Discord message permalink."""
    guild_segment = guild_id or "@me"
    return f"https://discord.com/channels/{guild_segment}/{channel_id}/{message_id}"


@dataclass
class TrackedArchive:
    """Tracked upload state for a single split archive on a Discord server."""

    archive_name: str
    archive_filename: str
    guild_id: str = ""
    channel_id: str = ""
    total_chunks: int | None = None
    original_name: str | None = None
    original_sha256: str | None = None
    original_size: int | None = None
    is_directory: bool | None = None
    chunk_size_mb: int = 950
    bitwarden_item_name: str = ""
    bitwarden_item_id: str | None = None
    expected_chunks: dict[str, dict[str, Any]] = field(default_factory=dict)
    recorded_chunks: dict[str, dict[str, Any]] = field(default_factory=dict)
    status_message_id: str | None = None
    # expected_chunks can come from the local manifest before anything is posted (upload start), so
    # "we know the manifest" and "the manifest is on Discord" are tracked separately.
    manifest_on_discord: bool = False
    auto_exported: bool = False
    updated_at: str = field(default_factory=utc_now_iso)

    def __post_init__(self) -> None:
        if not self.bitwarden_item_name:
            self.bitwarden_item_name = self.archive_filename


def same_backup(
    manifest: StagingManifest, *, bitwarden_item_id: str | None, chunk_hashes: dict[int, str | None]
) -> bool:
    """False when ``manifest`` describes a different backup than the given Bitwarden item and hashes.

    A missing Bitwarden ID on either side does not excuse different chunk hashes.
    """
    if manifest.bitwarden_item_id and bitwarden_item_id and manifest.bitwarden_item_id != bitwarden_item_id:
        return False
    for c in manifest.chunks:
        known = chunk_hashes.get(c.index)
        if known and c.sha256 and known.lower() != c.sha256.lower():
            return False
    return True


def _upgrade_archive_record(item: dict[str, Any]) -> dict[str, Any]:
    """Convert a tracker entry written before ``expected_sha256`` / ``manifest_on_discord`` existed."""
    if "manifest_on_discord" not in item:
        item["manifest_on_discord"] = bool(item.get("expected_chunks"))
    expected = item.get("expected_chunks") or {}
    for part_key, rec in (item.get("recorded_chunks") or {}).items():
        if "expected_sha256" in rec:
            continue
        # The old "sha256" was copied from the manifest, never computed from the uploaded bytes.
        rec["expected_sha256"] = rec.get("sha256")
        rec["sha256"] = None
        if rec.get("status") == "VERIFIED" and (expected.get(part_key) or {}).get("size") is None:
            rec["status"] = "UNVERIFIED"
    return item


@dataclass
class ArchiveEvaluation:
    """Computed upload completeness report for user display and index generation."""

    archive_name: str
    expected_total: int | None
    uploaded_count: int
    uploaded_indices: list[int]
    missing_indices: list[int]
    missing_filenames: list[str]
    duplicate_warnings: list[str]
    size_warnings: list[str]
    is_complete: bool

    def format_summary_text(self) -> str:
        """Render concise human-readable completeness summary for Discord or CLI."""
        total_lbl = str(self.expected_total) if self.expected_total is not None else "? (unregistered)"
        status_icon = "✅ COMPLETE" if self.is_complete else "⏳ IN PROGRESS"
        lines = [
            f"**{self.archive_name}.7z** — {status_icon} ({self.uploaded_count}/{total_lbl} chunks)"
        ]
        if self.missing_filenames:
            preview = ", ".join(f"`{name}`" for name in self.missing_filenames[:15])
            extra = f" (+{len(self.missing_filenames) - 15} more)" if len(self.missing_filenames) > 15 else ""
            lines.append(f"⚠️ **Missing Segments**: {preview}{extra}")
        elif self.expected_total is None:
            lines.append("ℹ️ Upload `.staging.json` or run `/track` so the bot knows the final chunk total.")
        if self.duplicate_warnings:
            lines.append("⚠️ **Duplicates**: " + "; ".join(self.duplicate_warnings[:5]))
        if self.size_warnings:
            lines.append("❌ **Size Anomalies**: " + "; ".join(self.size_warnings[:5]))
        return "\n".join(lines)


class ArchiveTrackerStore:
    """Thread/async-friendly persistent store tracking uploaded archive segments."""

    def __init__(self, state_path: Path, *, vault_key: bytes | None = None) -> None:
        self.state_path = state_path
        self.archives: dict[str, TrackedArchive] = {}
        # Keep our own copy of the app-password vault key: the running bot owns a store for its
        # whole life, and a save during shutdown (after the app locked) must not downgrade the file.
        self._vault_key = vault_key or vault.current_key()
        self.load()

    def load(self) -> None:
        if not self.state_path.exists():
            return
        raw = load_json_dict(self.state_path)
        if "dpapi_state" in raw:
            raw = json.loads(
                unprotect_secret(str(raw["dpapi_state"]), require_dpapi_on_windows=True, vault_key=self._vault_key)
            )
        elif sys.platform == "win32":
            raise ManifestError(
                "Unprotected tracker_state.json is not allowed on Windows.",
                code="ERR_MANIFEST_INVALID",
            )
        loaded: dict[str, TrackedArchive] = {}
        by_norm: dict[str, str] = {}
        merged = False
        for key, item in raw.get("archives", {}).items():
            incoming = TrackedArchive(**_upgrade_archive_record(item))
            norm = _normalize_archive_key(key)
            existing_key = by_norm.get(norm)
            if existing_key is None:
                by_norm[norm] = key
                loaded[key] = incoming
                continue

            merged = True
            existing = loaded[existing_key]
            incoming_is_richer = (
                (bool(incoming.expected_chunks) and not existing.expected_chunks)
                or (incoming.total_chunks is not None and existing.total_chunks is None)
            )
            if incoming_is_richer:
                base, other = incoming, existing
                loaded.pop(existing_key)
                loaded[key] = base
                by_norm[norm] = key
            else:
                base, other = existing, incoming

            for part_key, rec in other.recorded_chunks.items():
                if part_key not in base.recorded_chunks:
                    base.recorded_chunks[part_key] = rec
                else:
                    base_rec = base.recorded_chunks[part_key]
                    dups = list(base_rec.get("duplicate_message_urls") or [])
                    other_url = rec.get("message_url")
                    if other_url and other_url != base_rec.get("message_url") and other_url not in dups:
                        dups.append(other_url)
                    for u in rec.get("duplicate_message_urls") or []:
                        if u and u != base_rec.get("message_url") and u not in dups:
                            dups.append(u)
                    base_rec["duplicate_message_urls"] = dups

            self._backfill_recorded_chunks(base)
            if not base.guild_id and other.guild_id:
                base.guild_id = other.guild_id
            if not base.channel_id and other.channel_id:
                base.channel_id = other.channel_id
            if not base.status_message_id and other.status_message_id:
                base.status_message_id = other.status_message_id
            base.auto_exported = base.auto_exported and other.auto_exported

        self.archives = loaded
        if merged:
            self.save()

    def save(self) -> None:
        inner = {
            "updated_at": utc_now_iso(),
            "archives": {k: asdict(v) for k, v in self.archives.items()},
        }
        if sys.platform == "win32":
            sealed = protect_secret(json.dumps(inner, ensure_ascii=False), use_vault=True, vault_key=self._vault_key)
            payload: dict[str, Any] = {
                "protected": "dpapi+k1" if is_vault_sealed(sealed) else "dpapi",
                "dpapi_state": sealed,
            }
        else:
            payload = inner
        save_json_atomic(self.state_path, payload, private=True)

    def get_archive(self, archive_name: str) -> TrackedArchive | None:
        """Look up a TrackedArchive by exact lowercase name or Discord-normalized name."""
        key = archive_name.lower()
        entry = self.archives.get(key)
        if entry is not None:
            return entry
        norm = _normalize_archive_key(archive_name)
        for existing_key, existing in self.archives.items():
            if _normalize_archive_key(existing_key) == norm:
                return existing
        return None

    def _get_or_create(self, archive_name: str, *, guild_id: str = "", channel_id: str = "") -> TrackedArchive:
        key = archive_name.lower()
        if key not in self.archives:
            norm = _normalize_archive_key(archive_name)
            for existing_key in self.archives:
                if _normalize_archive_key(existing_key) == norm:
                    key = existing_key
                    break
        if key not in self.archives:
            self.archives[key] = TrackedArchive(
                archive_name=archive_name,
                archive_filename=f"{archive_name}.7z",
                guild_id=guild_id,
                channel_id=channel_id,
            )
        entry = self.archives[key]
        if guild_id and not entry.guild_id:
            entry.guild_id = guild_id
        if channel_id and not entry.channel_id:
            entry.channel_id = channel_id
        return entry

    def register_staging_manifest(
        self,
        manifest: StagingManifest,
        *,
        guild_id: str = "",
        channel_id: str = "",
        on_discord: bool = True,
    ) -> TrackedArchive:
        """Register expected chunk count, sizes, and SHA-256 hashes from a staging manifest.

        ``on_discord`` says whether the manifest file itself has been posted.
        """
        entry = self._get_or_create(manifest.archive_name, guild_id=guild_id, channel_id=channel_id)
        entry.archive_name = manifest.archive_name
        entry.archive_filename = manifest.archive_filename
        entry.total_chunks = manifest.total_chunks
        entry.original_name = manifest.original_name
        entry.original_sha256 = manifest.original_sha256
        entry.original_size = manifest.original_size
        entry.is_directory = manifest.is_directory
        entry.chunk_size_mb = manifest.chunk_size_mb
        entry.bitwarden_item_name = (
            manifest.archive_filename if manifest.private_title else manifest.bitwarden_item_name
        )
        entry.bitwarden_item_id = manifest.bitwarden_item_id
        entry.expected_chunks = {
            str(c.index): {
                "filename": c.filename,
                "size": c.size,
                "sha256": c.sha256,
            }
            for c in manifest.chunks
        }
        entry.manifest_on_discord = on_discord
        self._backfill_recorded_chunks(entry)
        entry.updated_at = utc_now_iso()
        self.save()
        return entry

    @staticmethod
    def is_same_backup(entry: TrackedArchive, manifest: StagingManifest) -> bool:
        """Whether ``manifest`` describes the backup already tracked in ``entry``."""
        return same_backup(
            manifest,
            bitwarden_item_id=entry.bitwarden_item_id,
            chunk_hashes={int(k): v.get("sha256") for k, v in entry.expected_chunks.items()},
        )

    def register_local_manifest(self, manifest: StagingManifest) -> str:
        """Make the manifest staged on this PC authoritative before its upload starts.

        Manifests read from Discord never replace a registered entry, so registering the local one
        first means nothing posted there can decide what the chunks should look like. Returns
        'registered', or 'conflict' when a different backup with uploaded chunks has this name.
        """
        entry = self.get_archive(manifest.archive_name)
        same = entry is not None and self.is_same_backup(entry, manifest)
        if entry is not None and not same:
            if entry.recorded_chunks:
                return "conflict"
            # Only a foreign manifest, no chunks: drop it, including the thread it pointed to.
            entry.channel_id = ""
            entry.status_message_id = None
        on_discord = bool(entry is not None and same and entry.manifest_on_discord)
        self.register_staging_manifest(manifest, on_discord=on_discord)
        return "registered"

    @staticmethod
    def _backfill_recorded_chunks(entry: TrackedArchive) -> None:
        """Apply the expected hash and size to chunks recorded before the manifest was known."""
        for part_key, rec in entry.recorded_chunks.items():
            exp = entry.expected_chunks.get(part_key)
            if not exp:
                continue
            if exp.get("sha256"):
                rec["expected_sha256"] = exp["sha256"]
            exp_size = exp.get("size")
            if exp_size is not None:
                rec["status"] = "VERIFIED" if int(exp_size) == int(rec.get("size", -1)) else "SIZE_MISMATCH"

    @staticmethod
    def _accept_author(what: str, author_id: str | None, trusted_ids: Iterable[str]) -> bool:
        """The one rule for everything read from Discord: only trusted uploaders count (audit H1)."""
        if author_id and str(author_id) in {str(t) for t in trusted_ids}:
            return True
        _LOG.warning("Ignored %s posted by Discord user %s: not a trusted uploader.", what, author_id or "?")
        return False

    def ingest_staging_manifest(
        self,
        manifest: StagingManifest,
        *,
        author_id: str | None,
        trusted_ids: Iterable[str],
        guild_id: str = "",
        channel_id: str = "",
    ) -> str:
        """Register a .staging.json seen on Discord.

        Returns 'registered', 'duplicate', 'conflict' or 'untrusted'. 'conflict' means a *different*
        backup (other Bitwarden item, or other chunk hashes) is already tracked under the same name.
        An entry that already has a manifest is never overwritten from Discord.
        """
        if not self._accept_author(f"the manifest of '{manifest.archive_name}'", author_id, trusted_ids):
            return "untrusted"
        existing = self.get_archive(manifest.archive_name)
        if existing is not None and existing.expected_chunks:
            if not self.is_same_backup(existing, manifest):
                return "conflict"
            first_sighting = not existing.manifest_on_discord
            if first_sighting or existing.is_directory is None:
                existing.manifest_on_discord = True
                existing.guild_id = existing.guild_id or guild_id
                existing.channel_id = existing.channel_id or channel_id
                if existing.is_directory is None:
                    existing.is_directory = manifest.is_directory
                self.save()
            return "registered" if first_sighting else "duplicate"
        self.register_staging_manifest(manifest, guild_id=guild_id, channel_id=channel_id)
        return "registered"

    def register_total_chunks(
        self,
        archive_name: str,
        total_chunks: int,
        *,
        guild_id: str = "",
        channel_id: str = "",
    ) -> TrackedArchive:
        """Manually set the expected chunk count for an archive."""
        entry = self._get_or_create(archive_name, guild_id=guild_id, channel_id=channel_id)
        entry.total_chunks = total_chunks
        entry.updated_at = utc_now_iso()
        self.save()
        return entry

    def record_uploaded_attachment(
        self,
        *,
        filename: str,
        size: int,
        message_id: str,
        channel_id: str,
        guild_id: str,
        attachment_url: str,
        author_id: str | None,
        trusted_ids: Iterable[str],
        uploaded_at: str | None = None,
    ) -> tuple[TrackedArchive, IndexChunk] | None:
        """Record a Discord attachment if a trusted uploader posted it and it is named '.7z.NNN'.

        The allowlist is enforced here, so the bot, /scan, Scan Discord and the pre-upload sync all
        obey it (audit H1). Cleanup and purge ask Discord again before deleting anything.
        """
        parsed = parse_chunk_filename(filename)
        if parsed is None:
            return None
        if not self._accept_author(f"'{filename}'", author_id, trusted_ids):
            return None

        archive_name, part_idx = parsed
        entry = self._get_or_create(archive_name, guild_id=guild_id, channel_id=channel_id)
        msg_url = build_message_url(guild_id, channel_id, message_id)
        part_key = str(part_idx)

        duplicates: list[str] = []
        existing = entry.recorded_chunks.get(part_key)
        if existing:
            duplicates = list(existing.get("duplicate_message_urls", []))
            old_url = existing.get("message_url")
            if old_url and old_url != msg_url and old_url not in duplicates:
                duplicates.append(old_url)

        expected_info = entry.expected_chunks.get(part_key, {})
        expected_size = expected_info.get("size")
        expected_hash = expected_info.get("sha256")
        if expected_size is None:
            status = "UNVERIFIED"  # nothing to compare with yet; the manifest upgrades it
        elif int(expected_size) != int(size):
            status = "SIZE_MISMATCH"
        else:
            status = "VERIFIED"
        # A hash computed from the real bytes stays valid for the same message only.
        proven_hash = None
        if existing and str(existing.get("message_id")) == str(message_id):
            proven_hash = existing.get("sha256")

        chunk = IndexChunk(
            index=part_idx,
            filename=filename,
            size=size,
            message_id=str(message_id),
            channel_id=str(channel_id),
            guild_id=str(guild_id),
            message_url=msg_url,
            attachment_url=attachment_url,
            sha256=proven_hash,
            expected_sha256=expected_hash,
            uploaded_at=uploaded_at or utc_now_iso(),
            duplicate_message_urls=duplicates,
            status=status,
            author_id=str(author_id) if author_id else None,
        )
        entry.recorded_chunks[part_key] = asdict(chunk)
        entry.updated_at = utc_now_iso()
        self.save()
        return entry, chunk

    def record_proven_hashes(self, archive_name: str, hashes: dict[int, str]) -> None:
        """Store hashes computed from the bytes on Discord (``remote_proof.prove_remote_copy``)."""
        entry = self.get_archive(archive_name)
        if entry is None:
            return
        for idx, digest in hashes.items():
            rec = entry.recorded_chunks.get(str(idx))
            if rec is not None:
                rec["sha256"] = digest
        self.save()

    def remove_message_chunks(self, message_id: str) -> list[str]:
        """Remove any recorded chunks pointing to a deleted Discord message ID."""
        target_id = str(message_id)
        affected_archives: list[str] = []
        changed = False

        for entry in self.archives.values():
            to_delete: list[str] = []
            for part_key, rec in entry.recorded_chunks.items():
                if str(rec.get("message_id")) == target_id:
                    to_delete.append(part_key)
                else:
                    dups = rec.get("duplicate_message_urls") or []
                    filtered = [u for u in dups if not u.endswith("/" + target_id)]
                    if len(filtered) != len(dups):
                        rec["duplicate_message_urls"] = filtered
                        changed = True
            if to_delete:
                for k in to_delete:
                    entry.recorded_chunks.pop(k, None)
                entry.auto_exported = False
                entry.updated_at = utc_now_iso()
                affected_archives.append(entry.archive_name)
                changed = True

        if changed:
            self.save()
        return affected_archives

    def remove_channel_chunks(self, channel_id: str) -> list[str]:
        """Remove any recorded chunks belonging to a deleted Discord thread or channel."""
        target_id = str(channel_id)
        affected_archives: list[str] = []
        changed = False

        for entry in self.archives.values():
            to_delete: list[str] = []
            for part_key, rec in entry.recorded_chunks.items():
                dups = rec.get("duplicate_message_urls") or []
                filtered = [u for u in dups if f"/{target_id}/" not in u]
                if len(filtered) != len(dups):
                    rec["duplicate_message_urls"] = filtered
                    changed = True
                if str(rec.get("channel_id")) == target_id:
                    to_delete.append(part_key)
            if entry.channel_id == target_id:
                entry.channel_id = ""
                entry.status_message_id = None
                entry.manifest_on_discord = False
                changed = True
            if to_delete:
                for k in to_delete:
                    entry.recorded_chunks.pop(k, None)
                entry.auto_exported = False
                entry.updated_at = utc_now_iso()
                affected_archives.append(entry.archive_name)
                changed = True

        if changed:
            self.save()
        return affected_archives

    def delete_archive(self, archive_name: str) -> TrackedArchive | None:
        """Remove an archive entry from the local tracker store and persist."""
        key = archive_name.lower()
        if key not in self.archives:
            norm = _normalize_archive_key(archive_name)
            for existing_key in self.archives:
                if _normalize_archive_key(existing_key) == norm:
                    key = existing_key
                    break
        removed = self.archives.pop(key, None)
        if removed is not None:
            self.save()
        return removed

    def get_confirmed_filenames(self, archive_name: str) -> set[str]:
        """Return filenames of verified chunks already recorded on Discord for an archive."""
        entry = self.get_archive(archive_name)
        if entry is None:
            return set()
        return {
            str(rec["filename"])
            for rec in entry.recorded_chunks.values()
            if rec.get("status") == "VERIFIED" and rec.get("filename")
        }

    def evaluate(self, archive_name: str) -> ArchiveEvaluation | None:
        """Compute completeness, missing indices, duplicates, and size anomalies."""
        entry = self.get_archive(archive_name)
        if entry is None:
            return None

        uploaded_indices = sorted(int(k) for k in entry.recorded_chunks.keys())
        max_seen = max(uploaded_indices) if uploaded_indices else 0
        upper_bound = entry.total_chunks if entry.total_chunks is not None else max_seen

        missing_indices = [
            i for i in range(1, upper_bound + 1) if str(i) not in entry.recorded_chunks
        ]
        missing_filenames = [f"{entry.archive_filename}.{i:03d}" for i in missing_indices]

        duplicate_warnings: list[str] = []
        size_warnings: list[str] = []
        for idx in uploaded_indices:
            rec = entry.recorded_chunks[str(idx)]
            if rec.get("duplicate_message_urls"):
                duplicate_warnings.append(
                    f"{rec['filename']} uploaded {len(rec['duplicate_message_urls']) + 1} times"
                )
            if rec.get("status") == "SIZE_MISMATCH":
                exp_sz = entry.expected_chunks.get(str(idx), {}).get("size")
                size_warnings.append(
                    f"{rec['filename']} size {rec['size']} != expected {exp_sz}"
                )

        is_complete = (
            entry.total_chunks is not None
            and entry.total_chunks > 0
            and len(missing_indices) == 0
            and len(size_warnings) == 0
            and len(uploaded_indices) == entry.total_chunks
        )

        return ArchiveEvaluation(
            archive_name=entry.archive_name,
            expected_total=entry.total_chunks,
            uploaded_count=len(uploaded_indices),
            uploaded_indices=uploaded_indices,
            missing_indices=missing_indices,
            missing_filenames=missing_filenames,
            duplicate_warnings=duplicate_warnings,
            size_warnings=size_warnings,
            is_complete=is_complete,
        )

    def build_index_manifest(self, archive_name: str) -> IndexManifest | None:
        """Build an exportable IndexManifest mapping every segment to its Discord message link."""
        entry = self.get_archive(archive_name)
        if entry is None:
            return None
        ev = self.evaluate(archive_name)
        assert ev is not None

        chunks = [
            IndexChunk(**entry.recorded_chunks[str(idx)])
            for idx in ev.uploaded_indices
        ]
        warnings = ev.duplicate_warnings + ev.size_warnings
        return IndexManifest(
            archive_name=entry.archive_name,
            archive_filename=entry.archive_filename,
            original_name=entry.original_name,
            original_sha256=entry.original_sha256,
            original_size=entry.original_size,
            chunk_size_mb=entry.chunk_size_mb,
            total_chunks=entry.total_chunks,
            bitwarden_item_name=entry.bitwarden_item_name,
            bitwarden_item_id=entry.bitwarden_item_id,
            verified_complete=ev.is_complete,
            guild_id=entry.guild_id,
            channel_id=entry.channel_id,
            chunks=chunks,
            missing_indices=ev.missing_indices,
            warnings=warnings,
        )

    def export_index_file(self, archive_name: str, output_dir: Path) -> Path | None:
        """Write '<archive_name>.index.json' to output_dir and return the Path."""
        manifest = self.build_index_manifest(archive_name)
        if manifest is None:
            return None
        output_dir.mkdir(parents=True, exist_ok=True)
        resolved_out_dir = output_dir.resolve()
        out_path = (resolved_out_dir / f"{validate_safe_filename(manifest.archive_name, 'archive_name')}.index.json").resolve()
        if not out_path.is_relative_to(resolved_out_dir):
            raise ValueError("Unsafe export index path")
        manifest.save(out_path)
        return out_path
