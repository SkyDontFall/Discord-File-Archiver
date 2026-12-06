"""Streaming SHA-256 hashing and human-readable byte helpers."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Callable, Sequence

_CHUNK_BUFFER_BYTES = 8 * 1024 * 1024  # 8 MB streaming buffer for multi-GB files


def compute_sha256(
    file_path: Path,
    *,
    progress_cb: Callable[[int, int], None] | None = None,
) -> str:
    """Compute SHA-256 hex digest of a file using streaming 8 MB reads."""
    total_bytes = file_path.stat().st_size
    processed = 0
    digest = hashlib.sha256()

    with file_path.open("rb") as handle:
        while True:
            block = handle.read(_CHUNK_BUFFER_BYTES)
            if not block:
                break
            digest.update(block)
            processed += len(block)
            if progress_cb is not None:
                progress_cb(processed, total_bytes)

    return digest.hexdigest()


def compute_directory_sha256(dir_path: Path) -> str:
    """Compute a deterministic SHA-256 digest across all files in a directory tree."""
    digest = hashlib.sha256()
    files = sorted(
        (entry for entry in dir_path.rglob("*") if entry.is_file()),
        key=lambda p: p.relative_to(dir_path).as_posix(),
    )
    for entry in files:
        rel = entry.relative_to(dir_path).as_posix()
        size = entry.stat().st_size
        file_hash = compute_sha256(entry)
        digest.update(f"{rel}\0{size}\0{file_hash}\n".encode("utf-8"))
    return digest.hexdigest()


def compute_sources_sha256(paths: Sequence[Path]) -> str:
    """Compute a deterministic SHA-256 digest across one or more files/directories."""
    if len(paths) == 1:
        p = paths[0]
        return compute_directory_sha256(p) if p.is_dir() else compute_sha256(p)
    digest = hashlib.sha256()
    for root in sorted(paths, key=lambda p: p.name):
        if root.is_file():
            size = root.stat().st_size
            file_hash = compute_sha256(root)
            digest.update(f"{root.name}\0{size}\0{file_hash}\n".encode("utf-8"))
        else:
            files = sorted(
                (entry for entry in root.rglob("*") if entry.is_file()),
                key=lambda p: p.relative_to(root).as_posix(),
            )
            for entry in files:
                rel = entry.relative_to(root).as_posix()
                size = entry.stat().st_size
                file_hash = compute_sha256(entry)
                digest.update(f"{root.name}/{rel}\0{size}\0{file_hash}\n".encode("utf-8"))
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
