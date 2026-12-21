"""Contract tests for BitwardenClient with mocked bw.exe subprocesses."""

from __future__ import annotations

import base64
from datetime import datetime
import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from disbott import signatures
from disbott.bitwarden import BITWARDEN_FORMAT_PLACEHOLDERS, BitwardenClient, format_bitwarden_item_name
from disbott.cli import _unlock_bw_interactively
from disbott.config import AppConfig, DEFAULT_BITWARDEN_ITEM_FORMAT
from disbott.exceptions import BitwardenAuthError, BitwardenError
from disbott.models import StagingManifest


def test_bitwarden_session_key_generate_create_and_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_bw = tmp_path / "bw.exe"
    fake_bw.write_bytes(b"")

    calls: list[dict[str, Any]] = []
    vault_items: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"cmd": cmd, "input": kwargs.get("input"), "env": kwargs.get("env", {})})
        args = cmd[1:]

        if args == ["status"]:
            sess = kwargs["env"].get("BW_SESSION")
            state = "unlocked" if sess == "SESSION_KEY_XYZ_123" else "locked"
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"status": state, "userEmail": "u@example.com"}), "")

        if args[0] == "generate":
            assert "--uppercase" in args and "--special" in args
            return subprocess.CompletedProcess(cmd, 0, "GenPass!@#1234567890ABCDEF\n", "")

        if args == ["create", "item"]:
            assert kwargs["env"]["BW_SESSION"] == "SESSION_KEY_XYZ_123"
            decoded = json.loads(base64.b64decode(kwargs["input"]).decode("utf-8"))
            decoded["id"] = "item-uuid-001"
            vault_items.append(decoded)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(decoded), "")

        if args == ["sync"]:
            return subprocess.CompletedProcess(cmd, 0, "Syncing complete.", "")

        if args[:2] == ["list", "items"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(vault_items), "")

        raise AssertionError(f"Unexpected bw call: {args}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    bw = BitwardenClient(fake_bw)
    assert not hasattr(bw, "unlock")

    with pytest.raises(BitwardenAuthError):
        bw.ensure_unlocked()

    with pytest.raises(BitwardenAuthError):
        bw.set_session_key("   ")

    with pytest.raises(BitwardenAuthError):
        bw.set_session_key("INVALID_SESSION")
    assert bw.session_key is None

    st = bw.set_session_key("  SESSION_KEY_XYZ_123  ")
    assert st.status == "unlocked"
    assert bw.session_key == "SESSION_KEY_XYZ_123"

    pw = bw.generate_password(32)
    assert pw == "GenPass!@#1234567890ABCDEF"

    created = bw.create_archive_item("Backup2026.7z", pw, "Test notes")
    assert created["id"] == "item-uuid-001"
    assert created["login"]["username"] == "Backup2026.7z"
    assert created["login"]["password"] == pw

    # Confirm session key and item password never appeared in CLI command tokens
    for c in calls:
        joined = " ".join(c["cmd"])
        assert "SESSION_KEY_XYZ_123" not in joined
        assert pw not in joined

    found_item, found_pw = bw.get_archive_credentials("Backup2026.7z")
    assert found_item["id"] == "item-uuid-001"
    assert found_pw == pw

    with pytest.raises(BitwardenError):
        bw.get_archive_credentials("NonExistent.7z")


def test_cli_prompts_for_bw_session_not_master_password(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_bw = tmp_path / "tools" / "bw.exe"  # a trusted folder, so no installed bw.exe is needed or used
    fake_bw.parent.mkdir()
    fake_bw.write_bytes(b"")
    cfg = AppConfig(base_dir=tmp_path, bw_path=str(fake_bw))

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert cmd[0] == str(fake_bw)
        if cmd[1:] == ["status"]:
            sess = kwargs["env"].get("BW_SESSION")
            state = "unlocked" if sess == "CLI_SESSION_OK" else "locked"
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"status": state}), "")
        raise AssertionError(f"Unexpected bw call: {cmd}")

    prompts: list[str] = []

    def fake_getpass(prompt: str = "") -> str:
        prompts.append(prompt)
        return "CLI_SESSION_OK"

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("disbott.cli.getpass", fake_getpass)
    signed = signatures.Signature("valid", "Bitwarden Inc.")
    monkeypatch.setattr(signatures, "read_signature", lambda _p, cached=False: signed)
    monkeypatch.delenv("BW_SESSION", raising=False)

    bw = _unlock_bw_interactively(cfg)
    assert bw.session_key == "CLI_SESSION_OK"
    assert len(prompts) == 1
    assert "BW_SESSION" in prompts[0]
    assert "master password" not in prompts[0].lower()


def test_format_bitwarden_item_name_and_config_persistence(tmp_path: Path) -> None:
    fixed_dt = datetime(2026, 12, 4, 4, 38, 33)
    default_name = format_bitwarden_item_name(
        None,
        original_name="Secret Report.pdf",
        encrypted_name="Secret_Report.7z",
        size_bytes=1024 * 1024,
        now=fixed_dt,
    )
    assert default_name == "DissBot - 2026-12-04 04:38:33 - Secret Report.pdf - Secret_Report.7z"

    custom_name = format_bitwarden_item_name(
        "[{date} {time}] {archive_name} ({size}) {unknown_tok}",
        original_name="Photos",
        encrypted_name="Photos_2026-12-04.7z",
        archive_name="Photos_2026-12-04",
        size_bytes=2 * 1024 * 1024,
        now=fixed_dt,
    )
    assert custom_name == "[2026-12-04 04:38:33] Photos_2026-12-04 (2.00 MiB) {unknown_tok}"

    # All documented placeholders must be substituted
    for token, _desc in BITWARDEN_FORMAT_PLACEHOLDERS:
        out = format_bitwarden_item_name(
            token,
            original_name="doc.txt",
            encrypted_name="doc.7z",
            archive_name="doc",
            size_bytes=512,
            now=fixed_dt,
        )
        assert token not in out

    cfg = AppConfig(base_dir=tmp_path)
    assert cfg.bitwarden_item_format == DEFAULT_BITWARDEN_ITEM_FORMAT
    cfg.bitwarden_item_format = "Custom - {date} - {original_name}"
    cfg.save()
    loaded = AppConfig.load(tmp_path)
    assert loaded.bitwarden_item_format == "Custom - {date} - {original_name}"

    # Private Title Mode must not leak original_name in uploaded .staging.json
    manifest = StagingManifest(
        archive_name="vault_abc123",
        archive_filename="vault_abc123.7z",
        original_name="vault_abc123",
        original_size=100,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name=default_name,
        bitwarden_item_id="bw-id-1",
        private_title=True,
    )
    stripped = manifest.to_dict(strip_local_paths=True)
    assert stripped["bitwarden_item_name"] == "vault_abc123.7z"
    assert "Secret Report.pdf" not in stripped["bitwarden_item_name"]
