"""Proof that a backup really is on Discord, taken before the local copy is deleted (audit H1).

The tracker only knows what Discord *said* about an upload: a file name and a size. Its per-chunk
hash is copied from the manifest, so it proves nothing about the bytes. Before Disbott deletes the
local staging files, every chunk is therefore checked against Discord itself:

1. re-fetch each message: trusted author, inside the configured forum, right file name and size;
2. download each chunk and hash it; the SHA-256 must equal the one in the LOCAL ``.staging.json``.

Nothing is written to disk. Any mismatch, missing message or network error raises, which leaves the
local files alone.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Iterable, Protocol

from .downloader import hash_remote_file
from .exceptions import DisbottError, DiscordNotFoundError, raise_if_cancelled
from .hashing import format_bytes
from .models import IndexChunk, IndexManifest, StagingChunk, StagingManifest
from .trust import NO_TRUSTED_UPLOADERS_HINT, is_trusted_rest_message


class DiscordReader(Protocol):
    """The parts of ``DiscordRestClient`` the proof needs."""

    def get_message(self, channel_id: str, message_id: str) -> dict[str, Any]: ...

    def verify_channel_access(self, channel_id: str) -> dict[str, Any]: ...


def _blocked(problems: list[str]) -> DisbottError:
    return DisbottError(
        "Kept the local staging files because Discord does not hold a proven copy:\n"
        + "\n".join(f"- {p}" for p in problems),
        code="ERR_STAGING_CLEANUP_BLOCKED",
        remediation="Run Scan Discord, upload any missing or damaged chunks again, then verify once more.",
    )


def _find_attachment(msg: dict[str, Any], chunk: StagingChunk) -> dict[str, Any] | None:
    from .staging import _alnum_norm  # Discord strips some punctuation from file names

    wanted = _alnum_norm(chunk.filename)
    for att in msg.get("attachments", []) or []:
        if _alnum_norm(str(att.get("filename", ""))) == wanted:
            return att
    return None


def _check_message(
    chunk: StagingChunk,
    rec: IndexChunk,
    *,
    discord: DiscordReader,
    trusted: frozenset[str],
    in_forum: Callable[[str], bool],
) -> tuple[str | None, str]:
    """Return ``(problem, attachment_url)`` for one chunk's live Discord message."""
    if not rec.message_id or not rec.channel_id:
        return f"'{chunk.filename}' has no Discord message recorded.", ""
    if not in_forum(rec.channel_id):
        return f"'{chunk.filename}' is not in the configured forum.", ""
    try:
        msg = discord.get_message(rec.channel_id, rec.message_id)
    except DiscordNotFoundError:
        return f"The Discord message for '{chunk.filename}' no longer exists.", ""
    if not is_trusted_rest_message(msg, trusted):
        return f"'{chunk.filename}' was not posted by a trusted uploader.", ""
    att = _find_attachment(msg, chunk)
    if att is None or not att.get("url"):
        return f"The Discord message for '{chunk.filename}' does not contain that file.", ""
    size = int(att.get("size", -1))
    if size != chunk.size:
        return f"'{chunk.filename}' is {size} bytes on Discord but {chunk.size} bytes locally.", ""
    return None, str(att["url"])


def prove_remote_copy(
    manifest: StagingManifest,
    index: IndexManifest,
    *,
    discord: DiscordReader,
    forum_id: str,
    trusted_ids: Iterable[str],
    status_cb: Callable[[str], None] | None = None,
    progress_cb: Callable[[float], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[int, str]:
    """Download and hash every chunk in the LOCAL ``manifest``; return ``{chunk index: sha256}``.

    Raises DisbottError when anything does not match, and lets network errors through.
    """
    trusted = frozenset(str(t) for t in trusted_ids)
    if not trusted:
        raise _blocked([NO_TRUSTED_UPLOADERS_HINT])
    forum = str(forum_id or "")
    if not forum:
        raise _blocked(["No Discord forum is configured."])
    chunks = sorted(manifest.chunks, key=lambda c: c.index)
    if not chunks or len(chunks) != manifest.total_chunks:
        raise _blocked(["The local .staging.json does not list every chunk."])

    forum_cache: dict[str, bool] = {forum: True}

    def in_forum(cid: str) -> bool:
        if cid not in forum_cache:
            try:
                forum_cache[cid] = str(discord.verify_channel_access(cid).get("parent_id") or "") == forum
            except DiscordNotFoundError:
                forum_cache[cid] = False
        return forum_cache[cid]

    # Cheap checks for every chunk first, so a problem is found before gigabytes are downloaded.
    records = {c.index: c for c in index.chunks}
    problems: list[str] = []
    for chunk in chunks:
        raise_if_cancelled(cancel_event, "Verification")
        rec = records.get(chunk.index)
        if rec is None:
            problems.append(f"'{chunk.filename}' is not recorded on Discord.")
            continue
        if not chunk.sha256:
            problems.append(f"The local .staging.json has no SHA-256 for '{chunk.filename}'.")
            continue
        problem, _url = _check_message(chunk, rec, discord=discord, trusted=trusted, in_forum=in_forum)
        if problem:
            problems.append(problem)
    if problems:
        raise _blocked(problems)

    total = sum(max(1, c.size) for c in chunks)
    done = 0
    hashes: dict[int, str] = {}
    for pos, chunk in enumerate(chunks, start=1):
        if status_cb is not None:
            status_cb(f"Checking {chunk.filename} on Discord ({pos}/{len(chunks)}, {format_bytes(chunk.size)})...")

        def fresh_url(chunk: StagingChunk = chunk) -> str:
            # CDN links expire, and the message could have changed since the first pass: check again.
            problem, url = _check_message(
                chunk, records[chunk.index], discord=discord, trusted=trusted, in_forum=in_forum
            )
            if problem:
                raise _blocked([problem])
            return url

        def on_bytes(got: int, base: int = done) -> None:
            if progress_cb is not None:
                progress_cb(min(100.0, (base + got) / total * 100.0))

        actual = hash_remote_file(
            fresh_url, name=chunk.filename, expected_size=chunk.size, progress_cb=on_bytes, cancel_event=cancel_event
        )
        if actual.lower() != chunk.sha256.lower():
            raise _blocked([f"The content of '{chunk.filename}' on Discord is not the file staged on this PC."])
        hashes[chunk.index] = actual
        done += max(1, chunk.size)
    if progress_cb is not None:
        progress_cb(100.0)
    return hashes
