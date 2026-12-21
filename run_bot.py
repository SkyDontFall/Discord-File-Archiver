"""Convenience launcher for the Disbott Discord Archive Tracker Bot (auto-activates .venv)."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

_ROOT = Path(__file__).resolve().parent


def _ensure_venv() -> None:
    os.chdir(_ROOT)
    venv_py = _ROOT / ".venv" / "Scripts" / "python.exe"
    venv_pyw = _ROOT / ".venv" / "Scripts" / "pythonw.exe"
    allowed = {p.resolve() for p in (venv_py, venv_pyw) if p.is_file()}
    if (
        venv_py.is_file()
        and os.environ.get("DISBOTT_VENV_ACTIVE") != "1"
        and Path(sys.executable).resolve() not in allowed
    ):
        env = os.environ.copy()
        env["DISBOTT_VENV_ACTIVE"] = "1"
        proc = subprocess.run([str(venv_py), str(Path(__file__).resolve()), *sys.argv[1:]], env=env)
        sys.exit(proc.returncode)


if __name__ == "__main__":
    _ensure_venv()
    from disbott.auth import verify_cli_auth_if_configured
    from disbott.bot.discord_bot import run_bot
    from disbott.config import AppConfig, resolve_app_home
    from disbott.exceptions import DisbottError
    from disbott.logging_utils import configure_logging

    try:
        # Password first: the stored bot token is bound to it and cannot be decrypted before.
        # State lives in the per-user data folder, not the checkout (fix plan A1): with the repo folder
        # here, auth.json would not be found and the password gate would be skipped.
        app_home = resolve_app_home(_ROOT)
        verify_cli_auth_if_configured(app_home)
        cfg = AppConfig.load(app_home)
        configure_logging(cfg.resolved_logs_dir())
        run_bot(cfg)
    except DisbottError as exc:
        print(exc.format_report(), file=sys.stderr)
        sys.exit(1)
