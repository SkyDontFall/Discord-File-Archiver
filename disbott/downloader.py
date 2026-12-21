"""Resumable streaming chunk downloader with SHA-256 validation and retry policy."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
import threading
from typing import Callable
from urllib.parse import urljoin, urlparse

import requests

from .discord_api import DISCORD_CDN_HOSTS
from .exceptions import (
    ChunkVerificationError,
    DiscordAPIError,
    DiscordRateLimitError,
    ManifestError,
    raise_if_cancelled,
)
from .hashing import compute_sha256
from .retry import RetryPolicy, cancellable_sleep, execute_with_retry

_LOG = logging.getLogger("disbott.downloader")
_DOWNLOAD_BUFFER = 4 * 1024 * 1024  # 4 MB stream buffer
_ALLOW_INSECURE_LOCALHOST_FOR_TESTS = False


def _validate_download_url(url: str) -> str:
    cleaned = str(url or "").strip()
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if _ALLOW_INSECURE_LOCALHOST_FOR_TESTS and scheme in ("http", "https") and host in ("127.0.0.1", "localhost"):
        return cleaned
    if scheme != "https" or host not in DISCORD_CDN_HOSTS:
        raise ManifestError(
            f"Refusing unsafe download URL (scheme='{parsed.scheme}', host='{parsed.hostname}')",
            code="ERR_UNSAFE_URL",
            remediation="Ensure chunk attachment URLs are valid https://cdn.discordapp.com or https://media.discordapp.net links.",
        )
    return cleaned


def _open_validated_stream(url: str, *, headers: dict[str, str], timeout: float) -> requests.Response:
    """Open a streaming GET request while enforcing CDN URL validation on every redirect hop."""
    current = _validate_download_url(url)
    for _hop in range(4):
        resp = requests.get(current, headers=headers, stream=True, timeout=timeout, allow_redirects=False)
        if 300 <= resp.status_code < 400:
            loc = resp.headers.get("Location")
            resp.close()
            if not loc:
                raise DiscordAPIError("Redirect without Location header while downloading chunk.", retryable=True)
            current = _validate_download_url(urljoin(current, loc))
            continue
        return resp
    raise DiscordAPIError("Too many redirects while downloading chunk.", retryable=False)


def _raise_for_download_status(resp: requests.Response, name: str) -> None:
    """Map CDN error statuses to typed (retryable or fatal) errors."""
    if resp.status_code == 429:
        retry_after = float(resp.headers.get("Retry-After", 5.0))
        raise DiscordRateLimitError(
            f"Rate limited downloading {name}",
            status_code=429,
            retry_after=retry_after,
            retryable=True,
        )
    if resp.status_code >= 500:
        raise DiscordAPIError(
            f"Server error HTTP {resp.status_code} downloading {name}",
            status_code=resp.status_code,
            retryable=True,
        )
    if resp.status_code in (401, 403, 404):
        raise DiscordAPIError(
            f"Download failed with HTTP {resp.status_code} for {name}.",
            status_code=resp.status_code,
            retryable=False,
            remediation=(
                "CDN URL may have expired. Configure a Discord Bot Token in Settings "
                "so Disbott can automatically refresh attachment URLs from the message ID."
            ),
        )


def hash_remote_file(
    url_provider: Callable[[], str],
    *,
    name: str,
    expected_size: int,
    progress_cb: Callable[[int], None] | None = None,
    timeout: float = 120.0,
    retry_policy: RetryPolicy | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """SHA-256 of a Discord attachment, streamed without writing it to disk.

    A dropped connection resumes with an HTTP Range request, so earlier bytes are not fetched twice.
    """
    digest = hashlib.sha256()
    received = 0

    def attempt() -> None:
        nonlocal digest, received
        raise_if_cancelled(cancel_event, "Verification")
        headers = {"User-Agent": "Disbott/1.0"}
        if received:
            headers["Range"] = f"bytes={received}-"
        try:
            with _open_validated_stream(url_provider(), headers=headers, timeout=timeout) as resp:
                _raise_for_download_status(resp, name)
                resumed = resp.status_code == 206 and str(resp.headers.get("Content-Range", "")).startswith(
                    f"bytes {received}-"
                )
                if received and not resumed:
                    digest, received = hashlib.sha256(), 0
                    if resp.status_code != 200:
                        raise DiscordAPIError(f"Could not resume reading {name}; starting it again.", retryable=True)
                resp.raise_for_status()
                for block in resp.iter_content(chunk_size=_DOWNLOAD_BUFFER):
                    raise_if_cancelled(cancel_event, "Verification")
                    if not block:
                        continue
                    received += len(block)
                    if received > expected_size:
                        raise ChunkVerificationError(f"{name} is larger on Discord than the local file.", retryable=False)
                    digest.update(block)
                    if progress_cb is not None:
                        progress_cb(received)
        except requests.RequestException as exc:
            raise DiscordAPIError(
                f"Network error reading {name}: {exc}",
                retryable=True,
                remediation="Check the internet connection, then verify again.",
            ) from exc
        if received != expected_size:
            raise ChunkVerificationError(
                f"{name} ended early on Discord ({received} of {expected_size} bytes).", retryable=True
            )

    execute_with_retry(
        attempt,
        policy=retry_policy or RetryPolicy(max_attempts=5, base_delay=3.0),
        operation_name=f"Verify {name}",
        sleep_fn=lambda d: cancellable_sleep(d, cancel_event, "Verification"),
    )
    return digest.hexdigest()


def download_chunk_with_resume(
    url_provider: Callable[[], str],
    dest_path: Path,
    *,
    expected_size: int | None = None,
    expected_sha256: str | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    timeout: float = 120.0,
    retry_policy: RetryPolicy | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[Path, str]:
    """
    Download a large chunk to dest_path with HTTP Range resume and SHA-256 verification.

    Uses a `.part` temporary file while downloading and renames to dest_path once verified.
    Automatically clears corrupt files and retries if SHA-256 validation fails.
    Setting ``cancel_event`` stops between 4 MB blocks and keeps the ``.part`` file so the next run
    resumes with an HTTP Range request.
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_suffix(dest_path.suffix + ".part")

    # If the final file already exists on disk, verify it before skipping download.
    raise_if_cancelled(cancel_event, "Download")
    if dest_path.is_file():
        actual_hash = compute_sha256(dest_path, progress_cb=progress_cb, cancel_event=cancel_event)
        sz = dest_path.stat().st_size
        size_ok = expected_size is None or sz == expected_size
        hash_ok = expected_sha256 is None or actual_hash.lower() == expected_sha256.lower()
        if size_ok and hash_ok:
            _LOG.info("Reusing verified local chunk %s", dest_path.name)
            if progress_cb is not None:
                progress_cb(sz, sz)
            return dest_path, actual_hash
        _LOG.warning("Existing chunk %s failed verification; re-downloading.", dest_path.name)
        dest_path.unlink(missing_ok=True)

    def _download_and_verify() -> tuple[Path, str]:
        raise_if_cancelled(cancel_event, "Download")
        url = _validate_download_url(url_provider())
        existing_bytes = part_path.stat().st_size if part_path.is_file() else 0
        if expected_size is not None and existing_bytes > expected_size:
            part_path.unlink(missing_ok=True)
            existing_bytes = 0

        headers: dict[str, str] = {"User-Agent": "Disbott/1.0"}
        if existing_bytes > 0:
            headers["Range"] = f"bytes={existing_bytes}-"

        try:
            with _open_validated_stream(url, headers=headers, timeout=timeout) as resp:
                if resp.status_code == 416:
                    # Range not satisfiable: reset partial file and retry from byte 0
                    part_path.unlink(missing_ok=True)
                    raise DiscordAPIError(
                        f"HTTP 416 Range mismatch for {dest_path.name}; resetting partial file.",
                        status_code=416,
                        retryable=True,
                    )
                _raise_for_download_status(resp, dest_path.name)
                resp.raise_for_status()

                resuming = resp.status_code == 206 and existing_bytes > 0
                mode = "ab" if resuming else "wb"
                downloaded = existing_bytes if resuming else 0
                total = expected_size
                if total is None:
                    content_len = resp.headers.get("Content-Length")
                    if content_len and content_len.isdigit():
                        total = downloaded + int(content_len)

                with part_path.open(mode) as out_file:
                    for block in resp.iter_content(chunk_size=_DOWNLOAD_BUFFER):
                        raise_if_cancelled(cancel_event, "Download")
                        if not block:
                            continue
                        out_file.write(block)
                        downloaded += len(block)
                        if progress_cb is not None and total:
                            progress_cb(downloaded, total)
        except requests.RequestException as exc:
            raise DiscordAPIError(
                f"Network error downloading {dest_path.name}: {exc}",
                retryable=True,
                remediation="Check internet connection; download will automatically resume.",
            ) from exc

        if expected_size is not None and part_path.stat().st_size != expected_size:
            actual_sz = part_path.stat().st_size
            part_path.unlink(missing_ok=True)
            raise ChunkVerificationError(
                f"Downloaded size mismatch for {dest_path.name}: expected {expected_size} bytes, got {actual_sz}.",
                retryable=True,
                remediation="Chunk was incomplete in transit; retrying download.",
            )

        actual_hash = compute_sha256(part_path, cancel_event=cancel_event)
        if expected_sha256 and actual_hash.lower() != expected_sha256.lower():
            part_path.unlink(missing_ok=True)
            raise ChunkVerificationError(
                f"SHA-256 mismatch on downloaded chunk {dest_path.name}.",
                retryable=True,
                remediation="Downloaded chunk was corrupted; retrying download.",
                details={"expected": expected_sha256, "actual": actual_hash},
            )

        part_path.replace(dest_path)
        return dest_path, actual_hash

    return execute_with_retry(
        _download_and_verify,
        policy=retry_policy or RetryPolicy(max_attempts=5, base_delay=3.0),
        operation_name=f"Download {dest_path.name}",
        sleep_fn=lambda d: cancellable_sleep(d, cancel_event, "Download"),
    )
