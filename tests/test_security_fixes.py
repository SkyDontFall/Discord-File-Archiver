"""Regression tests for the 2026-12-19 security audit fixes (docs/SECURITY_AUDIT_2026-12-19.md)."""

from __future__ import annotations

import hashlib
import html as html_lib
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from disbott import vault
from disbott.auth import AppAuthManager, reset_stored_secrets, stored_secrets_exist, verify_cli_auth_if_configured
from disbott.bot.tracker import ArchiveTrackerStore
from disbott.config import AppConfig, find_executable
from disbott.dpapi import VaultLockedError, protect_secret
from disbott.exceptions import AuthError, DisbottError
from disbott.models import StagingChunk, StagingManifest
from disbott.staging import cleanup_verified_staging, verify_staging_against_index
from disbott.trust import owner_ids_from_application, parse_user_ids, rest_message_author_id
from disbott.web_api import DisbottWebApi, _requires_unlock

TRUSTED_ID = "555000000000000001"
STRANGER_ID = "666000000000000002"
PASSWORD = "AuditFix!2026"
DATA_SHA = hashlib.sha256(b"data").hexdigest()  # the content of every staged test chunk
_WINDOWS = sys.platform == "win32"
_REPO = Path(__file__).resolve().parents[1]


def _api(tmp_path: Path) -> tuple[DisbottWebApi, list[dict[str, Any]]]:
    events: list[dict[str, Any]] = []
    api = DisbottWebApi(
        tmp_path,
        emit=events.append,
        dialogs=None,  # type: ignore[arg-type]
        open_path=lambda _p: None,
        start_security_thread=False,
    )
    return api, events


def _unlocked_api(tmp_path: Path) -> tuple[DisbottWebApi, list[dict[str, Any]]]:
    api, events = _api(tmp_path)
    res = api.auth_submit(PASSWORD, PASSWORD, 15)
    assert res["ok"], res
    return api, events


def _staged(tmp_path: Path, name: str = "Arc") -> tuple[StagingManifest, Path, Path]:
    staging_root = tmp_path / "staging"
    job = staging_root / name
    job.mkdir(parents=True)
    (job / f"{name}.7z.001").write_bytes(b"data")
    m = StagingManifest(
        archive_name=name,
        archive_filename=f"{name}.7z",
        original_name="x.txt",
        original_size=4,
        original_sha256="a" * 64,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name=f"{name}.7z",
        bitwarden_item_id="bw-1",
        staging_dir=str(job),
        chunks=[StagingChunk(1, f"{name}.7z.001", 4, DATA_SHA)],
    )
    m.save(job / f"{name}.staging.json")
    return m, job, staging_root


# ---------------------------------------------------------------- H1: trusted uploaders


def test_parse_user_ids_and_owner_lookup() -> None:
    assert parse_user_ids(f"{TRUSTED_ID}, {STRANGER_ID} {TRUSTED_ID}") == [TRUSTED_ID, STRANGER_ID]
    assert parse_user_ids([]) == []
    with pytest.raises(ValueError):
        parse_user_ids("not-an-id")
    assert owner_ids_from_application({"owner": {"id": TRUSTED_ID}}) == {TRUSTED_ID}
    team_app = {
        "owner": {"id": "999999999"},
        "team": {
            "members": [
                {"user": {"id": TRUSTED_ID}, "membership_state": 2},
                {"user": {"id": STRANGER_ID}, "membership_state": 1},  # invited, not accepted
            ]
        },
    }
    assert owner_ids_from_application(team_app) == {TRUSTED_ID}
    assert rest_message_author_id({"author": {"id": TRUSTED_ID}}) == TRUSTED_ID
    assert rest_message_author_id({"author": {"id": TRUSTED_ID, "bot": True}}) is None
    assert rest_message_author_id({"author": {"id": TRUSTED_ID}, "webhook_id": "1"}) is None


def test_bot_ignores_attachments_from_untrusted_authors(tmp_path: Path) -> None:
    import asyncio
    from datetime import datetime, timezone

    from disbott.bot.discord_bot import DisbottTrackerBot

    cfg = AppConfig(
        base_dir=tmp_path, discord_guild_id="111", discord_channel_id="222", trusted_uploader_ids=[TRUSTED_ID]
    )
    bot = DisbottTrackerBot(cfg)

    class _Att:
        def __init__(self, name: str) -> None:
            self.filename = name
            self.size = 4
            self.url = f"https://cdn.discordapp.com/attachments/333/1/{name}"
            self.id = 1

    class _Author:
        def __init__(self, uid: str, bot: bool = False) -> None:
            self.id = int(uid)
            self.bot = bot

    class _Obj:
        def __init__(self, oid: int) -> None:
            self.id = oid

    class _Msg:
        def __init__(self, mid: int, author: _Author, name: str) -> None:
            self.id = mid
            self.author = author
            self.attachments = [_Att(name)]
            self.guild = _Obj(111)
            self.channel = _Obj(333)
            self.created_at = datetime(2026, 12, 19, tzinfo=timezone.utc)
            self.jump_url = f"https://discord.com/channels/111/333/{mid}"

    async def run() -> tuple[set[str], set[str], set[str]]:
        a = await bot._ingest_message_attachments(_Msg(1, _Author(STRANGER_ID), "Evil.7z.001"))  # type: ignore[arg-type]
        b = await bot._ingest_message_attachments(_Msg(2, _Author(TRUSTED_ID, bot=True), "Bot.7z.001"))  # type: ignore[arg-type]
        c = await bot._ingest_message_attachments(_Msg(3, _Author(TRUSTED_ID), "Good.7z.001"))  # type: ignore[arg-type]
        return a, b, c

    untrusted, from_bot, trusted = asyncio.run(run())
    assert untrusted == set() and from_bot == set()
    assert trusted
    archives = bot.store.archives
    assert set(archives) == {"good"}  # archive keys are normalised to lower case
    rec = next(iter(next(iter(archives.values())).recorded_chunks.values()))
    assert rec["author_id"] == TRUSTED_ID


def test_scan_skips_and_removes_untrusted_messages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from disbott.bot.runner import BotRunner
    from disbott.scan import scan_discord_channel

    state_file = tmp_path / "tracker_state.json"
    store = ArchiveTrackerStore(state_file)
    store.register_total_chunks("Planted", 1, guild_id="111", channel_id="444")
    store.record_uploaded_attachment(
        filename="Planted.7z.001",
        size=4,
        message_id="7001",
        channel_id="444",
        guild_id="111",
        attachment_url="https://cdn.discordapp.com/attachments/444/7001/Planted.7z.001",
        author_id=STRANGER_ID,
        trusted_ids={STRANGER_ID},  # as if recorded before the allowlist existed
    )

    def _att(cid: str, mid: str, name: str) -> dict[str, Any]:
        return {"filename": name, "size": 4, "url": f"https://cdn.discordapp.com/attachments/{cid}/{mid}/{name}"}

    msgs = {
        "333": [{"id": "9001", "timestamp": "2026-12-19T00:00:00Z", "author": {"id": TRUSTED_ID}, "attachments": [_att("333", "9001", "Good.7z.001")]}],
        "444": [{"id": "7001", "timestamp": "2026-12-19T00:00:00Z", "author": {"id": STRANGER_ID}, "attachments": [_att("444", "7001", "Planted.7z.001")]}],
    }
    monkeypatch.setattr("disbott.scan.DiscordRestClient.verify_channel_access", lambda _s, cid: {"id": cid, "type": 15, "guild_id": "111"})
    monkeypatch.setattr("disbott.scan.DiscordRestClient.list_forum_threads", lambda _s, _g, _f: [{"id": "333"}, {"id": "444"}])
    monkeypatch.setattr("disbott.scan.DiscordRestClient.iter_channel_messages", lambda _s, cid: iter(msgs.get(cid, [])))

    res = scan_discord_channel("tok", "222", "111", bot_runner=BotRunner(), state_file=state_file, trusted_ids={TRUSTED_ID})
    assert res.untrusted_messages == 1
    after = ArchiveTrackerStore(state_file)
    good = after.get_archive("Good")
    assert good is not None
    assert next(iter(good.recorded_chunks.values()))["author_id"] == TRUSTED_ID
    planted = after.get_archive("Planted")
    assert planted is None or not planted.recorded_chunks


def test_scan_with_no_trusted_ids_records_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from disbott.bot.runner import BotRunner
    from disbott.scan import scan_discord_channel

    state_file = tmp_path / "tracker_state.json"
    monkeypatch.setattr("disbott.scan.DiscordRestClient.verify_channel_access", lambda _s, cid: {"id": cid, "type": 15, "guild_id": "111"})
    monkeypatch.setattr("disbott.scan.DiscordRestClient.list_forum_threads", lambda _s, _g, _f: [{"id": "333"}])
    monkeypatch.setattr(
        "disbott.scan.DiscordRestClient.iter_channel_messages",
        lambda _s, cid: iter(
            [{"id": "9001", "timestamp": "2026-12-19T00:00:00Z", "author": {"id": TRUSTED_ID},
              "attachments": [{"filename": "A.7z.001", "size": 4, "url": "https://cdn.discordapp.com/attachments/333/9001/A.7z.001"}]}]
        ),
    )
    scan_discord_channel("tok", "222", "111", bot_runner=BotRunner(), state_file=state_file, trusted_ids=())
    assert ArchiveTrackerStore(state_file).archives == {}


def _record(store: ArchiveTrackerStore, m: StagingManifest, *, author: str | None, size: int = 4) -> None:
    store.register_staging_manifest(m, guild_id="111", channel_id="222")
    store.record_uploaded_attachment(
        filename=m.chunks[0].filename,
        size=size,
        message_id="9001",
        channel_id="222",
        guild_id="111",
        attachment_url=f"https://cdn.discordapp.com/attachments/222/9001/{m.chunks[0].filename}",
        author_id=author,
        trusted_ids={TRUSTED_ID},
    )


def test_cleanup_requires_trusted_author_and_matching_local_sha(tmp_path: Path, fake_discord: Any) -> None:
    m, job, root = _staged(tmp_path)
    store = ArchiveTrackerStore(tmp_path / "tracker_state.json")
    _record(store, m, author=TRUSTED_ID)
    index = store.build_index_manifest("Arc")
    assert index is not None and index.verified_complete

    # No trusted IDs at all: blocked.
    ok, problems = verify_staging_against_index(index, root, trusted_ids=())
    assert not ok and any("trusted uploader" in p for p in problems)

    # Chunk posted by someone else: blocked.
    index.chunks[0].author_id = STRANGER_ID
    ok, problems = verify_staging_against_index(index, root, trusted_ids={TRUSTED_ID})
    assert not ok and any("not posted by a trusted uploader" in p for p in problems)

    # Unknown author (records from before this fix): blocked, with a hint to rescan.
    index.chunks[0].author_id = None
    ok, problems = verify_staging_against_index(index, root, trusted_ids={TRUSTED_ID})
    assert not ok and any("Scan Discord" in p for p in problems)

    # The tracker expects other content than the local .staging.json: blocked before any download.
    fake_discord.add_file("222", "9001", "Arc.7z.001", b"data")
    index.chunks[0].author_id = TRUSTED_ID
    index.chunks[0].expected_sha256 = "f" * 64
    with pytest.raises(DisbottError):
        _clean(index, root, fake_discord)
    assert job.exists() and fake_discord.downloads == []

    # Everything matches, including the bytes on Discord: cleaned.
    index.chunks[0].expected_sha256 = DATA_SHA
    proven: dict[int, str] = {}
    assert _clean(index, root, fake_discord, on_proven=proven.update) == job.resolve()
    assert not job.exists()
    assert proven == {1: DATA_SHA}


def _clean(index: Any, root: Path, fake: Any, **kw: Any) -> Path:
    return cleanup_verified_staging(
        index, root, trusted_ids={TRUSTED_ID}, discord=fake, forum_id=fake.forum_id, **kw
    )


def _complete_backup(tmp_path: Path) -> tuple[Any, Path, Path]:
    """A staged backup whose tracker record is complete, as after a normal upload."""
    m, job, root = _staged(tmp_path)
    store = ArchiveTrackerStore(tmp_path / "tracker_state.json")
    _record(store, m, author=TRUSTED_ID)
    index = store.build_index_manifest("Arc")
    assert index is not None and index.verified_complete
    return index, job, root


def test_junk_with_the_right_name_and_size_never_unlocks_cleanup(tmp_path: Path, fake_discord: Any) -> None:
    """H1: the tracker only knows names and sizes, so the bytes themselves decide."""
    index, job, root = _complete_backup(tmp_path)
    assert index.chunks[0].sha256 is None  # nothing was hashed yet, and the index says so
    assert index.chunks[0].expected_sha256 == DATA_SHA
    fake_discord.add_file("222", "9001", "Arc.7z.001", b"junk")
    with pytest.raises(DisbottError, match="not the file staged on this PC"):
        _clean(index, root, fake_discord)
    assert (job / "Arc.7z.001").read_bytes() == b"data"


def test_cleanup_rechecks_the_live_message(tmp_path: Path, fake_discord: Any) -> None:
    index, job, root = _complete_backup(tmp_path)

    def blocked(reason: str) -> None:
        with pytest.raises(DisbottError, match=reason) as err:
            _clean(index, root, fake_discord)
        assert err.value.code == "ERR_STAGING_CLEANUP_BLOCKED"
        assert job.exists() and fake_discord.downloads == []

    blocked("no longer exists")
    fake_discord.add_file("222", "9001", "Arc.7z.001", b"data", author=STRANGER_ID)
    blocked("not posted by a trusted uploader")
    fake_discord.add_file("222", "9001", "Other.7z.001", b"data")
    blocked("does not contain that file")
    fake_discord.add_file("222", "9001", "Arc.7z.001", b"dat")
    blocked("3 bytes on Discord")
    fake_discord.add_file("777", "9001", "Arc.7z.001", b"data")
    fake_discord.channels["777"]["parent_id"] = "999"
    index.chunks[0].channel_id = "777"
    blocked("not in the configured forum")


def test_network_errors_and_cancel_keep_the_local_files(tmp_path: Path, fake_discord: Any) -> None:
    import requests

    from disbott.exceptions import OperationCancelledError

    index, job, root = _complete_backup(tmp_path)
    fake_discord.add_file("222", "9001", "Arc.7z.001", b"data")
    fake_discord.offline = True
    with pytest.raises(requests.ConnectionError):
        _clean(index, root, fake_discord)
    assert job.exists()

    fake_discord.offline = False
    fake_discord.drop_after = [0] * 5  # every attempt breaks
    with pytest.raises(DisbottError):
        _clean(index, root, fake_discord)
    assert job.exists()

    cancel = threading.Event()
    fake_discord.drop_after = []
    fake_discord.on_download = cancel.set
    with pytest.raises(OperationCancelledError):
        _clean(index, root, fake_discord, cancel_event=cancel)
    assert job.exists()


def test_content_check_resumes_after_a_dropped_connection(tmp_path: Path, fake_discord: Any) -> None:
    index, job, root = _complete_backup(tmp_path)
    fake_discord.add_file("222", "9001", "Arc.7z.001", b"data")
    fake_discord.drop_after = [3]
    _clean(index, root, fake_discord)
    assert fake_discord.downloads == ["full", "bytes=3-"]
    assert not job.exists()


def test_tracker_store_rejects_untrusted_authors_itself(tmp_path: Path) -> None:
    """H1: the allowlist is enforced in the store, so no ingest path can forget it."""
    m, _job, _root = _staged(tmp_path)
    store = ArchiveTrackerStore(tmp_path / "tracker_state.json")
    for author, trusted in ((STRANGER_ID, {TRUSTED_ID}), (None, {TRUSTED_ID}), (TRUSTED_ID, set())):
        assert store.ingest_staging_manifest(m, author_id=author, trusted_ids=trusted) == "untrusted"
        res = store.record_uploaded_attachment(
            filename="Arc.7z.001", size=4, message_id="1", channel_id="222", guild_id="111",
            attachment_url="u", author_id=author, trusted_ids=trusted,
        )
        assert res is None
    assert store.archives == {}


def test_local_manifest_wins_over_one_posted_on_discord(tmp_path: Path) -> None:
    m, _job, _root = _staged(tmp_path)
    fake = StagingManifest.from_dict(m.to_dict())
    fake.chunks[0].sha256 = "e" * 64
    fake.bitwarden_item_id = None  # leaving the ID out must not hide the different content

    # Local first: the posted one conflicts and changes nothing.
    store = ArchiveTrackerStore(tmp_path / "a.json")
    assert store.register_local_manifest(m) == "registered"
    entry = store.get_archive("Arc")
    assert entry is not None and entry.manifest_on_discord is False  # so the uploader still posts it
    assert store.ingest_staging_manifest(fake, author_id=TRUSTED_ID, trusted_ids={TRUSTED_ID}) == "conflict"
    assert store.ingest_staging_manifest(m, author_id=TRUSTED_ID, trusted_ids={TRUSTED_ID}) == "registered"
    assert store.ingest_staging_manifest(m, author_id=TRUSTED_ID, trusted_ids={TRUSTED_ID}) == "duplicate"
    entry = store.get_archive("Arc")
    assert entry is not None and entry.manifest_on_discord is True
    assert entry.expected_chunks["1"]["sha256"] == DATA_SHA

    # Posted first, no chunks yet: the local manifest replaces it.
    store = ArchiveTrackerStore(tmp_path / "b.json")
    store.ingest_staging_manifest(fake, author_id=TRUSTED_ID, trusted_ids={TRUSTED_ID}, channel_id="777")
    assert store.register_local_manifest(m) == "registered"
    entry = store.get_archive("Arc")
    assert entry is not None and entry.channel_id == "" and entry.manifest_on_discord is False
    assert entry.expected_chunks["1"]["sha256"] == DATA_SHA

    # A different backup that already has chunks is never overwritten.
    store = ArchiveTrackerStore(tmp_path / "c.json")
    _record(store, fake, author=TRUSTED_ID)
    assert store.register_local_manifest(m) == "conflict"


def test_old_tracker_records_are_not_treated_as_hashed(tmp_path: Path) -> None:
    m, _job, _root = _staged(tmp_path)
    state = tmp_path / "tracker_state.json"
    store = ArchiveTrackerStore(state)
    _record(store, m, author=TRUSTED_ID)
    raw = json.loads(state.read_text(encoding="utf-8"))

    def strip(node: Any) -> None:  # back to the format written before this fix
        if isinstance(node, dict):
            node.pop("manifest_on_discord", None)
            if "expected_sha256" in node:
                node["sha256"] = node.pop("expected_sha256")
            for v in node.values():
                strip(v)
        elif isinstance(node, list):
            for v in node:
                strip(v)

    strip(raw)
    state.write_text(json.dumps(raw), encoding="utf-8")
    entry = ArchiveTrackerStore(state).get_archive("Arc")
    assert entry is not None and entry.manifest_on_discord is True
    rec = entry.recorded_chunks["1"]
    assert rec["sha256"] is None and rec["expected_sha256"] == DATA_SHA


def test_chunk_without_a_manifest_is_unverified(tmp_path: Path) -> None:
    store = ArchiveTrackerStore(tmp_path / "tracker_state.json")
    res = store.record_uploaded_attachment(
        filename="Loose.7z.001", size=4, message_id="1", channel_id="222", guild_id="111",
        attachment_url="u", author_id=TRUSTED_ID, trusted_ids={TRUSTED_ID},
    )
    assert res is not None and res[1].status == "UNVERIFIED"


def test_cleanup_blocked_when_local_manifest_missing_or_other_bitwarden_item(tmp_path: Path) -> None:
    m, job, root = _staged(tmp_path)
    store = ArchiveTrackerStore(tmp_path / "tracker_state.json")
    _record(store, m, author=TRUSTED_ID)
    index = store.build_index_manifest("Arc")
    assert index is not None

    index.bitwarden_item_id = "bw-someone-else"
    ok, problems = verify_staging_against_index(index, root, trusted_ids={TRUSTED_ID})
    assert not ok and any("different Bitwarden entry" in p for p in problems)

    index.bitwarden_item_id = "bw-1"
    (job / "Arc.staging.json").unlink()
    ok, problems = verify_staging_against_index(index, root, trusted_ids={TRUSTED_ID})
    assert not ok and any(".staging.json is missing" in p for p in problems)


def test_slash_commands_fail_closed_without_guild_permissions(tmp_path: Path) -> None:
    from disbott.bot.discord_bot import DisbottTrackerBot

    bot = DisbottTrackerBot(
        AppConfig(base_dir=tmp_path, discord_guild_id="111", discord_channel_id="222", trusted_uploader_ids=[TRUSTED_ID])
    )

    class _User:
        def __init__(self, uid: str) -> None:
            self.id = int(uid)  # a partial User object: no guild_permissions attribute

    class _Channel:
        parent_id = None

    class _Interaction:
        def __init__(self, uid: str) -> None:
            self.guild_id = 111
            self.channel_id = 222
            self.channel = _Channel()
            self.user = _User(uid)

    assert bot._interaction_authorized(_Interaction(STRANGER_ID)) is not None  # type: ignore[arg-type]
    assert bot._interaction_authorized(_Interaction(TRUSTED_ID)) is None  # type: ignore[arg-type]


# ---------------------------------------------------------------- H2: secrets bound to the app password


@pytest.mark.skipif(not _WINDOWS, reason="vault sealing uses Windows DPAPI")
def test_bot_token_is_sealed_with_the_app_password(tmp_path: Path) -> None:
    mgr = AppAuthManager(tmp_path)
    mgr.setup_password(PASSWORD)
    assert vault.is_unlocked()
    cfg = AppConfig(base_dir=tmp_path, discord_bot_token="secret.token.value")
    cfg.save()
    raw = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert raw["discord_bot_token_enc"].startswith("dpapi+k1:")
    assert "secret.token.value" not in (tmp_path / "config.json").read_text(encoding="utf-8")

    vault.lock()
    locked = AppConfig.load(tmp_path)
    assert locked.discord_bot_token == "" and locked.sealed_token
    # Saving while locked keeps the sealed token instead of wiping it.
    locked.chunk_size_mb = 500
    locked.save()
    assert json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))["discord_bot_token_enc"] == raw["discord_bot_token_enc"]

    assert mgr.verify_password(PASSWORD)
    mgr.open_vault(PASSWORD)
    assert AppConfig.load(tmp_path).discord_bot_token == "secret.token.value"

    # A password change re-wraps the same key: the token stays readable under the new password.
    mgr.change_password(PASSWORD, "NewAuditPass!2027")
    vault.lock()
    assert AppConfig.load(tmp_path).discord_bot_token == ""
    mgr.open_vault("NewAuditPass!2027")
    assert AppConfig.load(tmp_path).discord_bot_token == "secret.token.value"


@pytest.mark.skipif(not _WINDOWS, reason="vault sealing uses Windows DPAPI")
def test_tracker_state_is_sealed_with_the_app_password(tmp_path: Path) -> None:
    AppAuthManager(tmp_path).setup_password(PASSWORD)
    state = tmp_path / "tracker_state.json"
    ArchiveTrackerStore(state).register_total_chunks("Arc", 1)
    assert json.loads(state.read_text(encoding="utf-8"))["protected"] == "dpapi+k1"
    vault.lock()
    with pytest.raises(VaultLockedError):
        ArchiveTrackerStore(state)


@pytest.mark.skipif(not _WINDOWS, reason="vault sealing uses Windows DPAPI")
def test_unlock_migrates_legacy_dpapi_secrets_into_the_vault(tmp_path: Path) -> None:
    # An install from before the vault: auth.json without a wrapped key, plain-DPAPI token and tracker.
    mgr = AppAuthManager(tmp_path)
    mgr.setup_password(PASSWORD)
    rec = mgr.load_record()
    assert rec is not None
    rec.wrapped_dek = ""
    rec.kek_salt_b64 = ""
    mgr.save_record(rec)
    vault.lock()
    (tmp_path / "config.json").write_text(
        json.dumps({"discord_bot_token_enc": protect_secret("legacy.token"), "trusted_uploader_ids": [TRUSTED_ID]}),
        encoding="utf-8",
    )
    ArchiveTrackerStore(tmp_path / "bot_data" / "tracker_state.json").register_total_chunks("Old", 1)
    assert json.loads((tmp_path / "bot_data" / "tracker_state.json").read_text(encoding="utf-8"))["protected"] == "dpapi"

    api, _ = _api(tmp_path)
    assert api.auth_submit(PASSWORD)["ok"]
    assert api._config.discord_bot_token == "legacy.token"
    raw_cfg = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert raw_cfg["discord_bot_token_enc"].startswith("dpapi+k1:")
    assert json.loads((tmp_path / "bot_data" / "tracker_state.json").read_text(encoding="utf-8"))["protected"] == "dpapi+k1"
    assert [a["name"] for a in api._archives_state()] == ["Old"]
    api.lock()


@pytest.mark.skipif(not _WINDOWS, reason="plaintext migration targets Windows")
def test_plaintext_token_is_encrypted_on_next_save(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text(json.dumps({"discord_bot_token": "plain.token"}), encoding="utf-8")
    cfg = AppConfig.load(tmp_path)
    assert cfg.discord_bot_token == "plain.token" and cfg.needs_resave
    assert any("plain text" in w for w in cfg.load_warnings)
    cfg.save()
    text = (tmp_path / "config.json").read_text(encoding="utf-8")
    assert "plain.token" not in text and '"discord_bot_token"' not in text


def test_setup_is_refused_while_old_secrets_exist_until_reset(tmp_path: Path) -> None:
    # auth.json deleted, tracker state left behind.
    state = tmp_path / "bot_data" / "tracker_state.json"
    ArchiveTrackerStore(state).register_total_chunks("Arc", 1)
    (tmp_path / "config.json").write_text(json.dumps({"discord_bot_token_enc": "dpapi:AAAA"}), encoding="utf-8")
    assert stored_secrets_exist(tmp_path)

    api, _ = _api(tmp_path)
    assert api.get_state()["auth"]["secretsWithoutPassword"] is True
    res = api.auth_submit(PASSWORD, PASSWORD, 15)
    assert res["ok"] is False and res.get("needsReset") is True

    assert api.reset_stored_secrets("nope")["ok"] is False
    assert state.exists()
    assert api.reset_stored_secrets("RESET")["ok"] is True
    assert not state.exists()
    assert json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))["discord_bot_token_enc"] == ""
    assert not stored_secrets_exist(tmp_path)

    assert api.auth_submit(PASSWORD, PASSWORD, 15)["ok"] is True
    # Once a password exists the reset call is refused.
    api.lock()
    assert api.reset_stored_secrets("RESET")["ok"] is False


def test_undecryptable_bot_token_does_not_stop_the_app(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text(json.dumps({"discord_bot_token_enc": "dpapi:AAAA"}), encoding="utf-8")
    cfg = AppConfig.load(tmp_path)
    assert cfg.discord_bot_token == "" and cfg.sealed_token == "dpapi:AAAA"
    assert cfg.has_bot_token()
    if _WINDOWS:
        assert any("could not be decrypted" in w for w in cfg.load_warnings)


def test_reset_stored_secrets_helper_reports_what_it_removed(tmp_path: Path) -> None:
    ArchiveTrackerStore(tmp_path / "bot_data" / "tracker_state.json").register_total_chunks("Arc", 1)
    (tmp_path / "config.json").write_text(json.dumps({"discord_bot_token_enc": "dpapi:AAAA", "chunk_size_mb": 500}), encoding="utf-8")
    removed = reset_stored_secrets(tmp_path)
    assert set(removed) == {"bot token", "tracker state"}
    assert json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))["chunk_size_mb"] == 500


def test_cli_gate_fails_closed_when_auth_json_is_missing(tmp_path: Path) -> None:
    verify_cli_auth_if_configured(tmp_path)  # fresh install: nothing to protect
    ArchiveTrackerStore(tmp_path / "bot_data" / "tracker_state.json").register_total_chunks("Arc", 1)
    with pytest.raises(AuthError) as exc:
        verify_cli_auth_if_configured(tmp_path)
    assert exc.value.code == "ERR_AUTH_MISSING"


def test_cli_gate_unlocks_the_vault_after_a_correct_password(tmp_path: Path) -> None:
    AppAuthManager(tmp_path).setup_password(PASSWORD)
    vault.lock()
    with pytest.raises(AuthError):
        verify_cli_auth_if_configured(tmp_path, prompt_fn=lambda _p: "wrong-password-1")
    assert not vault.is_unlocked()
    verify_cli_auth_if_configured(tmp_path, prompt_fn=lambda _p: PASSWORD)
    assert vault.is_unlocked()


def test_cli_config_has_no_bot_token_argument() -> None:
    from disbott.cli import build_parser

    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["config", "--bot-token", "abc"])
    assert parser.parse_args(["config", "--bot-token-stdin"]).bot_token_stdin is True


# ---------------------------------------------------------------- M1-M5, L1-L5, N1-N5


@pytest.mark.skipif(not _WINDOWS, reason="Windows ACLs")
def test_private_files_get_an_owner_only_acl(tmp_path: Path) -> None:
    from disbott.dpapi import current_user_sid, ensure_private_dir
    from disbott.models import save_json_atomic

    target = tmp_path / "secret.json"
    save_json_atomic(target, {"a": 1}, private=True)
    folder = ensure_private_dir(tmp_path / "bot_data")
    sid = current_user_sid()
    icacls = Path(r"C:\Windows\System32\icacls.exe")
    for path in (target, folder):
        out = subprocess.run([str(icacls), str(path)], capture_output=True, text=True, check=True).stdout
        aces = [ln for ln in out.splitlines()[:-2] if ":" in ln.replace(str(path), "", 1)]
        assert len(aces) == 1, out
        assert "Everyone" not in out and "BUILTIN\\Users" not in out and "Authenticated Users" not in out
    # .NET instead of Get-Acl: started from PowerShell 7 (as in CI), Windows PowerShell finds the newer
    # version of the module Get-Acl lives in and cannot load it. Rules are read as SIDs because SDDL text
    # abbreviates well-known accounts (the built-in Administrator is "LA").
    script = (
        f"$acl = [System.IO.File]::GetAccessControl('{target}'); $acl.AreAccessRulesProtected; "
        "$acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier]) | "
        "ForEach-Object { '{0} {1} {2}' -f $_.IdentityReference, $_.AccessControlType, $_.FileSystemRights }"
    )
    acl = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, check=True
    ).stdout
    assert acl.splitlines() == ["True", f"{sid} Allow FullControl"]


def test_explicit_program_paths_outside_install_folders_are_ignored(tmp_path: Path) -> None:
    fake = tmp_path / "evil" / "7z.exe"
    fake.parent.mkdir()
    fake.write_bytes(b"MZ")
    assert find_executable("7z", str(fake), base_dir=tmp_path / "app") != fake
    tools = tmp_path / "app" / "tools"
    tools.mkdir(parents=True)
    trusted = tools / "7z.exe"
    trusted.write_bytes(b"MZ")
    assert find_executable("7z", str(trusted), base_dir=tmp_path / "app") == trusted


def test_program_paths_need_the_app_password_and_a_trusted_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    api, _ = _unlocked_api(tmp_path)
    exe = tmp_path / "somewhere" / "bw.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"MZ")

    res = api.update_settings({"bitwardenPath": str(exe)})
    assert res["ok"] is False
    assert api._config.bw_path == ""

    assert api.set_program_path("bitwardenPath", str(exe), "wrong-password-1")["ok"] is False
    res = api.set_program_path("bitwardenPath", str(exe), PASSWORD)
    assert res["ok"] is False and "standard install folder" in res["error"]
    assert api._config.bw_path == ""

    monkeypatch.setattr("disbott.web_api.is_trusted_program_location", lambda *_a: True)
    if _WINDOWS:  # not signed: needs an explicit approval on top
        res = api.set_program_path("bitwardenPath", str(exe), PASSWORD)
        assert res["ok"] is False and res["needsApproval"] is True
        assert api._config.bw_path == ""
    assert api.set_program_path("bitwardenPath", str(exe), PASSWORD, True)["ok"] is True
    assert AppConfig.load(tmp_path).bw_path == str(exe)
    assert api.set_program_path("bitwardenPath", "", PASSWORD)["ok"] is True
    assert AppConfig.load(tmp_path).bw_path == ""


def _signed(monkeypatch: pytest.MonkeyPatch, status: str, publisher: str = "", admin_only: bool = False) -> None:
    from disbott import signatures

    monkeypatch.setattr(signatures, "read_signature", lambda _p, cached=False: signatures.Signature(status, publisher))
    monkeypatch.setattr(signatures, "_is_admin_only", lambda _p: admin_only)


def test_program_signature_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from disbott.signatures import check_program

    exe = tmp_path / "bw.exe"
    exe.write_bytes(b"MZ")

    def verdict(kind: str = "bitwarden", approvals: Any = None) -> tuple[bool, bool, bool]:
        trust = check_program(kind, exe, approvals=approvals or {})
        return trust.allowed, trust.needs_approval, bool(trust.note)

    _signed(monkeypatch, "valid", "Bitwarden Inc.")
    assert verdict() == (True, False, False)
    assert verdict("sevenzip") == (False, True, True)  # validly signed, but by somebody else
    _signed(monkeypatch, "unsigned", admin_only=True)
    assert verdict("sevenzip") == (True, False, True)  # the official 7-Zip: allowed, with a standing note
    _signed(monkeypatch, "invalid", admin_only=True)
    good = {"bitwarden": {"path": str(exe), "sha256": hashlib.sha256(b"MZ").hexdigest()}}
    assert verdict(approvals=good) == (False, False, True)  # a broken signature cannot be approved away
    _signed(monkeypatch, "unsigned")
    assert verdict() == (False, True, True)
    assert verdict(approvals=good) == (True, False, True)
    exe.write_bytes(b"MX")  # swapped after the approval
    assert verdict(approvals=good) == (False, True, True)


@pytest.mark.skipif(not _WINDOWS, reason="Authenticode is Windows-only")
def test_real_signature_check_detects_a_changed_file(tmp_path: Path) -> None:
    from disbott.signatures import read_signature

    python = Path(sys.executable)
    sig = read_signature(python)
    if sig.status != "valid":
        pytest.skip("this Python is not signed")
    assert sig.publisher == "Python Software Foundation"
    data = bytearray(python.read_bytes())
    data[5000] ^= 1
    changed = tmp_path / "python.exe"
    changed.write_bytes(data)
    assert read_signature(changed).status == "invalid"
    script = tmp_path / "bw.cmd"
    script.write_text("@echo off", encoding="ascii")
    assert read_signature(script).status == "unsigned"


@pytest.mark.skipif(not _WINDOWS, reason="signature policy is Windows-only")
def test_approvals_only_count_when_sealed_by_the_app_password(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    api, _ = _unlocked_api(tmp_path)
    cfg = api._config
    exe = tmp_path / "tools" / "bw.cmd"
    exe.parent.mkdir()
    exe.write_text("@echo off", encoding="ascii")
    monkeypatch.setattr("disbott.config.find_bitwarden", lambda *_a, **_kw: exe)
    assert cfg.resolve_bitwarden() is None
    assert api.get_state()["health"]["bitwarden"] == "blocked"
    with pytest.raises(DisbottError) as err:
        cfg.require_bitwarden()
    assert err.value.code == "ERR_PROGRAM_NOT_APPROVED"

    # Editing config.json (DPAPI without the vault key) approves nothing.
    forged = json.dumps({"bitwarden": {"path": str(exe), "sha256": hashlib.sha256(exe.read_bytes()).hexdigest()}})
    cfg.approved_programs_enc = protect_secret(forged)
    assert cfg.resolve_bitwarden() is None

    # An empty path with approve covers the automatically detected program.
    assert api.set_program_path("bitwardenPath", "", PASSWORD, True)["ok"] is True
    assert AppConfig.load(tmp_path).require_bitwarden() == exe
    assert "You approved exactly this file" in api.get_state()["settings"]["bitwardenNote"]
    vault.lock()
    assert AppConfig.load(tmp_path).resolve_bitwarden() is None  # no approvals while locked


def test_bitwarden_client_checks_the_program_before_every_command(tmp_path: Path) -> None:
    from disbott.bitwarden import BitwardenClient

    exe = tmp_path / "bw.exe"
    exe.write_bytes(b"MZ")
    seen: list[Path] = []

    def refuse(path: Path) -> None:
        seen.append(path)
        raise DisbottError("swapped", code="ERR_PROGRAM_SIGNATURE")

    client = BitwardenClient(exe, verify=refuse)
    with pytest.raises(DisbottError, match="swapped"):
        client._run_bw(["status"])
    assert seen == [exe]


@pytest.mark.skipif(not _WINDOWS, reason="DPAPI is Windows-only")
def test_private_titles_and_restore_journal_need_the_app_password(tmp_path: Path) -> None:
    """H2 part 2: old files are bound to the password on unlock, new ones are written that way."""
    from disbott.models import RetrievalState
    from disbott.staging import _record_private_title_mapping

    titles = tmp_path / "bot_data" / "private_titles.json"
    titles.parent.mkdir()
    journal = tmp_path / "restore" / "Arc" / "Arc.retrieval_state.json"
    journal.parent.mkdir(parents=True)
    _record_private_title_mapping(titles.parent, "vault_1", "Secret.docx")  # no password yet: DPAPI only
    RetrievalState("Arc", extracted=True).save(journal)
    assert "dpapi+k1" not in titles.read_text() + journal.read_text()
    titles.rename(tmp_path / "keep")  # so that first-run setup is allowed
    api, _ = _unlocked_api(tmp_path)
    api.lock()
    (tmp_path / "keep").rename(titles)
    assert api.auth_submit(PASSWORD, "", 15)["ok"] is True

    for path, field in ((titles, "dpapi_titles"), (journal, "dpapi_state")):
        raw = json.loads(path.read_text())
        assert raw["protected"] == "dpapi+k1" and raw[field].startswith("dpapi+k1:")
    key = vault.current_key()
    api.lock()
    with pytest.raises(VaultLockedError):
        RetrievalState.load_or_create(journal, "Arc")
    # A job that started before the lock keeps its key, and does not downgrade the files.
    assert RetrievalState.load_or_create(journal, "Arc", vault_key=key).extracted is True
    _record_private_title_mapping(titles.parent, "vault_2", "Other.docx", vault_key=key)
    raw = json.loads(titles.read_text())
    from disbott.dpapi import unprotect_secret

    assert json.loads(unprotect_secret(raw["dpapi_titles"], vault_key=key)) == {"vault_1": "Secret.docx", "vault_2": "Other.docx"}
    # After a password reset the journal is unreadable; the restore starts a new one.
    assert RetrievalState.load_or_create(journal, "Arc", vault_key=b"x" * 32).extracted is False


def test_reset_covers_titles_damaged_configs_and_the_browser_session(tmp_path: Path) -> None:
    assert stored_secrets_exist(tmp_path) is False
    titles = tmp_path / "bot_data" / "private_titles.json"
    titles.parent.mkdir()
    damaged = tmp_path / "config.json.corrupt-20261222-120000"
    broken = tmp_path / "config.json"
    for path in (titles, damaged, broken):
        path.write_text("{ not json", encoding="utf-8")
        assert stored_secrets_exist(tmp_path) is True, path.name
        path.unlink()
    for path in (titles, damaged, broken):
        path.write_text("{ not json", encoding="utf-8")
    session = tmp_path / "browser_profile" / "Default" / "Cookies"
    session.parent.mkdir(parents=True)
    session.write_bytes(b"session")
    removed = reset_stored_secrets(tmp_path)
    assert "Discord browser session" in removed and damaged.name in removed
    assert not session.exists() and not damaged.exists() and not broken.exists() and not titles.exists()
    assert stored_secrets_exist(tmp_path) is False


def test_upload_bridge_rejects_a_non_ascii_token_cleanly(tmp_path: Path) -> None:
    from disbott.uploader import LocalUploadServer

    m, job, _root = _staged(tmp_path)
    server = LocalUploadServer(m, job / "Arc.staging.json")
    port = server.start()
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(
                f"GET /manifest HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: https://discord.com\r\n"
                "X-Disbott-Token: t\u00f6ken\r\n\r\n".encode("latin-1")
            )
            assert b" 403 " in sock.recv(200)
    finally:
        server.stop()


def test_trusted_uploader_ids_are_validated_in_settings(tmp_path: Path) -> None:
    api, _ = _unlocked_api(tmp_path)
    assert api.update_settings({"trustedUploaderIds": "not-a-number"})["ok"] is False
    assert api.update_settings({"trustedUploaderIds": f"{TRUSTED_ID}, {STRANGER_ID}"})["ok"] is True
    assert AppConfig.load(tmp_path).trusted_uploader_ids == [TRUSTED_ID, STRANGER_ID]
    assert api.get_state()["settings"]["trustedUploaderIds"] == [TRUSTED_ID, STRANGER_ID]


def test_console_paste_script_needs_advanced_mode(tmp_path: Path) -> None:
    api, _ = _unlocked_api(tmp_path)
    api._config.ui_mode = "simplified"
    res = api.copy_paste_script()
    assert res["ok"] is False and "Advanced" in res["error"]


def test_unexpected_errors_reach_the_page_as_generic_text_with_a_reference(tmp_path: Path) -> None:
    api, _ = _unlocked_api(tmp_path)

    def boom(_self: Any) -> Any:
        raise RuntimeError(r"C:\Users\someone\secret\path.txt exploded")

    res = _requires_unlock(boom)(api)
    assert res["ok"] is False
    assert "secret" not in res["error"] and "C:\\" not in res["error"]
    assert re.search(r"ref [0-9A-F]{6}", res["error"])


def test_config_load_clamps_values_and_survives_a_corrupt_file(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text(
        json.dumps({"chunk_size_mb": 999999, "compression_level": -4, "password_length": 3, "idle_lock_minutes": "x"}),
        encoding="utf-8",
    )
    cfg = AppConfig.load(tmp_path)
    assert (cfg.chunk_size_mb, cfg.compression_level, cfg.password_length, cfg.idle_lock_minutes) == (1000, 0, 12, 15)
    assert cfg.load_warnings

    (tmp_path / "config.json").write_text("{not json", encoding="utf-8")
    warnings: list[str] = []
    cfg = AppConfig.load(tmp_path, on_warning=warnings.append)
    assert cfg.chunk_size_mb == 950 and warnings
    assert not (tmp_path / "config.json").exists()
    assert list(tmp_path.glob("config.json.corrupt-*"))


def test_private_title_mode_is_on_by_default_but_explicit_choice_is_kept(tmp_path: Path) -> None:
    assert AppConfig(base_dir=tmp_path).private_title_mode is True
    assert AppConfig.load(tmp_path).private_title_mode is True
    (tmp_path / "config.json").write_text(json.dumps({"private_title_mode": False}), encoding="utf-8")
    assert AppConfig.load(tmp_path).private_title_mode is False
    # A config from before the setting existed is not a new install: its names stay as they were.
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    assert AppConfig.load(tmp_path).private_title_mode is False


@pytest.mark.parametrize("private", [True, False])
def test_nothing_posted_on_discord_carries_the_source_hash(tmp_path: Path, private: bool) -> None:
    """L2/A2: the bridge serves a public copy of the manifest; the local file keeps the hash."""
    import requests

    from disbott.uploader import LocalUploadServer

    m, job, _root = _staged(tmp_path)
    m.private_title = private
    m.original_size = 987654321
    mp = job / "Arc.staging.json"
    m.save(mp)
    server = LocalUploadServer(m, mp)
    server.start()
    try:
        base = f"http://127.0.0.1:{server.port}"
        hdrs = {"Origin": "https://discord.com", "X-Disbott-Token": server.token}
        listing = requests.get(f"{base}/manifest", headers=hdrs, timeout=5).json()
        posted = requests.get(f"{base}/files/Arc.staging.json", headers=hdrs, timeout=5).content
        tail = requests.get(f"{base}/files/Arc.staging.json", headers={**hdrs, "Range": "bytes=10-"}, timeout=5).content
    finally:
        server.stop()
    assert next(f["size"] for f in listing["files"] if f["name"] == "Arc.staging.json") == len(posted)
    assert tail == posted[10:]
    assert m.original_sha256 is not None
    assert m.original_sha256 not in posted.decode() + json.dumps(listing)
    assert ("987654321" in posted.decode()) is not private
    # Still a valid manifest for a new PC, and the file on disk is unchanged.
    remote = StagingManifest.from_dict(json.loads(posted))
    assert remote.original_sha256 is None and remote.original_size == (None if private else 987654321)
    assert remote.chunks == m.chunks
    assert StagingManifest.load(mp).original_sha256 == m.original_sha256


def test_index_attached_on_discord_has_no_source_hash(tmp_path: Path) -> None:
    import asyncio

    from disbott.bot.discord_bot import DisbottTrackerBot

    m, _job, _root = _staged(tmp_path)

    async def run() -> bytes:
        bot = DisbottTrackerBot(AppConfig(base_dir=tmp_path))
        _record(bot.store, m, author=TRUSTED_ID)
        return bot._public_index_file("Arc", "Arc.index.json").fp.read()

    posted = asyncio.run(run())
    assert m.original_sha256 is not None and m.original_sha256.encode() not in posted
    assert json.loads(posted)["original_size"] is None  # its Bitwarden name is the archive name: private
    local = ArchiveTrackerStore(tmp_path / "bot_data" / "tracker_state.json").build_index_manifest("Arc")
    assert local is not None and local.original_sha256 == m.original_sha256


def test_source_facts_come_from_the_bitwarden_notes() -> None:
    from disbott.retrieval import source_facts_from_notes

    sha = "Ab" * 32
    notes = f"Source Name: x\nSource Size: 1234 bytes (1.21 KiB)\nSource SHA-256: {sha} (directory tree)\n"
    assert source_facts_from_notes(notes) == (sha.lower(), 1234)
    assert source_facts_from_notes(None) == (None, None)
    assert source_facts_from_notes("[FAILED_ENCRYPTION] a.7z") == (None, None)


def test_upload_bridge_caps_concurrent_connections(tmp_path: Path) -> None:
    import requests

    from disbott.uploader import _MAX_CONCURRENT_CONNECTIONS, LocalUploadServer

    m, job, _root = _staged(tmp_path)
    srv = LocalUploadServer(m, job / "Arc.staging.json")
    port = srv.start()
    idle: list[socket.socket] = []
    try:
        hdrs = {"Origin": "https://discord.com", "X-Disbott-Token": srv.token}
        for _ in range(_MAX_CONCURRENT_CONNECTIONS):
            s = socket.create_connection(("127.0.0.1", port), timeout=5)
            idle.append(s)
        time.sleep(0.3)
        with pytest.raises(requests.exceptions.ConnectionError):
            requests.get(f"http://127.0.0.1:{port}/manifest", headers=hdrs, timeout=5)
        for s in idle:
            s.close()
        idle.clear()
        deadline = time.time() + 5
        while True:
            try:
                assert requests.get(f"http://127.0.0.1:{port}/manifest", headers=hdrs, timeout=5).status_code == 200
                break
            except requests.exceptions.ConnectionError:
                assert time.time() < deadline
                time.sleep(0.1)
    finally:
        for s in idle:
            s.close()
        srv.stop()


@pytest.mark.skipif(not _WINDOWS, reason="NTFS junctions")
def test_extraction_rejects_junctions(tmp_path: Path) -> None:
    from disbott.sevenzip import _is_link_or_reparse_point, _reject_links_and_reparse_points

    root = tmp_path / "out"
    (root / "inner").mkdir(parents=True)
    (root / "inner" / "ok.txt").write_text("x", encoding="utf-8")
    _reject_links_and_reparse_points(root)  # clean tree passes

    target = tmp_path / "elsewhere"
    target.mkdir()
    junction = root / "inner" / "j"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(target)], check=True, capture_output=True)
    assert _is_link_or_reparse_point(junction)
    with pytest.raises(DisbottError):
        _reject_links_and_reparse_points(root)


def test_restore_never_overwrites_an_existing_folder(tmp_path: Path) -> None:
    from disbott.retrieval import _move_into_place

    partial = tmp_path / ".Arc.partial-1"
    partial.mkdir()
    (partial / "new.txt").write_text("new", encoding="utf-8")
    final = tmp_path / "Arc"
    final.mkdir()
    (final / "new.txt").write_text("old", encoding="utf-8")  # same name as the restored file
    with pytest.raises(DisbottError) as exc:
        _move_into_place(partial, final)
    assert exc.value.code == "ERR_RESTORE_TARGET_EXISTS"
    assert (final / "new.txt").read_text(encoding="utf-8") == "old"
    assert (partial / "new.txt").is_file()  # the restored copy is kept for the user

    fresh = tmp_path / "Fresh"
    _move_into_place(partial, fresh)
    assert (fresh / "new.txt").read_text(encoding="utf-8") == "new"


def test_window_navigation_is_pinned_to_the_local_origin() -> None:
    from disbott.web_gui import _pin_navigation, _same_origin

    home = "http://127.0.0.1:21166/index.html"
    assert _same_origin("http://127.0.0.1:21166/#/settings", home)
    assert not _same_origin("http://127.0.0.1:9999/", home)
    assert not _same_origin("https://example.com/", home)
    assert not _same_origin("file:///C:/x.html", "file:///C:/y.html")

    class _Event:
        def __init__(self) -> None:
            self.handlers: list[Any] = []

        def __iadd__(self, fn: Any) -> "_Event":
            self.handlers.append(fn)
            return self

    class _Args:
        def __init__(self, uri: str) -> None:
            self.Uri = uri
            self.Cancel = False

    class _Webview:
        NavigationStarting = _Event()

    class _Native:
        webview = _Webview()

    class _Window:
        native = _Native()
        real_url = home

    _pin_navigation(_Window())
    handler = _Webview.NavigationStarting.handlers[0]
    for uri, cancelled in (("http://127.0.0.1:21166/index.html#/x", False), ("https://evil.example/", True), ("about:blank", False)):
        args = _Args(uri)
        handler(None, args)
        assert args.Cancel is cancelled, uri


def test_built_ui_ships_a_strict_content_security_policy() -> None:
    html = (_REPO / "disbott" / "web" / "dist" / "index.html").read_text(encoding="utf-8")
    m = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)"', html)
    assert m, "dist/index.html has no CSP meta tag; rebuild the web UI"
    policy = html_lib.unescape(m.group(1))
    assert "script-src 'self'" in policy and "unsafe-eval" not in policy
    assert "object-src 'none'" in policy and "base-uri 'none'" in policy
    # No inline <script> bodies (they would be blocked by the policy anyway).
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>\s*\S", html)


def test_debug_mode_needs_both_flag_and_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    src = (_REPO / "run_gui.py").read_text(encoding="utf-8")
    assert '"--debug" in sys.argv[1:]' in src and 'DISBOTT_WEB_DEBUG' in src


# ---------------------------------------------------------------- A1: launchers use the per-user data folder


def test_run_bot_checks_the_data_folder_not_the_checkout(tmp_path: Path) -> None:
    """A stored token without auth.json in the data folder must stop run_bot.py (fail closed).

    Runs a COPY of run_bot.py: the script migrates state out of its own folder, so running the real
    one would move a developer's config.json into the temp folder.
    """
    import os
    import shutil

    checkout, home = tmp_path / "checkout", tmp_path / "home"
    checkout.mkdir()
    home.mkdir()
    shutil.copy(_REPO / "run_bot.py", checkout / "run_bot.py")
    (home / "config.json").write_text(json.dumps({"discord_bot_token_enc": "dpapi:AAAA"}), encoding="utf-8")
    env = {**os.environ, "DISBOTT_HOME": str(home), "PYTHONPATH": str(_REPO), "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.run(
        [sys.executable, str(checkout / "run_bot.py")], env=env, capture_output=True, text=True, timeout=60, check=False
    )
    assert proc.returncode == 1
    assert "ERR_AUTH_MISSING" in proc.stderr


def test_launchers_never_pass_the_checkout_as_the_state_folder() -> None:
    for name in ("run_bot.py", "run_gui.py"):
        src = (_REPO / name).read_text(encoding="utf-8")
        assert "resolve_app_home(_ROOT)" in src
        assert "AppConfig.load(_ROOT)" not in src and "launch_web_gui(_ROOT" not in src
