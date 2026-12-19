"""Security regression tests covering path traversal, injection, CORS/DNS rebinding, and URL safety."""

from __future__ import annotations

from pathlib import Path
import sys
from typing import Any
import webbrowser

import pytest
import requests

from disbott.bitwarden import BitwardenClient
from disbott.bot.tracker import ArchiveTrackerStore, parse_chunk_filename
from disbott.config import AppConfig, find_executable, find_sevenzip
from disbott.discord_api import DiscordRestClient, validate_discord_channel_url
from disbott.downloader import download_chunk_with_resume
from disbott.exceptions import BitwardenError, DiscordAPIError, DisbottError, ManifestError, SevenZipError
from disbott.logging_utils import configure_logging
from disbott.models import IndexManifest, StagingChunk, StagingManifest
from disbott.sevenzip import SevenZipClient
from disbott.uploader import LocalUploadServer, collect_upload_files
from disbott.web_api import DisbottWebApi


@pytest.mark.parametrize(
    "bad_name",
    ["../evil", "..\\evil", "a/b", "C:\\temp\\x", ".", "..", "name:stream", "bad\x00name", "trailing."],
)
def test_manifest_and_chunk_parser_reject_path_traversal(bad_name: str) -> None:
    assert parse_chunk_filename(f"{bad_name}.7z.001") is None

    with pytest.raises(ManifestError):
        IndexManifest.from_dict(
            {
                "archive_name": bad_name,
                "archive_filename": "ok.7z",
                "bitwarden_item_name": "ok.7z",
                "total_chunks": 1,
                "verified_complete": True,
                "guild_id": "1",
                "channel_id": "2",
                "chunks": [],
            }
        )

    with pytest.raises(ManifestError):
        StagingManifest.from_dict(
            {
                "archive_name": "ok",
                "archive_filename": "ok.7z",
                "original_name": "file.bin",
                "original_size": 10,
                "is_directory": False,
                "chunk_size_mb": 950,
                "total_chunks": 1,
                "bitwarden_item_name": "ok.7z",
                "staging_dir": "C:\\staging",
                "chunks": [{"index": 1, "filename": bad_name, "size": 10, "sha256": "a" * 64}],
            }
        )


def test_collect_upload_files_blocks_non_chunk_arbitrary_file_disclosure(tmp_path: Path) -> None:
    secret_file = tmp_path / "id_rsa"
    secret_file.write_text("PRIVATE-KEY", encoding="utf-8")

    manifest_path = tmp_path / "demo.staging.json"
    manifest = StagingManifest(
        archive_name="demo",
        archive_filename="demo.7z",
        original_name="file.bin",
        original_size=10,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name="demo.7z",
        bitwarden_item_id=None,
        staging_dir=str(tmp_path),
        chunks=[StagingChunk(index=1, filename="id_rsa", size=11, sha256="a" * 64)],
    )
    with pytest.raises(DisbottError) as exc_info:
        collect_upload_files(manifest, manifest_path)
    assert exc_info.value.code == "ERR_UNSAFE_PATH"


def test_local_upload_server_cors_host_rebinding_and_body_cap(tmp_path: Path) -> None:
    job_dir = tmp_path / "staging" / "sec"
    job_dir.mkdir(parents=True)
    c1 = job_dir / "sec.7z.001"
    c1.write_bytes(b"abc")
    manifest = StagingManifest(
        archive_name="sec",
        archive_filename="sec.7z",
        original_name="src.bin",
        original_size=3,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name="sec.7z",
        bitwarden_item_id=None,
        staging_dir=str(job_dir),
        chunks=[StagingChunk(index=1, filename="sec.7z.001", size=3, sha256="a" * 64)],
    )
    mp = job_dir / "sec.staging.json"
    manifest.save(mp)

    srv = LocalUploadServer(manifest, mp)
    port = srv.start()
    try:
        base = f"http://127.0.0.1:{port}"
        hdrs = {"Origin": "https://discord.com"}

        # DNS rebinding Host header and localhost alias must be rejected
        rebind = requests.get(
            f"{base}/manifest",
            params={"token": srv.token},
            headers={"Host": "evil.attacker", "Origin": "https://discord.com"},
            timeout=5,
        )
        assert rebind.status_code == 403

        localhost_hdr = requests.get(
            f"{base}/manifest",
            params={"token": srv.token},
            headers={"Host": f"localhost:{port}", "Origin": "https://discord.com"},
            timeout=5,
        )
        assert localhost_hdr.status_code == 403

        # Allowed Discord origin is reflected; missing or untrusted origin is rejected with 403
        ok_opt = requests.options(f"{base}/manifest", headers=hdrs, timeout=5)
        assert ok_opt.status_code == 204
        assert ok_opt.headers.get("Access-Control-Allow-Origin") == "https://discord.com"

        bad_opt = requests.options(f"{base}/manifest", headers={"Origin": "https://evil.example"}, timeout=5)
        assert bad_opt.status_code == 403
        assert bad_opt.headers.get("Access-Control-Allow-Origin") is None

        missing_origin = requests.get(f"{base}/manifest", params={"token": srv.token}, timeout=5)
        assert missing_origin.status_code == 403

        # Oversized status body is rejected with 413
        huge_payload = "x" * (70 * 1024)
        big_post = requests.post(
            f"{base}/status",
            params={"token": srv.token},
            headers=hdrs,
            data=huge_payload,
            timeout=5,
        )
        assert big_post.status_code == 413
    finally:
        srv.stop()


def test_cli_argument_injection_guards(tmp_path: Path) -> None:
    sz_exe = find_sevenzip()
    if sz_exe is not None:
        sz = SevenZipClient(sz_exe)
        src = tmp_path / "f.txt"
        src.write_text("hi", encoding="utf-8")
        with pytest.raises(SevenZipError):
            sz.create_split_archive(src, tmp_path / "out.7z", "bad\npassword")
        with pytest.raises(SevenZipError):
            sz.create_split_archive(src, tmp_path / "out.7z", "GoodPass1!", volume_spec="1m;calc")

    fake_bw = tmp_path / "bw.exe"
    fake_bw.write_bytes(b"")
    bw = BitwardenClient(fake_bw, session_key="SESSION_VALID_TOKEN_123")
    bw.ensure_unlocked = lambda: None  # type: ignore[method-assign]
    with pytest.raises(BitwardenError):
        bw.delete_item("--permanent")
    with pytest.raises(BitwardenError):
        bw.get_archive_credentials("-badflag")

    dc = DiscordRestClient("BotToken_ABCDEFGHIJKLMNOP")
    with pytest.raises(DiscordAPIError):
        dc.verify_channel_access("123/../../guilds")
    with pytest.raises(DiscordAPIError):
        dc.get_message("12345", "msg_not_numeric")


def test_unsafe_url_schemes_blocked_in_downloader_and_web_ui(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ManifestError) as exc_info:
        download_chunk_with_resume(lambda: "file:///C:/Windows/win.ini", tmp_path / "out.bin")
    assert exc_info.value.code == "ERR_UNSAFE_URL"

    api = DisbottWebApi(
        tmp_path,
        emit=lambda _e: None,
        dialogs=None,  # type: ignore[arg-type]
        open_path=lambda _p: None,
        start_security_thread=False,
    )
    assert api.auth_submit("TestPass!2026", "TestPass!2026", 15)["ok"] is True
    opened_urls: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda u, *_a, **_k: opened_urls.append(u) or True)

    for bad in (
        "https://evil.example/phish",
        "file:///C:/Windows/win.ini",
        "javascript:alert(1)",
        "https://discord.com.evil.example/channels/111/222/333",
    ):
        assert api.open_external(bad)["ok"] is False, bad
    assert opened_urls == []

    assert api.open_external("https://discord.com/channels/111/222/333")["ok"] is True
    assert opened_urls == ["https://discord.com/channels/111/222/333"]
    api.lock("test done")


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///C:/Windows/win.ini",
        "javascript:alert(1)",
        "http://discord.com/channels/111/222",
        "https://evil.com/channels/111/222",
        "https://discord.com/channels/@me/222",
        "https://discord.com/login",
    ],
)
def test_validate_discord_channel_url_allowlist(bad_url: str) -> None:
    with pytest.raises(DiscordAPIError) as exc_info:
        validate_discord_channel_url(bad_url)
    assert exc_info.value.code == "ERR_UNSAFE_URL"


def test_find_executable_never_picks_cwd_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rogue = tmp_path / "rogue7z.exe"
    rogue.write_bytes(b"evil")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert find_executable("rogue7z") is None
    assert find_executable("rogue7z", explicit_path=str(rogue)) is None


def test_staging_manifest_strips_local_paths_and_scrubs_cdn_urls(tmp_path: Path) -> None:
    job_dir = tmp_path / "staging" / "priv"
    job_dir.mkdir(parents=True)
    c1 = job_dir / "priv.7z.001"
    c1.write_bytes(b"123")
    mp = job_dir / "priv.staging.json"
    manifest = StagingManifest(
        archive_name="priv",
        archive_filename="priv.7z",
        original_name="priv",
        original_size=3,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name="priv.7z",
        bitwarden_item_id="bw-1",
        staging_dir=r"C:\Users\example\SecretFolder",
        private_title=True,
        chunks=[StagingChunk(1, "priv.7z.001", 3, "a" * 64)],
    )
    manifest.save(mp)
    raw_json = mp.read_text(encoding="utf-8")
    assert r"C:\Users" not in raw_json
    assert '"staging_dir": "."' in raw_json

    reloaded = StagingManifest.load(mp)
    files = collect_upload_files(reloaded, mp)
    assert files == [mp.resolve(), c1.resolve()]

    # Verify signed CDN URLs and upload bridge tokens are scrubbed from logs
    logs_dir = tmp_path / "logs"
    logger = configure_logging(logs_dir)
    logger.warning(
        "Fetched https://cdn.discordapp.com/attachments/1/2/a.bin?ex=67abc&is=67000&hm=deadbeef "
        "and http://127.0.0.1:9999/manifest?token=SECRET_BRIDGE_TOK app_password=MyPass123!"
    )
    for h in logger.handlers:
        h.flush()
    log_txt = (logs_dir / "disbott.log").read_text(encoding="utf-8")
    assert "deadbeef" not in log_txt
    assert "SECRET_BRIDGE_TOK" not in log_txt
    assert "MyPass123!" not in log_txt

    if sys.platform == "win32":
        state_file = tmp_path / "bot_data" / "tracker_state.json"
        store = ArchiveTrackerStore(state_file)
        store.register_total_chunks("SecretArc", 1, guild_id="1", channel_id="2")
        state_raw = state_file.read_text(encoding="utf-8")
        assert "SecretArc" not in state_raw
        assert "dpapi:" in state_raw
        reloaded_store = ArchiveTrackerStore(state_file)
        assert "secretarc" in reloaded_store.archives


def test_downloader_and_cdn_reject_ssrf_http_and_cross_host_redirects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad_url in (
        "http://cdn.discordapp.com/attachments/1/2/a.7z.001",
        "https://evil.example/a.7z.001",
        "http://127.0.0.1:8080/secret",
        "https://169.254.169.254/latest/meta-data/",
    ):
        with pytest.raises(ManifestError) as exc_info:
            download_chunk_with_resume(lambda u=bad_url: u, tmp_path / "out.bin")
        assert exc_info.value.code == "ERR_UNSAFE_URL"

    class _FakeResp:
        def __init__(self, status_code: int, headers: dict[str, str]) -> None:
            self.status_code = status_code
            self.headers = headers

        def close(self) -> None:
            return None

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

    monkeypatch.setattr(
        requests,
        "get",
        lambda *_a, **_kw: _FakeResp(302, {"Location": "http://127.0.0.1:9999/steal"}),
    )
    with pytest.raises(ManifestError) as redir_exc:
        download_chunk_with_resume(
            lambda: "https://cdn.discordapp.com/attachments/1/2/a.7z.001",
            tmp_path / "out2.bin",
        )
    assert redir_exc.value.code == "ERR_UNSAFE_URL"

    dc = DiscordRestClient("BotToken_ABCDEFGHIJKLMNOP")
    with pytest.raises(DiscordAPIError) as cdn_exc:
        dc.fetch_attachment_bytes("https://cdn.discordapp.com/attachments/1/2/a.staging.json")
    assert cdn_exc.value.code == "ERR_UNSAFE_URL"


def test_bitwarden_blocks_flag_and_cmd_metachar_injection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    fake_cmd = tmp_path / "bw.cmd"
    fake_cmd.write_text("@echo off\r\n", encoding="utf-8")
    bw = BitwardenClient(fake_cmd, session_key="SESSION_VALID_TOKEN_123")
    bw.ensure_unlocked = lambda: None  # type: ignore[method-assign]

    with pytest.raises(BitwardenError):
        bw.get_archive_credentials("ok.7z", item_name="--delete")
    with pytest.raises(BitwardenError):
        bw._run_bw(["list", "items", "--search", "foo & calc.exe"])

    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        if "sync" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "ok", "")
        return subprocess.CompletedProcess(
            cmd,
            0,
            '[{"id":"bw-1","name":"Safe & Sound","login":{"username":"ok.7z","password":"Pw!1234567890"}}]',
            "",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    item, pw = bw.get_archive_credentials("ok.7z", item_name="Safe & Sound")
    assert item["id"] == "bw-1"
    assert pw == "Pw!1234567890"
    assert all("--search" not in c for c in seen_cmds)


def test_sevenzip_blocks_pre_extraction_symlinks_and_strips_bw_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_7z = tmp_path / "7z.exe"
    fake_7z.write_bytes(b"")
    vol = tmp_path / "demo.7z.001"
    vol.write_bytes(b"dummy")
    sz = SevenZipClient(fake_7z)

    monkeypatch.setenv("BW_SESSION", "SENSITIVE_VAULT_SESSION_999")
    seen_envs: list[dict[str, str]] = []

    class _FakeProc:
        def __init__(self) -> None:
            import io

            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO(
                b"----------\nPath = sub\nAttributes = L\nSymbolic Link = C:\\Windows\\System32\n\n"
            )
            self.stderr = io.BytesIO(b"")
            self.returncode = 0

        def wait(self) -> int:
            return 0

    import subprocess

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
        seen_envs.append(dict(kwargs.get("env") or {}))
        assert cmd[1] == "l"  # extraction 'x' must never run when pre-check fails
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    with pytest.raises(SevenZipError) as exc_info:
        sz.extract_archive(vol, tmp_path / "out", "StrongPass!1")
    assert exc_info.value.code == "ERR_UNSAFE_SYMLINK"
    assert len(seen_envs) == 1
    assert "BW_SESSION" not in seen_envs[0]


def test_private_title_mode_never_leaks_original_name_through_sync(tmp_path: Path) -> None:
    from disbott.models import IndexManifest
    from disbott.scan import sync_archive_with_discord
    from disbott.staging import prepare_and_stage

    class _MockBw:
        def ensure_unlocked(self) -> None:
            return None

        def generate_password(self, length: int = 32) -> str:
            return "StrongGeneratedPassword!2026_"[:length]

        def create_archive_item(
            self,
            archive_filename: str,
            password: str,
            notes: str,
            *,
            item_name: str | None = None,
        ) -> dict[str, Any]:
            return {"id": "bw-priv-1", "name": item_name or archive_filename}

        def update_item_notes(self, item_id: str, _notes: str) -> dict[str, Any]:
            return {"id": item_id}

    class _MockSz:
        def create_split_archive(
            self,
            source_path: Any,
            archive_base_path: Path,
            password: str,
            **_kw: Any,
        ) -> list[Path]:
            archive_base_path.parent.mkdir(parents=True, exist_ok=True)
            p = archive_base_path.with_name(archive_base_path.name + ".001")
            p.write_bytes(b"encrypted-data")
            return [p]

        def test_archive(self, *_a: Any, **_kw: Any) -> None:
            return None

    cfg = AppConfig(base_dir=tmp_path, private_title_mode=True)
    src = tmp_path / "TopSecretPayroll.xlsx"
    src.write_bytes(b"payroll-secret")
    manifest, _mp = prepare_and_stage(
        src,
        cfg,
        private_title_mode=True,
        bw_client=_MockBw(),  # type: ignore[arg-type]
        sz_client=_MockSz(),  # type: ignore[arg-type]
    )
    assert "TopSecretPayroll" not in manifest.bitwarden_item_name
    assert "TopSecretPayroll" not in manifest.original_name

    # Syncing to tracker and exporting index must preserve privacy
    store = ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json")
    store.register_staging_manifest(manifest, guild_id="1", channel_id="2")
    idx_path = store.export_index_file(manifest.archive_name, cfg.resolved_bot_data_dir() / "indexes")
    assert idx_path is not None
    exported = idx_path.read_text(encoding="utf-8")
    assert "TopSecretPayroll" not in exported
    assert IndexManifest.load(idx_path).bitwarden_item_name == manifest.archive_filename


def test_exception_tracebacks_and_dpapi_downgrade_are_protected(tmp_path: Path) -> None:
    from disbott.auth import AppAuthManager
    from disbott.dpapi import unprotect_secret
    from disbott.exceptions import AuthError

    logs_dir = tmp_path / "logs"
    logger = configure_logging(logs_dir)
    try:
        raise RuntimeError("Crash with ?ex=1&hm=TRACEBACK_SECRET_HMAC and token=BRIDGE_SECRET_999")
    except RuntimeError:
        logger.exception("Unhandled worker failure")
    for h in logger.handlers:
        h.flush()
    err_txt = (logs_dir / "error.log").read_text(encoding="utf-8")
    assert "TRACEBACK_SECRET_HMAC" not in err_txt
    assert "BRIDGE_SECRET_999" not in err_txt

    if sys.platform == "win32":
        with pytest.raises(DisbottError):
            unprotect_secret("plaintext-not-dpapi", require_dpapi_on_windows=True)
        auth_file = tmp_path / "auth.json"
        auth_file.write_text('{"kdf":"scrypt","salt_b64":"AAAA","password_hash":"AAAA"}', encoding="utf-8")
        with pytest.raises(AuthError):
            AppAuthManager(tmp_path).load_record()


def test_uploader_script_uses_header_token_and_rejects_bad_status_index(tmp_path: Path) -> None:
    from disbott.uploader import generate_discord_paste_script

    script = generate_discord_paste_script(port=45678, token="tok_header_only", delay_ms=1000)
    assert "'X-Disbott-Token': TOKEN" in script
    assert "?token=" not in script

    job_dir = tmp_path / "staging" / "sec2"
    job_dir.mkdir(parents=True)
    c1 = job_dir / "sec2.7z.001"
    c1.write_bytes(b"abc")
    manifest = StagingManifest(
        archive_name="sec2",
        archive_filename="sec2.7z",
        original_name="src.bin",
        original_size=3,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name="sec2.7z",
        bitwarden_item_id=None,
        staging_dir=str(job_dir),
        chunks=[StagingChunk(index=1, filename="sec2.7z.001", size=3, sha256="a" * 64)],
    )
    mp = job_dir / "sec2.staging.json"
    manifest.save(mp)
    srv = LocalUploadServer(manifest, mp)
    port = srv.start()
    try:
        res = requests.post(
            f"http://127.0.0.1:{port}/status",
            headers={"Origin": "https://discord.com", "X-Disbott-Token": srv.token},
            json={"event": "file_progress", "index": "not-an-int"},
            timeout=5,
        )
        assert res.status_code == 400
    finally:
        srv.stop()


def test_state_lives_outside_checkout_and_legacy_is_migrated(tmp_path, monkeypatch) -> None:
    from disbott.config import AppConfig, default_data_dir, resolve_app_home

    home = tmp_path / "home"
    legacy = tmp_path / "repo"
    legacy.mkdir()
    (legacy / "config.json").write_text("{}", encoding="utf-8")
    (legacy / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DISBOTT_HOME", str(home))
    assert default_data_dir() == home
    assert resolve_app_home(legacy) == home
    assert (home / "config.json").exists() and (home / "auth.json").exists()
    assert not (legacy / "config.json").exists() and not (legacy / "auth.json").exists()
    assert AppConfig().base_dir == home
