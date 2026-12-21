"""Tracker writes survive Windows file locks, have one writer, and Discord-only recovery works."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from disbott.bot.runner import BotRunner
from disbott.bot.tracker import ArchiveTrackerStore
from disbott.config import AppConfig
from disbott.discord_api import DiscordRestClient
from disbott.models import StagingChunk, StagingManifest, load_json_dict, save_json_atomic
from disbott.web_api import DisbottWebApi

TRUSTED_ID = "555000000000000001"


def _manifest(bw_id: str = "bw-1", total: int = 2) -> StagingManifest:
    return StagingManifest(
        archive_name="Docs",
        archive_filename="Docs.7z",
        original_name="Docs",
        original_size=5000,
        original_sha256=None,
        is_directory=True,
        chunk_size_mb=950,
        total_chunks=total,
        bitwarden_item_name="Docs.7z",
        bitwarden_item_id=bw_id,
        staging_dir="",
        chunks=[StagingChunk(index=i, filename=f"Docs.7z.{i:03d}", size=100, sha256="a" * 64) for i in range(1, total + 1)],
    )


def test_atomic_save_retries_while_windows_holds_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_replace = os.replace
    calls = {"n": 0}

    def _locked_twice(src: Any, dst: Any) -> None:
        calls["n"] += 1
        if calls["n"] <= 2:
            raise PermissionError(5, "Access is denied")  # what Windows raises while a reader has dst open
        real_replace(src, dst)

    monkeypatch.setattr("disbott.models.os.replace", _locked_twice)
    monkeypatch.setattr("disbott.models.time.sleep", lambda _s: None)
    target = tmp_path / "tracker_state.json"
    save_json_atomic(target, {"ok": True})
    assert load_json_dict(target) == {"ok": True}
    assert calls["n"] == 3
    assert [p.name for p in tmp_path.iterdir()] == ["tracker_state.json"]  # no stray temp files


def test_ingest_staging_manifest_outcomes(tmp_path: Path) -> None:
    store = ArchiveTrackerStore(tmp_path / "s.json")
    assert store.ingest_staging_manifest(_manifest("bw-1"), author_id=TRUSTED_ID, trusted_ids={TRUSTED_ID}) == "registered"
    assert store.ingest_staging_manifest(_manifest("bw-1"), author_id=TRUSTED_ID, trusted_ids={TRUSTED_ID}) == "duplicate"
    assert store.ingest_staging_manifest(_manifest("bw-OTHER"), author_id=TRUSTED_ID, trusted_ids={TRUSTED_ID}) == "conflict"
    assert store.archives["docs"].bitwarden_item_id == "bw-1"


def test_call_with_store_runs_on_the_bot_loop_under_its_lock(tmp_path: Path) -> None:
    runner = BotRunner()
    assert runner.call_with_store(lambda s: 1) == (False, None)  # no bot running

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        class _FakeBot:
            store = ArchiveTrackerStore(tmp_path / "s.json")
            _lock = asyncio.Lock()

        runner._loop = loop
        runner._client = _FakeBot()  # type: ignore[assignment]
        ran_on: list[int] = []

        def _fn(store: ArchiveTrackerStore) -> str:
            ran_on.append(threading.get_ident())
            store.register_total_chunks("Docs", 3)
            return "ok"

        assert runner.call_with_store(_fn) == (True, "ok")
        assert ran_on == [thread.ident]
        assert _FakeBot.store.archives["docs"].total_chunks == 3
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()


def test_message_and_archived_thread_listing_page_through_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    dc = DiscordRestClient("FakeBotToken_ABCDEF123456")
    msgs = [{"id": str(1000 - i)} for i in range(250)]
    archived = [
        {"id": str(5000 + i), "thread_metadata": {"archive_timestamp": f"2026-01-{(i % 28) + 1:02d}T00:00:{i % 60:02d}+00:00"}}
        for i in range(230)
    ]
    archived.sort(key=lambda t: t["thread_metadata"]["archive_timestamp"], reverse=True)
    calls: list[str] = []

    def _fake(_method: str, path: str) -> Any:
        calls.append(path)
        if "/messages?" in path:
            before = int(path.split("before=")[1]) if "before=" in path else 10**9
            return [m for m in msgs if int(m["id"]) < before][:100]
        if "/threads/active" in path:
            return {"threads": []}
        if "/threads/archived/public" in path:
            from urllib.parse import unquote
            before = unquote(path.split("before=")[1]) if "before=" in path else "9999"
            page = [t for t in archived if t["thread_metadata"]["archive_timestamp"] < before][:100]
            return {"threads": page, "has_more": len(page) == 100}
        raise AssertionError(path)

    monkeypatch.setattr(dc, "_request_json", _fake)
    assert len(list(dc.iter_channel_messages("111"))) == 250
    assert len(dc.list_forum_threads("222", "333")) == len({t["id"] for t in archived})


def test_fetch_attachment_refuses_non_discord_hosts() -> None:
    from disbott.exceptions import DiscordAPIError

    with pytest.raises(DiscordAPIError):
        DiscordRestClient("FakeBotToken_ABCDEF123456").fetch_attachment_bytes("https://evil.example/Docs.staging.json")


def test_scan_recovers_a_restorable_index_from_discord_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """New PC: empty tracker, only what is on Discord. Scan must rebuild a complete index."""
    cfg = AppConfig(
        base_dir=tmp_path,
        discord_bot_token="FakeBotToken_ABCDEF123456",
        discord_guild_id="111",
        discord_channel_id="222",
        discord_channel_url="https://discord.com/channels/111/222",
        trusted_uploader_ids=[TRUSTED_ID],
    )
    manifest = _manifest("bw-42", total=2)
    staging_bytes = json.dumps(manifest.to_dict()).encode()

    def _att(name: str, size: int) -> dict[str, Any]:
        return {"filename": name, "size": size, "url": f"https://cdn.discordapp.com/attachments/333/9/{name}"}

    thread_msgs = [  # newest first, like Discord
        {"id": "9003", "timestamp": "2026-12-03T12:03:00Z", "author": {"id": TRUSTED_ID}, "attachments": [_att("Docs.7z.002", 100)]},
        {"id": "9002", "timestamp": "2026-12-03T12:02:00Z", "author": {"id": TRUSTED_ID}, "attachments": [_att("Docs.7z.001", 100)]},
        {"id": "9001", "timestamp": "2026-12-03T12:01:00Z", "author": {"id": TRUSTED_ID}, "attachments": [_att("Docs.staging.json", len(staging_bytes))]},
    ]
    monkeypatch.setattr("disbott.discord_api.DiscordRestClient.verify_channel_access", lambda _s, cid: {"id": cid, "type": 15, "guild_id": "111"})
    monkeypatch.setattr("disbott.discord_api.DiscordRestClient.list_forum_threads", lambda _s, _g, _f: [{"id": "333"}])
    monkeypatch.setattr("disbott.discord_api.DiscordRestClient.list_channel_messages", lambda _s, _c, limit=100, before=None: [] if before else thread_msgs)
    monkeypatch.setattr("disbott.discord_api.DiscordRestClient.fetch_attachment_bytes", lambda _s, _u, max_bytes=0: staging_bytes)

    events: list[dict[str, Any]] = []
    api = DisbottWebApi(
        tmp_path,
        emit=events.append,
        dialogs=None,  # type: ignore[arg-type]
        open_path=lambda _p: None,
        start_security_thread=False,
    )
    # Unlock without auto-starting the real bot: the scan must write the tracker directly.
    monkeypatch.setattr(api, "_ensure_bot_running", lambda **_kw: None)
    assert api.auth_submit("BentoPass!2026", "BentoPass!2026", 15)["ok"] is True
    # Settings are entered after the app password exists (setup is refused while secrets are stored).
    cfg.idle_lock_minutes = 15
    cfg.save()
    api._config = AppConfig.load(tmp_path)
    assert api.scan()["ok"] is True
    deadline = time.time() + 5
    while not any(e.get("type") == "toast" and e.get("title") == "Scan complete" for e in events):
        assert time.time() < deadline, "scan did not finish in time"
        time.sleep(0.02)
    archives = api.get_state()["archives"]
    assert [a["name"] for a in archives] == ["Docs"] and archives[0]["chunks"] == 2

    index = ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json").build_index_manifest("Docs")
    api.lock("test done")
    # Tracker state is sealed with the app password: unreadable once locked.
    from disbott.dpapi import VaultLockedError

    with pytest.raises(VaultLockedError):
        ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json")
    assert index is not None
    assert index.verified_complete is True
    assert index.total_chunks == 2
    assert index.bitwarden_item_id == "bw-42"
    assert index.original_size == 5000


def test_scan_detects_missing_threads_and_deleted_chunk_files(tmp_path: Path, monkeypatch: Any) -> None:
    from disbott.bot.runner import BotRunner
    from disbott.exceptions import DiscordNotFoundError
    from disbott.scan import scan_discord_channel

    state_file = tmp_path / "tracker_state.json"
    store = ArchiveTrackerStore(state_file)
    # Archive A lives in thread 333 (which will be deleted -> 404)
    store.register_total_chunks("GoneArchive", 2, guild_id="111", channel_id="333")
    store.record_uploaded_attachment(
        filename="GoneArchive.7z.001",
        size=100,
        message_id="8001",
        channel_id="333",
        guild_id="111",
        attachment_url="https://cdn.discordapp.com/attachments/333/8001/GoneArchive.7z.001",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    # Archive B lives in thread 444 (survives, but .002 message was deleted)
    store.register_total_chunks("PartialArchive", 2, guild_id="111", channel_id="444")
    for idx, mid in ((1, "9001"), (2, "9002")):
        store.record_uploaded_attachment(
            filename=f"PartialArchive.7z.00{idx}",
            size=100,
            message_id=mid,
            channel_id="444",
            guild_id="111",
            attachment_url=f"https://cdn.discordapp.com/attachments/444/{mid}/PartialArchive.7z.00{idx}",
            author_id=TRUSTED_ID,
            trusted_ids={TRUSTED_ID},
        )

    def _verify(_self: Any, cid: str) -> dict[str, Any]:
        if cid == "333":
            raise DiscordNotFoundError("Thread deleted", status_code=404)
        return {"id": cid, "type": 15, "guild_id": "111"}

    monkeypatch.setattr("disbott.scan.DiscordRestClient.verify_channel_access", _verify)
    monkeypatch.setattr("disbott.scan.DiscordRestClient.list_forum_threads", lambda _s, _g, _f: [{"id": "444"}])
    monkeypatch.setattr(
        "disbott.scan.DiscordRestClient.iter_channel_messages",
        lambda _s, cid: [
            {
                "id": "9001",
                "timestamp": "2026-12-06T00:00:00Z",
                "author": {"id": TRUSTED_ID},
                "attachments": [
                    {
                        "filename": "PartialArchive.7z.001",
                        "size": 100,
                        "url": "https://cdn.discordapp.com/attachments/444/9001/PartialArchive.7z.001",
                    }
                ],
            }
        ]
        if cid == "444"
        else [],
    )

    res = scan_discord_channel(
        "tok", "222", "111", bot_runner=BotRunner(), state_file=state_file, trusted_ids={TRUSTED_ID}
    )
    assert res.missing_thread_archives == ["GoneArchive"]
    assert len(res.partially_deleted) == 1
    assert res.partially_deleted[0]["name"] == "PartialArchive"
    assert res.partially_deleted[0]["remainingCount"] == 1
    assert res.partially_deleted[0]["missingCount"] == 1


def test_sync_archive_with_discord_discovers_live_forum_thread_and_handles_deleted_thread(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    from disbott.exceptions import DiscordNotFoundError
    from disbott.models import StagingChunk, StagingManifest
    from disbott.scan import sync_archive_with_discord

    manifest = StagingManifest(
        archive_name="Pentum_(Live)",
        archive_filename="Pentum_(Live).7z",
        original_name="Pentum (Live)",
        original_size=8,
        original_sha256="a" * 64,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=2,
        bitwarden_item_name="Pentum_(Live).7z",
        bitwarden_item_id="bw-live-1",
        staging_dir=".",
        chunks=[
            StagingChunk(1, "Pentum_(Live).7z.001", 4, "b" * 64),
            StagingChunk(2, "Pentum_(Live).7z.002", 4, "c" * 64),
        ],
    )
    mp = tmp_path / "Pentum_(Live).staging.json"
    manifest.save(mp)
    state_file = tmp_path / "tracker_state.json"

    monkeypatch.setattr(
        "disbott.scan.DiscordRestClient.verify_forum_channel_access",
        lambda _s, cid: {"id": cid, "type": 15, "guild_id": "111"},
    )
    monkeypatch.setattr(
        "disbott.scan.DiscordRestClient.list_forum_threads",
        lambda _s, _g, _f: [{"id": "555", "name": "Pentum (Live)"}],
    )
    monkeypatch.setattr(
        "disbott.scan.DiscordRestClient.fetch_attachment_bytes",
        lambda _s, _url: mp.read_bytes(),
    )
    monkeypatch.setattr(
        "disbott.scan.DiscordRestClient.iter_channel_messages",
        lambda _s, cid: iter(
            [
                {
                    "id": "m2",
                    "timestamp": "2026-12-06T12:01:00Z",
                    "author": {"id": TRUSTED_ID},
                    "attachments": [
                        {
                            "filename": "Pentum_Live.7z.001",
                            "size": 4,
                            "url": "https://cdn.discordapp.com/attachments/555/m2/Pentum_Live.7z.001",
                        }
                    ],
                },
                {
                    "id": "m1",
                    "timestamp": "2026-12-06T12:00:00Z",
                    "author": {"id": TRUSTED_ID},
                    "attachments": [
                        {
                            "filename": "Pentum_Live.staging.json",
                            "size": mp.stat().st_size,
                            "url": "https://cdn.discordapp.com/attachments/555/m1/Pentum_Live.staging.json",
                        }
                    ],
                },
            ]
            if cid == "555"
            else []
        ),
    )

    res = sync_archive_with_discord(
        manifest,
        token="tok",
        channel_id="222",
        guild_id="111",
        state_file=state_file,
        trusted_ids={TRUSTED_ID},
    )
    assert res.thread_id == "555"
    assert res.staging_live is True
    assert res.confirmed_filenames == {"Pentum_Live.7z.001"}
    assert res.discovered_live_count == 1

    # Now simulate thread 555 being deleted on Discord (404)
    def _verify_deleted(_self: Any, cid: str) -> dict[str, Any]:
        if cid == "555":
            raise DiscordNotFoundError("Missing", status_code=404)
        return {"id": cid, "type": 15, "guild_id": "111"}

    monkeypatch.setattr("disbott.scan.DiscordRestClient.verify_channel_access", _verify_deleted)
    monkeypatch.setattr("disbott.scan.DiscordRestClient.list_forum_threads", lambda _s, _g, _f: [])
    res2 = sync_archive_with_discord(
        manifest,
        token="tok",
        channel_id="222",
        guild_id="111",
        state_file=state_file,
        trusted_ids={TRUSTED_ID},
    )
    assert res2.staging_live is False
    assert res2.confirmed_filenames == set()
    assert res2.removed_missing_count == 1
