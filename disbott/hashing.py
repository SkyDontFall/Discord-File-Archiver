"""Streaming SHA-256 hashing and human-readable byte helpers."""

from __future__ import annotations

import hashlib
from pathlib import Path
import threading
from typing import Callable, Sequence

from .exceptions import raise_if_cancelled

_CHUNK_BUFFER_BYTES = 8 * 1024 * 1024  # 8 MB streaming buffer for multi-GB files


def compute_sha256(
    file_path: Path,
    *,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """Compute SHA-256 hex digest of a file using streaming 8 MB reads (checks cancel_event per block)."""
    total_bytes = file_path.stat().st_size
    processed = 0
    digest = hashlib.sha256()

    with file_path.open("rb") as handle:
        while True:
            raise_if_cancelled(cancel_event, "Hashing")
            block = handle.read(_CHUNK_BUFFER_BYTES)
            if not block:
                break
            digest.update(block)
            processed += len(block)
            if progress_cb is not None:
                progress_cb(processed, total_bytes)

    return digest.hexdigest()


def compute_directory_sha256(
    dir_path: Path,
    *,
    progress_cb: Callable[[int, int], None] | None = None,
    total_bytes: int | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """Compute a deterministic SHA-256 digest across all files in a directory tree."""
    digest = hashlib.sha256()
    files = sorted(
        (entry for entry in dir_path.rglob("*") if entry.is_file()),
        key=lambda p: p.relative_to(dir_path).as_posix(),
    )
    sizes = [entry.stat().st_size for entry in files]
    overall_total = total_bytes if total_bytes is not None else sum(sizes)
    completed = 0
    for entry, size in zip(files, sizes):
        rel = entry.relative_to(dir_path).as_posix()
        file_cb = (
            (lambda done, _ftot, base=completed, tot=overall_total: progress_cb(min(base + done, tot), tot))
            if progress_cb is not None and overall_total > 0
            else None
        )
        file_hash = compute_sha256(entry, progress_cb=file_cb, cancel_event=cancel_event)
        completed += size
        digest.update(f"{rel}\0{size}\0{file_hash}\n".encode("utf-8"))
    if progress_cb is not None:
        progress_cb(overall_total, overall_total)
    return digest.hexdigest()


def compute_sources_sha256(
    paths: Sequence[Path],
    *,
    progress_cb: Callable[[int, int], None] | None = None,
    total_bytes: int | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """Compute a deterministic SHA-256 digest across one or more files/directories."""
    if len(paths) == 1:
        p = paths[0]
        if p.is_dir():
            return compute_directory_sha256(
                p, progress_cb=progress_cb, total_bytes=total_bytes, cancel_event=cancel_event
            )
        res = compute_sha256(p, progress_cb=progress_cb, cancel_event=cancel_event)
        if progress_cb is not None:
            sz = total_bytes if total_bytes is not None else p.stat().st_size
            progress_cb(sz, sz)
        return res

    digest = hashlib.sha256()
    entries: list[tuple[str, Path, int]] = []
    for root in sorted(paths, key=lambda p: p.name):
        if root.is_file():
            entries.append((root.name, root, root.stat().st_size))
        else:
            files = sorted(
                (entry for entry in root.rglob("*") if entry.is_file()),
                key=lambda p: p.relative_to(root).as_posix(),
            )
            for entry in files:
                rel = entry.relative_to(root).as_posix()
                entries.append((f"{root.name}/{rel}", entry, entry.stat().st_size))

    overall_total = total_bytes if total_bytes is not None else sum(sz for _, _, sz in entries)
    completed = 0
    for label, entry, size in entries:
        file_cb = (
            (lambda done, _ftot, base=completed, tot=overall_total: progress_cb(min(base + done, tot), tot))
            if progress_cb is not None and overall_total > 0
            else None
        )
        file_hash = compute_sha256(entry, progress_cb=file_cb, cancel_event=cancel_event)
        completed += size
        digest.update(f"{label}\0{size}\0{file_hash}\n".encode("utf-8"))
    if progress_cb is not None:
        progress_cb(overall_total, overall_total)
    return digest.hexdigest()


def compute_directory_size(path: Path) -> int:
    """Compute total bytes of a file or recursively across a directory."""
    if path.is_file():
        return path.stat().st_size
    total = 0
    for entry in path.rglob("*"):
        if entry.is_file():
            total += entry.stat().st_size
    return total


def format_bytes(num_bytes: int) -> str:
    """Format byte counts into readable IEC units."""
    value = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024.0 or unit == "TiB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"
