"""Tests for the pywebview bridge (disbott/web_api.py) used by the React UI."""

from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any

import pytest

from disbott.bot.tracker import ArchiveTrackerStore
from disbott.config import AppConfig
from disbott.web_api import DisbottWebApi
from disbott.web_gui import _coalesce

TRUSTED_ID = "555000000000000001"

PASSWORD = "WebBridge!2026"


class _Dialogs:
    def __init__(self) -> None:
        self.file: str | None = None
        self.folder: str | None = None

    def pick_file(self, title: str, file_types: tuple[str, ...] = ()) -> str | None:
        return self.file

    def pick_folder(self, title: str) -> str | None:
        return self.folder


def _make(tmp_path: Path) -> tuple[DisbottWebApi, list[dict[str, Any]], _Dialogs]:
    events: list[dict[str, Any]] = []
    dialogs = _Dialogs()
    api = DisbottWebApi(
        tmp_path,
        emit=events.append,
        dialogs=dialogs,
        open_path=lambda _p: None,
        start_security_thread=False,
    )
    return api, events, dialogs


def _unlocked(tmp_path: Path) -> tuple[DisbottWebApi, list[dict[str, Any]], _Dialogs]:
    api, events, dialogs = _make(tmp_path)
    res = api.auth_submit(PASSWORD, PASSWORD, 15)
    assert res["ok"], res
    return api, events, dialogs


def _wait_for(pred: Any, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while not pred():
        if time.time() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.02)


def test_locked_bridge_refuses_calls_and_hides_state(tmp_path: Path) -> None:
    api, _events, _ = _make(tmp_path)
    state = api.get_state()
    assert state["locked"] is True
    assert state["auth"]["configured"] is False
    assert set(state) == {"locked", "auth"}

    for call in (lambda: api.scan(), lambda: api.update_settings({"chunkSizeMb": 10}), lambda: api.pick_source("file")):
        res = call()
        assert res == {"ok": False, "error": "Disbott is locked.", "locked": True}


def test_first_run_setup_then_lock_and_unlock(tmp_path: Path) -> None:
    api, events, _ = _make(tmp_path)
    assert api.auth_submit(PASSWORD, "different", 15)["ok"] is False

    res = api.auth_submit(PASSWORD, PASSWORD, 7)
    assert res["ok"] and res["state"]["locked"] is False
    assert AppConfig.load(tmp_path).idle_lock_minutes == 7

    api.lock("Locked manually.")
    assert api.get_state()["locked"] is True
    assert events[-1] == {"type": "state", "state": api._locked_state()}
    assert events[-1]["state"]["auth"]["notice"] == "Locked manually."

    assert api.auth_submit("wrong-password-1")["ok"] is False
    assert api.auth_submit(PASSWORD)["ok"] is True


def test_state_never_contains_the_bot_token(tmp_path: Path) -> None:
    api, events, _ = _unlocked(tmp_path)
    assert api.set_bot_token("secret.bot.token.value")["ok"]
    api.lock()
    api.auth_submit(PASSWORD)
    events.clear()
    state = api.get_state()
    assert state["settings"]["botTokenSet"] is True
    dumped = json.dumps(state) + json.dumps(events)
    assert "secret.bot.token.value" not in dumped

    api.lock()
    assert api._config.discord_bot_token == ""
    api.auth_submit(PASSWORD)
    assert api._config.discord_bot_token == "secret.bot.token.value"


def test_update_settings_validates_saves_and_parses_forum_link(tmp_path: Path) -> None:
    api, _events, _ = _unlocked(tmp_path)

    res = api.update_settings({"chunkSizeMb": 5000})
    assert res["ok"] is False and "Chunk size" in res["error"]

    res = api.update_settings(
        {
            "chunkSizeMb": 500,
            "passwordLength": 40,
            "forumLink": "https://discord.com/channels/111/222",
            "lockOnMinimize": True,
            "idleLockMin": 9,
            "bitwardenItemFormat": "  ",
        }
    )
    assert res["ok"], res
    cfg = AppConfig.load(tmp_path)
    assert (cfg.chunk_size_mb, cfg.password_length) == (500, 40)
    assert (cfg.discord_guild_id, cfg.discord_channel_id) == ("111", "222")
    assert cfg.lock_on_minimize is True
    assert cfg.bitwarden_item_format  # blank resets to the default
    rec = api._auth.load_record()
    assert rec is not None and rec.idle_lock_minutes == 9 and rec.lock_on_minimize is True

    bad = api.update_settings({"forumLink": "https://example.com/nope"})
    assert bad["ok"] is False


def test_set_bot_token_is_saved_encrypted(tmp_path: Path) -> None:
    api, _events, _ = _unlocked(tmp_path)
    assert api.set_bot_token("  ")["ok"] is False
    assert api.set_bot_token("abc.def.ghi")["ok"] is True
    raw = (tmp_path / "config.json").read_text(encoding="utf-8")
    assert "abc.def.ghi" not in raw
    assert AppConfig.load(tmp_path).discord_bot_token == "abc.def.ghi"


def test_pick_source_and_backup_fields(tmp_path: Path) -> None:
    api, _events, dialogs = _unlocked(tmp_path)
    src = tmp_path / "My Photos"
    src.mkdir()
    (src / "a.bin").write_bytes(b"x" * 1234)

    assert api.pick_source("folder")["cancelled"] is True
    dialogs.folder = str(src)
    assert api.pick_source("folder")["ok"]
    backup = api.get_state()["backup"]
    assert backup["sourceKind"] == "folder"
    assert backup["sourceSizeBytes"] == 1234
    assert backup["archiveName"] == "My_Photos"

    api.set_backup({"archiveName": "custom name", "privateTitle": False})
    backup = api.get_state()["backup"]
    assert backup["archiveName"] == "custom_name" and backup["privateTitle"] is False


def test_start_staging_without_bitwarden_cli_fails_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    api, _events, dialogs = _unlocked(tmp_path)
    monkeypatch.setattr(AppConfig, "resolve_bitwarden", lambda self: None)
    f = tmp_path / "doc.txt"
    f.write_text("hello")
    dialogs.file = str(f)
    api.pick_source("file")
    res = api.start_staging()
    assert res["ok"] is False and "Bitwarden" in res["error"]
    assert api.get_state()["backup"]["step"] == "source"


def test_start_staging_asks_for_bitwarden_when_locked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from disbott import web_api
    from disbott.bitwarden import BitwardenStatus

    api, _events, dialogs = _unlocked(tmp_path)

    class _FakeBw:
        session_key = None

        def __init__(self, *_a: Any, **_kw: Any) -> None: ...

        def status(self) -> BitwardenStatus:
            return BitwardenStatus(status="locked")

    monkeypatch.setattr(web_api, "BitwardenClient", _FakeBw)
    f = tmp_path / "doc.txt"
    f.write_text("hello")
    dialogs.file = str(f)
    api.pick_source("file")
    assert api.start_staging() == {"ok": False, "error": "Unlock Bitwarden first.", "needs": "bitwarden"}


def _seed_tracker(cfg: AppConfig) -> None:
    store = ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json")
    store.register_total_chunks("Alpha", 2, guild_id="111", channel_id="333")
    for i in (1, 2):
        store.record_uploaded_attachment(
            filename=f"Alpha.7z.00{i}",
            size=100,
            message_id=f"90{i}",
            channel_id="333",
            guild_id="111",
            attachment_url=f"https://cdn.discordapp.com/attachments/333/90{i}/Alpha.7z.00{i}",
            author_id=TRUSTED_ID,
            trusted_ids={TRUSTED_ID},
        )
    store.register_total_chunks("Beta", 3, guild_id="111", channel_id="334")
    store.record_uploaded_attachment(
        filename="Beta.7z.001",
        size=100,
        message_id="801",
        channel_id="334",
        guild_id="111",
        attachment_url="https://cdn.discordapp.com/attachments/334/801/Beta.7z.001",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    store.save()


def test_archives_state_and_select_restore(tmp_path: Path) -> None:
    api, _events, _ = _unlocked(tmp_path)
    _seed_tracker(api._config)
    archives = {a["name"]: a for a in api.get_state()["archives"]}
    assert archives["Alpha"]["status"] == "complete" and archives["Alpha"]["chunks"] == 2
    assert archives["Beta"]["status"] == "incomplete" and archives["Beta"]["missing"] == 2
    assert archives["Alpha"]["threadUrl"] == "https://discord.com/channels/111/333"

    assert api.select_restore("Alpha")["ok"]
    restore = api.get_state()["restore"]
    assert restore["index"]["archiveName"] == "Alpha"
    assert restore["index"]["complete"] is True
    assert Path(restore["indexPath"]).is_file()

    assert api.select_restore("Nope")["ok"] is False


def test_scan_rebuilds_tracker_from_discord(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    api, events, _ = _unlocked(tmp_path)
    AppConfig(
        base_dir=tmp_path,
        discord_bot_token="tok",
        discord_guild_id="111",
        discord_channel_id="222",
        discord_channel_url="https://discord.com/channels/111/222",
        trusted_uploader_ids=[TRUSTED_ID],
    ).save()
    api._config = AppConfig.load(tmp_path)
    monkeypatch.setattr(
        "disbott.scan.DiscordRestClient.verify_channel_access",
        lambda _self, cid: {"id": cid, "type": 15, "guild_id": "111"},
    )
    monkeypatch.setattr("disbott.scan.DiscordRestClient.list_forum_threads", lambda _self, _g, _f: [{"id": "333"}])
    monkeypatch.setattr(
        "disbott.scan.DiscordRestClient.iter_channel_messages",
        lambda _self, _cid: iter(
            [
                {
                    "id": "9001",
                    "timestamp": "2026-12-03T12:00:00Z",
                    "author": {"id": TRUSTED_ID},
                    "attachments": [
                        {"filename": "Alpha.7z.001", "size": 2048, "url": "https://cdn.discordapp.com/attachments/333/9001/Alpha.7z.001"}
                    ],
                }
            ]
        ),
    )
    assert api.scan()["ok"]
    _wait_for(lambda: any(e.get("type") == "toast" and e.get("title") == "Scan complete" for e in events))
    archives = api.get_state()["archives"]
    assert [a["name"] for a in archives] == ["Alpha"]
    assert archives[0]["chunks"] == 1


def test_upload_events_update_chunk_states(tmp_path: Path) -> None:
    from disbott.web_api import _ChunkView

    api, events, _ = _unlocked(tmp_path)
    api._chunks = {"A.7z.001": _ChunkView("A.7z.001", 1000, "h"), "A.7z.002": _ChunkView("A.7z.002", 3000, "h")}
    api._on_upload_event("file_start", "A.7z.001", 1, 3)
    api._on_upload_chunk_progress("A.7z.001", 48.5)
    api._on_upload_event("file_sent", "A.7z.002", 2, 3)
    api._on_upload_event("file_sent", "A.staging.json", 3, 3)  # not a chunk: ignored
    chunks = {c["name"]: c for c in api.get_state()["backup"]["chunks"]}
    assert chunks["A.7z.001"]["state"] == "uploading"
    assert chunks["A.7z.001"]["progress"] == 48.5
    assert chunks["A.7z.002"]["state"] == "confirmed"
    assert chunks["A.7z.002"]["progress"] == 100.0

    # Overall confirmed progress is byte-weighted (3000 / 4000 = 75%), not chunk count (50%)
    api._sync_chunk_views_from_confirmed({"A.7z.002"}, reset_missing=False)
    assert api.get_state()["backup"]["uploadProgress"] == 75.0


def test_open_external_only_allows_discord(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr("disbott.web_api.webbrowser.open", opened.append)
    api, _events, _ = _unlocked(tmp_path)
    assert api.open_external("https://evil.example.com/")["ok"] is False
    assert api.open_external("https://discord.com/channels/1/2")["ok"] is True
    assert opened == ["https://discord.com/channels/1/2"]


def test_bridge_exposes_no_public_internals(tmp_path: Path) -> None:
    """pywebview exposes every public attribute to the page, so internals must stay private."""
    api, _events, _ = _unlocked(tmp_path)
    public_attrs = [k for k in vars(api) if not k.startswith("_")]
    assert public_attrs == []


def test_answer_unblocks_a_waiting_question(tmp_path: Path) -> None:
    import threading

    api, events, _ = _unlocked(tmp_path)
    box: dict[str, bool] = {}
    t = threading.Thread(target=lambda: box.setdefault("v", api._ask("Q", "Continue?")))
    t.start()
    _wait_for(lambda: any(e.get("type") == "confirm" for e in events))
    confirm = next(e for e in events if e.get("type") == "confirm")
    api.answer(confirm["id"], True)
    t.join(2)
    assert box["v"] is True


def test_event_batches_keep_only_latest_state_per_slice() -> None:
    batch = [
        {"type": "state", "state": {"backup": {"p": 1}}},
        {"type": "log", "entry": {"id": 1}},
        {"type": "state", "state": {"backup": {"p": 2}}},
        {"type": "state", "state": {"health": {}}},
    ]
    assert _coalesce(batch) == [
        {"type": "log", "entry": {"id": 1}},
        {"type": "state", "state": {"backup": {"p": 2}}},
        {"type": "state", "state": {"health": {}}},
    ]


def test_archives_state_reports_file_vs_folder_and_dir_sha256(tmp_path: Path) -> None:
    from disbott.hashing import compute_directory_sha256
    from disbott.models import StagingChunk, StagingManifest

    folder = tmp_path / "my_folder"
    folder.mkdir()
    (folder / "b.txt").write_text("bravo", encoding="utf-8")
    (folder / "a.txt").write_text("alpha", encoding="utf-8")
    h1 = compute_directory_sha256(folder)
    h2 = compute_directory_sha256(folder)
    assert len(h1) == 64 and h1 == h2

    api, _events, _ = _unlocked(tmp_path)
    cfg = AppConfig.load(tmp_path)
    store = ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json")
    store.register_staging_manifest(
        StagingManifest(
            archive_name="FolderArc",
            archive_filename="FolderArc.7z",
            original_name="my_folder",
            original_size=10,
            original_sha256=h1,
            is_directory=True,
            chunk_size_mb=950,
            total_chunks=1,
            bitwarden_item_name="FolderArc.7z",
            bitwarden_item_id="bw-f1",
            staging_dir=str(tmp_path),
            chunks=[StagingChunk(1, "FolderArc.7z.001", 10, "a" * 64)],
        ),
        guild_id="111",
        channel_id="333",
    )
    store.register_staging_manifest(
        StagingManifest(
            archive_name="FileArc",
            archive_filename="FileArc.7z",
            original_name="doc.txt",
            original_size=5,
            original_sha256="b" * 64,
            is_directory=False,
            chunk_size_mb=950,
            total_chunks=1,
            bitwarden_item_name="FileArc.7z",
            bitwarden_item_id="bw-f2",
            staging_dir=str(tmp_path),
            chunks=[StagingChunk(1, "FileArc.7z.001", 5, "c" * 64)],
        ),
        guild_id="111",
        channel_id="334",
    )
    store.record_uploaded_attachment(
        filename="FolderArc.7z.001",
        size=6,
        message_id="m1",
        channel_id="333",
        guild_id="111",
        attachment_url="https://cdn.example/f1",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    rows = {r["name"]: r for r in api.get_state()["archives"]}
    assert rows["FolderArc"]["sourceKind"] == "folder"
    assert rows["FolderArc"]["originalSizeBytes"] == 10
    assert rows["FolderArc"]["compressedSizeBytes"] == 6
    assert rows["FileArc"]["sourceKind"] == "file"
    assert rows["FileArc"]["originalSizeBytes"] == 5
    assert rows["FileArc"]["compressedSizeBytes"] == 0


def test_start_upload_requires_and_autostarts_bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from disbott import web_api
    from disbott.models import StagingChunk, StagingManifest

    api, _events, _ = _unlocked(tmp_path)
    cfg = AppConfig.load(tmp_path)
    cfg.discord_bot_token = "tok"
    cfg.discord_guild_id = "111"
    cfg.discord_channel_id = "222"
    cfg.save()
    api._config = cfg

    stage_dir = cfg.resolved_staging_dir() / "Arc"
    stage_dir.mkdir(parents=True, exist_ok=True)
    chunk_path = stage_dir / "Arc.7z.001"
    chunk_path.write_bytes(b"data")
    m = StagingManifest(
        archive_name="Arc",
        archive_filename="Arc.7z",
        original_name="doc.txt",
        original_size=4,
        original_sha256="a" * 64,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name="Arc.7z",
        bitwarden_item_id="bw-1",
        staging_dir=str(stage_dir),
        chunks=[StagingChunk(1, "Arc.7z.001", 4, "b" * 64)],
    )
    mp = stage_dir / "Arc.staging.json"
    m.save(mp)
    api._manifest, api._manifest_path = m, mp

    started = {"called": False}

    class _FakeBot:
        state = "STOPPED"
        last_error = None
        is_active = False

        def start(self, *_a: Any, **_kw: Any) -> None:
            started["called"] = True
            self.state = "RUNNING"
            self.is_active = True

        def stop(self, **_kw: Any) -> bool:
            return True

        def call_with_store(self, _fn: Any) -> tuple[bool, Any]:
            return False, None

    api._bot = _FakeBot()  # type: ignore[assignment]
    monkeypatch.setattr(api._browser, "run_upload", lambda *a, **kw: setattr(a[0], "stopped_by_user", True) or a[0].done_event.set())
    res = api.start_upload()
    assert res["ok"] is True
    assert started["called"] is True


def _uploaded_backup(tmp_path: Path, api: DisbottWebApi, name: str = "DoneArc") -> tuple[Any, Path, Path]:
    """A staged backup that the tracker already lists as complete. Its one chunk holds b"data"."""
    import hashlib

    from disbott.bot.tracker import ArchiveTrackerStore
    from disbott.models import StagingChunk, StagingManifest

    cfg = AppConfig.load(tmp_path)
    cfg.discord_bot_token = "tok"
    cfg.discord_channel_id = "222"
    cfg.trusted_uploader_ids = [TRUSTED_ID]
    api._config = cfg
    stage_dir = cfg.resolved_staging_dir() / name
    stage_dir.mkdir(parents=True, exist_ok=True)
    (stage_dir / f"{name}.7z.001").write_bytes(b"data")
    m = StagingManifest(
        archive_name=name,
        archive_filename=f"{name}.7z",
        original_name="done.txt",
        original_size=4,
        original_sha256="a" * 64,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name=f"{name}.7z",
        bitwarden_item_id="bw-done",
        staging_dir=str(stage_dir),
        chunks=[StagingChunk(1, f"{name}.7z.001", 4, hashlib.sha256(b"data").hexdigest())],
    )
    mp = stage_dir / f"{name}.staging.json"
    m.save(mp)
    store = ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json")
    store.register_staging_manifest(m, guild_id="111", channel_id="555")
    store.record_uploaded_attachment(
        filename=f"{name}.7z.001",
        size=4,
        message_id="9001",
        channel_id="555",
        guild_id="111",
        attachment_url=f"https://cdn.discordapp.com/attachments/555/9001/{name}.7z.001",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    return m, mp, stage_dir


def test_drawing_the_page_never_deletes_staging(tmp_path: Path, fake_discord: Any) -> None:
    api, _events, _ = _unlocked(tmp_path)
    _m, _mp, stage_dir = _uploaded_backup(tmp_path, api)
    fake_discord.add_file("555", "9001", "DoneArc.7z.001", b"data")
    state = api.get_state()
    assert [p["name"] for p in state["backup"]["pending"]] == ["DoneArc"]
    assert stage_dir.exists()
    assert fake_discord.downloads == []


def test_verify_and_clean_compares_content_then_removes_staging(tmp_path: Path, fake_discord: Any) -> None:
    from disbott.bot.tracker import ArchiveTrackerStore

    api, events, _ = _unlocked(tmp_path)
    m, mp, stage_dir = _uploaded_backup(tmp_path, api)
    api._load_manifest(m, mp)

    # Same name and size, other bytes: the files stay and the user is told.
    fake_discord.add_file("555", "9001", "DoneArc.7z.001", b"junk")
    assert api.verify_and_clean()["ok"] is True
    _wait_for(lambda: not api._busy)
    assert stage_dir.exists() and api._manifest is m
    _wait_for(lambda: any("not the file staged on this PC" in str(e) for e in events))

    fake_discord.add_file("555", "9001", "DoneArc.7z.001", b"data")
    assert api.verify_and_clean()["ok"] is True
    _wait_for(lambda: not api._busy)
    assert not stage_dir.exists()
    assert api._step == "source" and api._manifest is None
    entry = ArchiveTrackerStore(api._config.resolved_bot_data_dir() / "tracker_state.json").get_archive("DoneArc")
    assert entry is not None and entry.recorded_chunks["1"]["sha256"] == m.chunks[0].sha256


def test_verify_can_be_cancelled_and_blocks_other_steps(tmp_path: Path, fake_discord: Any) -> None:
    import threading

    api, _events, _ = _unlocked(tmp_path)
    m, mp, stage_dir = _uploaded_backup(tmp_path, api)
    api._load_manifest(m, mp)
    fake_discord.add_file("555", "9001", "DoneArc.7z.001", b"data")
    started, release = threading.Event(), threading.Event()

    def hold() -> None:
        started.set()
        release.wait(5)

    fake_discord.on_download = hold
    assert api.verify_and_clean()["ok"] is True
    assert started.wait(5)
    assert api.get_state()["backup"]["verifying"] is True
    assert api.verify_and_clean()["ok"] is False  # one at a time
    assert api.cancel_verify()["ok"] is True
    release.set()
    _wait_for(lambda: not api._busy)
    assert stage_dir.exists() and api._manifest is m
    assert api.get_state()["backup"]["verifying"] is False


def test_content_check_survives_the_app_lock(tmp_path: Path, fake_discord: Any) -> None:
    """A check of a large backup outlasts the idle lock; it must still finish and save its result sealed."""
    import threading

    from disbott.bot.tracker import ArchiveTrackerStore

    api, _events, _ = _unlocked(tmp_path)
    m, mp, stage_dir = _uploaded_backup(tmp_path, api)
    api._config.save()
    api._load_manifest(m, mp)
    fake_discord.add_file("555", "9001", "DoneArc.7z.001", b"data")
    started, release = threading.Event(), threading.Event()

    def hold() -> None:
        started.set()
        release.wait(5)

    fake_discord.on_download = hold
    assert api.verify_and_clean()["ok"] is True
    assert started.wait(5)
    assert api.start_upload()["ok"] is False  # its files are about to be removed
    assert api.lock()["ok"] is True
    release.set()
    _wait_for(lambda: not api._busy)
    assert not stage_dir.exists()

    assert api.auth_submit(PASSWORD, "", 15)["ok"] is True
    entry = ArchiveTrackerStore(api._config.resolved_bot_data_dir() / "tracker_state.json").get_archive("DoneArc")
    assert entry is not None and entry.recorded_chunks["1"]["sha256"] == m.chunks[0].sha256


def test_multi_folder_selection_names_archive_from_parent_and_children(tmp_path: Path) -> None:
    from disbott.staging import derive_multi_folder_display_name

    dock = tmp_path / "Dock"
    boat = dock / "Boat"
    yot = dock / "Yot"
    jetski = dock / "JetSki"
    for d, data in ((boat, b"12345"), (yot, b"1234567"), (jetski, b"1234567890")):
        d.mkdir(parents=True)
        (d / "item.bin").write_bytes(data)

    assert derive_multi_folder_display_name([boat, yot]) == "Dock - Boat & Yot"

    api, _events, _ = _unlocked(tmp_path)
    assert api.set_source(str(dock))["ok"] is True
    b_state = api.get_state()["backup"]
    assert [sf["name"] for sf in b_state["subfolders"]] == ["Boat", "JetSki", "Yot"]

    assert api.set_subfolders([str(boat), str(yot)])["ok"] is True
    b_state = api.get_state()["backup"]
    assert b_state["sourcePath"] == "Dock - Boat & Yot"
    assert b_state["archiveName"] == "Dock_-_Boat_Yot"
    assert b_state["sourceSizeBytes"] == 12
    assert b_state["sourcePaths"] == [str(boat), str(yot)]


def test_restart_upload_and_start_over_during_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from disbott.models import StagingChunk, StagingManifest

    api, _events, _ = _unlocked(tmp_path)
    cfg = AppConfig.load(tmp_path)
    cfg.discord_bot_token = "tok"
    cfg.discord_guild_id = "111"
    cfg.discord_channel_id = "222"
    cfg.save()
    api._config = cfg

    stage_dir = cfg.resolved_staging_dir() / "RestartArc"
    stage_dir.mkdir(parents=True, exist_ok=True)
    (stage_dir / "RestartArc.7z.001").write_bytes(b"data")
    m = StagingManifest(
        archive_name="RestartArc",
        archive_filename="RestartArc.7z",
        original_name="restart.txt",
        original_size=4,
        original_sha256="a" * 64,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name="RestartArc.7z",
        bitwarden_item_id="bw-r1",
        staging_dir=str(stage_dir),
        chunks=[StagingChunk(1, "RestartArc.7z.001", 4, "b" * 64)],
    )
    mp = stage_dir / "RestartArc.staging.json"
    m.save(mp)
    assert api.resume_staged(str(mp))["ok"] is True

    class _FakeBot:
        state = "RUNNING"
        last_error = None
        is_active = True

        def start(self, *_a: Any, **_kw: Any) -> None:
            pass

        def stop(self, **_kw: Any) -> bool:
            return True

        def call_with_store(self, _fn: Any) -> tuple[bool, Any]:
            return False, None

    api._bot = _FakeBot()  # type: ignore[assignment]
    runs = {"count": 0}

    seen_skip: list[bool] = []

    def fake_run_upload(server: Any, *_a: Any, **_kw: Any) -> None:
        runs["count"] += 1
        seen_skip.append(server.skip_uploaded)
        server.stopped_by_user = True
        server.done_event.set()

    monkeypatch.setattr(api._browser, "run_upload", fake_run_upload)
    api._chunks["RestartArc.7z.001"].state = "confirmed"
    assert api.restart_upload()["ok"] is True
    if api._upload_thread is not None:
        api._upload_thread.join(timeout=2.0)
    assert runs["count"] == 1
    assert seen_skip == [False]
    assert api._chunks["RestartArc.7z.001"].state == "staged"
    assert (stage_dir / "RestartArc.7z.001").is_file()
    assert mp.is_file()

    assert api.reset_backup()["ok"] is True
    assert api._step == "source"
    assert api._manifest is None


def test_bot_confirm_matches_discord_stripped_parens_and_ignores_restart_baseline(tmp_path: Path) -> None:
    import requests
    from disbott.bot.tracker import ArchiveTrackerStore
    from disbott.models import StagingChunk, StagingManifest
    from disbott.uploader import LocalUploadServer

    stage_dir = tmp_path / "staging" / "Pentum_(Test)"
    stage_dir.mkdir(parents=True)
    (stage_dir / "Pentum_(Test).7z.001").write_bytes(b"data")
    m = StagingManifest(
        archive_name="Pentum_(Test)",
        archive_filename="Pentum_(Test).7z",
        original_name="Pentum (Test)",
        original_size=4,
        original_sha256="a" * 64,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name="Pentum_(Test).7z",
        bitwarden_item_id="bw-p1",
        staging_dir=str(stage_dir),
        chunks=[StagingChunk(1, "Pentum_(Test).7z.001", 4, "b" * 64)],
    )
    mp = stage_dir / "Pentum_(Test).staging.json"
    m.save(mp)

    bot_data = tmp_path / "bot_data"
    bot_data.mkdir()
    store = ArchiveTrackerStore(bot_data / "tracker_state.json")
    # Discord CDN stripped '(' and ')' when recording the chunk
    store.record_uploaded_attachment(
        filename="Pentum_Test.7z.001",
        size=4,
        message_id="1001",
        channel_id="222",
        guild_id="111",
        attachment_url="https://cdn.discordapp.com/attachments/222/1001/Pentum_Test.7z.001",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    # Ingesting the manifest with parens links into the same tracker entry
    assert store.ingest_staging_manifest(m, guild_id="111", channel_id="222", author_id=TRUSTED_ID, trusted_ids={TRUSTED_ID}) == "registered"

    # Restart mode (skip_uploaded=False) snapshots the old baseline so /bot-confirm waits for new uploads
    srv = LocalUploadServer(m, mp, bot_data_dir=bot_data, skip_uploaded=False)
    port = srv.start()
    try:
        headers = {"Origin": "https://discord.com", "X-Disbott-Token": srv.token}
        r1 = requests.get(
            f"http://127.0.0.1:{port}/bot-confirm?filename=Pentum_(Test).7z.001",
            headers=headers,
            timeout=5,
        )
        assert r1.status_code == 200
        assert r1.json()["confirmed"] is False

        # New upload arrives with a new message ID
        store2 = ArchiveTrackerStore(bot_data / "tracker_state.json")
        store2.record_uploaded_attachment(
            filename="Pentum_Test.7z.001",
            size=4,
            message_id="1002",
            channel_id="333",
            guild_id="111",
            attachment_url="https://cdn.discordapp.com/attachments/333/1002/Pentum_Test.7z.001",
            author_id=TRUSTED_ID,
            trusted_ids={TRUSTED_ID},
        )
        r2 = requests.get(
            f"http://127.0.0.1:{port}/bot-confirm?filename=Pentum_(Test).7z.001",
            headers=headers,
            timeout=5,
        )
        assert r2.status_code == 200
        assert r2.json()["confirmed"] is True
    finally:
        srv.stop()


def test_delete_archive_removes_tracker_entry(tmp_path: Path) -> None:
    from disbott.bot.tracker import ArchiveTrackerStore

    api, events, _ = _unlocked(tmp_path)
    cfg = AppConfig.load(tmp_path)
    api._config = cfg

    store = ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json")
    store.register_total_chunks("OldBackup_(1)", 2, guild_id="111", channel_id="222")
    assert any(a["name"] == "OldBackup_(1)" for a in api._archives_state())

    res = api.delete_archive("OldBackup_(1)")
    assert res["ok"] is True
    assert api._archives_state() == []
    assert ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json").archives == {}

    missing_res = api.delete_archive("DoesNotExist")
    assert missing_res["ok"] is False


def test_purge_archive_everywhere_deletes_discord_messages_thread_and_entry(tmp_path: Path, monkeypatch: Any) -> None:
    from disbott.bot.tracker import ArchiveTrackerStore

    api, events, _ = _unlocked(tmp_path)
    cfg = AppConfig.load(tmp_path)
    cfg.discord_bot_token = "tok"
    cfg.discord_channel_id = "222"
    cfg.trusted_uploader_ids = [TRUSTED_ID]
    api._config = cfg

    store = ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json")
    store.register_total_chunks("PurgeMe", 3, guild_id="111", channel_id="555")
    for idx, (mid, cid, author) in enumerate(
        [("9001", "555", TRUSTED_ID), ("9002", "555", "666000000000000002"), ("9003", "888", TRUSTED_ID)], start=1
    ):
        store.record_uploaded_attachment(
            filename=f"PurgeMe.7z.00{idx}",
            size=100,
            message_id=mid,
            channel_id=cid,
            guild_id="111",
            attachment_url=f"https://cdn.discordapp.com/attachments/{cid}/{mid}/PurgeMe.7z.00{idx}",
            author_id=author,
            trusted_ids={author},  # the untrusted one was recorded before the allowlist existed
        )

    # 555 is a thread in the configured forum (222) that the trusted user started; 888 is elsewhere.
    channels = {
        "555": {"id": "555", "type": 11, "parent_id": "222", "owner_id": TRUSTED_ID},
        "888": {"id": "888", "type": 11, "parent_id": "999", "owner_id": TRUSTED_ID},
    }
    messages = {
        ("555", "9001"): {"id": "9001", "author": {"id": TRUSTED_ID}, "attachments": [{"filename": "PurgeMe.7z.001"}]},
        ("555", "9002"): {"id": "9002", "author": {"id": "666000000000000002"}, "attachments": [{"filename": "PurgeMe.7z.002"}]},
        ("888", "9003"): {"id": "9003", "author": {"id": TRUSTED_ID}, "attachments": [{"filename": "PurgeMe.7z.003"}]},
    }
    deleted: dict[str, Any] = {"msgs": [], "threads": []}
    monkeypatch.setattr("disbott.web_api.DiscordRestClient.verify_channel_access", lambda _s, c: channels[c])
    monkeypatch.setattr("disbott.web_api.DiscordRestClient.get_message", lambda _s, c, m: messages[(c, m)])
    monkeypatch.setattr("disbott.web_api.DiscordRestClient.get_bot_user", lambda _s: {"id": "777", "bot": True})
    # The bot's own status post does not count as somebody else's message.
    thread_msgs = [messages[("555", "9001")], {"id": "1", "author": {"id": "777", "bot": True}, "attachments": []}]
    monkeypatch.setattr(
        "disbott.web_api.DiscordRestClient.iter_channel_messages", lambda _s, _c, **_kw: iter(thread_msgs)
    )
    monkeypatch.setattr("disbott.web_api.DiscordRestClient.delete_message", lambda _s, c, m: deleted["msgs"].append((c, m)) or True)
    monkeypatch.setattr("disbott.web_api.DiscordRestClient.delete_channel_or_thread", lambda _s, c: deleted["threads"].append(c) or True)

    res = api.purge_archive_everywhere("PurgeMe")
    assert res["ok"] is True

    _wait_for(lambda: any(e.get("type") == "confirm" for e in events))
    confirm = next(e for e in events if e.get("type") == "confirm")
    assert "1 file message(s) and the forum post" in confirm["message"]
    assert "2 item(s) will be left alone" in confirm["message"]
    api.answer(confirm["id"], True)

    _wait_for(lambda: not api._archives_state())
    # Only the trusted message inside the configured forum is deleted, plus the trusted thread.
    assert deleted["msgs"] == [("555", "9001")]
    assert deleted["threads"] == ["555"]


def _purgeable(tmp_path: Path, api: DisbottWebApi, fake: Any, monkeypatch: Any) -> list[tuple[str, ...]]:
    """One uploaded chunk in thread 555; returns the list that records deletions."""
    _uploaded_backup(tmp_path, api, "PurgeMe")
    fake.add_file("555", "9001", "PurgeMe.7z.001", b"data")
    deleted: list[tuple[str, ...]] = []
    client = "disbott.web_api.DiscordRestClient"
    monkeypatch.setattr(f"{client}.get_bot_user", lambda _s: {"id": "777", "bot": True})
    monkeypatch.setattr(
        f"{client}.iter_channel_messages",
        lambda _s, c, **_kw: iter([m for (cid, _mid), m in fake.messages.items() if cid == c]),
    )
    monkeypatch.setattr(f"{client}.delete_message", lambda _s, c, m: deleted.append((c, m)) or True)
    monkeypatch.setattr(f"{client}.delete_channel_or_thread", lambda _s, c: deleted.append((c,)) or True)
    return deleted


def _confirm(api: DisbottWebApi, events: list[dict[str, Any]]) -> dict[str, Any]:
    _wait_for(lambda: any(e.get("type") == "confirm" for e in events))
    confirm = next(e for e in events if e.get("type") == "confirm")
    api.answer(confirm["id"], True)
    return confirm


def test_purge_keeps_a_thread_that_holds_someone_elses_post(tmp_path: Path, monkeypatch: Any, fake_discord: Any) -> None:
    api, events, _ = _unlocked(tmp_path)
    deleted = _purgeable(tmp_path, api, fake_discord, monkeypatch)
    fake_discord.messages[("555", "9050")] = {"id": "9050", "author": {"id": "666000000000000002"}, "attachments": []}
    assert api.purge_archive_everywhere("PurgeMe")["ok"] is True
    assert "forum post" not in _confirm(api, events)["message"]
    _wait_for(lambda: not api._archives_state())
    assert deleted == [("555", "9001")]


def test_purge_stops_on_network_errors_and_keeps_the_tracker_entry(
    tmp_path: Path, monkeypatch: Any, fake_discord: Any
) -> None:
    api, events, _ = _unlocked(tmp_path)
    deleted = _purgeable(tmp_path, api, fake_discord, monkeypatch)

    # Discord unreachable while checking: nothing is asked, nothing is deleted.
    fake_discord.offline = True
    assert api.purge_archive_everywhere("PurgeMe")["ok"] is True
    _wait_for(lambda: any("Something went wrong" in str(e) for e in events))
    assert not any(e.get("type") == "confirm" for e in events)
    assert deleted == [] and [a["name"] for a in api._archives_state()] == ["PurgeMe"]

    # A delete that fails keeps the entry, so the purge can be repeated.
    fake_discord.offline = False

    def refuse(_s: Any, _c: str, _m: str) -> bool:
        raise RuntimeError("HTTP 500")

    monkeypatch.setattr("disbott.web_api.DiscordRestClient.delete_message", refuse)
    assert api.purge_archive_everywhere("PurgeMe")["ok"] is True
    _confirm(api, events)
    _wait_for(lambda: any("could not be deleted" in str(e) for e in events))
    assert deleted == [] and [a["name"] for a in api._archives_state()] == ["PurgeMe"]


def test_purge_archive_everywhere_refuses_without_trusted_uploaders(tmp_path: Path, monkeypatch: Any) -> None:
    from disbott.bot.tracker import ArchiveTrackerStore

    api, _events, _ = _unlocked(tmp_path)
    cfg = AppConfig.load(tmp_path)
    cfg.discord_bot_token = "tok"
    cfg.discord_channel_id = "222"
    api._config = cfg
    store = ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json")
    store.register_total_chunks("PurgeMe", 1, guild_id="111", channel_id="555")

    called: list[Any] = []
    monkeypatch.setattr("disbott.web_api.DiscordRestClient.delete_message", lambda *a: called.append(a) or True)
    res = api.purge_archive_everywhere("PurgeMe")
    assert res["ok"] is False and res.get("needs") == "settings"
    assert called == []


def test_purge_archive_everywhere_cancel_deletes_nothing(tmp_path: Path, monkeypatch: Any) -> None:
    from disbott.bot.tracker import ArchiveTrackerStore

    api, events, _ = _unlocked(tmp_path)
    cfg = AppConfig.load(tmp_path)
    cfg.discord_bot_token = "tok"
    cfg.discord_channel_id = "222"
    cfg.trusted_uploader_ids = [TRUSTED_ID]
    api._config = cfg
    store = ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json")
    store.register_total_chunks("Keep", 1, guild_id="111", channel_id="555")
    monkeypatch.setattr(
        "disbott.web_api.DiscordRestClient.verify_channel_access",
        lambda _s, c: {"id": c, "parent_id": "222", "owner_id": TRUSTED_ID},
    )
    monkeypatch.setattr("disbott.web_api.DiscordRestClient.get_bot_user", lambda _s: {"id": "777"})
    monkeypatch.setattr("disbott.web_api.DiscordRestClient.iter_channel_messages", lambda _s, _c, **_kw: iter([]))
    called: list[Any] = []
    monkeypatch.setattr("disbott.web_api.DiscordRestClient.delete_channel_or_thread", lambda *a: called.append(a) or True)

    assert api.purge_archive_everywhere("Keep")["ok"] is True
    _wait_for(lambda: any(e.get("type") == "confirm" for e in events))
    confirm = next(e for e in events if e.get("type") == "confirm")
    api.answer(confirm["id"], False)
    _wait_for(lambda: any("Cancelled deleting" in str(e) for e in events))
    assert called == []
    assert [a["name"] for a in api._archives_state()] == ["Keep"]


def test_start_upload_syncs_live_discord_files_and_skips_already_live_chunks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from disbott.models import StagingChunk, StagingManifest

    api, _events, _ = _unlocked(tmp_path)
    cfg = AppConfig.load(tmp_path)
    cfg.discord_bot_token = "tok"
    cfg.discord_guild_id = "111"
    cfg.discord_channel_id = "222"
    cfg.discord_channel_url = "https://discord.com/channels/111/222"
    cfg.trusted_uploader_ids = [TRUSTED_ID]
    cfg.save()
    api._config = cfg

    stage_dir = cfg.resolved_staging_dir() / "Pentum_(Sync)"
    stage_dir.mkdir(parents=True, exist_ok=True)
    (stage_dir / "Pentum_(Sync).7z.001").write_bytes(b"aaaa")
    (stage_dir / "Pentum_(Sync).7z.002").write_bytes(b"bbbb")
    m = StagingManifest(
        archive_name="Pentum_(Sync)",
        archive_filename="Pentum_(Sync).7z",
        original_name="Pentum (Sync)",
        original_size=8,
        original_sha256="a" * 64,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=2,
        bitwarden_item_name="Pentum_(Sync).7z",
        bitwarden_item_id="bw-sync-1",
        staging_dir=str(stage_dir),
        chunks=[
            StagingChunk(1, "Pentum_(Sync).7z.001", 4, "b" * 64),
            StagingChunk(2, "Pentum_(Sync).7z.002", 4, "c" * 64),
        ],
    )
    mp = stage_dir / "Pentum_(Sync).staging.json"
    m.save(mp)
    assert api.resume_staged(str(mp))["ok"] is True

    # Stale tracker falsely thinks chunk 2 is uploaded and doesn't know chunk 1 is live
    store = ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json")
    store.register_staging_manifest(m, guild_id="111", channel_id="777")
    store.record_uploaded_attachment(
        filename="Pentum_Sync.7z.002",
        size=4,
        message_id="msg-stale-2",
        channel_id="777",
        guild_id="111",
        attachment_url="https://cdn.discordapp.com/attachments/777/msg-stale-2/Pentum_Sync.7z.002",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )

    class _FakeBot:
        state = "RUNNING"
        last_error = None
        is_active = True

        def start(self, *_a: Any, **_kw: Any) -> None:
            pass

        def stop(self, **_kw: Any) -> bool:
            return True

        def call_with_store(self, fn: Any) -> tuple[bool, Any]:
            return True, fn(ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json"))

    api._bot = _FakeBot()  # type: ignore[assignment]

    # Live Discord thread 777 has .staging.json and .001 (stripped parens), while .002 was deleted
    monkeypatch.setattr(
        "disbott.scan.DiscordRestClient.verify_forum_channel_access",
        lambda _s, cid: {"id": cid, "type": 15, "guild_id": "111"},
    )
    monkeypatch.setattr(
        "disbott.scan.DiscordRestClient.verify_channel_access",
        lambda _s, cid: {"id": cid, "type": 11, "guild_id": "111"},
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
                    "id": "msg-live-1",
                    "timestamp": "2026-12-06T12:00:00Z",
                    "author": {"id": TRUSTED_ID},
                    "attachments": [
                        {
                            "filename": "Pentum_Sync.7z.001",
                            "size": 4,
                            "url": "https://cdn.discordapp.com/attachments/777/msg-live-1/Pentum_Sync.7z.001",
                        }
                    ],
                },
                {
                    "id": "msg-live-0",
                    "timestamp": "2026-12-06T11:59:00Z",
                    "author": {"id": TRUSTED_ID},
                    "attachments": [
                        {
                            "filename": "Pentum_Sync.staging.json",
                            "size": mp.stat().st_size,
                            "url": "https://cdn.discordapp.com/attachments/777/msg-live-0/Pentum_Sync.staging.json",
                        }
                    ],
                },
            ]
            if cid == "777"
            else []
        ),
    )

    seen_manifest_flags: list[tuple[str, bool]] = []

    def fake_run_upload(server: Any, *_a: Any, **_kw: Any) -> None:
        import requests

        hdrs = {"Origin": "https://discord.com", "X-Disbott-Token": server.token}
        body = requests.get(
            f"http://127.0.0.1:{server.port}/manifest",
            headers=hdrs,
            timeout=5,
        ).json()
        for f in body["files"]:
            seen_manifest_flags.append((f["name"], f["already_uploaded"]))
        server.stopped_by_user = True
        server.done_event.set()

    monkeypatch.setattr(api._browser, "run_upload", fake_run_upload)
    assert api.start_upload()["ok"] is True
    if api._upload_thread is not None:
        api._upload_thread.join(timeout=5.0)

    # .staging.json and .001 are already live on Discord; deleted .002 is NOT skipped
    assert seen_manifest_flags == [
        ("Pentum_(Sync).staging.json", True),
        ("Pentum_(Sync).7z.001", True),
        ("Pentum_(Sync).7z.002", False),
    ]
    chunks = {c["name"]: c["state"] for c in api.get_state()["backup"]["chunks"]}
    assert chunks["Pentum_(Sync).7z.001"] == "confirmed"
    assert chunks["Pentum_(Sync).7z.002"] == "staged"


def test_open_external_rejects_embedded_discord_url_and_lock_clears_transient_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[str] = []
    monkeypatch.setattr("disbott.web_api.webbrowser.open", opened.append)
    api, _events, _ = _unlocked(tmp_path)

    # Embedded Discord URL inside untrusted URL must be rejected
    assert api.open_external("https://evil.example/?next=https://discord.com/channels/1/2")["ok"] is False
    assert api.open_external("file:///C:/Windows/win.ini#https://discord.com/channels/1/2")["ok"] is False
    assert opened == []

    # Populate transient sensitive state, then lock
    src = tmp_path / "SecretDocs"
    src.mkdir()
    (src / "tax.pdf").write_bytes(b"123")
    assert api.set_source(str(src))["ok"] is True
    api._restore_dir = str(tmp_path / "restore_custom")
    api._scan_reconcile = [{"name": "SecretDocs"}]
    api._forum_name = "private-forum"

    api.lock("Locked for test")
    assert api._sources == []
    assert api._archive_name == ""
    assert api._restore_dir == ""
    assert api._scan_reconcile == []
    assert api._forum_name is None


def test_settings_mode_and_export_persist_across_relaunch(tmp_path: Path) -> None:
    """Settings parity, upload guard and Export Index."""
    api, _events, _ = _unlocked(tmp_path)

    # Nothing staged -> upload refuses instead of starting a browser
    res = api.start_upload()
    assert res["ok"] is False and "Nothing is staged" in res["error"]

    # Bitwarden entry format: live preview fills every placeholder, then the template persists
    preview = api.bitwarden_preview("DissBot - {datetime} - {original_name} - {encrypted_name}")
    assert "{" not in preview and "Vacation Videos" in preview and "Vacation_Videos.7z" in preview
    assert api.update_settings({"bitwardenItemFormat": "Backup - {date} - {original_name}", "passwordLength": 48})["ok"]

    # Advanced mode persists to config.json
    assert api.get_state()["advanced"] is False
    assert api.set_advanced(True)["ok"]
    assert api.get_state()["advanced"] is True

    # Export Index writes <name>.index.json for a tracked archive and fails cleanly for unknown names
    store = ArchiveTrackerStore(tmp_path / "bot_data" / "tracker_state.json")
    store.register_total_chunks("Alpha", 1, guild_id="111", channel_id="222")
    store.record_uploaded_attachment(
        filename="Alpha.7z.001",
        size=10,
        message_id="9001",
        channel_id="222",
        guild_id="111",
        attachment_url="https://cdn.discordapp.com/attachments/222/9001/Alpha.7z.001",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    res = api.export_index("Alpha")
    assert res["ok"], res
    assert Path(res["path"]) == tmp_path / "bot_data" / "indexes" / "Alpha.index.json"
    assert Path(res["path"]).is_file()
    assert api.export_index("Nope")["ok"] is False
    api.lock()

    # Re-launch: everything above is restored
    api2, _events2, _ = _make(tmp_path)
    assert api2.auth_submit(PASSWORD)["ok"]
    state = api2.get_state()
    assert state["advanced"] is True
    assert state["settings"]["passwordLength"] == 48
    assert state["settings"]["bitwardenItemFormat"] == "Backup - {date} - {original_name}"
    api2.lock()
