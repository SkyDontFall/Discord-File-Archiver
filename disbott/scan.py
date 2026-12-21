"""Rebuild tracker state from Discord history (used by the web UI and the CLI)."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Callable, Iterable

from .bot.runner import BotRunner
from .bot.tracker import ArchiveTrackerStore, _normalize_archive_key, parse_chunk_filename, same_backup
from .discord_api import DiscordRestClient
from .exceptions import DiscordNotFoundError
from .logging_utils import scrub_text
from .models import IndexManifest, StagingManifest
from .trust import NO_TRUSTED_UPLOADERS_HINT, rest_message_author_id

_MAX_MANIFEST_BYTES = 5 * 1024 * 1024


@dataclass
class ScanResult:
    scanned_messages: int = 0
    touched: set[str] = field(default_factory=set)
    indexes: dict[str, IndexManifest] = field(default_factory=dict)
    conflicts: list[str] = field(default_factory=list)
    missing_thread_archives: list[str] = field(default_factory=list)
    partially_deleted: list[dict[str, object]] = field(default_factory=list)
    # Messages with backup files that were skipped because a non-trusted user posted them (audit H1).
    untrusted_messages: int = 0


@dataclass
class LiveArchiveSyncResult:
    thread_id: str = ""
    guild_id: str = ""
    staging_live: bool = False
    confirmed_filenames: set[str] = field(default_factory=set)
    removed_missing_count: int = 0
    discovered_live_count: int = 0


def sync_archive_with_discord(
    manifest: StagingManifest,
    *,
    token: str,
    channel_id: str,
    guild_id: str = "",
    bot_runner: BotRunner | None = None,
    state_file: Path,
    status_cb: Callable[[str], None] | None = None,
    trusted_ids: Iterable[str] = (),
) -> LiveArchiveSyncResult:
    """Check the live Discord channel/thread for already-uploaded files of ``manifest`` and sync tracker.

    Only messages posted by ``trusted_ids`` count as uploaded (audit H1).
    """

    def emit(msg: str) -> None:
        if status_cb:
            status_cb(msg)

    trusted = {str(t) for t in trusted_ids}
    if not trusted:
        emit(f"[Bot] Warning: {NO_TRUSTED_UPLOADERS_HINT}")

    dc = DiscordRestClient(token)
    ch_info = dc.verify_forum_channel_access(channel_id)
    ch_type = int(ch_info.get("type", 0) or 0)
    resolved_gid = str(ch_info.get("guild_id") or guild_id or "@me")
    resolved_forum_id = str(ch_info.get("id") or channel_id)
    target_norm = _normalize_archive_key(manifest.archive_name)

    snap = ArchiveTrackerStore(state_file) if state_file.is_file() else None
    existing = snap.get_archive(manifest.archive_name) if snap else None

    candidate_cids: list[str] = []
    dead_thread_ids: set[str] = set()
    known_tids: list[str] = []
    if existing is not None:
        if existing.channel_id and existing.channel_id != resolved_forum_id:
            known_tids.append(str(existing.channel_id))
        for rec in existing.recorded_chunks.values():
            rcid = str(rec.get("channel_id") or "")
            if rcid and rcid != resolved_forum_id and rcid not in known_tids:
                known_tids.append(rcid)

    for tid in known_tids:
        try:
            dc.verify_channel_access(tid)
            candidate_cids.append(tid)
        except DiscordNotFoundError:
            dead_thread_ids.add(tid)

    if not candidate_cids:
        resolved_from_thread = ch_info.get("_resolved_from_thread")
        if isinstance(resolved_from_thread, dict) and resolved_from_thread.get("id"):
            candidate_cids = [str(resolved_from_thread["id"])]
        elif ch_type in (15, 16) and resolved_gid != "@me":
            threads = dc.list_forum_threads(resolved_gid, resolved_forum_id)
            title_keys = {
                _normalize_archive_key(x)
                for x in (manifest.archive_name, manifest.archive_filename, manifest.original_name or "")
                if x
            }
            matched_tids = [
                str(th["id"])
                for th in threads
                if th.get("id")
                and (
                    _normalize_archive_key(str(th.get("name") or "")) in title_keys
                    or _normalize_archive_key(str(th.get("name") or "")).startswith(target_norm)
                )
            ]
            if matched_tids:
                candidate_cids = matched_tids
            elif len(threads) <= 10:
                candidate_cids = [str(th["id"]) for th in threads if th.get("id")]
        else:
            candidate_cids = [resolved_forum_id]

    seen_msg_ids: set[tuple[str, str]] = set()
    untrusted_msg_ids: set[tuple[str, str]] = set()
    scanned_cids_set = set(candidate_cids)
    live_staging: list[tuple[StagingManifest, str]] = []
    conflicting_cids: set[str] = set()
    live_chunks: list[dict[str, object]] = []

    for target_cid in candidate_cids:
        for msg in dc.iter_channel_messages(target_cid):
            msg_id = str(msg.get("id", ""))
            seen_msg_ids.add((target_cid, msg_id))
            uploaded_at = str(msg.get("timestamp", "")) or None
            author_id = rest_message_author_id(msg)
            if author_id is None or author_id not in trusted:
                untrusted_msg_ids.add((target_cid, msg_id))
                continue
            for att in msg.get("attachments", []):
                fname = str(att.get("filename", ""))
                url = str(att.get("url") or "")
                if not url:
                    continue
                if fname.lower().endswith(".staging.json") and int(att.get("size", 0) or 0) <= _MAX_MANIFEST_BYTES:
                    stem = fname[: -len(".staging.json")]
                    if _normalize_archive_key(stem) != target_norm:
                        continue
                    try:
                        raw = dc.fetch_attachment_bytes(url)
                        remote_m = StagingManifest.from_dict(json.loads(raw.decode("utf-8")))
                    except Exception as exc:
                        emit(f"[Bot] Skipped unreadable {fname}: {scrub_text(str(exc))}")
                        continue
                    if not same_backup(
                        remote_m,
                        bitwarden_item_id=manifest.bitwarden_item_id,
                        chunk_hashes={c.index: c.sha256 for c in manifest.chunks},
                    ):
                        conflicting_cids.add(target_cid)
                        continue
                    live_staging.append((remote_m, target_cid))
                else:
                    parsed = parse_chunk_filename(fname)
                    if parsed is not None and _normalize_archive_key(parsed[0]) == target_norm:
                        live_chunks.append(
                            {
                                "filename": fname,
                                "size": int(att.get("size", 0)),
                                "message_id": msg_id,
                                "channel_id": target_cid,
                                "guild_id": resolved_gid,
                                "attachment_url": url,
                                "uploaded_at": uploaded_at,
                                "author_id": author_id,
                            }
                        )

    filtered_chunks = [rec for rec in live_chunks if str(rec["channel_id"]) not in conflicting_cids]

    def _apply(store: ArchiveTrackerStore) -> LiveArchiveSyncResult:
        removed_cnt = 0
        discovered_cnt = 0
        entry = store.get_archive(manifest.archive_name)
        if entry is not None:
            changed = False
            for part_key in list(entry.recorded_chunks.keys()):
                rec = entry.recorded_chunks[part_key]
                rcid = str(rec.get("channel_id") or "")
                rmid = str(rec.get("message_id") or "")
                if (
                    rcid in dead_thread_ids
                    or (rcid in scanned_cids_set and (rcid, rmid) not in seen_msg_ids)
                    or (rcid, rmid) in untrusted_msg_ids
                ):
                    entry.recorded_chunks.pop(part_key, None)
                    entry.auto_exported = False
                    removed_cnt += 1
                    changed = True
            if changed:
                store.save()

        for tid in dead_thread_ids:
            store.remove_channel_chunks(tid)
        entry = store.get_archive(manifest.archive_name)

        staging_live = bool(live_staging)
        primary_tid = ""
        if live_staging:
            primary_tid = live_staging[0][1]
            if entry is None or not entry.expected_chunks:
                store.register_staging_manifest(manifest, guild_id=resolved_gid, channel_id=primary_tid)
                entry = store.get_archive(manifest.archive_name)
            else:
                entry.manifest_on_discord = True
                entry.channel_id = entry.channel_id or primary_tid
                entry.guild_id = entry.guild_id or resolved_gid
                store.save()
        elif filtered_chunks:
            primary_tid = str(filtered_chunks[-1]["channel_id"])
            if entry is None or (
                not entry.expected_chunks
                and (
                    not manifest.bitwarden_item_id
                    or not entry.bitwarden_item_id
                    or manifest.bitwarden_item_id == entry.bitwarden_item_id
                )
            ):
                store.register_staging_manifest(
                    manifest, guild_id=resolved_gid, channel_id=primary_tid, on_discord=False
                )
                entry = store.get_archive(manifest.archive_name)
        if not live_staging and entry is not None and entry.manifest_on_discord:
            entry.manifest_on_discord = False  # the manifest message is gone: it must be posted again
            store.save()

        for rec in reversed(filtered_chunks):
            parsed = parse_chunk_filename(str(rec["filename"]))
            part_key = str(parsed[1]) if parsed is not None else ""
            existing_rec = entry.recorded_chunks.get(part_key) if (entry is not None and part_key) else None
            if (
                existing_rec is None
                or str(existing_rec.get("message_id") or "") != str(rec["message_id"])
                or not existing_rec.get("author_id")
            ):
                discovered_cnt += 1
                store.record_uploaded_attachment(**rec, trusted_ids=trusted)  # type: ignore[arg-type]
                entry = store.get_archive(manifest.archive_name)

        confirmed: set[str] = set()
        out_tid = primary_tid
        out_gid = resolved_gid
        if entry is not None:
            has_conflict = bool(
                manifest.bitwarden_item_id
                and entry.bitwarden_item_id
                and manifest.bitwarden_item_id != entry.bitwarden_item_id
            )
            if not has_conflict:
                confirmed = {
                    str(rec["filename"])
                    for rec in entry.recorded_chunks.values()
                    if rec.get("status") == "VERIFIED" and rec.get("filename")
                }
                if entry.channel_id:
                    out_tid = str(entry.channel_id)
                if entry.guild_id:
                    out_gid = str(entry.guild_id)

        return LiveArchiveSyncResult(
            thread_id=out_tid,
            guild_id=out_gid,
            staging_live=staging_live,
            confirmed_filenames=confirmed,
            removed_missing_count=removed_cnt,
            discovered_live_count=discovered_cnt,
        )

    if bot_runner is not None:
        via_bot, applied = bot_runner.call_with_store(_apply)
        if via_bot and applied is not None:
            return applied
    return _apply(ArchiveTrackerStore(state_file))


def scan_discord_channel(
    token: str,
    channel_id: str,
    guild_id: str,
    *,
    bot_runner: BotRunner,
    state_file: Path,
    status_cb: Callable[[str], None] | None = None,
    trusted_ids: Iterable[str] = (),
) -> ScanResult:
    """Read every Forum post (or the channel) and apply manifests + chunks to the tracker.

    The running bot is the only writer of tracker_state.json, so results are applied through
    ``bot_runner.call_with_store`` when it is running and written directly otherwise.
    """

    def emit(msg: str) -> None:
        if status_cb:
            status_cb(msg)

    trusted = {str(t) for t in trusted_ids}
    if not trusted:
        emit(f"[Bot] Warning: {NO_TRUSTED_UPLOADERS_HINT}")

    dc = DiscordRestClient(token)
    ch_info = dc.verify_channel_access(channel_id)
    ch_type = int(ch_info.get("type", 0) or 0)
    resolved_gid = str(ch_info.get("guild_id") or guild_id or "@me")
    if ch_type in (15, 16) and resolved_gid != "@me":
        threads = dc.list_forum_threads(resolved_gid, channel_id)
        channel_ids = [str(th["id"]) for th in threads if th.get("id")]
    else:
        channel_ids = [channel_id]

    # 1) Read everything from Discord first (network, no tracker lock held).
    result = ScanResult()
    manifests: list[tuple[StagingManifest, str, str]] = []
    chunk_records: list[dict[str, object]] = []
    seen_msg_ids: set[tuple[str, str]] = set()
    untrusted_msg_ids: set[tuple[str, str]] = set()
    scanned_channels_set = set(channel_ids)
    for target_cid in channel_ids:
        for msg in dc.iter_channel_messages(target_cid):
            result.scanned_messages += 1
            msg_id = str(msg.get("id", ""))
            seen_msg_ids.add((target_cid, msg_id))
            uploaded_at = str(msg.get("timestamp", "")) or None
            author_id = rest_message_author_id(msg)
            if author_id is None or author_id not in trusted:
                untrusted_msg_ids.add((target_cid, msg_id))
                if any(
                    str(a.get("filename", "")).lower().endswith(".staging.json")
                    or parse_chunk_filename(str(a.get("filename", ""))) is not None
                    for a in msg.get("attachments", [])
                ):
                    result.untrusted_messages += 1
                continue
            for att in msg.get("attachments", []):
                fname = str(att.get("filename", ""))
                if not att.get("url"):
                    continue
                if fname.lower().endswith(".staging.json") and int(att.get("size", 0) or 0) <= _MAX_MANIFEST_BYTES:
                    try:
                        raw = dc.fetch_attachment_bytes(str(att["url"]))
                        remote_m = StagingManifest.from_dict(json.loads(raw.decode("utf-8")))
                        manifests.append((remote_m, target_cid, author_id))
                    except Exception as exc:  # one unreadable manifest must not abort the scan
                        emit(f"[Bot] Skipped unreadable {fname}: {scrub_text(str(exc))}")
                elif parse_chunk_filename(fname) is not None:
                    chunk_records.append(
                        {
                            "filename": fname,
                            "size": int(att.get("size", 0)),
                            "message_id": msg_id,
                            "channel_id": target_cid,
                            "guild_id": resolved_gid,
                            "attachment_url": str(att["url"]),
                            "uploaded_at": uploaded_at,
                            "author_id": author_id,
                        }
                    )

    # 1b) Verify any tracked thread IDs not seen in the forum listing to confirm 404 deletion.
    deleted_thread_ids: set[str] = set()
    if ch_type in (15, 16) and state_file.is_file():
        try:
            snap = ArchiveTrackerStore(state_file)
            candidate_tids: set[str] = set()
            for entry in snap.archives.values():
                if entry.guild_id and resolved_gid != "@me" and entry.guild_id != resolved_gid:
                    continue
                if entry.channel_id and entry.channel_id != channel_id:
                    candidate_tids.add(str(entry.channel_id))
                for rec in entry.recorded_chunks.values():
                    rcid = str(rec.get("channel_id") or "")
                    if rcid and rcid != channel_id:
                        candidate_tids.add(rcid)
            for tid in candidate_tids - scanned_channels_set:
                try:
                    dc.verify_channel_access(tid)
                except DiscordNotFoundError:
                    deleted_thread_ids.add(tid)
                except Exception:
                    pass
        except Exception:
            pass

    # 2) Apply to the tracker. Manifests first so chunk sizes are checked against them.
    def _apply(store: ArchiveTrackerStore) -> tuple[set[str], dict[str, IndexManifest], list[str], list[dict[str, object]]]:
        touched: set[str] = set()
        missing_threads: list[str] = []
        partial_deleted_names: set[str] = set()

        for entry in list(store.archives.values()):
            if entry.guild_id and resolved_gid != "@me" and entry.guild_id != resolved_gid:
                continue
            ref_tids = {str(entry.channel_id)} if entry.channel_id and entry.channel_id != channel_id else set()
            for rec in entry.recorded_chunks.values():
                rcid = str(rec.get("channel_id") or "")
                if rcid and rcid != channel_id:
                    ref_tids.add(rcid)
            if ref_tids and ref_tids.issubset(deleted_thread_ids):
                missing_threads.append(entry.archive_name)
                continue

            removed_any = False
            for part_key in list(entry.recorded_chunks.keys()):
                rec = entry.recorded_chunks[part_key]
                rcid = str(rec.get("channel_id") or "")
                rmid = str(rec.get("message_id") or "")
                if (rcid, rmid) in untrusted_msg_ids:
                    # Recorded before uploads were limited to trusted users: drop it quietly.
                    entry.recorded_chunks.pop(part_key, None)
                    entry.auto_exported = False
                    touched.add(entry.archive_name)
                    store.save()
                    continue
                if rcid in deleted_thread_ids or (rcid in scanned_channels_set and (rcid, rmid) not in seen_msg_ids):
                    entry.recorded_chunks.pop(part_key, None)
                    entry.auto_exported = False
                    removed_any = True
            if removed_any:
                partial_deleted_names.add(entry.archive_name)
                touched.add(entry.archive_name)
                store.save()

        for tid in deleted_thread_ids:
            store.remove_channel_chunks(tid)

        # Oldest first, so the original backup wins a name if two ever collide
        for manifest, thread_cid, manifest_author in reversed(manifests):
            outcome = store.ingest_staging_manifest(
                manifest,
                author_id=manifest_author,
                trusted_ids=trusted,
                guild_id=resolved_gid,
                channel_id=thread_cid,
            )
            if outcome == "conflict":
                result.conflicts.append(manifest.archive_name)
            elif outcome == "registered":
                touched.add(manifest.archive_name)
        for rec in reversed(chunk_records):
            res = store.record_uploaded_attachment(**rec, trusted_ids=trusted)  # type: ignore[arg-type]
            if res is not None:
                touched.add(res[0].archive_name)

        partially_deleted: list[dict[str, object]] = []
        for name in sorted(partial_deleted_names):
            entry = store.get_archive(name)
            if entry is None:
                continue
            remaining = len(entry.recorded_chunks)
            total = entry.total_chunks
            missing_cnt = (total - remaining) if total is not None else 1
            partially_deleted.append(
                {
                    "name": entry.archive_name,
                    "originalName": entry.original_name or entry.archive_name,
                    "threadId": entry.channel_id,
                    "remainingCount": remaining,
                    "totalChunks": total,
                    "missingCount": max(1, missing_cnt),
                }
            )

        built = {n: store.build_index_manifest(n) for n in touched}
        return touched, {n: m for n, m in built.items() if m is not None}, missing_threads, partially_deleted

    via_bot, applied = bot_runner.call_with_store(_apply)
    if not via_bot:
        applied = _apply(ArchiveTrackerStore(state_file))
    assert applied is not None
    result.touched, result.indexes, result.missing_thread_archives, result.partially_deleted = applied
    return result
