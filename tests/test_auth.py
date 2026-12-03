"""Tests for Disbott application authentication, Argon2id/scrypt hashing, brute-force lockout, and gating."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

from disbott.auth import AppAuthManager, verify_cli_auth_if_configured
from disbott.cli import main as cli_main
from disbott.exceptions import AuthError, AuthLockedError
from disbott.gui import DisbottApp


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


def test_gui_launch_gated_until_unlocked_and_wipes_on_lock(tmp_path: Path) -> None:
    app = DisbottApp(base_dir=tmp_path)
    app.withdraw()

    # Dashboard widgets must NOT be mounted before setup/unlock
    assert app._unlocked is False
    assert not hasattr(app, "notebook")
    assert not hasattr(app, "stage_tree")

    app.setup_and_unlock("GuiGatePass!2026")
    assert app._unlocked is True
    assert hasattr(app, "notebook")
    assert hasattr(app, "stage_tree")

    app.var_bot_token.set("SensitiveBotToken_XYZ123456")
    app.lock_app("Test lock")
    assert app._unlocked is False
    assert app.config_obj.discord_bot_token == ""
    assert app.bw_client is None

    assert app.unlock_with_password("WrongPass!1") is False
    assert app._unlocked is False
    assert app.unlock_with_password("GuiGatePass!2026") is True
    assert app._unlocked is True
    app._on_close()
