"""Unit tests for Discord Tracker Bot state, gap detection, duplicates, and index export."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import discord

from disbott.bot.discord_bot import DisbottTrackerBot, _missing_channel_permissions
from disbott.bot.tracker import ArchiveTrackerStore, parse_chunk_filename
from disbott.config import AppConfig
from disbott.models import IndexManifest, StagingChunk, StagingManifest

TRUSTED_ID = "555000000000000001"


def test_parse_chunk_filename() -> None:
    assert parse_chunk_filename("files.7z.001") == ("files", 1)
    assert parse_chunk_filename("my.project.backup.7z.042") == ("my.project.backup", 42)
    assert parse_chunk_filename("readme.txt") is None
    assert parse_chunk_filename("files.7z.staging.json") is None


def test_tracker_out_of_order_gaps_duplicates_size_mismatch_and_export(tmp_path: Path) -> None:
    store = ArchiveTrackerStore(tmp_path / "tracker_state.json")

    staging = StagingManifest(
        archive_name="BigArchive",
        archive_filename="BigArchive.7z",
        original_name="big.iso",
        original_size=3000,
        original_sha256="orig_sha",
        is_directory=False,
        chunk_size_mb=990,
        total_chunks=3,
        bitwarden_item_name="BigArchive.7z",
        bitwarden_item_id="bw-1",
        staging_dir=str(tmp_path / "staging"),
        chunks=[
            StagingChunk(1, "BigArchive.7z.001", 1000, "sha1"),
            StagingChunk(2, "BigArchive.7z.002", 1000, "sha2"),
            StagingChunk(3, "BigArchive.7z.003", 950, "sha3"),
        ],
    )
    store.register_staging_manifest(staging, guild_id="111", channel_id="222")

    # Upload 003 and 001 out of order (002 missing)
    store.record_uploaded_attachment(
        filename="BigArchive.7z.003",
        size=950,
        message_id="3003",
        channel_id="222",
        guild_id="111",
        attachment_url="https://cdn.example/003",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    store.record_uploaded_attachment(
        filename="BigArchive.7z.001",
        size=1000,
        message_id="3001",
        channel_id="222",
        guild_id="111",
        attachment_url="https://cdn.example/001",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )

    ev_partial = store.evaluate("BigArchive")
    assert ev_partial is not None
    assert not ev_partial.is_complete
    assert ev_partial.missing_indices == [2]
    assert ev_partial.missing_filenames == ["BigArchive.7z.002"]

    # Upload 002 with wrong size first -> triggers SIZE_MISMATCH
    store.record_uploaded_attachment(
        filename="BigArchive.7z.002",
        size=500,
        message_id="3002_bad",
        channel_id="222",
        guild_id="111",
        attachment_url="https://cdn.example/002_bad",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    ev_bad = store.evaluate("BigArchive")
    assert ev_bad is not None
    assert not ev_bad.is_complete
    assert len(ev_bad.size_warnings) == 1

    # Re-upload 002 with correct size -> becomes VERIFIED, records duplicate link
    store.record_uploaded_attachment(
        filename="BigArchive.7z.002",
        size=1000,
        message_id="3002_good",
        channel_id="222",
        guild_id="111",
        attachment_url="https://cdn.example/002_good",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    ev_done = store.evaluate("BigArchive")
    assert ev_done is not None
    assert ev_done.is_complete
    assert ev_done.missing_indices == []
    assert len(ev_done.duplicate_warnings) == 1

    # Export and reload across fresh store instance
    out_file = store.export_index_file("BigArchive", tmp_path / "indexes")
    assert out_file is not None and out_file.is_file()

    loaded = IndexManifest.load(out_file)
    assert loaded.verified_complete is True
    assert [c.index for c in loaded.chunks] == [1, 2, 3]
    assert loaded.chunks[0].message_url == "https://discord.com/channels/111/222/3001"
    assert loaded.chunks[1].message_url == "https://discord.com/channels/111/222/3002_good"
    assert loaded.chunks[1].duplicate_message_urls == ["https://discord.com/channels/111/222/3002_bad"]


def test_discord_bot_registers_slash_commands(tmp_path: Path) -> None:
    cfg = AppConfig(base_dir=tmp_path, discord_channel_id="222")
    bot = DisbottTrackerBot(cfg)
    cmd_names = {cmd.name for cmd in bot.tree.get_commands()}
    assert {"track", "status", "scan", "export"}.issubset(cmd_names)


def test_discord_bot_matches_forum_and_thread_parent_id(tmp_path: Path) -> None:
    cfg = AppConfig(base_dir=tmp_path, discord_guild_id="111", discord_channel_id="222")
    bot = DisbottTrackerBot(cfg)
    # Direct channel match
    assert bot._channel_matches(222, guild_id=111) is True
    # Thread / Forum post inside configured channel (channel_id is thread ID, parent_id is 222)
    assert bot._channel_matches(999888, guild_id=111, parent_id=222) is True
    # Unrelated channel or guild
    assert bot._channel_matches(999888, guild_id=111, parent_id=333) is False
    assert bot._channel_matches(222, guild_id=444) is False


def test_publish_status_update_falls_back_to_plain_text_and_exports_on_403(tmp_path: Path) -> None:
    cfg = AppConfig(base_dir=tmp_path, discord_guild_id="111", discord_channel_id="222")
    bot = DisbottTrackerBot(cfg)
    staging = StagingManifest(
        archive_name="DemoPerm",
        archive_filename="DemoPerm.7z",
        original_name="demo.bin",
        original_size=10,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name="DemoPerm.7z",
        bitwarden_item_id="bw-1",
        staging_dir=".",
        chunks=[StagingChunk(1, "DemoPerm.7z.001", 10, "a" * 64)],
    )
    bot.store.register_staging_manifest(staging, guild_id="111", channel_id="222")
    bot.store.record_uploaded_attachment(
        filename="DemoPerm.7z.001",
        size=10,
        message_id="9001",
        channel_id="222",
        guild_id="111",
        attachment_url="https://cdn.example/1",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )

    class _FakeResp:
        status = 403
        reason = "Forbidden"

    class _FakeChannel:
        id = 222
        parent_id = 111
        guild = None

        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        def permissions_for(self, _member: Any) -> discord.Permissions:
            return discord.Permissions(
                view_channel=True,
                read_message_history=True,
                send_messages_in_threads=True,
                embed_links=False,
                attach_files=True,
            )

        async def send(self, content: str | None = None, *, embed: Any = None, file: Any = None) -> Any:
            if embed is not None:
                raise discord.Forbidden(_FakeResp(), {"code": 50013, "message": "Missing Permissions"})
            self.sent.append({"content": content, "file": getattr(file, "filename", None)})

            class _Msg:
                id = 777

            return _Msg()

    fake_ch = _FakeChannel()
    assert _missing_channel_permissions(fake_ch, object()) == ["Embed Links"]

    asyncio.run(bot._publish_status_update(fake_ch, "DemoPerm"))  # type: ignore[arg-type]

    # Plain-text status was sent and .index.json was exported locally + attached
    assert any(m["content"] and "DemoPerm.7z" in m["content"] for m in fake_ch.sent)
    assert any(m["file"] == "DemoPerm.index.json" for m in fake_ch.sent)
    assert (bot.indexes_dir / "DemoPerm.index.json").is_file()


def test_tracker_merges_discord_normalized_names_and_backfills_manifest(tmp_path: Path) -> None:
    state_file = tmp_path / "tracker_state.json"
    store = ArchiveTrackerStore(state_file)

    # Chunk arrives first with Discord CDN stripping parentheses
    res = store.record_uploaded_attachment(
        filename="Pentum_-_Smaller_Files_Excluding_Env.7z.001",
        size=100,
        message_id="1001",
        channel_id="555",
        guild_id="111",
        attachment_url="https://cdn.example/1",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    assert res is not None
    assert store.evaluate("Pentum_-_Smaller_Files_Excluding_Env").expected_total is None

    # .staging.json arrives with original parentheses in archive_name
    staging = StagingManifest(
        archive_name="Pentum_-_Smaller_Files_(Excluding_Env)",
        archive_filename="Pentum_-_Smaller_Files_(Excluding_Env).7z",
        original_name="Pentum - Smaller Files (Excluding Env)",
        original_size=90,
        original_sha256="b" * 64,
        is_directory=True,
        chunk_size_mb=950,
        total_chunks=2,
        bitwarden_item_name="Pentum.7z",
        bitwarden_item_id="bw-pentum",
        staging_dir=".",
        chunks=[
            StagingChunk(1, "Pentum_-_Smaller_Files_(Excluding_Env).7z.001", 100, "c" * 64),
            StagingChunk(2, "Pentum_-_Smaller_Files_(Excluding_Env).7z.002", 50, "d" * 64),
        ],
    )
    outcome = store.ingest_staging_manifest(staging, guild_id="111", channel_id="555", author_id=TRUSTED_ID, trusted_ids={TRUSTED_ID})
    assert outcome == "registered"

    # Both lookup variants resolve to the same unified entry with expected_total == 2
    ev_norm = store.evaluate("Pentum_-_Smaller_Files_Excluding_Env")
    ev_orig = store.evaluate("Pentum_-_Smaller_Files_(Excluding_Env)")
    assert ev_norm is not None and ev_orig is not None
    assert ev_norm.expected_total == 2
    assert ev_orig.expected_total == 2
    assert ev_norm.uploaded_count == 1
    assert ev_norm.missing_indices == [2]
    assert store.get_archive("Pentum_-_Smaller_Files_Excluding_Env").recorded_chunks["1"]["expected_sha256"] == "c" * 64

    # Simulate pre-existing split-brain entries on disk and verify load() merges them
    store.archives["pentum_-_smaller_files_excluding_env"] = store.archives.pop("pentum_-_smaller_files_excluding_env", store.get_archive("Pentum_-_Smaller_Files_Excluding_Env"))
    # Create a separate split entry directly to simulate older state file
    from disbott.bot.tracker import TrackedArchive
    store.archives["pentum_-_smaller_files_(excluding_env)"] = TrackedArchive(
        archive_name="Pentum_-_Smaller_Files_(Excluding_Env)",
        archive_filename="Pentum_-_Smaller_Files_(Excluding_Env).7z",
        total_chunks=2,
        expected_chunks={"1": {"filename": "a", "size": 100, "sha256": "c" * 64}, "2": {"filename": "b", "size": 50, "sha256": "d" * 64}},
    )
    store.archives["pentum_-_smaller_files_excluding_env"].total_chunks = None
    store.archives["pentum_-_smaller_files_excluding_env"].expected_chunks = {}
    store.save()

    reloaded = ArchiveTrackerStore(state_file)
    assert len(reloaded.archives) == 1
    ev_reloaded = reloaded.evaluate("Pentum_-_Smaller_Files_Excluding_Env")
    assert ev_reloaded is not None
    assert ev_reloaded.expected_total == 2
    assert ev_reloaded.uploaded_count == 1


def test_on_raw_thread_delete_clears_chunks_and_prevents_false_duplicate(tmp_path: Path) -> None:
    cfg = AppConfig(base_dir=tmp_path, discord_guild_id="111", discord_channel_id="222")
    bot = DisbottTrackerBot(cfg)
    bot.store.register_total_chunks("MyArchive", 2, guild_id="111", channel_id="555")
    bot.store.record_uploaded_attachment(
        filename="MyArchive.7z.001",
        size=100,
        message_id="1001",
        channel_id="555",
        guild_id="111",
        attachment_url="https://cdn.example/1",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )

    # User deletes Forum thread 555
    event = discord.RawThreadDeleteEvent({"id": "555", "guild_id": "111", "parent_id": "222", "type": 11})
    asyncio.run(bot.on_raw_thread_delete(event))

    ev_after_delete = bot.store.evaluate("MyArchive")
    assert ev_after_delete is not None
    assert ev_after_delete.uploaded_count == 0

    # User creates a new Forum thread 666 and re-uploads chunk 1 — no duplicate warning
    bot.store.record_uploaded_attachment(
        filename="MyArchive.7z.001",
        size=100,
        message_id="2001",
        channel_id="666",
        guild_id="111",
        attachment_url="https://cdn.example/2",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    ev_reupload = bot.store.evaluate("MyArchive")
    assert ev_reupload is not None
    assert ev_reupload.uploaded_count == 1
    assert ev_reupload.duplicate_warnings == []


def test_discord_bot_requires_configured_channel_and_slash_permissions(tmp_path: Path) -> None:
    unconfigured = DisbottTrackerBot(AppConfig(base_dir=tmp_path, discord_channel_id=""))
    assert unconfigured._channel_matches(222, guild_id=111) is False

    bot = DisbottTrackerBot(AppConfig(base_dir=tmp_path, discord_guild_id="111", discord_channel_id="222"))

    class _Perms:
        def __init__(self, *, manage_guild: bool = False, administrator: bool = False) -> None:
            self.manage_guild = manage_guild
            self.administrator = administrator

    class _Member:
        def __init__(self, *, manage_guild: bool = False, administrator: bool = False) -> None:
            self.guild_permissions = _Perms(manage_guild=manage_guild, administrator=administrator)

    class _Channel:
        parent_id = None

    class _Interaction:
        def __init__(self, gid: int, cid: int, user: Any) -> None:
            self.guild_id = gid
            self.channel_id = cid
            self.channel = _Channel()
            self.user = user

    assert bot._interaction_authorized(_Interaction(111, 222, _Member(manage_guild=False))) is not None
    assert bot._interaction_authorized(_Interaction(111, 999, _Member(manage_guild=True))) is not None
    assert bot._interaction_authorized(_Interaction(444, 222, _Member(manage_guild=True))) is not None
    assert bot._interaction_authorized(_Interaction(111, 222, _Member(manage_guild=True))) is None

