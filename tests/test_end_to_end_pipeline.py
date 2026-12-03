"""End-to-end staging, bot tracking, resumable download, and decryption tests."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
from typing import Any

import pytest

from disbott.bot.tracker import ArchiveTrackerStore
from disbott.cli import build_parser
from disbott.config import AppConfig, find_sevenzip
from disbott.discord_api import DiscordRestClient
from disbott.downloader import download_chunk_with_resume
from disbott.exceptions import DisbottError, ManifestError, SevenZipError
from disbott.gui import DisbottApp
from disbott.models import IndexManifest
from disbott.retrieval import retrieve_and_restore
from disbott.retry import RetryPolicy
from disbott.sevenzip import SevenZipClient
from disbott.staging import cleanup_verified_staging, prepare_and_stage, verify_staging_against_index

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
                    "attachments": [
                        {
                            "id": f"att-{msg_id}",
                            "filename": filename,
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
def test_full_staging_bot_tracking_and_retrieval_roundtrip(tmp_path: Path) -> None:
    cfg = AppConfig(base_dir=tmp_path, chunk_size_mb=990)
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
        )

    index_path = store.export_index_file("ImportantBackup", cfg.resolved_bot_data_dir() / "indexes")
    assert index_path is not None

    # Verify staging matches index before cleanup
    loaded_idx = IndexManifest.load(index_path)
    ok, probs = verify_staging_against_index(loaded_idx, cfg.resolved_staging_dir())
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

        # Test staging cleanup gate: refuses if incomplete, succeeds when complete
        bad_idx = IndexManifest.load(index_path)
        bad_idx.verified_complete = False
        with pytest.raises(DisbottError):
            cleanup_verified_staging(bad_idx, cfg.resolved_staging_dir())

        removed = cleanup_verified_staging(loaded_idx, cfg.resolved_staging_dir())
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


def test_corrupted_chunk_download_triggers_hash_mismatch_error(tmp_path: Path) -> None:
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


def test_cli_parser_and_gui_smoke(tmp_path: Path) -> None:
    parser = build_parser()
    parsed = parser.parse_args(["preflight", "--discord"])
    assert parsed.command == "preflight"
    assert parsed.discord is True

    app = DisbottApp(base_dir=tmp_path)
    app.withdraw()
    app.setup_and_unlock("TestPass!2026")
    app.update_idletasks()
    app._on_close()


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
