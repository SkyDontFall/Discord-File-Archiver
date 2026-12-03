"""Contract tests for BitwardenClient with mocked bw.exe subprocesses."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from disbott.bitwarden import BitwardenClient
from disbott.exceptions import BitwardenAuthError, BitwardenError


def test_bitwarden_unlock_generate_create_and_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_bw = tmp_path / "bw.exe"
    fake_bw.write_bytes(b"")

    calls: list[dict[str, Any]] = []
    vault_items: list[dict[str, Any]] = []
    locked = True

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal locked
        calls.append({"cmd": cmd, "input": kwargs.get("input"), "env": kwargs.get("env", {})})
        args = cmd[1:]

        if args == ["status"]:
            state = "locked" if locked else "unlocked"
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"status": state, "userEmail": "u@example.com"}), "")

        if args[:2] == ["unlock", "--passwordenv"]:
            env_var = args[2]
            assert kwargs["env"][env_var] == "MasterSecret!1"
            locked = False
            return subprocess.CompletedProcess(cmd, 0, "SESSION_KEY_XYZ_123\n", "")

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
    with pytest.raises(BitwardenAuthError):
        bw.ensure_unlocked()

    session = bw.unlock("MasterSecret!1")
    assert session == "SESSION_KEY_XYZ_123"

    pw = bw.generate_password(32)
    assert pw == "GenPass!@#1234567890ABCDEF"

    created = bw.create_archive_item("Backup2026.7z", pw, "Test notes")
    assert created["id"] == "item-uuid-001"
    assert created["login"]["username"] == "Backup2026.7z"
    assert created["login"]["password"] == pw

    # Confirm master password and session key never appeared in CLI command tokens
    for c in calls:
        joined = " ".join(c["cmd"])
        assert "MasterSecret!1" not in joined
        assert "SESSION_KEY_XYZ_123" not in joined
        assert pw not in joined

    found_item, found_pw = bw.get_archive_credentials("Backup2026.7z")
    assert found_item["id"] == "item-uuid-001"
    assert found_pw == pw

    with pytest.raises(BitwardenError):
        bw.get_archive_credentials("NonExistent.7z")
