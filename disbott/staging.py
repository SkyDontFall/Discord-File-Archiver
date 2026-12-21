"""Phase 1 orchestrator: Bitwarden secret -> 7-Zip split encryption -> verify -> staging manifest."""

from __future__ import annotations

from datetime import datetime
from functools import partial
import json
import logging
from pathlib import Path
import re
import secrets
import shutil
import sys
import threading
from typing import TYPE_CHECKING, Callable, Iterable, Sequence

from . import vault
from .bitwarden import BitwardenClient, format_bitwarden_item_name
from .config import AppConfig
from .dpapi import is_vault_sealed, protect_secret, unprotect_secret
from .exceptions import (
    ArchiveIntegrityError,
    DisbottError,
    OperationCancelledError,
    SevenZipError,
    raise_if_cancelled,
)
from .hashing import compute_directory_size, compute_sources_sha256, compute_sha256, format_bytes
from .models import StagingChunk, StagingManifest, save_json_atomic, utc_now_iso
from .preflight import check_disk_space
from .retry import RetryPolicy, cancellable_sleep, execute_with_retry
from .sevenzip import SevenZipClient

if TYPE_CHECKING:
    from .remote_proof import DiscordReader

_LOG = logging.getLogger("disbott.staging")


def sanitize_archive_name(name: str) -> str:
    """Normalize an archive base name so it matches Discord CDN filenames (ASCII [A-Za-z0-9._-] only)."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip())
    cleaned = re.sub(r"_+", "_", cleaned)
    cleaned = re.sub(r"\.7z$", "", cleaned, flags=re.IGNORECASE).strip(" ._")
    return cleaned or "DisbottArchive"


def derive_multi_folder_display_name(sources: Sequence[Path]) -> str:
    """Build a readable archive/forum name for one or more selected paths.

    When multiple child folders from the same parent are selected (e.g. Boat & Yot inside Dock),
    returns ``"Dock - Boat & Yot"``.
    """
    if not sources:
        return "DisbottArchive"
    if len(sources) == 1:
        return sources[0].name
    parents = {p.parent.resolve() for p in sources}
    children = " & ".join(p.name for p in sources)
    if len(parents) == 1 and sources[0].parent.name:
        return f"{sources[0].parent.name} - {children}"
    return children


def _archive_name_taken(name: str, config: AppConfig, bw: BitwardenClient) -> str | None:
    """Return why an archive name is already in use, or None if it is free.

    Re-using a name would make the uploader treat the new chunks as "already uploaded" (same
    filenames as the earlier backup) and leave the Discord index pointing at the old password.
    """
    if (config.resolved_staging_dir() / name).exists():
        return "a staging folder with this name already exists"
    state_path = config.resolved_bot_data_dir() / "tracker_state.json"
    if state_path.is_file():
        from .bot.tracker import ArchiveTrackerStore

        try:
            if ArchiveTrackerStore(state_path).get_archive(name) is not None:
                return "the tracker bot already has an upload with this name"
        except Exception as exc:  # unreadable state must not block staging, Bitwarden check still runs
            _LOG.warning("Could not read tracker state while checking archive name: %s", exc)
    if bw.archive_item_exists(f"{name}.7z"):
        return "Bitwarden already has an entry for this archive name"
    return None


def choose_unique_archive_name(
    base_name: str,
    config: AppConfig,
    bw: BitwardenClient,
    *,
    now: datetime | None = None,
) -> tuple[str, str | None]:
    """Return (name, reason_renamed). Appends a timestamp (then a counter) when base_name is taken."""
    reason = _archive_name_taken(base_name, config, bw)
    if reason is None:
        return base_name, None
    stamp = (now or datetime.now()).strftime("%Y-%m-%d_%H%M")
    candidate = f"{base_name}_{stamp}"
    counter = 2
    while _archive_name_taken(candidate, config, bw) is not None:
        candidate = f"{base_name}_{stamp}_{counter}"
        counter += 1
        if counter > 99:
            raise DisbottError(
                f"Could not find a free archive name for '{base_name}'.",
                code="ERR_ARCHIVE_NAME_TAKEN",
                remediation="Enter a different Archive Name and try again.",
            )
    return candidate, reason


def _record_private_title_mapping(
    bot_data_dir: Path, archive_name: str, real_name: str, *, vault_key: bytes | None = None
) -> None:
    """Persist the obfuscated-to-real archive title mapping, bound to the app password when one is set."""
    map_path = bot_data_dir / "private_titles.json"
    mapping: dict[str, str] = {}
    if map_path.is_file():
        try:
            raw = json.loads(map_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and "dpapi_titles" in raw:
                mapping = json.loads(
                    unprotect_secret(str(raw["dpapi_titles"]), require_dpapi_on_windows=True, vault_key=vault_key)
                )
            elif isinstance(raw, dict) and sys.platform != "win32":
                mapping = {str(k): str(v) for k, v in raw.items()}
        except Exception as exc:
            # Never overwrite a mapping we could not read: that would lose every other title.
            _LOG.warning("Could not read %s (%s); not recording the private title for '%s'.", map_path, exc, archive_name)
            return
    mapping[archive_name] = real_name
    if sys.platform == "win32":
        sealed = protect_secret(json.dumps(mapping, ensure_ascii=False), use_vault=True, vault_key=vault_key)
        payload = {"protected": "dpapi+k1" if is_vault_sealed(sealed) else "dpapi", "dpapi_titles": sealed}
    else:
        payload = mapping
    save_json_atomic(map_path, payload, private=True)


def prepare_and_stage(
    source_path: Path | Sequence[Path],
    config: AppConfig,
    *,
    archive_name: str | None = None,
    private_title_mode: bool | None = None,
    bw_client: BitwardenClient | None = None,
    sz_client: SevenZipClient | None = None,
    volume_spec: str | None = None,
    status_cb: Callable[[str], None] | None = None,
    progress_cb: Callable[[int], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[StagingManifest, Path]:
    """
    Encrypt and split source_path (or multiple folders) into staging chunks with Bitwarden credential backup.

    Sequence:
    1. Validate source existence and pre-flight disk space (>= 1.25x source size).
    2. Ensure Bitwarden is unlocked, generate a password, and store the vault item
       with username = '<archive_name>.7z'.
    3. Run 7-Zip encryption with -mhe=on and -v{chunk_size_mb}m via stdin password.
    4. Verify archive integrity via '7z t' (with retry on transient errors, rollback on fatal).
    5. Compute SHA-256 of source (if single file) and every generated chunk.
    6. Write '<archive_name>.staging.json' and update Bitwarden item notes with metadata.

    Setting ``cancel_event`` stops the job at the next checkpoint (7-Zip is killed immediately) and
    raises OperationCancelledError after removing partial staging files and the Bitwarden item.
    """
    def emit(msg: str) -> None:
        _LOG.info(msg)
        if status_cb is not None:
            status_cb(msg)

    last_pct = -1

    def emit_pct(pct: float) -> None:
        nonlocal last_pct
        if progress_cb is None:
            return
        val = max(0, min(100, int(round(pct))))
        if val > last_pct:
            last_pct = val
            progress_cb(val)

    sources = [source_path] if isinstance(source_path, Path) else list(source_path)
    if not sources:
        raise SevenZipError(
            "No source paths provided.",
            code="ERR_SOURCE_MISSING",
            remediation="Select an existing file or folder to encrypt.",
        )
    for src in sources:
        if not src.exists():
            raise SevenZipError(
                f"Source path does not exist: {src}",
                code="ERR_SOURCE_MISSING",
                remediation="Select an existing file or folder to encrypt.",
            )

    display_name = derive_multi_folder_display_name(sources)
    default_stem = sources[0].stem if (len(sources) == 1 and sources[0].is_file()) else display_name

    sz = sz_client or SevenZipClient(config.require_sevenzip())
    bw = bw_client or BitwardenClient(config.require_bitwarden(), verify=partial(config.ensure_program_allowed, "bitwarden"))
    raise_if_cancelled(cancel_event, "Staging")
    bw.ensure_unlocked()

    vault_key = vault.current_key()  # the app may lock itself while a large source is being encrypted
    use_private_title = config.private_title_mode if private_title_mode is None else bool(private_title_mode)
    if use_private_title:
        base_name = f"vault_{secrets.token_hex(6)}"
        public_original_name = base_name
    else:
        requested_name = sanitize_archive_name(archive_name or default_stem)
        base_name, taken_reason = choose_unique_archive_name(requested_name, config, bw)
        if taken_reason:
            emit(f"Archive name '{requested_name}' is already used ({taken_reason}); using '{base_name}' instead.")
        public_original_name = display_name
    archive_filename = f"{base_name}.7z"
    job_staging_dir = config.resolved_staging_dir() / base_name
    archive_base_path = job_staging_dir / archive_filename
    manifest_path = job_staging_dir / f"{base_name}.staging.json"

    is_dir = len(sources) > 1 or sources[0].is_dir()
    source_size = sum(compute_directory_size(s) for s in sources)

    log_label = base_name if use_private_title else display_name
    emit(f"Pre-flight: Checking disk space for {log_label} ({format_bytes(source_size)})...")
    check_disk_space(config.resolved_staging_dir(), source_size, safety_factor=1.25)

    emit("Hashing: Computing Source SHA-256 checksum...")
    emit_pct(0)
    original_sha256 = compute_sources_sha256(
        sources,
        total_bytes=source_size,
        progress_cb=(
            (lambda done, tot: emit_pct((done / tot) * 15.0) if tot > 0 else None)
            if progress_cb is not None
            else None
        ),
        cancel_event=cancel_event,
    )
    emit_pct(15)
    raise_if_cancelled(cancel_event, "Staging")
    sha_note_label = f"{original_sha256} (directory tree)" if is_dir else original_sha256

    emit("Bitwarden: Generating encryption secret and creating vault entry...")
    password = bw.generate_password(length=config.password_length)
    bw_item_name = format_bitwarden_item_name(
        config.bitwarden_item_format,
        original_name=display_name,
        encrypted_name=archive_filename,
        archive_name=base_name,
        size_bytes=source_size,
    )
    initial_notes = (
        f"Disbott Encrypted Archive\n"
        f"Archive File: {archive_filename}\n"
        f"Source Name: {display_name}\n"
        f"Source Type: {'Folder' if is_dir else 'Single File'}\n"
        f"Source Size: {source_size} bytes ({format_bytes(source_size)})\n"
        f"Source SHA-256: {sha_note_label}\n"
        f"Status: ENCRYPTING\n"
        f"Created: {utc_now_iso()}\n"
    )
    bw_item = bw.create_archive_item(
        archive_filename=archive_filename,
        password=password,
        notes=initial_notes,
        item_name=bw_item_name,
    )
    bw_item_id = str(bw_item.get("id", ""))
    emit_pct(17)

    volumes: list[Path] = []
    try:
        emit(f"7-Zip: Encrypting & splitting into {volume_spec or f'{config.chunk_size_mb}m'} chunks...")

        def _compress_and_verify() -> list[Path]:
            created = sz.create_split_archive(
                source_path=sources if len(sources) > 1 else sources[0],
                archive_base_path=archive_base_path,
                password=password,
                volume_size_mb=config.chunk_size_mb,
                compression_level=config.compression_level,
                volume_spec=volume_spec,
                progress_cb=(lambda p: emit_pct(17.0 + p * 0.51)) if progress_cb is not None else None,
                cancel_event=cancel_event,
            )
            emit_pct(68)
            emit(f"7-Zip: Running integrity test (7z t) across {len(created)} volume(s)...")
            sz.test_archive(
                created[0],
                password,
                progress_cb=(lambda p: emit_pct(68.0 + p * 0.16)) if progress_cb is not None else None,
                cancel_event=cancel_event,
            )
            emit_pct(84)
            return created

        volumes = execute_with_retry(
            _compress_and_verify,
            policy=RetryPolicy(max_attempts=2, base_delay=2.0),
            operation_name="7z create & test",
            should_retry=lambda e: not isinstance(e, OperationCancelledError) and (
                isinstance(e, ArchiveIntegrityError) or (isinstance(e, DisbottError) and e.retryable)
            ),
            sleep_fn=lambda d: cancellable_sleep(d, cancel_event, "Staging"),
        )

        emit("Hashing: Computing SHA-256 checksums for staging chunks...")

        vol_sizes = [vol.stat().st_size for vol in volumes]
        total_vol_bytes = sum(vol_sizes)
        hashed_bytes = 0
        staging_chunks: list[StagingChunk] = []
        for idx, (vol, vol_size) in enumerate(zip(volumes, vol_sizes), start=1):
            vol_cb = (
                (lambda done, _tot, base=hashed_bytes: emit_pct(84.0 + ((base + done) / total_vol_bytes) * 15.0))
                if progress_cb is not None and total_vol_bytes > 0
                else None
            )
            chunk_hash = compute_sha256(vol, progress_cb=vol_cb, cancel_event=cancel_event)
            hashed_bytes += vol_size
            staging_chunks.append(
                StagingChunk(
                    index=idx,
                    filename=vol.name,
                    size=vol_size,
                    sha256=chunk_hash,
                )
            )
        raise_if_cancelled(cancel_event, "Staging")
    except Exception as exc:
        if isinstance(exc, OperationCancelledError):
            emit("Staging cancelled; removing partial staging files and the Bitwarden entry...")
        else:
            emit("Encryption failed; cleaning up partial staging files and rolling back Bitwarden item...")
        _cleanup_staging_dir(job_staging_dir)
        if bw_item_id:
            try:
                bw.delete_item(bw_item_id)
            except Exception as rollback_exc:
                _LOG.error("Rollback deletion of Bitwarden item %s failed: %s", bw_item_id, rollback_exc)
                try:
                    bw.update_item_notes(
                        bw_item_id,
                        f"[FAILED_ENCRYPTION] {archive_filename}\nError: {exc}\n",
                    )
                except Exception:
                    pass
        raise

    emit_pct(99)

    public_bw_item_name = archive_filename if use_private_title else bw_item_name
    manifest = StagingManifest(
        archive_name=base_name,
        archive_filename=archive_filename,
        original_name=public_original_name,
        original_size=source_size,
        original_sha256=original_sha256,
        is_directory=is_dir,
        chunk_size_mb=config.chunk_size_mb,
        total_chunks=len(staging_chunks),
        bitwarden_item_name=public_bw_item_name,
        bitwarden_item_id=bw_item_id or None,
        staging_dir=str(job_staging_dir),
        private_title=use_private_title,
        chunks=staging_chunks,
    )
    manifest.save(manifest_path)
    if use_private_title:
        _record_private_title_mapping(config.resolved_bot_data_dir(), base_name, display_name, vault_key=vault_key)

    final_notes = (
        f"Disbott Encrypted Archive (VERIFIED)\n"
        f"Archive File: {archive_filename}\n"
        f"Source Name: {display_name}\n"
        f"Source Type: {'Folder' if is_dir else 'Single File'}\n"
        f"Source Size: {source_size} bytes ({format_bytes(source_size)})\n"
        f"Source SHA-256: {sha_note_label}\n"
        f"Total Chunks: {len(staging_chunks)} ({config.chunk_size_mb} MB split)\n"
        f"Staging Manifest: {manifest_path.name}\n"
        f"Created: {manifest.created_at}\n"
    )
    if bw_item_id:
        try:
            execute_with_retry(
                lambda: bw.update_item_notes(bw_item_id, final_notes),
                policy=RetryPolicy(max_attempts=2, base_delay=1.5),
                operation_name="Bitwarden update_item_notes",
                should_retry=lambda e: isinstance(e, DisbottError),
            )
        except Exception as exc:
            _LOG.warning("Failed to update Bitwarden item notes after staging: %s", exc)
            emit(f"Warning: Bitwarden notes update failed ({exc}); initial notes with Source SHA-256 are preserved.")

    emit_pct(100)
    emit(f"Staging complete! {len(staging_chunks)} chunk(s) ready in {job_staging_dir}")
    return manifest, manifest_path


def _cleanup_staging_dir(job_dir: Path) -> None:
    """Remove partial encrypted volumes when staging fails."""
    if job_dir.exists():
        shutil.rmtree(job_dir, ignore_errors=True)


def _alnum_norm(name: str) -> str:
    """Normalize a filename ignoring punctuation/underscores so Discord CDN edits still match."""
    return re.sub(r"[^a-z0-9.]+", "", name.lower())


def _resolve_staging_job_dir(index: "IndexManifest", staging_root: Path) -> Path:
    """Locate the staging folder for ``index``, falling back to Discord-normalized folder names."""
    from .bot.tracker import _normalize_archive_key

    root_resolved = staging_root.resolve()
    exact = (root_resolved / index.archive_name).resolve()
    if exact == root_resolved or not exact.is_relative_to(root_resolved):
        return exact
    if exact.exists() or not root_resolved.is_dir():
        return exact
    norm_target = _normalize_archive_key(index.archive_name)
    alnum_target = _alnum_norm(index.archive_name)
    for candidate in sorted(root_resolved.iterdir()):
        if candidate.is_dir() and (
            _normalize_archive_key(candidate.name) == norm_target
            or _alnum_norm(candidate.name) == alnum_target
        ):
            return candidate.resolve()
    return exact


def _local_staging_manifest(job_dir: Path) -> StagingManifest | None:
    """The .staging.json written when this folder was staged (None if missing or unreadable)."""
    try:
        candidates = sorted(job_dir.glob("*.staging.json"))
    except OSError:
        return None
    for cand in candidates:
        try:
            return StagingManifest.load(cand)
        except Exception:
            continue
    return None


def verify_staging_against_index(
    index: "IndexManifest",
    staging_root: Path,
    *,
    trusted_ids: "Iterable[str] | None" = None,
) -> tuple[bool, list[str]]:
    """Check the tracker's records against the local staging folder (offline, first gate only).

    Compares gaps, sizes, expected hashes, the Bitwarden item and the recorded uploader. The hashes
    come from the manifest, not from the bytes on Discord, so passing this is NOT proof of a good
    copy: ``cleanup_verified_staging`` also runs ``remote_proof.prove_remote_copy`` (audit H1).
    """
    from .bot.tracker import _normalize_archive_key
    from .models import IndexManifest

    if not isinstance(index, IndexManifest):
        raise TypeError("index must be an IndexManifest")
    trusted = {str(t) for t in (trusted_ids or ())}

    problems: list[str] = []
    if not index.verified_complete:
        problems.append("Index manifest is not marked verified_complete.")
    if index.missing_indices:
        missing_names = ", ".join(f"{index.archive_filename}.{i:03d}" for i in index.missing_indices)
        problems.append(f"Missing segments on Discord: {missing_names}")

    root_resolved = staging_root.resolve()
    job_dir = _resolve_staging_job_dir(index, staging_root)
    indexed_by_name = {c.filename: c for c in index.chunks}
    indexed_by_norm = {_normalize_archive_key(c.filename): c for c in index.chunks}
    indexed_by_alnum = {_alnum_norm(c.filename): c for c in index.chunks}
    norm_prefix = _normalize_archive_key(index.archive_filename) + "."
    alnum_prefix = _alnum_norm(index.archive_filename) + "."
    local = None
    if job_dir != root_resolved and job_dir.is_relative_to(root_resolved) and job_dir.exists():
        local = _local_staging_manifest(job_dir)
        if local is None:
            problems.append("The local .staging.json is missing or unreadable, so chunk hashes cannot be checked.")
        elif local.bitwarden_item_id and index.bitwarden_item_id and local.bitwarden_item_id != index.bitwarden_item_id:
            problems.append(
                "The archive tracked on Discord belongs to a different Bitwarden entry than the local staging folder."
            )
    local_sha = {}
    if local is not None:
        for c in local.chunks:
            local_sha[c.filename] = c.sha256
            local_sha[_normalize_archive_key(c.filename)] = c.sha256
            local_sha[_alnum_norm(c.filename)] = c.sha256
    if not trusted:
        problems.append(
            "No trusted uploader is configured, so Disbott cannot confirm who posted the chunks. "
            "Add your Discord user ID in Settings."
        )
    if job_dir != root_resolved and job_dir.is_relative_to(root_resolved) and job_dir.exists():
        for entry in sorted(job_dir.iterdir()):
            entry_norm = _normalize_archive_key(entry.name)
            entry_alnum = _alnum_norm(entry.name)
            is_chunk_file = entry.is_file() and (
                entry.name.startswith(index.archive_filename + ".")
                or entry_norm.startswith(norm_prefix)
                or entry_alnum.startswith(alnum_prefix)
            )
            if is_chunk_file:
                rec = (
                    indexed_by_name.get(entry.name)
                    or indexed_by_norm.get(entry_norm)
                    or indexed_by_alnum.get(entry_alnum)
                )
                if rec is None:
                    problems.append(f"Staged file '{entry.name}' is missing from the Discord index.")
                elif rec.size != entry.stat().st_size:
                    problems.append(
                        f"Size mismatch for '{entry.name}': local={entry.stat().st_size} vs discord={rec.size}"
                    )
                elif rec.status != "VERIFIED":
                    problems.append(f"Chunk '{entry.name}' has non-verified status: {rec.status}")
                else:
                    expected_sha = (
                        local_sha.get(entry.name) or local_sha.get(entry_norm) or local_sha.get(entry_alnum)
                    )
                    if local is not None and not expected_sha:
                        problems.append(f"'{entry.name}' is not listed in the local .staging.json.")
                    elif expected_sha and (rec.wanted_sha256 or "").lower() != expected_sha.lower():
                        problems.append(
                            f"SHA-256 for '{entry.name}' on Discord does not match the local staging manifest."
                        )
                    if trusted and str(rec.author_id or "") not in trusted:
                        problems.append(
                            f"'{entry.name}' was not posted by a trusted uploader"
                            + (" (uploader unknown; run Scan Discord to refresh)." if not rec.author_id else ".")
                        )

    return len(problems) == 0, problems


def cleanup_verified_staging(
    index: "IndexManifest",
    staging_root: Path,
    *,
    trusted_ids: Iterable[str],
    discord: "DiscordReader",
    forum_id: str,
    status_cb: Callable[[str], None] | None = None,
    progress_cb: Callable[[float], None] | None = None,
    cancel_event: threading.Event | None = None,
    on_proven: Callable[[dict[int, str]], None] | None = None,
) -> Path:
    """Delete the local staging folder, but only once Discord provably holds the same bytes.

    This is the only way staging files of a finished upload are deleted. It downloads every chunk to
    hash it (``remote_proof``), so it takes as long as a restore. Any doubt, network error or
    cancellation raises and keeps the files.
    """
    from .remote_proof import prove_remote_copy

    trusted = frozenset(str(t) for t in trusted_ids)
    ok, problems = verify_staging_against_index(index, staging_root, trusted_ids=trusted)
    if not ok:
        raise DisbottError(
            "Refusing to delete staging files because Discord index verification failed:\n"
            + "\n".join(f"- {p}" for p in problems),
            code="ERR_STAGING_CLEANUP_BLOCKED",
            remediation="Upload any missing or corrupted segments and re-export the index before cleaning staging.",
        )
    root_resolved = staging_root.resolve()
    job_dir = _resolve_staging_job_dir(index, staging_root)
    if job_dir == root_resolved or not job_dir.is_relative_to(root_resolved):
        raise DisbottError(
            f"Refusing to delete staging directory outside staging root: {job_dir}",
            code="ERR_UNSAFE_PATH",
        )
    local = _local_staging_manifest(job_dir)
    if local is None:
        raise DisbottError(
            "Refusing to delete staging files: the local .staging.json is missing.",
            code="ERR_STAGING_CLEANUP_BLOCKED",
        )
    hashes = prove_remote_copy(
        local,
        index,
        discord=discord,
        forum_id=forum_id,
        trusted_ids=trusted,
        status_cb=status_cb,
        progress_cb=progress_cb,
        cancel_event=cancel_event,
    )
    if on_proven is not None:
        on_proven(hashes)
    _cleanup_staging_dir(job_dir)
    return job_dir

