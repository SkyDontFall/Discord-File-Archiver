"""Launcher for the Disbott desktop app (auto-activates .venv)."""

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
    try:
        from disbott.config import default_data_dir

        log_dir = default_data_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "error.log").open("a", encoding="utf-8") as fh:
            fh.write("\n[GUI Startup Crash]\n" + exc_text + "\n")
    except Exception:  # a broken install must still show the message box below
        pass
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(
            None,
            f"Disbott failed to start:\n\n{exc_text[:1200]}",
            "Disbott Startup Error",
            0x10,  # MB_ICONERROR
        )


def _web_ui_problem() -> str | None:
    """Return why the web UI cannot start (missing pywebview or built UI), or None when it can."""
    try:
        import webview  # noqa: F401
    except ImportError:
        return (
            "pywebview is not installed in this Python environment.\n\n"
            "Run setup_tools.ps1 again, or install it with:\n"
            "  .\\.venv\\Scripts\\python.exe -m pip install -r requirements.lock"
        )
    if not (_ROOT / "disbott" / "web" / "dist" / "index.html").is_file():
        return (
            "The built web UI (disbott/web/dist/index.html) is missing.\n\n"
            "Restore it from git (git checkout -- disbott/web/dist) or rebuild it with "
            "'npm ci && npm run build' in disbott/web."
        )
    return None


if __name__ == "__main__":
    _ensure_venv()
    problem = _web_ui_problem()
    if problem is not None:
        print(problem, file=sys.stderr)
        _show_fatal_error(problem)
        sys.exit(1)
    try:
        from disbott.config import resolve_app_home
        from disbott.web_gui import launch_web_gui

        # WebView DevTools need BOTH the --debug flag and DISBOTT_WEB_DEBUG=1 (audit N4), so a
        # stray environment variable alone never opens them.
        debug = "--debug" in sys.argv[1:] and os.environ.get("DISBOTT_WEB_DEBUG") == "1"
        launch_web_gui(resolve_app_home(_ROOT), debug=debug)
    except Exception:
        tb = traceback.format_exc()
        print(tb, file=sys.stderr)
        _show_fatal_error(tb)
        sys.exit(1)
