"""Tests for Disbott application authentication, Argon2id/scrypt hashing, brute-force lockout, and gating."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

from disbott.auth import AppAuthManager, verify_cli_auth_if_configured
from disbott.bitwarden import BitwardenClient
from disbott.cli import main as cli_main
from disbott.exceptions import AuthError, AuthLockedError
from disbott.web_api import DisbottWebApi


def test_argon2id_and_scrypt_fallback_with_lockout(tmp_path: Path) -> None:
    now = [1000.0]
    mgr = AppAuthManager(tmp_path, clock=lambda: now[0])

    with pytest.raises(AuthError):
        mgr.setup_password("short")
    with pytest.raises(AuthError):
        mgr.setup_password("onlylowercaseletters")

    rec = mgr.setup_password("StrongPass!2026")
    assert rec.kdf == "argon2id"
    assert mgr.is_configured()
    raw_auth = (tmp_path / "auth.json").read_text(encoding="utf-8")
    assert "StrongPass!2026" not in raw_auth
    if sys.platform == "win32":
        assert "dpapi_auth" in raw_auth

    assert mgr.verify_password("StrongPass!2026") is True

    # 4 failed attempts allowed; 5th triggers 30s lockout
    for _ in range(4):
        assert mgr.verify_password("WrongPass!999") is False
    with pytest.raises(AuthLockedError) as exc_info:
        mgr.verify_password("WrongPass!999")
    assert exc_info.value.details["retry_after_seconds"] == 30

    # Even the right password is blocked during lockout
    with pytest.raises(AuthLockedError):
        mgr.verify_password("StrongPass!2026")

    # Advance past cooldown -> succeeds and resets counter
    now[0] += 31.0
    assert mgr.verify_password("StrongPass!2026") is True
    assert mgr.load_record().failed_attempts == 0  # type: ignore[union-attr]

    # Verify scrypt fallback explicitly
    scrypt_dir = tmp_path / "scrypt_case"
    mgr_scrypt = AppAuthManager(scrypt_dir, clock=lambda: now[0])
    srec = mgr_scrypt.setup_password("FallbackPass!2026", force_scrypt=True)
    assert srec.kdf == "scrypt"
    assert mgr_scrypt.verify_password("FallbackPass!2026") is True
    assert mgr_scrypt.verify_password("WrongPass!2026") is False


def test_cli_auth_gate_blocks_automation_when_configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = AppAuthManager(tmp_path)
    mgr.setup_password("CliGatePass!2026")

    monkeypatch.chdir(tmp_path)
    with pytest.raises(AuthError):
        verify_cli_auth_if_configured(tmp_path, prompt_fn=lambda _p: "WrongPass!1")
    verify_cli_auth_if_configured(tmp_path, prompt_fn=lambda _p: "CliGatePass!2026")

    # Protected CLI command rejects wrong password when auth.json exists
    monkeypatch.setattr("getpass.getpass", lambda _p="": "WrongPass!1")
    assert cli_main(["stage", str(tmp_path / "missing.txt")]) == 1


def test_web_ui_gated_until_unlocked_and_wipes_on_lock(tmp_path: Path) -> None:
    api = DisbottWebApi(
        tmp_path,
        emit=lambda _e: None,
        dialogs=None,  # type: ignore[arg-type]
        open_path=lambda _p: None,
        start_security_thread=False,
    )

    # Nothing but the lock screen is exposed before setup/unlock
    assert api._unlocked is False
    assert set(api.get_state()) == {"locked", "auth"}

    assert api.auth_submit("GuiGatePass!2026", "GuiGatePass!2026", 15)["ok"] is True
    assert api._unlocked is True
    assert "backup" in api.get_state()

    assert api.set_bot_token("SensitiveBotToken_XYZ123456")["ok"] is True
    fake_bw = tmp_path / "bw.exe"
    fake_bw.write_bytes(b"")
    bw = BitwardenClient(fake_bw, session_key="FakeBwSession_0123456789")
    api._bw = bw
    api.lock("Test lock")
    assert api._unlocked is False
    assert api._config.discord_bot_token == ""
    assert api._bw is None
    assert bw.session_key is None

    assert api.auth_submit("WrongPass!1")["ok"] is False
    assert api._unlocked is False
    assert api.auth_submit("GuiGatePass!2026")["ok"] is True
    assert api._unlocked is True
    assert api._config.discord_bot_token == "SensitiveBotToken_XYZ123456"
