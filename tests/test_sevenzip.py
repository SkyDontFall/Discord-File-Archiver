"""Integration tests against the real 7z.exe binary on Windows."""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from disbott.config import find_sevenzip
from disbott.exceptions import ArchiveIntegrityError
from disbott.sevenzip import SevenZipClient

_SEVENZIP = find_sevenzip()


@pytest.mark.skipif(_SEVENZIP is None, reason="7z.exe is not installed")
def test_real_sevenzip_split_encrypt_test_and_extract(tmp_path: Path) -> None:
    sz = SevenZipClient(_SEVENZIP)
    assert "7-Zip" in sz.get_version()

    src_file = tmp_path / "payload.bin"
    payload = b"Disbott-Test-Data-" * 150
    src_file.write_bytes(payload)

    archive_base = tmp_path / "staging" / "MyArchive.7z"
    secret = "Strong!Pass#2026$Split"

    volumes = sz.create_split_archive(
        src_file,
        archive_base,
        secret,
        volume_spec="250b",
    )
    assert len(volumes) >= 2
    assert volumes[0].name == "MyArchive.7z.001"

    # Verify -mhe=on encrypted headers: listing without password must fail
    list_res = subprocess.run(
        [str(_SEVENZIP), "l", "-pwrong", str(volumes[0])],
        capture_output=True,
        text=True,
    )
    assert list_res.returncode != 0
    assert "payload.bin" not in list_res.stdout

    # Correct password passes integrity test
    sz.test_archive(volumes[0], secret)

    # Wrong password raises ArchiveIntegrityError
    with pytest.raises(ArchiveIntegrityError):
        sz.test_archive(volumes[0], "IncorrectPassword!")

    # Extract reconstructs exact binary payload
    out_dir = tmp_path / "extracted"
    sz.extract_archive(volumes[0], out_dir, secret)
    assert (out_dir / "payload.bin").read_bytes() == payload
