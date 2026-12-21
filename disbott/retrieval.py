"""Phase 4 orchestrator: import index -> download segments -> Bitwarden key -> 7z extract -> verify."""

from __future__ import annotations

from datetime import datetime
from functools import partial
import logging
import os
from pathlib import Path
import re
import shutil
import threading
from typing import Callable

from . import vault
from .bitwarden import BitwardenClient
from .config import AppConfig
from .discord_api import DiscordRestClient
from .downloader import download_chunk_with_resume
from .exceptions import DisbottError, ManifestError, OperationCancelledError, raise_if_cancelled
from .hashing import compute_directory_sha256, compute_sha256, compute_sources_sha256, format_bytes
from .models import IndexChunk, IndexManifest, RetrievalState
from .preflight import check_disk_space
from .sevenzip import SevenZipClient

_LOG = logging.getLogger("disbott.retrieval")


def source_facts_from_notes(notes: str | None) -> tuple[str | None, int | None]:
    """``(sha256, size)`` of the original source, from the notes staging wrote into Bitwarden.

    Files on Discord do not carry them (audit L2/A2).
    """
    text = str(notes or "")
    sha = re.search(r"^Source SHA-256: ([0-9a-fA-F]{64})\b", text, re.MULTILINE)
    size = re.search(r"^Source Size: (\d+) bytes\b", text, re.MULTILINE)
    return (sha.group(1).lower() if sha else None), (int(size.group(1)) if size else None)


def validate_index_completeness(index: IndexManifest) -> None:
    """Assert that an imported IndexManifest contains every sequential chunk 1..N without gaps."""
    if not index.chunks:
        raise ManifestError(
            f"Index manifest '{index.archive_name}' contains zero chunks.",
            code="ERR_MANIFEST_EMPTY",
            remediation="Wait for chunks to be uploaded and re-export the index from Discord (/export).",
        )

    expected_total = index.total_chunks or max(c.index for c in index.chunks)
    present_indices = {c.index for c in index.chunks}
    missing = [i for i in range(1, expected_total + 1) if i not in present_indices]
    if missing or not index.verified_complete:
        missing_str = ", ".join(f"{index.archive_filename}.{i:03d}" for i in (missing or index.missing_indices))
        raise ManifestError(
            f"Archive '{index.archive_name}' is incomplete; cannot restore until missing chunks are uploaded: {missing_str}",
            code="ERR_MANIFEST_INCOMPLETE",
            remediation="Upload the missing segments shown above to Discord, then re-export the index file.",
            details={"missing_indices": missing or index.missing_indices},
        )


def retrieve_and_restore(
    index_path: Path,
    config: AppConfig,
    *,
    output_dir: Path | None = None,
    bw_client: BitwardenClient | None = None,
    sz_client: SevenZipClient | None = None,
    discord_client: DiscordRestClient | None = None,
    status_cb: Callable[[str], None] | None = None,
    chunk_progress_cb: Callable[[int, int, str], None] | None = None,
    extract_progress_cb: Callable[[int], None] | None = None,
    overall_progress_cb: Callable[[str, float, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> Path:
    """
    Download all chunks referenced by index_path, fetch secret from Bitwarden, and decrypt.

    Persists RetrievalState so partial multi-GB downloads resume cleanly after interruptions.
    Returns the final extracted directory path.

    Setting ``cancel_event`` stops at the next checkpoint (7-Zip is killed immediately) and raises
    OperationCancelledError. Verified chunks and the current ``.part`` download are kept so the
    next run resumes.

    Extraction goes into a fresh hidden ``.<name>.partial-<time>`` folder next to the output folder
    and is moved into place only after the SHA-256 check, so existing files are never overwritten
    (audit L4). A name that already exists in the output folder stops the restore instead.
    """
    def emit(msg: str) -> None:
        _LOG.info(msg)
        if status_cb is not None:
            status_cb(msg)

    best_pct = -1.0

    def emit_overall(phase: str, pct: float, label: str) -> None:
        nonlocal best_pct
        if overall_progress_cb is None:
            return
        clamped = max(0.0, min(100.0, float(pct)))
        if clamped < best_pct:
            clamped = best_pct
        if clamped - best_pct >= 0.2 or clamped >= 100.0 or best_pct < 0:
            best_pct = clamped
            overall_progress_cb(phase, round(clamped, 1), label)

    emit_overall("links", 0.0, "Loading index manifest")
    emit(f"Loading index manifest: {index_path.name}")
    index = IndexManifest.load(index_path)
    validate_index_completeness(index)

    total_download_bytes = sum(c.size for c in index.chunks)
    base_restore_root = config.resolved_restore_dir().resolve()
    restore_root = (base_restore_root / index.archive_name).resolve()
    if not restore_root.is_relative_to(base_restore_root):
        raise ManifestError("Archive name escapes restore directory.", code="ERR_UNSAFE_PATH")
    chunks_dir = restore_root / "chunks"
    extracted_dir = (output_dir or (restore_root / "extracted")).resolve()
    state_path = restore_root / f"{index.archive_name}.retrieval_state.json"

    already_present_bytes = 0
    for c in index.chunks:
        existing = chunks_dir / c.filename
        if existing.is_file() and existing.stat().st_size == c.size:
            already_present_bytes += c.size
    remaining_download_bytes = max(0, total_download_bytes - already_present_bytes)
    # Extraction writes the *uncompressed* data, which can be far larger than the downloaded
    # chunks for compressible sources. Older index files lack original_size; fall back to the
    # compressed size there (the old behaviour) and say so.
    if index.original_size is not None:
        extract_bytes = max(index.original_size, 0)
    else:
        extract_bytes = total_download_bytes
        emit("Note: this index has no original size; disk check assumes the data did not compress.")
    needed_disk_bytes = remaining_download_bytes + extract_bytes

    restore_root.mkdir(parents=True, exist_ok=True)
    extracted_dir.mkdir(parents=True, exist_ok=True)
    if index.original_name and (extracted_dir / index.original_name).exists():
        raise DisbottError(
            f"'{index.original_name}' already exists in {extracted_dir}.",
            code="ERR_RESTORE_TARGET_EXISTS",
            remediation="Choose an empty restore folder, or move the existing copy away first.",
        )
    same_drive = os.stat(restore_root).st_dev == os.stat(extracted_dir).st_dev
    if same_drive:
        emit(f"Pre-flight: Checking disk space (~{format_bytes(needed_disk_bytes)} needed for remaining chunks + extraction)...")
        check_disk_space(restore_root, needed_disk_bytes, safety_factor=1.05)
    else:
        emit(
            f"Pre-flight: Checking disk space (~{format_bytes(remaining_download_bytes)} for downloads, "
            f"~{format_bytes(extract_bytes)} on the output drive for extraction)..."
        )
        check_disk_space(restore_root, remaining_download_bytes, safety_factor=1.05)
        check_disk_space(extracted_dir, extract_bytes, safety_factor=1.05)

    sz = sz_client or SevenZipClient(config.require_sevenzip())
    bw = bw_client or BitwardenClient(config.require_bitwarden(), verify=partial(config.ensure_program_allowed, "bitwarden"))
    raise_if_cancelled(cancel_event, "Restore")
    bw.ensure_unlocked()

    dc = discord_client
    if dc is None and config.discord_bot_token:
        dc = DiscordRestClient(config.discord_bot_token)

    vault_key = vault.current_key()  # the app may lock itself during a long restore
    state = RetrievalState.load_or_create(state_path, index.archive_name, vault_key=vault_key)

    emit_overall("links", 2.0, "Checking Bitwarden secret")
    emit(f"Bitwarden: Looking up secret for '{index.archive_filename}'...")
    item, password = bw.get_archive_credentials(
        index.archive_filename,
        item_name=index.bitwarden_item_name,
        item_id=index.bitwarden_item_id,
    )
    noted_sha256, noted_size = source_facts_from_notes(item.get("notes"))
    expected_sha256 = noted_sha256 or index.original_sha256
    if index.original_size is None and noted_size is not None:
        emit(f"Bitwarden: The original size is {format_bytes(noted_size)}; checking disk space for it...")
        check_disk_space(
            extracted_dir, noted_size + (remaining_download_bytes if same_drive else 0), safety_factor=1.05
        )
    emit_overall("links", 5.0, "Refreshing Discord links")

    sorted_chunks = sorted(index.chunks, key=lambda c: c.index)
    downloaded_files: list[Path] = []
    total_chunk_bytes = sum(max(1, c.size) for c in sorted_chunks)
    completed_bytes = 0

    for idx_pos, chunk in enumerate(sorted_chunks, start=1):
        dest_file = (chunks_dir / chunk.filename).resolve()
        if not dest_file.is_relative_to(chunks_dir.resolve()):
            raise ManifestError(f"Chunk path escapes chunks directory: {chunk.filename}", code="ERR_UNSAFE_PATH")
        if chunk_progress_cb is not None:
            chunk_progress_cb(idx_pos, len(sorted_chunks), chunk.filename)
        dl_label = f"Downloading {chunk.filename} ({idx_pos}/{len(sorted_chunks)})"
        emit_overall(
            "download",
            5.0 + (completed_bytes / total_chunk_bytes) * 65.0,
            dl_label,
        )

        emit(f"Downloading [{idx_pos}/{len(sorted_chunks)}]: {chunk.filename} ({format_bytes(chunk.size)})...")
        url_provider = _build_url_provider(chunk, dc)
        chunk_weight = max(1, chunk.size)

        def _on_dl_bytes(
            done: int,
            tot: int,
            base: int = completed_bytes,
            weight: int = chunk_weight,
            lbl: str = dl_label,
        ) -> None:
            if tot <= 0:
                return
            frac = max(0.0, min(1.0, done / tot))
            emit_overall("download", 5.0 + ((base + weight * frac) / total_chunk_bytes) * 65.0, lbl)

        saved_path, verified_hash = download_chunk_with_resume(
            url_provider,
            dest_file,
            expected_size=chunk.size if chunk.size > 0 else None,
            expected_sha256=chunk.wanted_sha256,
            progress_cb=_on_dl_bytes if overall_progress_cb is not None else None,
            cancel_event=cancel_event,
        )
        completed_bytes += chunk_weight
        emit_overall("download", 5.0 + (completed_bytes / total_chunk_bytes) * 65.0, dl_label)
        downloaded_files.append(saved_path)
        state.completed_chunks[str(chunk.index)] = {
            "filename": chunk.filename,
            "path": str(saved_path),
            "sha256": verified_hash,
        }
        state.save(state_path, vault_key=vault_key)

    first_volume = chunks_dir / sorted_chunks[0].filename
    emit(f"7-Zip: Testing encrypted archive integrity on {first_volume.name}...")
    emit_overall("extract", 70.0, "Verifying encrypted archive")
    sz.test_archive(
        first_volume,
        password,
        progress_cb=(
            (lambda pct: emit_overall("extract", 70.0 + pct * 0.06, "Verifying encrypted archive"))
            if overall_progress_cb is not None
            else None
        ),
        cancel_event=cancel_event,
    )

    partial_dir = extracted_dir.parent / f".{extracted_dir.name}.partial-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    emit(f"7-Zip: Extracting decrypted archive into {extracted_dir} (via a temporary folder)...")
    emit_overall("extract", 76.0, "Decrypting and extracting")

    def _on_extract(pct: int) -> None:
        if extract_progress_cb is not None:
            extract_progress_cb(pct)
        emit_overall("extract", 76.0 + pct * 0.20, "Decrypting and extracting")

    try:
        sz.extract_archive(
            first_volume, partial_dir, password, progress_cb=_on_extract, cancel_event=cancel_event
        )
    except BaseException as exc:
        shutil.rmtree(partial_dir, ignore_errors=True)
        if isinstance(exc, OperationCancelledError):
            emit("Restore cancelled during extraction; the partly extracted files were removed.")
        raise
    state.extracted = True

    if expected_sha256 is None:
        emit(
            "Warning: neither the Bitwarden notes nor the index has the source SHA-256, so the restored files "
            "were not compared with the original (the archive itself passed 7-Zip's integrity test)."
        )
    else:
        source_label = index.original_name or index.archive_name
        restored_target = partial_dir / source_label
        verify_lbl = f"Verifying {source_label}"
        pct_cb = (
            (lambda done, tot: emit_overall("extract", 96.0 + (done / max(1, tot)) * 3.5, verify_lbl))
            if overall_progress_cb is not None
            else None
        )
        actual_sha: str | None = None
        if restored_target.is_file():
            emit(f"Verifying restored file SHA-256 for {source_label}...")
            emit_overall("extract", 96.0, verify_lbl)
            actual_sha = compute_sha256(restored_target, progress_cb=pct_cb, cancel_event=cancel_event)
        elif restored_target.is_dir():
            emit(f"Verifying restored folder SHA-256 for {source_label}...")
            emit_overall("extract", 96.0, verify_lbl)
            actual_sha = compute_directory_sha256(restored_target, progress_cb=pct_cb, cancel_event=cancel_event)
        else:
            top_entries = sorted(partial_dir.iterdir(), key=lambda p: p.name)
            if top_entries:
                emit(f"Verifying restored tree SHA-256 for {source_label}...")
                emit_overall("extract", 96.0, verify_lbl)
                actual_sha = compute_sources_sha256(top_entries, progress_cb=pct_cb, cancel_event=cancel_event)
        if actual_sha is not None:
            if actual_sha.lower() != expected_sha256.lower():
                raise DisbottError(
                    f"Restored output SHA-256 mismatch for '{source_label}'!",
                    code="ERR_RESTORED_HASH_MISMATCH",
                    remediation=(
                        f"The extracted files were left in {partial_dir} for inspection. "
                        "Re-run retrieval to re-verify downloaded chunks."
                    ),
                    details={"expected": expected_sha256, "actual": actual_sha},
                )
            state.verified_output = True

    _move_into_place(partial_dir, extracted_dir)
    state.save(state_path, vault_key=vault_key)
    emit_overall("done", 100.0, "Done")
    emit(f"Restoration complete! Files extracted to {extracted_dir}")
    return extracted_dir


def _move_into_place(partial_dir: Path, final_dir: Path) -> None:
    """Move every extracted top-level entry into ``final_dir``, refusing to replace anything."""
    entries = sorted(partial_dir.iterdir(), key=lambda p: p.name)
    clashes = [e.name for e in entries if (final_dir / e.name).exists() or (final_dir / e.name).is_symlink()]
    if clashes:
        raise DisbottError(
            f"Not overwriting existing item(s) in {final_dir}: {', '.join(clashes[:5])}",
            code="ERR_RESTORE_TARGET_EXISTS",
            remediation=f"The restored files are in {partial_dir}. Move them yourself, or restore into an empty folder.",
        )
    final_dir.mkdir(parents=True, exist_ok=True)
    for entry in entries:
        os.replace(entry, final_dir / entry.name)
    shutil.rmtree(partial_dir, ignore_errors=True)


def _build_url_provider(chunk: IndexChunk, dc: DiscordRestClient | None) -> Callable[[], str]:
    """Prefer refreshing fresh signed CDN URL via Discord Bot API, falling back to stored URL."""
    def _provide() -> str:
        if dc is not None and chunk.channel_id and chunk.message_id:
            return dc.resolve_attachment_url(chunk.channel_id, chunk.message_id, chunk.filename)
        if chunk.attachment_url:
            return chunk.attachment_url
        raise ManifestError(
            f"No attachment URL or Discord message reference available for {chunk.filename}.",
            code="ERR_MISSING_DOWNLOAD_URL",
            remediation="Configure your Discord Bot Token in Settings to resolve message attachment URLs.",
        )

    return _provide
