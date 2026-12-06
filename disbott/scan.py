"""Rebuild tracker state from Discord history (shared by the Tk and web UIs)."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Callable

from .bot.runner import BotRunner
from .bot.tracker import ArchiveTrackerStore, parse_chunk_filename
from .discord_api import DiscordRestClient
from .exceptions import DiscordNotFoundError
from .models import IndexManifest, StagingManifest

_MAX_MANIFEST_BYTES = 5 * 1024 * 1024


@dataclass
class ScanResult:
    scanned_messages: int = 0
    touched: set[str] = field(default_factory=set)
    indexes: dict[str, IndexManifest] = field(default_factory=dict)
    conflicts: list[str] = field(default_factory=list)
    missing_thread_archives: list[str] = field(default_factory=list)
    partially_deleted: list[dict[str, object]] = field(default_factory=list)


def scan_discord_channel(
    token: str,
    channel_id: str,
    guild_id: str,
    *,
    bot_runner: BotRunner,
    state_file: Path,
    status_cb: Callable[[str], None] | None = None,
) -> ScanResult:
    """Read every Forum post (or the channel) and apply manifests + chunks to the tracker.

    The running bot is the only writer of tracker_state.json, so results are applied through
    ``bot_runner.call_with_store`` when it is running and written directly otherwise.
    """

    def emit(msg: str) -> None:
        if status_cb:
            status_cb(msg)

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
    manifests: list[tuple[StagingManifest, str]] = []
    chunk_records: list[dict[str, object]] = []
    seen_msg_ids: set[tuple[str, str]] = set()
    scanned_channels_set = set(channel_ids)
    for target_cid in channel_ids:
        for msg in dc.iter_channel_messages(target_cid):
            result.scanned_messages += 1
            msg_id = str(msg.get("id", ""))
            seen_msg_ids.add((target_cid, msg_id))
            uploaded_at = str(msg.get("timestamp", "")) or None
            for att in msg.get("attachments", []):
                fname = str(att.get("filename", ""))
                if not att.get("url"):
                    continue
                if fname.lower().endswith(".staging.json") and int(att.get("size", 0) or 0) <= _MAX_MANIFEST_BYTES:
                    try:
                        raw = dc.fetch_attachment_bytes(str(att["url"]))
                        manifests.append((StagingManifest.from_dict(json.loads(raw.decode("utf-8"))), target_cid))
                    except Exception as exc:  # one unreadable manifest must not abort the scan
                        emit(f"[Bot] Skipped unreadable {fname}: {exc}")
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
        for manifest, thread_cid in reversed(manifests):
            outcome = store.ingest_staging_manifest(manifest, guild_id=resolved_gid, channel_id=thread_cid)
            if outcome == "conflict":
                result.conflicts.append(manifest.archive_name)
            elif outcome == "registered":
                touched.add(manifest.archive_name)
        for rec in reversed(chunk_records):
            res = store.record_uploaded_attachment(**rec)  # type: ignore[arg-type]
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
