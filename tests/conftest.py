"""Shared test fixtures."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import requests

from disbott import vault
from disbott.exceptions import DiscordNotFoundError

# A Discord user ID used as the trusted uploader in tests.
TRUSTED_ID = "555000000000000001"


@pytest.fixture(autouse=True)
def _locked_vault():
    """The vault key is process-global (set by setup_password / open_vault).

    Lock it around every test so one test's unlocked vault cannot leak into
    another and hide a missing unlock step.
    """
    vault.lock()
    yield
    vault.lock()


@pytest.fixture(autouse=True)
def _no_application_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never ask the real Discord API who owns the bot (trusted-uploader fallback).

    Tests that need the fallback patch ``disbott.trust._fetch_application`` themselves.
    """

    def _offline(_token: str):  # type: ignore[no-untyped-def]
        raise RuntimeError("network disabled in tests")

    monkeypatch.setattr("disbott.trust._fetch_application", _offline)


@pytest.fixture(autouse=True)
def _isolated_disbott_home(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep tests from reading/writing the real per-user data dir (config, auth, tokens)."""
    monkeypatch.setenv("DISBOTT_HOME", str(tmp_path))
    # resolve_app_home() MOVES legacy state out of the working directory. Never let a test run from a
    # checkout that holds real state sweep the user's config.json / auth.json into a temp folder.
    monkeypatch.chdir(tmp_path_factory.mktemp("cwd"))


class _FakeStream:
    """The parts of a streaming ``requests.Response`` the downloader uses."""

    def __init__(self, body: bytes, *, start: int, drop_after: int | None) -> None:
        self.status_code = 206 if start else 200
        self.headers = {"Content-Range": f"bytes {start}-{len(body) - 1}/{len(body)}"} if start else {}
        self._body, self._drop_after = body[start:], drop_after

    def __enter__(self) -> "_FakeStream":
        return self

    def __exit__(self, *_a: Any) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    def iter_content(self, chunk_size: int = 0) -> Any:
        if self._drop_after is not None:
            yield self._body[: self._drop_after]
            raise requests.ConnectionError("connection dropped")
        yield self._body


class FakeDiscord:
    """Messages and file contents as Discord would serve them. Forum ``222`` with threads inside it."""

    forum_id = "222"

    def __init__(self) -> None:
        self.channels: dict[str, dict[str, Any]] = {}
        self.messages: dict[tuple[str, str], dict[str, Any]] = {}
        self.files: dict[str, bytes] = {}
        self.downloads: list[str] = []
        self.offline = False
        self.drop_after: list[int] = []  # each entry breaks one download after that many bytes
        self.on_download: Any = None

    def add_file(self, cid: str, mid: str, name: str, data: bytes, *, author: str = TRUSTED_ID) -> None:
        url = f"https://cdn.discordapp.com/attachments/{cid}/{mid}/{name}"
        self.channels.setdefault(cid, {"id": cid, "type": 11, "parent_id": self.forum_id, "owner_id": author})
        self.messages[(cid, mid)] = {
            "id": mid,
            "author": {"id": author},
            "attachments": [{"filename": name, "size": len(data), "url": url}],
        }
        self.files[url] = data

    def get_message(self, channel_id: str, message_id: str) -> dict[str, Any]:
        if self.offline:
            raise requests.ConnectionError("offline")
        if (channel_id, message_id) not in self.messages:
            raise DiscordNotFoundError("Unknown Message", status_code=404)
        return self.messages[(channel_id, message_id)]

    def verify_channel_access(self, channel_id: str) -> dict[str, Any]:
        if self.offline:
            raise requests.ConnectionError("offline")
        if channel_id not in self.channels:
            raise DiscordNotFoundError("Unknown Channel", status_code=404)
        return self.channels[channel_id]

    def open_stream(self, url: str, *, headers: dict[str, str], timeout: float) -> _FakeStream:
        self.downloads.append(headers.get("Range", "full"))
        if self.on_download is not None:
            self.on_download()
        start = int(headers.get("Range", "bytes=0-")[len("bytes=") : -1])
        return _FakeStream(self.files[url], start=start, drop_after=self.drop_after.pop(0) if self.drop_after else None)


@pytest.fixture
def fake_discord(monkeypatch: pytest.MonkeyPatch) -> FakeDiscord:
    """A FakeDiscord whose files are what the downloader streams and what the web API's client sees."""
    fake = FakeDiscord()
    monkeypatch.setattr("disbott.downloader._open_validated_stream", fake.open_stream)
    monkeypatch.setattr("disbott.downloader.cancellable_sleep", lambda *_a, **_kw: None)
    monkeypatch.setattr("disbott.web_api.DiscordRestClient.get_message", lambda _s, c, m: fake.get_message(c, m))
    monkeypatch.setattr("disbott.web_api.DiscordRestClient.verify_channel_access", lambda _s, c: fake.verify_channel_access(c))
    return fake
