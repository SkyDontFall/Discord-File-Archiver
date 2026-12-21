"""Native window for the React UI (pywebview + Edge WebView2).

The UI is the static build in ``disbott/web/dist`` (``npm run build`` in ``disbott/web``).
pywebview serves it from a local HTTP server bound to 127.0.0.1 and exposes ``DisbottWebApi``
to the page as ``window.pywebview.api``. Python -> page events are batched and delivered by
calling ``window.__disbottReceive([...])``.
"""

from __future__ import annotations

import ctypes
import json
import logging
from pathlib import Path
import queue
import sys
import threading
from typing import Any
from urllib.parse import urlsplit

from .config import resolve_app_home
from .web_api import DisbottWebApi, Event

WEB_DIST = Path(__file__).resolve().parent / "web" / "dist"
_LOG = logging.getLogger("disbott.web_gui")
_FLUSH_INTERVAL_S = 0.05
_BG = "#1b1c22"


class _EventPump:
    """Collects events from any thread and delivers them to the page in small batches."""

    def __init__(self) -> None:
        self.window: Any = None
        self._queue: queue.SimpleQueue[Event] = queue.SimpleQueue()
        self._ready = threading.Event()
        self._stopped = threading.Event()

    def emit(self, event: Event) -> None:
        self._queue.put(event)

    def start(self) -> None:
        if not self._ready.is_set():
            self._ready.set()
            threading.Thread(target=self._run, name="disbott-events", daemon=True).start()

    def stop(self) -> None:
        self._stopped.set()

    def _run(self) -> None:
        while not self._stopped.wait(_FLUSH_INTERVAL_S):
            batch: list[Event] = []
            while True:
                try:
                    batch.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            if not batch or self.window is None:
                continue
            # Progress callbacks can fire many times per flush; only the newest state per slice matters.
            batch = _coalesce(batch)
            try:
                self.window.evaluate_js(f"window.__disbottReceive && window.__disbottReceive({json.dumps(batch)})")
            except Exception:
                pass


def _coalesce(batch: list[Event]) -> list[Event]:
    out: list[Event] = []
    last_state_at: dict[str, int] = {}
    for ev in batch:
        if ev.get("type") == "state" and len(ev.get("state", {})) == 1:
            key = next(iter(ev["state"]))
            if key in last_state_at:
                out[last_state_at[key]] = {"type": "skip"}
            last_state_at[key] = len(out)
        out.append(ev)
    return [e for e in out if e.get("type") != "skip"]


class _WebviewDialogs:
    def __init__(self) -> None:
        self.window: Any = None

    def pick_file(self, title: str, file_types: tuple[str, ...] = ()) -> str | None:
        import webview

        res = self.window.create_file_dialog(
            webview.FileDialog.OPEN, allow_multiple=False, file_types=tuple(file_types) + ("All files (*.*)",)
        )
        return str(res[0]) if res else None

    def pick_folder(self, title: str) -> str | None:
        import webview

        res = self.window.create_file_dialog(webview.FileDialog.FOLDER)
        return str(res[0]) if res else None

    def pick_folders(self, title: str) -> list[str]:
        import webview

        res = self.window.create_file_dialog(webview.FileDialog.FOLDER, allow_multiple=True)
        return [str(p) for p in res] if res else []


def _apply_dark_titlebar(window: Any) -> None:
    if sys.platform != "win32":
        return
    try:
        hwnd = int(window.native.Handle.ToInt64())
        value = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (Win11 / older Win10)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                break
    except Exception:
        pass


def _same_origin(url: str, allowed: str) -> bool:
    try:
        a, b = urlsplit(str(url)), urlsplit(str(allowed))
    except ValueError:
        return False
    return (a.scheme, a.hostname, a.port) == (b.scheme, b.hostname, b.port) and a.scheme in ("http", "https")


def _pin_navigation(window: Any) -> None:
    """Cancel any top-level navigation away from the local UI server (audit N1).

    pywebview injects ``window.pywebview.api`` (the whole privileged bridge) into whatever page the
    window shows, so the window must never leave the app's own origin. New windows already open in
    the system browser (pywebview's OPEN_EXTERNAL_LINKS_IN_BROWSER).
    """
    try:
        control = window.native.webview
    except Exception as exc:
        _LOG.warning("Could not install the navigation guard: %s", exc)
        return

    def on_navigation_starting(_sender: Any, args: Any) -> None:
        try:
            uri = str(args.Uri)
            home = str(getattr(window, "real_url", "") or "")
            if uri == "about:blank" or (home and _same_origin(uri, home)):
                return
            args.Cancel = True
            _LOG.warning("Blocked navigation of the Disbott window to %s", uri[:200])
        except Exception:
            args.Cancel = True

    control.NavigationStarting += on_navigation_starting


def launch_web_gui(base_dir: Path | None = None, *, debug: bool = False) -> None:
    """Open the Disbott window. ``debug`` (run_gui.py --debug) turns on WebView DevTools."""
    import webview

    index_html = (WEB_DIST / "index.html").read_text(encoding="utf-8") if (WEB_DIST / "index.html").is_file() else ""
    if "Content-Security-Policy" not in index_html:
        _LOG.warning("disbott/web/dist/index.html has no Content-Security-Policy; rebuild the UI (npm run build).")
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
    webview.settings["ALLOW_DOWNLOADS"] = False

    index = WEB_DIST / "index.html"
    if not index.is_file():
        raise RuntimeError(
            f"The web UI has not been built ({index} is missing). Run 'npm install' and 'npm run build' in disbott/web."
        )

    pump = _EventPump()
    dialogs = _WebviewDialogs()
    api = DisbottWebApi(base_dir or resolve_app_home(), emit=pump.emit, dialogs=dialogs)

    window = webview.create_window(
        "Disbott",
        url=str(index),
        js_api=api,
        width=1280,
        height=840,
        min_size=(960, 640),
        background_color=_BG,
        text_select=True,
    )
    pump.window = window
    dialogs.window = window

    def on_closing() -> None:
        pump.stop()
        api._on_closing()

    window.events.loaded += pump.start
    window.events.shown += lambda: _apply_dark_titlebar(window)
    window.events.shown += lambda: _pin_navigation(window)
    window.events.minimized += api._on_minimized
    window.events.closing += on_closing

    if debug:
        _LOG.warning("Disbott window DevTools are ON (--debug). Anyone at this PC can inspect the unlocked app.")
    webview.start(
        gui="edgechromium",
        http_server=True,
        private_mode=True,
        debug=bool(debug),
    )
