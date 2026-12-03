"""Convenience launcher for the Disbott Windows Desktop GUI (auto-activates .venv)."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import subprocess
import sys
import traceback

_ROOT = Path(__file__).resolve().parent


def _ensure_venv() -> None:
    """Re-launch under project .venv if invoked with global Python or double-clicked."""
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


def _show_fatal_error(exc_text: str) -> None:
    log_dir = _ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    with (log_dir / "error.log").open("a", encoding="utf-8") as fh:
        fh.write("\n[GUI Startup Crash]\n" + exc_text + "\n")
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(
            None,
            f"Disbott failed to start:\n\n{exc_text[:1200]}",
            "Disbott Startup Error",
            0x10,  # MB_ICONERROR
        )


if __name__ == "__main__":
    _ensure_venv()
    try:
        from disbott.gui import launch_gui

        launch_gui()
    except Exception:
        tb = traceback.format_exc()
        print(tb, file=sys.stderr)
        _show_fatal_error(tb)
        sys.exit(1)
