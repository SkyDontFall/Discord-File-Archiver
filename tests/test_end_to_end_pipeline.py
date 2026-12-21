"""End-to-end staging, bot tracking, resumable download, and decryption tests."""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import threading
from typing import Any

import pytest

from disbott.bot.tracker import ArchiveTrackerStore
from disbott.cli import build_parser
from disbott.config import AppConfig, find_sevenzip
from disbott.discord_api import DiscordRestClient
from disbott.downloader import download_chunk_with_resume
from disbott.exceptions import DisbottError, ManifestError, SevenZipError
from disbott.models import IndexChunk, IndexManifest, StagingChunk, StagingManifest
from disbott.retrieval import retrieve_and_restore
from disbott.retry import RetryPolicy
from disbott.sevenzip import SevenZipClient
from disbott.staging import cleanup_verified_staging, prepare_and_stage, verify_staging_against_index
from disbott.web_api import DisbottWebApi

TRUSTED_ID = "555000000000000001"

_SEVENZIP = find_sevenzip()


class FakeBitwarden:
    """In-memory fake BitwardenClient matching the production interface."""

    def __init__(self, *, fail_unlock: bool = False) -> None:
        self.fail_unlock = fail_unlock
        self.items: dict[str, dict[str, Any]] = {}
        self.deleted_ids: list[str] = []
        self._seq = 0

    def ensure_unlocked(self) -> None:
        return None

    def generate_password(self, length: int = 32) -> str:
        return "T3st#Archive!Secret$Pass99887766"[:length]

    def create_archive_item(
        self,
        archive_filename: str,
        password: str,
        notes: str,
        *,
        item_name: str | None = None,
    ) -> dict[str, Any]:
        self._seq += 1
        item_id = f"bw-{self._seq}"
        item = {
            "id": item_id,
            "name": item_name or archive_filename,
            "notes": notes,
            "login": {"username": archive_filename, "password": password},
        }
        self.items[item_id] = item
        return item

    def archive_item_exists(self, archive_filename: str) -> bool:
        target = archive_filename.lower()
        return any(
            item["login"]["username"].lower() == target or item["name"].lower() == target
            for item in self.items.values()
        )

    def update_item_notes(self, item_id: str, notes: str) -> dict[str, Any]:
        self.items[item_id]["notes"] = notes
        return self.items[item_id]

    def delete_item(self, item_id: str) -> None:
        self.deleted_ids.append(item_id)
        self.items.pop(item_id, None)

    def get_archive_credentials(
        self,
        archive_filename: str,
        *,
        item_name: str | None = None,
        item_id: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        if item_id and item_id in self.items:
            item = self.items[item_id]
            return item, item["login"]["password"]
        for item in self.items.values():
            if item["login"]["username"] == archive_filename or (item_name and item["name"] == item_name):
                return item, item["login"]["password"]
        raise RuntimeError(f"Item not found: {archive_filename}")


class _MockDiscordHandler(BaseHTTPRequestHandler):
    """HTTP server simulating Discord REST API (/channels/.../messages/...) + Range CDN downloads."""

    chunks_by_name: dict[str, bytes] = {}
    msg_map: dict[str, str] = {}
    base_url: str = ""

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path.startswith("/api/v10/channels/222/messages/"):
            msg_id = self.path.rsplit("/", 1)[-1]
            filename = self.msg_map.get(msg_id)
            if not filename:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(
                {
                    "id": msg_id,
                    "author": {"id": TRUSTED_ID},
                    "attachments": [
                        {
                            "id": f"att-{msg_id}",
                            "filename": filename,
                            "size": len(self.chunks_by_name[filename]),
                            "url": f"{self.base_url}/cdn/{filename}",
                        }
                    ],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path.startswith("/cdn/"):
            filename = self.path[len("/cdn/") :]
            data = self.chunks_by_name.get(filename)
            if data is None:
                self.send_response(404)
                self.end_headers()
                return
            range_hdr = self.headers.get("Range")
            if range_hdr and range_hdr.startswith("bytes="):
                start_str = range_hdr[len("bytes=") :].split("-")[0]
                start = int(start_str)
                if start >= len(data):
                    self.send_response(416)
                    self.end_headers()
                    return
                slice_data = data[start:]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                self.send_header("Content-Length", str(len(slice_data)))
                self.end_headers()
                self.wfile.write(slice_data)
                return

            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self.send_response(404)
        self.end_headers()


@pytest.mark.skipif(_SEVENZIP is None, reason="7z.exe is not installed")
def test_full_staging_bot_tracking_and_retrieval_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("disbott.downloader._ALLOW_INSECURE_LOCALHOST_FOR_TESTS", True)
    cfg = AppConfig(base_dir=tmp_path, chunk_size_mb=990, private_title_mode=False)
    bw = FakeBitwarden()
    sz = SevenZipClient(_SEVENZIP)

    # Create source file large enough to split into multiple small test volumes
    src_file = tmp_path / "source" / "important_dataset.bin"
    src_file.parent.mkdir(parents=True)
    raw_payload = os.urandom(3000)
    src_file.write_bytes(raw_payload)

    # Phase 1: Encrypt & Stage
    staging_manifest, staging_json_path = prepare_and_stage(
        src_file,
        cfg,
        archive_name="ImportantBackup",
        bw_client=bw,  # type: ignore[arg-type]
        sz_client=sz,
        volume_spec="800b",
    )
    assert staging_json_path.is_file()
    assert staging_manifest.total_chunks >= 3
    assert staging_manifest.bitwarden_item_id == "bw-1"
    assert bw.items["bw-1"]["login"]["username"] == "ImportantBackup.7z"

    # Phase 2: Bot tracks staged manifest & uploaded chunks
    store = ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json")
    store.register_staging_manifest(staging_manifest, guild_id="111", channel_id="222")

    staging_dir = Path(staging_manifest.staging_dir)
    chunk_bytes: dict[str, bytes] = {}
    msg_map: dict[str, str] = {}
    for idx, ch in enumerate(staging_manifest.chunks, start=1):
        msg_id = str(9000 + idx)
        chunk_file = staging_dir / ch.filename
        chunk_bytes[ch.filename] = chunk_file.read_bytes()
        msg_map[msg_id] = ch.filename
        store.record_uploaded_attachment(
            filename=ch.filename,
            size=ch.size,
            message_id=msg_id,
            channel_id="222",
            guild_id="111",
            attachment_url="https://expired.cdn.invalid/old",  # Intentionally stale!
            author_id=TRUSTED_ID,
            trusted_ids={TRUSTED_ID},
        )

    index_path = store.export_index_file("ImportantBackup", cfg.resolved_bot_data_dir() / "indexes")
    assert index_path is not None

    # Verify staging matches index before cleanup
    loaded_idx = IndexManifest.load(index_path)
    ok, probs = verify_staging_against_index(loaded_idx, cfg.resolved_staging_dir(), trusted_ids={TRUSTED_ID})
    assert ok and not probs

    # Spin up local HTTP mock simulating Discord REST API + Range CDN
    handler_cls = type(
        "_BoundHandler",
        (_MockDiscordHandler,),
        {"chunks_by_name": chunk_bytes, "msg_map": msg_map},
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    handler_cls.base_url = f"http://127.0.0.1:{port}"
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        dc = DiscordRestClient("FakeBotToken_ABCDEFGHIJKLMNOPQRSTUVWXYZ", base_url=f"http://127.0.0.1:{port}/api/v10")

        # Test resumable Range download on first chunk with pre-seeded .part file
        restore_chunks_dir = cfg.resolved_restore_dir() / "ImportantBackup" / "chunks"
        restore_chunks_dir.mkdir(parents=True, exist_ok=True)
        first_chunk_name = staging_manifest.chunks[0].filename
        partial_file = restore_chunks_dir / f"{first_chunk_name}.part"
        partial_file.write_bytes(chunk_bytes[first_chunk_name][:200])

        # Phase 4: Full retrieval + extraction + SHA-256 verification
        extracted_dir = retrieve_and_restore(
            index_path,
            cfg,
            bw_client=bw,  # type: ignore[arg-type]
            sz_client=sz,
            discord_client=dc,
        )
        restored_file = extracted_dir / "important_dataset.bin"
        assert restored_file.read_bytes() == raw_payload

        # The copy of the index on Discord has no source hash; the Bitwarden notes still catch bad content.
        public_index = tmp_path / "from_discord.index.json"
        public_index.write_bytes(loaded_idx.public_bytes())
        assert IndexManifest.load(public_index).original_sha256 is None
        notes = bw.items["bw-1"]["notes"]
        bw.items["bw-1"]["notes"] = notes.replace(str(staging_manifest.original_sha256), "0" * 64)
        with pytest.raises(DisbottError) as mismatch:
            retrieve_and_restore(
                public_index, cfg, output_dir=tmp_path / "again",
                bw_client=bw, sz_client=sz, discord_client=dc,  # type: ignore[arg-type]
            )
        assert mismatch.value.code == "ERR_RESTORED_HASH_MISMATCH"
        bw.items["bw-1"]["notes"] = notes

        # Test staging cleanup gate: refuses if incomplete, succeeds when complete
        bad_idx = IndexManifest.load(index_path)
        bad_idx.verified_complete = False
        with pytest.raises(DisbottError):
            cleanup_verified_staging(
                bad_idx, cfg.resolved_staging_dir(), trusted_ids={TRUSTED_ID}, discord=dc, forum_id="222"
            )

        removed = cleanup_verified_staging(
            loaded_idx, cfg.resolved_staging_dir(), trusted_ids={TRUSTED_ID}, discord=dc, forum_id="222"
        )
        assert not removed.exists()
    finally:
        server.shutdown()
        server.server_close()


def test_staging_rollback_on_7z_failure(tmp_path: Path) -> None:
    cfg = AppConfig(base_dir=tmp_path)
    bw = FakeBitwarden()

    src_file = tmp_path / "doc.txt"
    src_file.write_text("hello", encoding="utf-8")

    class BrokenSevenZip:
        def create_split_archive(self, *args: Any, **kwargs: Any) -> list[Path]:
            raise SevenZipError("Simulated fatal 7z error", exit_code=2, retryable=False)

    with pytest.raises(SevenZipError):
        prepare_and_stage(
            src_file,
            cfg,
            archive_name="BrokenJob",
            bw_client=bw,  # type: ignore[arg-type]
            sz_client=BrokenSevenZip(),  # type: ignore[arg-type]
        )

    # Bitwarden item created before compression should have been rolled back
    assert bw.deleted_ids == ["bw-1"]
    assert not bw.items
    assert not (cfg.resolved_staging_dir() / "BrokenJob").exists()


def test_corrupted_chunk_download_triggers_hash_mismatch_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("disbott.downloader._ALLOW_INSECURE_LOCALHOST_FOR_TESTS", True)
    handler_cls = type(
        "_CorruptHandler",
        (_MockDiscordHandler,),
        {"chunks_by_name": {"c.7z.001": b"corrupted-bytes"}, "msg_map": {}},
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        with pytest.raises(DisbottError) as exc_info:
            download_chunk_with_resume(
                lambda: f"http://127.0.0.1:{port}/cdn/c.7z.001",
                tmp_path / "c.7z.001",
                expected_size=len(b"corrupted-bytes"),
                expected_sha256="0" * 64,
                retry_policy=RetryPolicy(max_attempts=2, base_delay=0.05),
            )
        assert exc_info.value.code == "ERR_CHUNK_HASH_MISMATCH"
    finally:
        server.shutdown()
        server.server_close()


def test_incomplete_index_refuses_retrieval(tmp_path: Path) -> None:
    idx_path = tmp_path / "partial.index.json"
    IndexManifest(
        archive_name="Partial",
        archive_filename="Partial.7z",
        bitwarden_item_name="Partial.7z",
        total_chunks=2,
        verified_complete=False,
        guild_id="1",
        channel_id="2",
        missing_indices=[1, 2],
    ).save(idx_path)

    with pytest.raises(ManifestError):
        retrieve_and_restore(idx_path, AppConfig(base_dir=tmp_path))


def test_cli_parser_and_web_bridge_smoke(tmp_path: Path) -> None:
    parser = build_parser()
    parsed = parser.parse_args(["preflight", "--discord"])
    assert parsed.command == "preflight"
    assert parsed.discord is True

    api = DisbottWebApi(
        tmp_path,
        emit=lambda _e: None,
        dialogs=None,  # type: ignore[arg-type]
        open_path=lambda _p: None,
        start_security_thread=False,
    )
    assert api.auth_submit("TestPass!2026", "TestPass!2026", 15)["ok"] is True
    state = api.get_state()
    assert state["locked"] is False
    assert {"backup", "restore", "archives", "settings", "health"} <= set(state)
    api.lock("test done")


@pytest.mark.skipif(_SEVENZIP is None, reason="7z.exe is not installed")
def test_private_title_mode_obfuscates_discord_filenames_and_manifest(tmp_path: Path) -> None:
    cfg = AppConfig(base_dir=tmp_path, chunk_size_mb=990, private_title_mode=True)
    bw = FakeBitwarden()
    sz = SevenZipClient(_SEVENZIP)

    src_file = tmp_path / "HighlySensitiveTaxReturn2026.txt"
    src_file.write_text("confidential-data", encoding="utf-8")

    manifest, manifest_path = prepare_and_stage(
        src_file,
        cfg,
        bw_client=bw,  # type: ignore[arg-type]
        sz_client=sz,
        volume_spec="1m",
    )
    assert manifest.archive_name.startswith("vault_")
    assert "HighlySensitiveTaxReturn2026" not in manifest.original_name
    assert "HighlySensitiveTaxReturn2026" not in manifest_path.read_text(encoding="utf-8")
    # Real source name is preserved inside Bitwarden notes
    assert "HighlySensitiveTaxReturn2026.txt" in bw.items["bw-1"]["notes"]


def test_verify_and_cleanup_staging_with_discord_normalized_filenames(tmp_path: Path, fake_discord: Any) -> None:
    staging_root = tmp_path / "staging"
    archive_name = "Pentum_-_Smaller_FIles_(Excluding_EnvAssets_and_faction_folders)"
    archive_filename = f"{archive_name}.7z"
    job_dir = staging_root / archive_name
    job_dir.mkdir(parents=True)

    c1 = job_dir / f"{archive_filename}.001"
    c2 = job_dir / f"{archive_filename}.002"
    c1.write_bytes(b"chunk-1-data")
    c2.write_bytes(b"chunk-2")

    store = ArchiveTrackerStore(tmp_path / "tracker_state.json")
    manifest = StagingManifest(
        archive_name=archive_name,
        archive_filename=archive_filename,
        original_name="Pentum - Smaller FIles (Excluding EnvAssets and faction folders)",
        original_size=19,
        original_sha256="a" * 64,
        is_directory=True,
        chunk_size_mb=950,
        total_chunks=2,
        bitwarden_item_name=archive_filename,
        bitwarden_item_id="bw-pentum",
        staging_dir=str(job_dir),
        chunks=[
            StagingChunk(1, c1.name, len(b"chunk-1-data"), hashlib.sha256(b"chunk-1-data").hexdigest()),
            StagingChunk(2, c2.name, len(b"chunk-2"), hashlib.sha256(b"chunk-2").hexdigest()),
        ],
    )
    # Written directly: the atomic-save temp name would push this deliberately long path past MAX_PATH.
    (job_dir / f"{archive_name}.staging.json").write_text(json.dumps(manifest.to_dict()), encoding="utf-8")
    store.register_staging_manifest(manifest, guild_id="111", channel_id="555")
    # Discord CDN strips '(' and ')' from uploaded attachment filenames
    discord_base = "Pentum_-_Smaller_FIles_Excluding_EnvAssets_and_faction_folders.7z"
    store.record_uploaded_attachment(
        filename=f"{discord_base}.001",
        size=len(b"chunk-1-data"),
        message_id="9001",
        channel_id="555",
        guild_id="111",
        attachment_url="https://cdn.example/001",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )
    store.record_uploaded_attachment(
        filename=f"{discord_base}.002",
        size=len(b"chunk-2"),
        message_id="9002",
        channel_id="555",
        guild_id="111",
        attachment_url="https://cdn.example/002",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )

    index = store.build_index_manifest(archive_name)
    assert index is not None and index.verified_complete is True

    ok, problems = verify_staging_against_index(index, staging_root, trusted_ids={TRUSTED_ID})
    assert ok and not problems

    # Extra unrecognized chunk on disk or size mismatch must still fail verification
    extra = job_dir / f"{archive_filename}.003"
    extra.write_bytes(b"stray")
    ok_extra, probs_extra = verify_staging_against_index(index, staging_root, trusted_ids={TRUSTED_ID})
    assert not ok_extra
    assert any("003" in p for p in probs_extra)
    extra.unlink()

    # Normalized index.archive_name without parentheses should also match and clean job_dir
    norm_only_idx = IndexManifest(
        archive_name="Pentum_-_Smaller_FIles_Excluding_EnvAssets_and_faction_folders",
        archive_filename=discord_base,
        bitwarden_item_name=archive_filename,
        total_chunks=2,
        verified_complete=True,
        guild_id="111",
        channel_id="555",
        chunks=[
            IndexChunk(1, f"{discord_base}.001", len(b"chunk-1-data"), "9001", "555", "111", "u1", "a1", hashlib.sha256(b"chunk-1-data").hexdigest(), author_id=TRUSTED_ID),
            IndexChunk(2, f"{discord_base}.002", len(b"chunk-2"), "9002", "555", "111", "u2", "a2", hashlib.sha256(b"chunk-2").hexdigest(), author_id=TRUSTED_ID),
        ],
    )
    ok_norm, probs_norm = verify_staging_against_index(norm_only_idx, staging_root, trusted_ids={TRUSTED_ID})
    assert ok_norm and not probs_norm

    fake_discord.add_file("555", "9001", f"{discord_base}.001", b"chunk-1-data")
    fake_discord.add_file("555", "9002", f"{discord_base}.002", b"chunk-2")
    removed = cleanup_verified_staging(
        index, staging_root, trusted_ids={TRUSTED_ID}, discord=fake_discord, forum_id="222"
    )
    assert removed == job_dir.resolve()
    assert not job_dir.exists()


def test_staging_and_restore_progress_callbacks_cover_all_phases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("disbott.downloader._ALLOW_INSECURE_LOCALHOST_FOR_TESTS", True)
    from disbott.hashing import compute_sources_sha256
    from disbott.sevenzip import _PROGRESS_RE

    # 1. 7z progress regex must ignore '%' inside filenames
    assert _PROGRESS_RE.findall("\r    \r 42% 1 + 100%test.bin") == ["42"]

    # 2. Directory SHA-256 reports intermediate byte progress
    src_dir = tmp_path / "src_folder"
    src_dir.mkdir()
    (src_dir / "a.bin").write_bytes(b"a" * 4000)
    (src_dir / "b.bin").write_bytes(b"b" * 6000)
    hash_updates: list[tuple[int, int]] = []
    compute_sources_sha256([src_dir], progress_cb=lambda d, t: hash_updates.append((d, t)))
    assert (4000, 10000) in hash_updates
    assert hash_updates[-1] == (10000, 10000)

    # 3. prepare_and_stage emits progress across hashing, 7z create, 7z test, and chunk hashing
    class _StubSz:
        def create_split_archive(self, *, archive_base_path: Path, progress_cb=None, **_kw):
            archive_base_path.parent.mkdir(parents=True, exist_ok=True)
            if progress_cb:
                progress_cb(0)
                progress_cb(50)
                progress_cb(100)
            v1 = Path(f"{archive_base_path}.001")
            v1.write_bytes(b"stub-encrypted-volume-data")
            return [v1]

        def test_archive(self, _vol, _pw, progress_cb=None, **_kw):
            if progress_cb:
                progress_cb(50)
                progress_cb(100)

        def extract_archive(self, _vol, output_dir: Path, _pw, progress_cb=None, **_kw):
            shutil.copytree(src_dir, output_dir / "src_folder", dirs_exist_ok=True)
            if progress_cb:
                progress_cb(50)
                progress_cb(100)

    cfg = AppConfig(base_dir=tmp_path)
    bw = FakeBitwarden()
    stage_pcts: list[int] = []
    manifest, _mpath = prepare_and_stage(
        src_dir,
        cfg,
        bw_client=bw,  # type: ignore[arg-type]
        sz_client=_StubSz(),  # type: ignore[arg-type]
        progress_cb=stage_pcts.append,
    )
    assert stage_pcts == sorted(stage_pcts)
    assert any(0 < p <= 15 for p in stage_pcts)
    assert any(17 <= p <= 68 for p in stage_pcts)
    assert any(68 < p <= 84 for p in stage_pcts)
    assert any(84 < p <= 99 for p in stage_pcts)
    assert stage_pcts[-1] == 100

    # 4. retrieve_and_restore reports smooth byte-level download progress even on a 1-chunk archive
    chunk_bytes = (Path(manifest.staging_dir) / manifest.chunks[0].filename).read_bytes()
    chunk_sha = manifest.chunks[0].sha256

    class _StreamHandler(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(chunk_bytes)))
            self.end_headers()
            self.wfile.write(chunk_bytes)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _StreamHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        idx_path = tmp_path / "one.index.json"
        IndexManifest(
            archive_name=manifest.archive_name,
            archive_filename=manifest.archive_filename,
            original_name=manifest.original_name,
            original_size=manifest.original_size,
            chunk_size_mb=950,
            total_chunks=1,
            bitwarden_item_name=manifest.bitwarden_item_name,
            bitwarden_item_id=manifest.bitwarden_item_id,
            verified_complete=True,
            guild_id="1",
            channel_id="2",
            chunks=[
                IndexChunk(
                    1,
                    manifest.chunks[0].filename,
                    len(chunk_bytes),
                    "10",
                    "2",
                    "1",
                    "https://discord.com/channels/1/2/10",
                    f"http://127.0.0.1:{port}/chunk.001",
                    sha256=chunk_sha,
                )
            ],
        ).save(idx_path)

        restore_events: list[tuple[str, float, str]] = []
        retrieve_and_restore(
            idx_path,
            cfg,
            bw_client=bw,  # type: ignore[arg-type]
            sz_client=_StubSz(),  # type: ignore[arg-type]
            overall_progress_cb=lambda ph, pct, lbl: restore_events.append((ph, pct, lbl)),
        )
        phases = [ph for ph, _p, _l in restore_events]
        pcts = [p for _ph, p, _l in restore_events]
        assert "links" in phases and "download" in phases and "extract" in phases
        assert pcts == sorted(pcts)
        assert any(ph == "download" and p > 5.0 for ph, p, _l in restore_events)
        assert restore_events[-1][:2] == ("done", 100.0)
    finally:
        srv.shutdown()
        srv.server_close()
