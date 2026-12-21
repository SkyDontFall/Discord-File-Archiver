"""Repeat backups of the same source must never be merged with (or skipped as) an earlier upload."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
from typing import Any

import pytest

from disbott.bot.tracker import ArchiveTrackerStore
from disbott.config import AppConfig, find_sevenzip
from disbott.exceptions import BrowserUploadError, DiskSpaceError
from disbott.models import IndexChunk, IndexManifest, StagingChunk, StagingManifest
from disbott.retrieval import retrieve_and_restore
from disbott.sevenzip import SevenZipClient
from disbott.staging import choose_unique_archive_name, prepare_and_stage
from disbott.uploader import LocalUploadServer
from test_end_to_end_pipeline import FakeBitwarden

TRUSTED_ID = "555000000000000001"

_SEVENZIP = find_sevenzip()
_NOW = datetime(2026, 12, 3, 19, 42)


def test_free_name_is_kept(tmp_path: Path) -> None:
    cfg = AppConfig(base_dir=tmp_path)
    assert choose_unique_archive_name("Documents", cfg, FakeBitwarden(), now=_NOW) == ("Documents", None)  # type: ignore[arg-type]


def test_name_known_to_tracker_gets_timestamp(tmp_path: Path) -> None:
    cfg = AppConfig(base_dir=tmp_path)
    ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json").register_total_chunks("documents", 2)
    name, reason = choose_unique_archive_name("Documents", cfg, FakeBitwarden(), now=_NOW)  # type: ignore[arg-type]
    assert name == "Documents_2026-12-03_1942"
    assert reason and "tracker" in reason


def test_name_in_bitwarden_or_staging_gets_timestamp_then_counter(tmp_path: Path) -> None:
    cfg = AppConfig(base_dir=tmp_path)
    bw = FakeBitwarden()
    bw.create_archive_item("Documents.7z", "pw-1", "notes")
    (cfg.resolved_staging_dir() / "Documents_2026-12-03_1942").mkdir(parents=True)
    name, reason = choose_unique_archive_name("Documents", cfg, bw, now=_NOW)  # type: ignore[arg-type]
    assert name == "Documents_2026-12-03_1942_2"
    assert reason and "Bitwarden" in reason


@pytest.mark.skipif(_SEVENZIP is None, reason="7z.exe is not installed")
def test_staging_same_source_twice_creates_two_distinct_archives(tmp_path: Path) -> None:
    cfg = AppConfig(base_dir=tmp_path, chunk_size_mb=990, private_title_mode=False)
    bw = FakeBitwarden()
    sz = SevenZipClient(_SEVENZIP)
    src = tmp_path / "Documents"
    src.mkdir()
    (src / "notes.txt").write_bytes(os.urandom(2000))

    first, first_path = prepare_and_stage(src, cfg, bw_client=bw, sz_client=sz, volume_spec="800b")  # type: ignore[arg-type]
    second, second_path = prepare_and_stage(src, cfg, bw_client=bw, sz_client=sz, volume_spec="800b")  # type: ignore[arg-type]

    assert first.archive_name == "Documents"
    assert second.archive_name.startswith("Documents_")
    assert second.bitwarden_item_id != first.bitwarden_item_id
    # The first backup's staged volumes are untouched by the second run
    assert all((first_path.parent / c.filename).is_file() for c in first.chunks)
    assert not {c.filename for c in first.chunks} & {c.filename for c in second.chunks}


def _staging(tmp_path: Path, bw_id: str) -> tuple[StagingManifest, Path]:
    job = tmp_path / bw_id / "demo"
    job.mkdir(parents=True)
    (job / "demo.7z.001").write_bytes(b"bytes-" + bw_id.encode())
    manifest = StagingManifest(
        archive_name="demo",
        archive_filename="demo.7z",
        original_name="src.bin",
        original_size=10,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name="demo.7z",
        bitwarden_item_id=bw_id,
        staging_dir=str(job),
        chunks=[StagingChunk(index=1, filename="demo.7z.001", size=(job / "demo.7z.001").stat().st_size, sha256="a" * 64)],
    )
    path = job / "demo.staging.json"
    manifest.save(path)
    return manifest, path


def test_uploader_refuses_a_different_archive_under_a_tracked_name(tmp_path: Path) -> None:
    bot_data = tmp_path / "bot_data"
    old, _ = _staging(tmp_path, "bw-week1")
    store = ArchiveTrackerStore(bot_data / "tracker_state.json")
    store.register_staging_manifest(old, guild_id="1", channel_id="2")
    store.record_uploaded_attachment(
        filename="demo.7z.001", size=old.chunks[0].size, message_id="m1",
        channel_id="2", guild_id="1", attachment_url="https://cdn.example/1",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )

    new, new_path = _staging(tmp_path, "bw-week2")
    with pytest.raises(BrowserUploadError) as exc_info:
        LocalUploadServer(new, new_path, bot_data_dir=bot_data).start()
    assert exc_info.value.code == "ERR_ARCHIVE_NAME_CONFLICT"

    # Resuming the SAME archive (same Bitwarden item) is still allowed
    server = LocalUploadServer(old, tmp_path / "bw-week1" / "demo" / "demo.staging.json", bot_data_dir=bot_data)
    server.start()
    server.stop()


def test_index_carries_original_size(tmp_path: Path) -> None:
    manifest, _ = _staging(tmp_path, "bw-1")
    manifest.original_size = 123_456_789
    store = ArchiveTrackerStore(tmp_path / "tracker_state.json")
    store.register_staging_manifest(manifest)
    index = store.build_index_manifest("demo")
    assert index is not None and index.original_size == 123_456_789
    assert IndexManifest.from_dict(index.to_dict()).original_size == 123_456_789
    legacy = index.to_dict()
    legacy.pop("original_size")
    assert IndexManifest.from_dict(legacy).original_size is None


def test_restore_disk_check_uses_uncompressed_size(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = AppConfig(base_dir=tmp_path)
    index = IndexManifest(
        archive_name="demo",
        archive_filename="demo.7z",
        bitwarden_item_name="demo.7z",
        total_chunks=1,
        verified_complete=True,
        guild_id="1",
        channel_id="2",
        original_size=50_000_000_000,  # 50 GB of text that compressed to a 1 KB chunk
        chunks=[IndexChunk(index=1, filename="demo.7z.001", size=1000, message_id="m", channel_id="2",
                           guild_id="1", message_url="", attachment_url="https://cdn.example/1")],
    )
    index_path = tmp_path / "demo.index.json"
    index.save(index_path)

    checked: list[int] = []

    def _fake_check(_path: Path, required: int, safety_factor: float = 1.25) -> None:
        checked.append(required)
        raise DiskSpaceError("stop here")

    monkeypatch.setattr("disbott.retrieval.check_disk_space", _fake_check)
    with pytest.raises(DiskSpaceError):
        retrieve_and_restore(index_path, cfg, bw_client=FakeBitwarden())  # type: ignore[arg-type]
    assert checked == [1000 + 50_000_000_000]


def test_restore_disk_check_uses_the_size_from_bitwarden_when_the_index_has_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Private backups do not publish their size, so an index from Discord cannot say it."""
    index = IndexManifest(
        archive_name="demo", archive_filename="demo.7z", bitwarden_item_name="demo.7z", total_chunks=1,
        verified_complete=True, guild_id="1", channel_id="2",
        chunks=[IndexChunk(index=1, filename="demo.7z.001", size=1000, message_id="m", channel_id="2",
                           guild_id="1", message_url="", attachment_url="https://cdn.example/1")],
    )
    index_path = tmp_path / "demo.index.json"
    index.save(index_path)

    class _Bw:
        def ensure_unlocked(self) -> None:
            return None

        def get_archive_credentials(self, *_a: Any, **_kw: Any) -> tuple[dict[str, Any], str]:
            return {"notes": "Source Size: 50000000000 bytes (46.57 GiB)\n"}, "pw"

    checked: list[int] = []

    def _fake_check(_path: Path, required: int, safety_factor: float = 1.25) -> None:
        checked.append(required)
        if len(checked) == 2:
            raise DiskSpaceError("stop here")

    monkeypatch.setattr("disbott.retrieval.check_disk_space", _fake_check)
    with pytest.raises(DiskSpaceError):
        retrieve_and_restore(index_path, AppConfig(base_dir=tmp_path), bw_client=_Bw())  # type: ignore[arg-type]
    assert checked == [2000, 1000 + 50_000_000_000]
