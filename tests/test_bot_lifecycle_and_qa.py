"""Deep QA tests for BotRunner lifecycle, Stop button, embed bounds, delete events, and Bitwarden ID lookup."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from disbott.bitwarden import BitwardenClient
from disbott.bot.discord_bot import _build_status_embed
from disbott.bot.runner import BotRunner
from disbott.bot.tracker import ArchiveTrackerStore
from disbott.config import AppConfig
from disbott.exceptions import DisbottError
from disbott.models import StagingChunk, StagingManifest
from disbott.preflight import run_preflight_checks
from disbott.staging import sanitize_archive_name
from disbott.web_api import DisbottWebApi

TRUSTED_ID = "555000000000000001"


def _unlocked_web_api(tmp_path: Path) -> DisbottWebApi:
    api = DisbottWebApi(
        tmp_path,
        emit=lambda _e: None,
        dialogs=None,  # type: ignore[arg-type]
        open_path=lambda _p: None,
        start_security_thread=False,
    )
    assert api.auth_submit("TestPass!2026", "TestPass!2026", 15)["ok"] is True
    return api


class _FakeAsyncDiscordClient:
    """Simulates discord.Client start/close behavior inside BotRunner's event loop."""

    def __init__(self, *, fail_exc: Exception | None = None) -> None:
        self.fail_exc = fail_exc
        self._closed = False
        self._stop_event: asyncio.Event | None = None
        self.close_called = False

    async def __aenter__(self) -> "_FakeAsyncDiscordClient":
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    def is_closed(self) -> bool:
        return self._closed

    async def start(self, _token: str, reconnect: bool = True) -> None:  # noqa: ARG002
        self._stop_event = asyncio.Event()
        if self.fail_exc is not None:
            raise self.fail_exc
        await self._stop_event.wait()

    async def close(self) -> None:
        self.close_called = True
        self._closed = True
        if self._stop_event is not None:
            self._stop_event.set()


def test_bot_runner_start_stop_and_pid_lock(tmp_path: Path) -> None:
    cfg = AppConfig(base_dir=tmp_path, discord_bot_token="FakeToken_1234567890")
    runner = BotRunner()
    states: list[str] = []
    logs: list[str] = []
    created_clients: list[_FakeAsyncDiscordClient] = []

    def factory(_cfg: AppConfig) -> _FakeAsyncDiscordClient:
        cli = _FakeAsyncDiscordClient()
        created_clients.append(cli)
        # Simulate on_ready firing shortly after start
        threading.Timer(0.05, lambda: runner._set_state("RUNNING", states.append)).start()
        return cli

    runner.start(cfg, status_cb=logs.append, state_cb=states.append, client_factory=factory)  # type: ignore[arg-type]

    deadline = time.time() + 3.0
    while runner.state != "RUNNING" and time.time() < deadline:
        time.sleep(0.02)
    assert runner.state == "RUNNING"

    pid_file = cfg.resolved_bot_data_dir() / "bot.pid"
    assert pid_file.is_file()

    # Starting a second BotRunner while locked must fail cleanly
    runner2 = BotRunner()
    with pytest.raises(DisbottError) as exc_info:
        runner2.start(cfg, client_factory=factory)  # type: ignore[arg-type]
    assert exc_info.value.code == "ERR_BOT_ALREADY_RUNNING"

    stopped = runner.stop(timeout=3.0, status_cb=logs.append, state_cb=states.append)
    assert stopped is True
    assert runner.state == "STOPPED"
    assert created_clients[0].close_called is True
    assert not pid_file.exists()
    assert "STOPPING" in states and states[-1] == "STOPPED"


def test_bot_runner_startup_failure_resets_to_stopped_and_records_error(tmp_path: Path) -> None:
    cfg = AppConfig(base_dir=tmp_path, discord_bot_token="BadToken_1234567890")
    runner = BotRunner()
    logs: list[str] = []
    states: list[str] = []

    def failing_factory(_cfg: AppConfig) -> _FakeAsyncDiscordClient:
        return _FakeAsyncDiscordClient(fail_exc=RuntimeError("PrivilegedIntentsRequired simulated"))

    runner.start(
        cfg,
        status_cb=logs.append,
        state_cb=states.append,
        client_factory=failing_factory,  # type: ignore[arg-type]
    )

    deadline = time.time() + 3.0
    while runner.is_active and time.time() < deadline:
        time.sleep(0.02)

    assert runner.state == "STOPPED"
    assert runner.last_error is not None and "PrivilegedIntentsRequired" in runner.last_error
    assert any("ERROR" in line for line in logs)
    assert not (cfg.resolved_bot_data_dir() / "bot.pid").exists()


def test_web_bot_toggle_start_and_stop_transitions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    api = _unlocked_web_api(tmp_path)
    cfg = AppConfig.load(tmp_path)
    cfg.discord_bot_token = "FakeBotToken_ABCDEF12345"
    cfg.save()
    api._config = AppConfig.load(tmp_path)
    runner = api._bot
    created: list[_FakeAsyncDiscordClient] = []

    def fake_start(
        config: AppConfig,  # noqa: ARG001
        *,
        status_cb: Any = None,
        state_cb: Any = None,
        client_factory: Any = None,  # noqa: ARG001
    ) -> None:
        created.append(_FakeAsyncDiscordClient())
        runner._state = "RUNNING"
        if state_cb:
            state_cb("RUNNING")
        if status_cb:
            status_cb("[Bot] Online (simulated)")

    def fake_stop(**kwargs: Any) -> bool:
        runner._state = "STOPPED"
        if kwargs.get("state_cb"):
            kwargs["state_cb"]("STOPPED")
        return True

    # Unlocking may auto-start the bot; reset to a known stopped state first.
    runner._state = "STOPPED"
    monkeypatch.setattr(runner, "start", fake_start)
    monkeypatch.setattr(runner, "stop", fake_stop)

    assert runner.is_active is False
    assert api.toggle_bot()["ok"] is True
    assert runner.is_active is True and len(created) == 1

    assert api.toggle_bot()["ok"] is True  # stop runs on a worker thread
    deadline = time.time() + 2.0
    while runner.is_active and time.time() < deadline:
        time.sleep(0.02)
    assert runner.is_active is False

    api._bot.stop = lambda **_kw: True  # type: ignore[method-assign]
    api.lock("test done")


def test_web_bot_toggle_requires_a_bot_token(tmp_path: Path) -> None:
    api = _unlocked_web_api(tmp_path)
    res = api.toggle_bot()
    assert res["ok"] is False and res.get("needs") == "settings"

def test_status_embed_respects_1024_char_limit_with_long_filenames(tmp_path: Path) -> None:
    store = ArchiveTrackerStore(tmp_path / "tracker_state.json")
    long_name = "Very.Long.Release.Name.2026.2160p.WEB-DL.DDP5.1.Atmos.H.265-GroupTag-ExtraLong"
    chunks = [
        StagingChunk(i, f"{long_name}.7z.{i:03d}", 1000, f"{i:064x}")
        for i in range(1, 31)
    ]
    manifest = StagingManifest(
        archive_name=long_name,
        archive_filename=f"{long_name}.7z",
        original_name="movie.mkv",
        original_size=30000,
        original_sha256="abc",
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=30,
        bitwarden_item_name=f"{long_name}.7z",
        bitwarden_item_id="bw-long-1",
        staging_dir=str(tmp_path),
        chunks=chunks,
    )
    entry = store.register_staging_manifest(manifest, guild_id="1", channel_id="2")
    store.record_uploaded_attachment(
        filename=f"{long_name}.7z.001",
        size=1000,
        message_id="5001",
        channel_id="2",
        guild_id="1",
        attachment_url="https://cdn.example/001",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    ev = store.evaluate(long_name)
    assert ev is not None
    embed = _build_status_embed(entry, ev)
    assert len(embed.title or "") <= 256
    for field in embed.fields:
        assert len(field.value or "") <= 1024


def test_tracker_remove_message_chunks_invalidates_completion(tmp_path: Path) -> None:
    store = ArchiveTrackerStore(tmp_path / "tracker_state.json")
    store.register_total_chunks("Clip", 2, guild_id="1", channel_id="2")
    store.record_uploaded_attachment(
        filename="Clip.7z.001",
        size=100,
        message_id="m1",
        channel_id="2",
        guild_id="1",
        attachment_url="https://cdn.example/1",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    store.record_uploaded_attachment(
        filename="Clip.7z.002",
        size=100,
        message_id="m2",
        channel_id="2",
        guild_id="1",
        attachment_url="https://cdn.example/2",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    entry = store.archives["clip"]
    entry.auto_exported = True
    store.save()

    affected = store.remove_message_chunks("m2")
    assert affected == ["Clip"]
    ev = store.evaluate("Clip")
    assert ev is not None
    assert ev.is_complete is False
    assert ev.missing_indices == [2]
    assert store.archives["clip"].auto_exported is False


def test_bitwarden_exact_item_id_lookup_and_preflight_chunk_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    fake_bw = tmp_path / "bw.exe"
    fake_bw.write_bytes(b"")
    real_run = subprocess.run

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        if "7z" in Path(cmd[0]).name.lower():
            return real_run(cmd, **kwargs)
        args = cmd[1:]
        if args == ["status"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"status": "unlocked"}), "")
        if args == ["sync"]:
            return subprocess.CompletedProcess(cmd, 0, "ok", "")
        if args == ["get", "item", "exact-id-42"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({"id": "exact-id-42", "name": "Dup.7z", "login": {"username": "Dup.7z", "password": "ExactIDPassword!"}}),
                "",
            )
        raise AssertionError(f"Unexpected call: {args}")

    monkeypatch.setattr("subprocess.run", fake_run)
    bw = BitwardenClient(fake_bw, session_key="SESS")
    item, pw = bw.get_archive_credentials("Dup.7z", item_id="exact-id-42")
    assert item["id"] == "exact-id-42"
    assert pw == "ExactIDPassword!"

    cfg = AppConfig(base_dir=tmp_path, chunk_size_mb=995)
    results = run_preflight_checks(cfg, bw_client=bw)
    chunk_check = next(r for r in results if r.name == "Chunk Size")
    assert chunk_check.passed is True
    assert "950 MiB recommended" in chunk_check.summary

    # Verify preflight enforces Forum channels when Discord is configured
    cfg_dc = AppConfig(
        base_dir=tmp_path,
        discord_bot_token="FakeBotToken_ABCDEF123456",
        discord_channel_id="123456789012345678",
    )
    monkeypatch.setattr(
        "disbott.preflight.DiscordRestClient.verify_channel_access",
        lambda _self, _cid: {"id": _cid, "name": "general", "type": 0},
    )
    res_text = run_preflight_checks(cfg_dc, bw_client=bw, require_discord=True)
    dc_check_text = next(r for r in res_text if r.name == "Discord Bot")
    assert dc_check_text.passed is False
    assert "not a Forum channel" in dc_check_text.summary

    monkeypatch.setattr(
        "disbott.preflight.DiscordRestClient.verify_channel_access",
        lambda _self, _cid: {"id": _cid, "name": "backups", "type": 15},
    )
    res_forum = run_preflight_checks(cfg_dc, bw_client=bw, require_discord=True)
    dc_check_forum = next(r for r in res_forum if r.name == "Discord Bot")
    assert dc_check_forum.passed is True
    assert "Forum #backups" in dc_check_forum.summary

    # Thread URL / ID (type 11) inside a Forum (type 15) resolves parent_id cleanly
    def _mock_thread_or_parent(_self: Any, cid: str) -> dict[str, Any]:
        if cid == "123456789012345678":
            return {"id": cid, "name": "my-post", "type": 11, "parent_id": "999888777"}
        return {"id": cid, "name": "test-shoot", "type": 15}

    monkeypatch.setattr("disbott.preflight.DiscordRestClient.verify_channel_access", _mock_thread_or_parent)
    res_thread = run_preflight_checks(cfg_dc, bw_client=bw, require_discord=True)
    dc_check_thread = next(r for r in res_thread if r.name == "Discord Bot")
    assert dc_check_thread.passed is True
    assert "Forum #test-shoot" in dc_check_thread.summary


def test_sanitize_archive_name_normalizes_spaces_and_source_updates_archive_name(tmp_path: Path) -> None:
    assert sanitize_archive_name("My Backup 2026.7z") == "My_Backup_2026"
    assert sanitize_archive_name("  bad:name/test*  ") == "bad_name_test"

    api = _unlocked_web_api(tmp_path)
    f1 = tmp_path / "First Movie.mkv"
    f2 = tmp_path / "Second Movie.mkv"
    f1.write_bytes(b"123")
    f2.write_bytes(b"4567")

    assert api.set_source(str(f1))["ok"] is True
    assert api.get_state()["backup"]["archiveName"] == "First_Movie"
    assert api.set_source(str(f2))["ok"] is True
    assert api.get_state()["backup"]["archiveName"] == "Second_Movie"
    api.lock("test done")


def test_bot_runner_retries_transient_dns_error_and_recovers(tmp_path: Path) -> None:
    import socket

    cfg = AppConfig(base_dir=tmp_path, discord_bot_token="fake-token", discord_guild_id="1", discord_channel_id="2")
    attempts = 0
    runner = BotRunner()
    ready_ev = threading.Event()

    class _FlakyBot:
        def __init__(self, _cfg: AppConfig, *, on_ready_cb: Any = None) -> None:
            self._on_ready_cb = on_ready_cb
            self._closed = False

        async def __aenter__(self) -> "_FlakyBot":
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            self._closed = True

        def is_closed(self) -> bool:
            return self._closed

        async def close(self) -> None:
            self._closed = True

        async def start(self, _token: str, *, reconnect: bool = True) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise socket.gaierror(11001, "getaddrinfo failed")
            if self._on_ready_cb:
                self._on_ready_cb("[Bot] Ready!")
            ready_ev.set()
            while not self._closed:
                await asyncio.sleep(0.05)

    runner.start(cfg, client_factory=lambda c: _FlakyBot(c, on_ready_cb=lambda _m: (runner._set_state("RUNNING", None), ready_ev.set())))
    assert ready_ev.wait(timeout=8), "BotRunner did not recover after transient DNS error"
    assert attempts >= 2
    assert runner.state == "RUNNING"
    assert runner.stop(timeout=5.0) is True
