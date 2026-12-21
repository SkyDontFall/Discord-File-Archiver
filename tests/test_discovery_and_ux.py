"""Tests for Discord server/channel discovery, channel link parsing, invite URL, CLI & web UI helpers."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from typing import Any

import pytest

from disbott.bot.tracker import ArchiveTrackerStore
from disbott.cli import build_parser, main as cli_main
from disbott.config import AppConfig
from disbott.discord_api import (
    DISCORD_BOT_PERMISSIONS,
    DiscordRestClient,
    build_bot_invite_url,
    parse_discord_channel_url,
)
from disbott.web_api import DisbottWebApi

TRUSTED_ID = "555000000000000001"


class _DiscoveryHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        routes: dict[str, Any] = {
            "/api/v10/oauth2/applications/@me": {"id": "999000111", "name": "Disbott Tracker"},
            "/api/v10/users/@me": {"id": "999000111", "username": "DisbottTracker"},
            "/api/v10/users/@me/guilds": [{"id": "111222333", "name": "My Backup Server"}],
            "/api/v10/guilds/111222333/channels": [
                {"id": "400", "type": 4, "name": "Backups", "position": 0},
                {"id": "444555666", "type": 0, "name": "disbott-uploads", "parent_id": "400", "position": 1},
                {"id": "444555668", "type": 15, "name": "archive-threads", "parent_id": "400", "position": 2},
                {"id": "444555667", "type": 2, "name": "Voice", "position": 3},
            ],
        }
        payload = routes.get(self.path)
        if payload is None:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_parse_discord_channel_url_and_build_invite_url() -> None:
    assert parse_discord_channel_url("https://discord.com/channels/123456789/987654321") == (
        "123456789",
        "987654321",
    )
    assert parse_discord_channel_url("https://ptb.discord.com/channels/123456789/987654321/555666") == (
        "123456789",
        "987654321",
    )
    assert parse_discord_channel_url(
        "https://discord.com/channels/111222333444555666/222333444555666777/threads/333444555666777888"
    ) == (
        "111222333444555666",
        "222333444555666777",
    )
    assert parse_discord_channel_url("https://discord.com/channels/@me/987654321") == ("", "987654321")
    assert parse_discord_channel_url("not a discord link") is None

    invite = build_bot_invite_url("999000111")
    assert "client_id=999000111" in invite
    assert f"permissions={DISCORD_BOT_PERMISSIONS}" in invite
    assert "scope=bot%20applications.commands" in invite


def test_discord_rest_discover_servers_and_channels() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _DiscoveryHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        dc = DiscordRestClient("FakeBotToken_ABCDEF123456", base_url=f"http://127.0.0.1:{port}/api/v10")
        info = dc.discover_servers_and_channels()
        assert info["application_id"] == "999000111"
        assert info["bot_username"] == "DisbottTracker"
        assert "client_id=999000111" in info["invite_url"]
        assert len(info["guilds"]) == 1
        g = info["guilds"][0]
        assert g["name"] == "My Backup Server"
        assert len(g["channels"]) == 2  # Voice channel filtered out; Text + Forum kept
        assert g["channels"][0] == {
            "id": "444555666",
            "name": "disbott-uploads",
            "category": "Backups",
            "type": 0,
            "kind": "text",
        }
        assert g["channels"][1] == {
            "id": "444555668",
            "name": "archive-threads",
            "category": "Backups",
            "type": 15,
            "kind": "forum",
        }
        forum_only_info = dc.discover_servers_and_channels(forum_only=True)
        assert len(forum_only_info["guilds"][0]["channels"]) == 1
        assert forum_only_info["guilds"][0]["channels"][0]["id"] == "444555668"
    finally:
        server.shutdown()
        server.server_close()


def test_cli_config_channel_url_and_guide(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    rc = cli_main(["config", "--channel-url", "https://discord.com/channels/777888999/111222333"])
    assert rc == 0
    loaded = AppConfig.load(tmp_path)
    assert loaded.discord_guild_id == "777888999"
    assert loaded.discord_channel_id == "111222333"

    assert cli_main(["guide"]) == 0
    parsed = build_parser().parse_args(["discover", "--open-invite"])
    assert parsed.command == "discover"
    assert parsed.open_invite is True


def test_web_ux_helpers_forum_link_and_index_loaders(tmp_path: Path) -> None:
    api = DisbottWebApi(
        tmp_path,
        emit=lambda _e: None,
        dialogs=None,  # type: ignore[arg-type]
        open_path=lambda _p: None,
        start_security_thread=False,
    )
    assert api.auth_submit("TestPass!2026", "TestPass!2026", 15)["ok"] is True

    # Seed both an exported .index.json and live tracker_state.json
    bot_data = tmp_path / "bot_data"
    store = ArchiveTrackerStore(bot_data / "tracker_state.json")
    store.register_total_chunks("Film", 1, guild_id="111", channel_id="222")
    store.record_uploaded_attachment(
        filename="Film.7z.001",
        size=1024,
        message_id="888",
        channel_id="222",
        guild_id="111",
        attachment_url="https://cdn.example/Film.7z.001",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    idx_path = store.export_index_file("Film", bot_data / "indexes")
    assert idx_path is not None

    # Pasting a channel link fills in Guild + Channel IDs
    assert api.update_settings({"forumLink": "https://discord.com/channels/555666777/999888777"})["ok"] is True
    settings = api.get_state()["settings"]
    assert (settings["guildId"], settings["channelId"]) == ("555666777", "999888777")

    # Load the newest exported bot index into Restore
    assert api.latest_index()["ok"] is True
    restore = api.get_state()["restore"]
    assert restore["index"]["archiveName"] == "Film"
    assert restore["indexPath"] == str(idx_path)

    # Live tracker view lists the archive, and picking it re-exports the index for Restore
    archives = api.get_state()["archives"]
    assert [a["name"] for a in archives] == ["Film"]
    assert archives[0]["chunks"] == 1 and archives[0]["status"] == "complete"
    assert api.select_restore("Film")["ok"] is True
    restore = api.get_state()["restore"]
    assert restore["index"]["archiveFilename"] == "Film.7z"
    assert Path(restore["indexPath"]).name == "Film.index.json"

    api.lock("test done")

