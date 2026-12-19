"""Windows Desktop GUI for Disbott using a modern dark-mode Bento Dashboard in tkinter/ttk."""

from __future__ import annotations

import ctypes
from datetime import datetime
import logging
import os
from pathlib import Path
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Callable
import webbrowser

from .auth import AppAuthManager
from .bitwarden import (
    BITWARDEN_FORMAT_PLACEHOLDERS,
    BitwardenClient,
    format_bitwarden_item_name,
)
from .bot.runner import BotRunner
from .bot.tracker import ArchiveTrackerStore
from .browser_runner import BrowserUploadRunner
from .config import AppConfig, DEFAULT_BITWARDEN_ITEM_FORMAT
from .discord_api import (
    DiscordRestClient,
    parse_discord_channel_url,
    parse_discord_url_details,
    validate_discord_channel_url,
    validate_discord_permalink_url,
)
from .exceptions import DisbottError, OperationCancelledError
from .guides import BOT_SETUP_GUIDE, CONSOLE_PASTE_GUIDE, DISCORD_DEV_PORTAL_URL
from .hashing import compute_directory_size, format_bytes
from .logging_utils import configure_logging
from .models import IndexManifest, StagingManifest
from .preflight import run_preflight_checks
from .retrieval import retrieve_and_restore
from .scan import scan_discord_channel, sync_archive_with_discord
from .staging import cleanup_verified_staging, prepare_and_stage, verify_staging_against_index
from .theme import (
    DARK_THEME,
    ScrollableFrame,
    WrapButtonBar,
    apply_dark_titlebar,
    attach_tooltip,
    attach_treeview,
    bind_auto_wrap,
    configure_dark_styles,
    enable_high_dpi,
    make_card,
    make_log_console,
    scaled,
    ui_scale,
)
from .uploader import LocalUploadServer, discover_staging_manifests, resolve_staging_manifest


_MAX_LOG_LINES = 1000

_LOG = logging.getLogger("disbott.gui")

# Worker -> Tk main-thread queue pump: per-tick budget keeps the window responsive under log floods.
_PUMP_MAX_ITEMS = 200
_PUMP_TIME_BUDGET_S = 0.025
_PUMP_ACTIVE_MS = 40
_PUMP_IDLE_MS = 100


def _trim_text_lines(widget: tk.Text, max_lines: int = _MAX_LOG_LINES) -> None:
    """Drop the oldest lines so a long-running log panel never grows without bound."""
    try:
        line_count = int(widget.index("end-1c").split(".")[0])
        if line_count > max_lines:
            widget.delete("1.0", f"{line_count - max_lines + 1}.0")
    except (tk.TclError, ValueError):
        pass


class _NavRouter:
    """Lightweight tab router compatible with ttk.Notebook.select(tab_frame)."""

    def __init__(self, on_select: Callable[[tk.Widget], None]) -> None:
        self._on_select = on_select

    def select(self, tab: tk.Widget) -> None:
        self._on_select(tab)


def _is_windows_workstation_locked() -> bool:
    """Return True if the Windows session desktop is locked (Win+L / switch user)."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        h_desk = user32.OpenInputDesktop(0, False, 0x0001)
        if not h_desk:
            return True
        user32.CloseDesktop(h_desk)
        return False
    except Exception:
        return False


def _reflow_wrap_bars(root_widget: tk.Misc) -> None:
    """Recursively reflow all WrapButtonBar descendants after layout/tab switches."""
    try:
        if not root_widget.winfo_exists():
            return
        for child in root_widget.winfo_children():
            if isinstance(child, WrapButtonBar):
                child._last_width = 0
                child.reflow()
            else:
                _reflow_wrap_bars(child)
    except tk.TclError:
        pass


class DisbottApp(tk.Tk):
    """Main Tkinter desktop window coordinating auth gate, Bento dashboard, staging, tracking, and retrieval."""

    def __init__(self, base_dir: Path | None = None) -> None:
        enable_high_dpi()
        super().__init__()
        self.base_dir = base_dir or Path.cwd()
        self.auth_manager = AppAuthManager(self.base_dir)
        configure_logging(self.base_dir / "logs")

        self.config_obj = AppConfig(base_dir=self.base_dir)
        self.bw_client: BitwardenClient | None = None
        self.bot_runner = BotRunner()
        self.browser_runner = BrowserUploadRunner(self.base_dir / "browser_profile")
        self.loaded_index: IndexManifest | None = None
        self.loaded_index_path: Path | None = None
        self.last_staging_manifest: StagingManifest | None = None
        self.last_staging_manifest_path: Path | None = None
        self.upload_server: LocalUploadServer | None = None
        self._upload_port: int | None = None
        self._last_auto_arc_name: str = ""
        self._ui_queue: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        # Cancellation for long jobs: the Stage / Restore buttons turn into Cancel while these are set.
        self._stage_cancel: threading.Event | None = None
        self._stage_thread: threading.Thread | None = None
        self._restore_cancel: threading.Event | None = None
        self._restore_thread: threading.Thread | None = None
        self._main_thread_id = threading.get_ident()
        self._closing = False
        self._unlocked = False
        self._pump_after_id: str | None = None
        self._sec_after_id: str | None = None
        self._clip_after_id: str | None = None
        self._last_copied_script: str = ""
        self._last_activity_ts = time.monotonic()

        self._auth_frame: tk.Frame | None = None
        self._dashboard_shell: tk.Frame | None = None
        self._nav_items: dict[tk.Widget, tk.Label] = {}
        self._nav_bars: dict[tk.Widget, tk.Frame] = {}
        self._active_tab: tk.Widget | None = None
        self.ui_mode: str = "simplified"
        self._layout_mode: str = ""
        self._logs_expanded: bool = False
        self._log_entries: list[tuple[str, tuple[str, ...], str, bool]] = []

        self.title("Disbott — 7-Zip + Bitwarden + Discord Archive Manager")
        self._ui_scale = ui_scale(self)
        self.minsize(self._px(640), self._px(480))
        self.geometry(self._fit_to_screen(1160, 780))

        configure_dark_styles(self)
        apply_dark_titlebar(self)

        self._build_auth_screen()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind_all("<Key>", self._record_activity, add="+")
        self.bind_all("<Button>", self._record_activity, add="+")
        self.bind_all("<Motion>", self._record_activity, add="+")
        self.bind("<Unmap>", self._on_window_unmap, add="+")
        self._pump_ui_queue()
        self._schedule_security_tick()

    def _px(self, value: int | float) -> int:
        """Scale a 96-DPI pixel value to the current Windows display scale."""
        return int(round(value * getattr(self, "_ui_scale", 1.0)))

    def _fit_to_screen(self, width: int, height: int, *, margin: float = 0.92) -> str:
        """Return a scaled 'WxH' geometry clamped to the screen so windows never open off-screen."""
        w = self._px(width)
        h = self._px(height)
        try:
            w = min(w, int(self.winfo_screenwidth() * margin))
            h = min(h, int(self.winfo_screenheight() * margin) - self._px(40))  # leave room for the taskbar
        except tk.TclError:
            pass
        return f"{max(w, 320)}x{max(h, 240)}"

    def _dialog_geometry(self, width: int, height: int) -> str:
        return self._fit_to_screen(width, height, margin=0.85)

    def _record_activity(self, _event: tk.Event[tk.Misc] | None = None) -> None:
        self._last_activity_ts = time.monotonic()

    def _on_window_unmap(self, event: tk.Event[tk.Misc]) -> None:
        if event.widget is not self or not self._unlocked or self._closing:
            return
        try:
            if self.state() == "iconic" and self.config_obj.lock_on_minimize:
                self.lock_app("Locked automatically on minimize.")
        except tk.TclError:
            pass

    def _schedule_security_tick(self) -> None:
        if self._closing:
            return
        try:
            self._sec_after_id = self.after(5000, self._security_tick)
        except tk.TclError:
            self._sec_after_id = None

    def _security_tick(self) -> None:
        if self._closing:
            return
        if self._unlocked:
            idle_limit_s = max(1, int(self.config_obj.idle_lock_minutes)) * 60
            if time.monotonic() - self._last_activity_ts >= idle_limit_s:
                self.lock_app("Locked automatically after inactivity.")
            elif self.config_obj.lock_on_session_lock and _is_windows_workstation_locked():
                self.lock_app("Locked automatically on Windows session lock.")
        self._schedule_security_tick()

    # ------------------------------------------------------------------ Auth Gate
    def _build_auth_screen(self, notice: str = "") -> None:
        t = DARK_THEME
        if self._auth_frame is not None:
            try:
                self._auth_frame.destroy()
            except tk.TclError:
                pass
            self._auth_frame = None

        host = tk.Frame(self, bg=t["bg_app"])
        host.pack(fill="both", expand=True)
        self._auth_frame = host

        card = make_card(
            host,
            "Welcome to Disbott — First-Time Security Setup"
            if not self.auth_manager.is_configured()
            else "Disbott Locked",
            "Argon2id + Windows DPAPI App Gate",
            padx=24,
            pady=20,
        )
        card.place(relx=0.5, rely=0.5, anchor="center", width=self._px(500))

        def _resize_auth_card(event: tk.Event[tk.Misc]) -> None:
            if event.width > 1:
                target_w = max(self._px(360), min(self._px(520), event.width - self._px(48)))
                card.place_configure(width=target_w)

        host.bind("<Configure>", _resize_auth_card, add="+")

        is_setup = not self.auth_manager.is_configured()
        var_pw = tk.StringVar()
        var_pw2 = tk.StringVar()
        var_idle = tk.StringVar(value="15")
        var_status = tk.StringVar(value=notice)

        if is_setup:
            desc_lbl = ttk.Label(
                card,
                text=(
                    "Create a local app password (>= 10 chars, mixing letters with digits or symbols). "
                    "Your dashboard, credentials, and automations stay locked until unlocked."
                ),
                style="CardMuted.TLabel",
                wraplength=self._px(440),
            )
            desc_lbl.pack(fill="x", pady=(0, 12))
            bind_auto_wrap(desc_lbl, card, pad=48)
        else:
            rem = self.auth_manager.remaining_lockout_seconds()
            if rem > 0 and not notice:
                var_status.set(f"Too many failed attempts. Try again in {rem}s.")
            desc_lbl = ttk.Label(
                card,
                text="Enter your Disbott app password to unlock the Bento vault dashboard.",
                style="CardMuted.TLabel",
                wraplength=self._px(440),
            )
            desc_lbl.pack(fill="x", pady=(0, 12))
            bind_auto_wrap(desc_lbl, card, pad=48)

        r1 = tk.Frame(card, bg=t["bg_card"])
        r1.pack(fill="x", pady=4)
        ttk.Label(r1, text="App Password:", width=18, style="Card.TLabel").pack(side="left")
        pw_entry = ttk.Entry(r1, textvariable=var_pw, show="•")
        pw_entry.pack(side="left", fill="x", expand=True)

        if is_setup:
            r2 = tk.Frame(card, bg=t["bg_card"])
            r2.pack(fill="x", pady=4)
            ttk.Label(r2, text="Confirm Password:", width=18, style="Card.TLabel").pack(side="left")
            pw2_entry = ttk.Entry(r2, textvariable=var_pw2, show="•")
            pw2_entry.pack(side="left", fill="x", expand=True)

            r3 = tk.Frame(card, bg=t["bg_card"])
            r3.pack(fill="x", pady=4)
            ttk.Label(r3, text="Auto-Lock Idle (min):", width=18, style="Card.TLabel").pack(side="left")
            ttk.Entry(r3, textvariable=var_idle, width=8).pack(side="left")
        else:
            pw2_entry = None

        status_lbl = tk.Label(
            card,
            textvariable=var_status,
            bg=t["bg_card"],
            fg=t["danger"],
            font=("Segoe UI", 9, "bold"),
            anchor="w",
            wraplength=self._px(440),
            justify="left",
        )
        status_lbl.pack(fill="x", pady=(8, 4))

        def _submit(_event: tk.Event[tk.Misc] | None = None) -> None:
            pw = var_pw.get()
            pw2 = var_pw2.get()
            try:
                if is_setup:
                    if pw != pw2:
                        var_status.set("Passwords do not match.")
                        return
                    try:
                        idle_mins = max(1, int(var_idle.get().strip() or "15"))
                    except ValueError:
                        var_status.set("Idle lock minutes must be a positive integer.")
                        return
                    self.setup_and_unlock(pw, idle_lock_minutes=idle_mins)
                else:
                    if not self.unlock_with_password(pw):
                        var_status.set("Incorrect app password.")
            except DisbottError as exc:
                var_status.set(exc.message)
            finally:
                var_pw.set("")
                var_pw2.set("")

        pw_entry.bind("<Return>", _submit)
        if pw2_entry is not None:
            pw2_entry.bind("<Return>", _submit)

        btn_txt = "Create Password & Unlock" if is_setup else "Unlock Disbott"
        ttk.Button(card, text=btn_txt, command=_submit, style="Accent.TButton").pack(anchor="e", pady=(8, 0))
        try:
            pw_entry.focus_set()
        except tk.TclError:
            pass

    def setup_and_unlock(
        self,
        password: str,
        *,
        idle_lock_minutes: int = 15,
        lock_on_minimize: bool = False,
        lock_on_session_lock: bool = True,
    ) -> None:
        """Create initial app password and unlock the dashboard."""
        self.auth_manager.setup_password(
            password,
            idle_lock_minutes=idle_lock_minutes,
            lock_on_minimize=lock_on_minimize,
            lock_on_session_lock=lock_on_session_lock,
        )
        cfg = AppConfig.load(self.base_dir)
        cfg.idle_lock_minutes = max(1, int(idle_lock_minutes))
        cfg.lock_on_minimize = bool(lock_on_minimize)
        cfg.lock_on_session_lock = bool(lock_on_session_lock)
        cfg.save()
        self._complete_unlock()

    def unlock_with_password(self, password: str) -> bool:
        """Verify app password and mount dashboard if valid."""
        if not self.auth_manager.verify_password(password):
            return False
        self._complete_unlock()
        return True

    def _complete_unlock(self) -> None:
        if self._auth_frame is not None:
            try:
                self._auth_frame.destroy()
            except tk.TclError:
                pass
            self._auth_frame = None

        self.config_obj = AppConfig.load(self.base_dir)
        self.ui_mode = "advanced" if self.config_obj.ui_mode == "advanced" else "simplified"
        rec = self.auth_manager.load_record()
        if rec is not None:
            self.config_obj.idle_lock_minutes = rec.idle_lock_minutes
            self.config_obj.lock_on_minimize = rec.lock_on_minimize
            self.config_obj.lock_on_session_lock = rec.lock_on_session_lock
        configure_logging(self.config_obj.resolved_logs_dir())
        self._unlocked = True
        self._last_activity_ts = time.monotonic()
        self._build_ui()

    def lock_app(self, reason: str = "Disbott locked.") -> None:
        """Stop active upload automation, wipe in-memory secrets, unmount dashboard, and show Lock screen."""
        if not self._unlocked:
            return
        self._unlocked = False
        self._stop_upload_server()

        if self._last_copied_script:
            try:
                if self.clipboard_get() == self._last_copied_script:
                    self.clipboard_clear()
                    self.update()
            except tk.TclError:
                pass
            self._last_copied_script = ""

        if self.bw_client is not None:
            self.bw_client.session_key = None
            self.bw_client = None

        if hasattr(self, "var_bot_token"):
            self.var_bot_token.set("")
        self.config_obj.discord_bot_token = ""

        if self._dashboard_shell is not None:
            try:
                self._dashboard_shell.destroy()
            except tk.TclError:
                pass
            self._dashboard_shell = None
        for attr in ("notebook", "stage_tree", "index_tree", "restore_tree"):
            if hasattr(self, attr):
                delattr(self, attr)
        self._nav_items.clear()
        self._nav_bars.clear()
        self._active_tab = None
        self._layout_mode = ""
        self._logs_expanded = False
        self._build_auth_screen(notice=reason)

    # ------------------------------------------------------------------ Bento Dashboard UI
    def _build_ui(self) -> None:
        t = DARK_THEME
        self._log_entries.clear()
        self._logs_expanded = False
        self._layout_mode = ""

        shell = tk.Frame(self, bg=t["bg_app"], padx=16, pady=12)
        shell.pack(fill="both", expand=True)
        self._dashboard_shell = shell

        # 1. Top Header Bar
        header_wrap = tk.Frame(shell, bg=t["bg_app"])
        header_wrap.pack(fill="x")
        header = tk.Frame(header_wrap, bg=t["bg_app"])
        header.pack(fill="x", pady=(0, 10))

        brand_left = tk.Frame(header, bg=t["bg_app"])
        brand_left.pack(side="left")
        tk.Label(
            brand_left,
            text="◆ Disbott",
            bg=t["bg_app"],
            fg=t["fg_primary"],
            font=("Segoe UI", 13, "bold"),
        ).pack(side="left")
        badge = tk.Label(
            brand_left,
            text="Bento",
            bg="#1d2442",
            fg=t["fg_accent"],
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=2,
        )
        badge.pack(side="left", padx=(8, 0))
        attach_tooltip(badge, "Disbott Bento Dashboard — Zero-Trust 7-Zip + Bitwarden + Discord Vault")

        mode_box = tk.Frame(
            header,
            bg=t["bg_card"],
            highlightbackground=t["border"],
            highlightthickness=1,
            padx=2,
            pady=2,
        )
        mode_box.pack(side="right")
        self.btn_mode_simple = tk.Label(
            mode_box,
            text="Simplified",
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=4,
            cursor="hand2",
        )
        self.btn_mode_simple.pack(side="left")
        self.btn_mode_adv = tk.Label(
            mode_box,
            text="Advanced",
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=4,
            cursor="hand2",
        )
        self.btn_mode_adv.pack(side="left")
        self.btn_mode_simple.bind("<Button-1>", lambda _e: self._set_ui_mode("simplified", persist=True))
        self.btn_mode_adv.bind("<Button-1>", lambda _e: self._set_ui_mode("advanced", persist=True))
        attach_tooltip(
            self.btn_mode_simple,
            "Simplified: plain-language status labels and essential progress/info (all settings remain available).",
        )
        attach_tooltip(
            self.btn_mode_adv,
            "Advanced: exposes 7z CLI flags, BW_SESSION env status, 127.0.0.1 bridge port, SHA-256 hashes, thread IDs, and verbose logs.",
        )

        # Header divider + 16px bottom spacing
        tk.Frame(header_wrap, bg=t["border"], height=1).pack(fill="x", pady=(0, 16))

        # 2. Main Bento Grid (2-col >=1024px, stacked 1fr/268px <1024px)
        self._bento_grid = tk.Frame(shell, bg=t["bg_app"])
        self._bento_grid.pack(fill="both", expand=True)
        self._bento_grid.grid_propagate(False)

        self._left_col = tk.Frame(self._bento_grid, bg=t["bg_app"])

        self._telemetry_panel = tk.Frame(
            self._bento_grid,
            bg=t["bg_card"],
            highlightbackground=t["border"],
            highlightthickness=1,
            padx=16,
            pady=16,
        )

        # 2A. Quick Actions Card (Dedicated Section, top of Left Column)
        self._quick_actions_card = tk.Frame(
            self._left_col,
            bg=t["bg_card"],
            highlightbackground=t["border"],
            highlightthickness=1,
            padx=16,
            pady=10,
        )
        self._quick_actions_card.pack(fill="x", pady=(0, 16))

        qa_row = tk.Frame(self._quick_actions_card, bg=t["bg_card"])
        qa_row.pack(fill="x")
        tk.Label(
            qa_row,
            text="Quick Actions",
            bg=t["bg_card"],
            fg=t["fg_primary"],
            font=("Segoe UI", 10, "bold"),
        ).pack(side="left", padx=(0, 10))

        self._qa_btns = WrapButtonBar(qa_row, bg=t["bg_card"], hgap=6, vgap=4)
        self._qa_btns.pack(side="left", fill="x", expand=True)

        self.btn_qa_discord = ttk.Button(
            self._qa_btns,
            text="Open Discord Web",
            command=self._open_discord_web_ui,
            style="Compact.TButton",
        )
        self.btn_qa_bw = ttk.Button(
            self._qa_btns,
            text="BW: Locked",
            command=self._quick_bw_action_ui,
            style="Compact.TButton",
        )
        self.btn_qa_lock = ttk.Button(
            self._qa_btns,
            text="Lock App",
            command=lambda: self.lock_app("Locked manually."),
            style="Compact.TButton",
        )

        attach_tooltip(
            self.btn_qa_discord,
            "Open or focus your configured Discord Web Forum channel to watch live chunk uploads.",
        )
        self._tip_qa_bw = attach_tooltip(
            self.btn_qa_bw,
            "Bitwarden CLI session status (BW_SESSION). Click to unlock or manage your vault session.",
        )
        attach_tooltip(
            self.btn_qa_lock,
            "Lock Disbott behind the Argon2id + DPAPI passphrase gate and wipe in-memory secrets.",
        )

        # 2B. Active Workspace Card (fills remaining Left Column height)
        self._workspace_card = tk.Frame(
            self._left_col,
            bg=t["bg_card"],
            highlightbackground=t["border"],
            highlightthickness=1,
            padx=16,
            pady=16,
        )
        self._workspace_card.pack(fill="both", expand=True)

        tab_bar = tk.Frame(self._workspace_card, bg=t["bg_card"])
        tab_bar.pack(fill="x")
        self._tab_strip = WrapButtonBar(tab_bar, bg=t["bg_card"], hgap=6, vgap=6)
        self._tab_strip.pack(fill="x")
        tk.Frame(self._workspace_card, bg=t["border"], height=1).pack(fill="x", pady=(0, self._px(12)))

        self._content_host = ScrollableFrame(self._workspace_card, bg=t["bg_card"])
        self._content_host.pack(fill="both", expand=True)

        self.tab_stage = tk.Frame(self._content_host.body, bg=t["bg_card"])
        self.tab_restore = tk.Frame(self._content_host.body, bg=t["bg_card"])
        self.tab_index = tk.Frame(self._content_host.body, bg=t["bg_card"])
        self.tab_bot = self.tab_index
        self.tab_settings = tk.Frame(self._content_host.body, bg=t["bg_card"])

        for tab_frame, label in (
            (self.tab_stage, "Backup"),
            (self.tab_restore, "Retrieve"),
            (self.tab_index, "Tracker Bot"),
            (self.tab_settings, "Settings"),
        ):
            self._add_workspace_tab(tab_frame, label)

        self.notebook = _NavRouter(self._select_tab)

        # 3. Right Column: Full-Height Live Telemetry
        self._build_telemetry_panel()

        # 4. Build the 4 Workspace Views
        self._build_stage_tab()
        self._build_restore_tab()
        self._build_index_tab()
        self._build_settings_tab()

        self._select_tab(self.tab_stage)
        self._set_ui_mode(self.ui_mode, persist=False)
        self._refresh_telemetry_health()
        self._refresh_bot_kpis()
        if self.bot_runner.is_active:
            self._on_bot_state_change(self.bot_runner.state)

        self._bento_grid.bind("<Configure>", self._on_bento_configure, add="+")
        self._layout_bento_grid(max(640, self.winfo_width()), max(480, self.winfo_height()))
        self._append_log(
            self.telemetry_log,
            "Disbott Bento Dashboard ready.",
            verbose_msg=f"Disbott Bento Dashboard ready (mode={self.ui_mode}, auth=Argon2id+DPAPI).",
        )

    def _add_workspace_tab(self, tab_frame: tk.Widget, label: str) -> None:
        """Underline-style tab: text + 2px indicator bar (accent when selected)."""
        t = DARK_THEME
        cell = tk.Frame(self._tab_strip, bg=t["bg_card"], cursor="hand2")
        btn = tk.Label(
            cell,
            text=label,
            bg=t["bg_card"],
            fg=t["fg_secondary"],
            font=("Segoe UI", 10, "bold"),
            padx=self._px(12),
            pady=self._px(6),
            cursor="hand2",
        )
        btn.pack(fill="x")
        bar = tk.Frame(cell, bg=t["bg_card"], height=max(2, self._px(2)))
        bar.pack(fill="x")
        self._nav_items[tab_frame] = btn
        self._nav_bars[tab_frame] = bar

        def _click(_e: tk.Event[tk.Misc]) -> None:
            self._select_tab(tab_frame)

        def _enter(_e: tk.Event[tk.Misc]) -> None:
            if self._active_tab is not tab_frame:
                btn.configure(fg=t["fg_primary"])
                bar.configure(bg=t["border"])

        def _leave(_e: tk.Event[tk.Misc]) -> None:
            if self._active_tab is not tab_frame:
                btn.configure(fg=t["fg_secondary"])
                bar.configure(bg=t["bg_card"])

        for w in (cell, btn, bar):
            w.bind("<Button-1>", _click)
        cell.bind("<Enter>", _enter)
        cell.bind("<Leave>", _leave)

    def _select_tab(self, tab_frame: tk.Widget) -> None:
        t = DARK_THEME
        if (
            self._active_tab is getattr(self, "tab_settings", None)
            and tab_frame is not self._active_tab
            and self._unlocked
        ):
            self._save_settings(silent=True)
        if self._active_tab is not None:
            self._active_tab.pack_forget()
        self._active_tab = tab_frame
        tab_frame.pack(fill="both", expand=True, padx=(0, 6))

        for tab, btn in self._nav_items.items():
            selected = tab is tab_frame
            btn.configure(fg=t["fg_primary"] if selected else t["fg_secondary"])
            bar = self._nav_bars.get(tab)
            if bar is not None:
                bar.configure(bg=t["accent"] if selected else t["bg_card"])

        self._content_host.scroll_to_top()
        self._content_host.refresh()
        self._schedule_reflow(tab_frame)

    def _schedule_reflow(self, target: tk.Misc) -> None:
        if self._closing:
            return
        try:
            self.after_idle(
                lambda w=target: None
                if self._closing
                else (_reflow_wrap_bars(w), self._content_host.refresh() if hasattr(self, "_content_host") else None)
            )
        except tk.TclError:
            pass

    def _on_bento_configure(self, event: tk.Event[tk.Misc]) -> None:
        if event.widget is not self._bento_grid or event.width <= 1:
            return
        self._layout_bento_grid(event.width, event.height)

    def _layout_bento_grid(self, width: int, height: int) -> None:
        """Apply wide (>=1024px: 2/3 + 1/3) or stacked (<1024px: 1fr / 268px) Bento layout."""
        is_wide = width >= self._px(1024)
        stacked_h = self._px(268)
        target_key = "wide" if is_wide else "stacked"
        if target_key == self._layout_mode:
            if not is_wide and height > 1:
                top_h = max(100, height - stacked_h - 16)
                self._left_col.configure(width=max(300, width), height=top_h)
            return
        self._layout_mode = target_key

        if is_wide:
            self._left_col.pack_propagate(True)
            self._telemetry_panel.pack_propagate(True)
            self._bento_grid.grid_columnconfigure(0, weight=2, uniform="bento_col")
            self._bento_grid.grid_columnconfigure(1, weight=1, uniform="bento_col")
            self._bento_grid.grid_rowconfigure(0, weight=1, minsize=0)
            self._bento_grid.grid_rowconfigure(1, weight=0, minsize=0)
            self._left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 8), pady=0)
            self._telemetry_panel.grid(row=0, column=1, sticky="nsew", padx=(8, 0), pady=0)
        else:
            top_h = max(100, (height if height > 1 else 680) - stacked_h - 16)
            self._left_col.configure(width=max(300, width), height=top_h)
            self._left_col.pack_propagate(False)
            self._telemetry_panel.configure(width=max(300, width), height=stacked_h)
            self._telemetry_panel.pack_propagate(False)
            self._bento_grid.grid_columnconfigure(0, weight=1, uniform="")
            self._bento_grid.grid_columnconfigure(1, weight=0, uniform="")
            self._bento_grid.grid_rowconfigure(0, weight=1, minsize=100)
            self._bento_grid.grid_rowconfigure(1, weight=0, minsize=stacked_h)
            self._left_col.grid(row=0, column=0, sticky="nsew", padx=0, pady=(0, 8))
            self._telemetry_panel.grid(row=1, column=0, sticky="nsew", padx=0, pady=(8, 0))

        self._schedule_reflow(self._bento_grid)

    def _build_telemetry_panel(self) -> None:
        t = DARK_THEME
        panel = self._telemetry_panel

        hdr = tk.Frame(panel, bg=t["bg_card"])
        hdr.pack(fill="x", pady=(0, 6))
        tk.Label(
            hdr,
            text="Live Telemetry",
            bg=t["bg_card"],
            fg=t["fg_primary"],
            font=("Segoe UI", 10, "bold"),
        ).pack(side="left")

        bot_pill = tk.Frame(hdr, bg=t["bg_card"])
        bot_pill.pack(side="right")
        self._lbl_bot_dot = tk.Label(bot_pill, text="●", bg=t["bg_card"], fg=t["fg_muted"], font=("Segoe UI", 9))
        self._lbl_bot_dot.pack(side="left", padx=(0, 4))
        self._lbl_bot_status = tk.Label(
            bot_pill,
            text="Bot Offline",
            bg=t["bg_card"],
            fg=t["fg_secondary"],
            font=("Segoe UI", 9, "bold"),
        )
        self._lbl_bot_status.pack(side="left")
        attach_tooltip(
            bot_pill,
            "Official DisbottTrackerBot Gateway connection status (passive listener, Bot Token protected via DPAPI).",
        )

        # Health Summary (2 compact tiles)
        health_grid = tk.Frame(panel, bg=t["bg_card"])
        health_grid.pack(fill="x", pady=(0, 6))
        health_grid.grid_columnconfigure(0, weight=1, uniform="tel_tile")
        health_grid.grid_columnconfigure(1, weight=1, uniform="tel_tile")

        bw_tile, self._lbl_tel_bw = self._make_status_tile(health_grid, "Bitwarden", "LOCKED", t["warning"], pady=5)
        bw_tile.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self._tip_tel_bw = attach_tooltip(
            bw_tile,
            "Bitwarden CLI session status (BW_SESSION passed strictly via transient env, never CLI args).",
        )

        env_tile, self._lbl_tel_env = self._make_status_tile(health_grid, "7-Zip / Auth", "READY", t["success"], pady=5)
        env_tile.grid(row=0, column=1, sticky="ew", padx=(4, 0))
        self._tip_tel_env = attach_tooltip(
            env_tile,
            "7-Zip encryption engine + Argon2id / Windows DPAPI authentication gate.",
        )

        # Pipeline Logs slot (stretches to bottom; >= 3 lines guaranteed)
        self._telemetry_logs_slot = tk.Frame(panel, bg=t["bg_card"])
        self._telemetry_logs_slot.pack(fill="both", expand=True)

        # Child of _bento_grid so Expand Logs can cover the full Bento grid without clipping!
        self._logs_box = tk.Frame(
            self._bento_grid,
            bg=t["bg_input"],
            highlightbackground=t["border"],
            highlightthickness=1,
            padx=10,
            pady=8,
        )
        self._logs_box.pack(in_=self._telemetry_logs_slot, fill="both", expand=True)

        logs_hdr = tk.Frame(self._logs_box, bg=t["bg_input"])
        logs_hdr.pack(fill="x", pady=(0, 6))
        self._lbl_logs_title = tk.Label(
            logs_hdr,
            text="Pipeline Logs",
            bg=t["bg_input"],
            fg=t["fg_primary"],
            font=("Segoe UI", 9, "bold"),
        )
        self._lbl_logs_title.pack(side="left")

        self.btn_expand_logs = ttk.Button(
            logs_hdr,
            text="Expand Logs",
            command=self._toggle_expand_logs,
            style="Compact.TButton",
        )
        self.btn_expand_logs.pack(side="right")
        self._tip_expand_logs = attach_tooltip(
            self.btn_expand_logs,
            "Expand Pipeline Logs to fill the Disbott window (click 'Back to Dashboard' to restore).",
        )

        self.telemetry_log = make_log_console(self._logs_box, height=3, pady=5)
        self.stage_log = self.telemetry_log
        self.restore_log = self.telemetry_log
        self.settings_log = self.telemetry_log

    def _make_status_tile(
        self,
        parent: tk.Misc,
        title: str,
        value: str,
        fg_color: str,
        *,
        center: bool = False,
        pady: int = 8,
    ) -> tuple[tk.Frame, tk.Label]:
        t = DARK_THEME
        tile = tk.Frame(
            parent,
            bg=t["bg_input"],
            highlightbackground=t["border"],
            highlightthickness=1,
            padx=10,
            pady=pady,
        )
        tk.Label(
            tile,
            text=title,
            bg=t["bg_input"],
            fg=t["fg_secondary"],
            font=("Segoe UI", 8),
            anchor="center" if center else "w",
        ).pack(fill="x")
        val_lbl = tk.Label(
            tile,
            text=value,
            bg=t["bg_input"],
            fg=fg_color,
            font=("Segoe UI", 10, "bold"),
            anchor="center" if center else "w",
        )
        val_lbl.pack(fill="x", pady=(2, 0))
        return tile, val_lbl

    def _toggle_expand_logs(self) -> None:
        self._logs_expanded = not self._logs_expanded
        if self._logs_expanded:
            self._logs_box.pack_forget()
            self._logs_box.place(in_=self._bento_grid, relx=0.0, rely=0.0, relwidth=1.0, relheight=1.0)
            self._logs_box.lift()
            self.btn_expand_logs.configure(text="Back to Dashboard")
            self._tip_expand_logs.set_text("Restore Pipeline Logs back to the Live Telemetry panel.")
        else:
            self._logs_box.place_forget()
            self._logs_box.pack(in_=self._telemetry_logs_slot, fill="both", expand=True)
            self.btn_expand_logs.configure(text="Expand Logs")
            self._tip_expand_logs.set_text(
                "Expand Pipeline Logs to fill the Disbott window (click 'Back to Dashboard' to restore)."
            )

    def _set_ui_mode(self, mode: str, *, persist: bool = True) -> None:
        t = DARK_THEME
        self.ui_mode = "advanced" if str(mode).strip().lower() == "advanced" else "simplified"
        is_adv = self.ui_mode == "advanced"

        self.btn_mode_simple.configure(
            bg=t["bg_card"] if is_adv else t["accent"],
            fg=t["fg_secondary"] if is_adv else "#ffffff",
        )
        self.btn_mode_adv.configure(
            bg=t["accent"] if is_adv else t["bg_card"],
            fg="#ffffff" if is_adv else t["fg_secondary"],
        )

        # Backup view mode-specific strips
        if hasattr(self, "_backup_adv_strip"):
            if is_adv:
                self._backup_adv_strip.pack(fill="x", pady=(0, 10), before=self._backup_progress_card)
            else:
                self._backup_adv_strip.pack_forget()
        self._refresh_backup_mode_labels()

        # Retrieve view mode-specific refresh
        if self.loaded_index is not None:
            self._update_restore_preview(self.loaded_index)

        # Tracker Bot view mode-specific strips & KPIs
        if hasattr(self, "_bot_adv_strip"):
            if is_adv:
                self._bot_adv_strip.pack(fill="x", pady=(0, 10), before=self._bot_actions_wrap)
            else:
                self._bot_adv_strip.pack_forget()
        self._refresh_bot_kpis()

        # Settings status cards refresh
        self._refresh_settings_mode_labels()

        # Telemetry header + logs re-render
        if hasattr(self, "_lbl_logs_title"):
            self._lbl_logs_title.configure(text="Pipeline Logs (Verbose)" if is_adv else "Pipeline Logs")
        self._rerender_telemetry_log()
        self._refresh_telemetry_health()

        if persist:
            self.config_obj.ui_mode = self.ui_mode
            self.config_obj.save()

        if self._active_tab is not None:
            self._schedule_reflow(self._workspace_card)

    # ------------------------------------------------------------------ View 1: Backup
    def _build_stage_tab(self) -> None:
        t = DARK_THEME
        frame = self.tab_stage

        form = make_card(frame, "Source & Archive", bg=t["bg_input"], padx=14, pady=12)
        form.pack(fill="x", pady=(0, 10))

        self.var_src_path = tk.StringVar()
        self.var_arc_name = tk.StringVar()
        self.var_src_info = tk.StringVar(
            value=f"Select a file or folder up to 40 GB to encrypt & split into {self.config_obj.chunk_size_mb} MB chunks."
        )
        self.var_skip_uploaded = tk.BooleanVar(value=True)
        self.var_private_title = tk.BooleanVar(value=self.config_obj.private_title_mode)
        self.var_paste_delay = tk.StringVar(value="1500")
        self.var_backup_forum_summary = tk.StringVar(value="Not configured")
        self.var_backup_adv_flags = tk.StringVar(value="")
        self.var_backup_adv_bridge = tk.StringVar(value="")
        self.var_backup_adv_bw = tk.StringVar(value="")
        self.var_backup_progress_title = tk.StringVar(value="Ready to encrypt & upload")
        self.var_backup_progress_pct = tk.StringVar(value="0%")
        self.var_backup_progress_detail = tk.StringVar(value="Select a source file or folder to begin.")

        row0 = tk.Frame(form, bg=t["bg_input"])
        row0.pack(fill="x", pady=3)
        ttk.Label(row0, text="Source Path:", width=14, style="SubCard.TLabel").pack(side="left")
        ttk.Entry(row0, textvariable=self.var_src_path).pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(row0, text="File...", command=self._pick_source_file).pack(side="left", padx=(0, 4))
        ttk.Button(row0, text="Folder...", command=self._pick_source_folder).pack(side="left")

        row1 = tk.Frame(form, bg=t["bg_input"])
        row1.pack(fill="x", pady=3)
        ttk.Label(row1, text="Archive Name:", width=14, style="SubCard.TLabel").pack(side="left")
        ttk.Entry(row1, textvariable=self.var_arc_name).pack(side="left", fill="x", expand=True, padx=(0, 10))
        ttk.Label(row1, text="Forum:", style="SubCardMuted.TLabel").pack(side="left", padx=(0, 4))
        ttk.Label(row1, textvariable=self.var_backup_forum_summary, style="SubCardAccent.TLabel").pack(side="left")

        info_lbl = ttk.Label(form, textvariable=self.var_src_info, style="SubCardMuted.TLabel")
        info_lbl.pack(fill="x", pady=(4, 4))
        bind_auto_wrap(info_lbl, form, pad=28)

        opts = WrapButtonBar(form, bg=t["bg_input"], hgap=12, vgap=4)
        opts.pack(fill="x", pady=(2, 0))
        ttk.Checkbutton(
            opts,
            text="Skip uploaded chunks (resume)",
            variable=self.var_skip_uploaded,
            style="SubCard.TCheckbutton",
        )
        chk_private = ttk.Checkbutton(
            opts,
            text="Private Title Mode",
            variable=self.var_private_title,
            style="SubCard.TCheckbutton",
            command=self._refresh_backup_mode_labels,
        )
        attach_tooltip(
            chk_private,
            "Obfuscates Discord Forum post title and chunk filenames using a random vault_* prefix; real name is saved inside Bitwarden notes.",
        )
        delay_box = tk.Frame(opts, bg=t["bg_input"])
        ttk.Label(delay_box, text="Paste Delay (ms):", style="SubCardMuted.TLabel").pack(side="left", padx=(0, 6))
        ttk.Entry(delay_box, textvariable=self.var_paste_delay, width=7).pack(side="left")

        # Action bar (directly under the form so the primary action is visible without scrolling)
        actions = WrapButtonBar(frame, bg=t["bg_card"], hgap=6, vgap=6)
        actions.pack(fill="x", pady=(0, 10))
        self.btn_run_stage = ttk.Button(
            actions,
            text="Encrypt & Stage (with Bitwarden)",
            command=self._start_staging,
            style="Accent.TButton",
        )
        self.btn_auto_upload = ttk.Button(
            actions,
            text="Start Automated Upload",
            command=self._toggle_auto_upload,
            style="Success.TButton",
        )
        attach_tooltip(self.btn_auto_upload, "Requires a staged archive in staging/ (run Encrypt & Stage first).")
        self._refresh_upload_button_state()
        self.btn_copy_script = ttk.Button(
            actions,
            text="Copy Console JS (Fallback)",
            command=self._copy_active_paste_script,
        )
        self.btn_open_staging = ttk.Button(actions, text="Open Staging Folder", command=self._open_staging_folder)
        ttk.Button(actions, text="Console Paste Guide", command=self._show_paste_guide)

        # Advanced-only technical strip
        self._backup_adv_strip = make_card(frame, bg=t["bg_input"], padx=12, pady=8)
        adv_grid = tk.Frame(self._backup_adv_strip, bg=t["bg_input"])
        adv_grid.pack(fill="x")
        for col_idx, var in enumerate((self.var_backup_adv_flags, self.var_backup_adv_bridge, self.var_backup_adv_bw)):
            adv_grid.grid_columnconfigure(col_idx, weight=1)
            tk.Label(
                adv_grid,
                textvariable=var,
                bg=t["bg_input"],
                fg=t["fg_secondary"],
                font=("Consolas", 8),
                anchor="w",
            ).grid(row=0, column=col_idx, sticky="ew", padx=(0, 8))

        # Progress card
        self._backup_progress_card = make_card(frame, bg=t["bg_input"], padx=14, pady=10)
        self._backup_progress_card.pack(fill="x", pady=(0, 10))
        prog_top = tk.Frame(self._backup_progress_card, bg=t["bg_input"])
        prog_top.pack(fill="x", pady=(0, 6))
        tk.Label(
            prog_top,
            textvariable=self.var_backup_progress_title,
            bg=t["bg_input"],
            fg=t["fg_primary"],
            font=("Segoe UI", 10, "bold"),
            anchor="w",
        ).pack(side="left")
        tk.Label(
            prog_top,
            textvariable=self.var_backup_progress_pct,
            bg=t["bg_input"],
            fg=t["fg_accent"],
            font=("Segoe UI", 10, "bold"),
            anchor="e",
        ).pack(side="right")
        self.stage_progress = ttk.Progressbar(self._backup_progress_card, mode="determinate", maximum=100)
        self.stage_progress.pack(fill="x", pady=(0, 4))
        tk.Label(
            self._backup_progress_card,
            textvariable=self.var_backup_progress_detail,
            bg=t["bg_input"],
            fg=t["fg_secondary"],
            font=("Segoe UI", 9),
            anchor="w",
        ).pack(fill="x")

        # Staged Chunks table
        checklist_box = make_card(frame, "Staged Chunks", "Ordered .7z.NNN volumes", bg=t["bg_input"], padx=14, pady=12)
        checklist_box.pack(fill="both", expand=True, pady=(0, 10))

        cols = ("idx", "filename", "size", "sha256")
        self.stage_tree = ttk.Treeview(checklist_box, columns=cols, show="headings", height=6)
        self.stage_tree.heading("idx", text="#")
        self.stage_tree.heading("filename", text="Chunk Filename")
        self.stage_tree.heading("size", text="Size")
        self.stage_tree.heading("sha256", text="SHA-256")
        self.stage_tree.column("idx", width=45, anchor="e")
        self.stage_tree.column("filename", width=220)
        self.stage_tree.column("size", width=95, anchor="e")
        self.stage_tree.column("sha256", width=310)
        self.stage_tree.tag_configure("even", background="#151923")
        self.stage_tree.tag_configure("odd", background="#11141c")
        attach_treeview(checklist_box, self.stage_tree)

    # ------------------------------------------------------------------ View 2: Retrieve
    def _build_restore_tab(self) -> None:
        t = DARK_THEME
        frame = self.tab_restore

        form = make_card(frame, "Restore Archive from Index + Bitwarden", bg=t["bg_input"], padx=14, pady=12)
        form.pack(fill="x", pady=(0, 10))

        self.var_restore_index = tk.StringVar()
        self.var_restore_out = tk.StringVar(value=str(self.config_obj.resolved_restore_dir()))
        self.var_restore_preview = tk.StringVar(
            value="Select an exported .index.json file to preview chunk count, size, and Bitwarden lookup."
        )

        r0 = tk.Frame(form, bg=t["bg_input"])
        r0.pack(fill="x", pady=3)
        ttk.Label(r0, text="Index File (.json):", width=16, style="SubCard.TLabel").pack(side="left")
        ttk.Entry(r0, textvariable=self.var_restore_index).pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(r0, text="Browse...", command=self._pick_restore_index).pack(side="left", padx=(0, 4))
        ttk.Button(r0, text="Load Latest", command=self._load_latest_bot_index_to_restore).pack(side="left")

        r1 = tk.Frame(form, bg=t["bg_input"])
        r1.pack(fill="x", pady=3)
        ttk.Label(r1, text="Output Folder:", width=16, style="SubCard.TLabel").pack(side="left")
        ttk.Entry(r1, textvariable=self.var_restore_out).pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(r1, text="Browse...", command=self._pick_restore_output).pack(side="left")

        preview_lbl = ttk.Label(form, textvariable=self.var_restore_preview, style="SubCardAccent.TLabel")
        preview_lbl.pack(anchor="w", fill="x", pady=(8, 0))
        bind_auto_wrap(preview_lbl, form, pad=28)

        chunks_card = make_card(
            frame,
            "Index Segments Preview",
            "SHA-256 & Discord message readiness",
            bg=t["bg_input"],
            padx=14,
            pady=12,
        )
        chunks_card.pack(fill="both", expand=True, pady=(0, 10))

        cols = ("part", "filename", "size", "status")
        self.restore_tree = ttk.Treeview(chunks_card, columns=cols, show="headings", height=7)
        self.restore_tree.heading("part", text="Part")
        self.restore_tree.heading("filename", text="Segment File")
        self.restore_tree.heading("size", text="Size")
        self.restore_tree.heading("status", text="Verification")
        self.restore_tree.column("part", width=55, anchor="e")
        self.restore_tree.column("filename", width=230)
        self.restore_tree.column("size", width=95, anchor="e")
        self.restore_tree.column("status", width=240)
        self.restore_tree.tag_configure("ok", background="#151923", foreground="#4ade80")
        self.restore_tree.tag_configure("missing", background="#23161b", foreground="#f87171")
        attach_treeview(chunks_card, self.restore_tree)

        self.restore_progress = ttk.Progressbar(frame, mode="determinate", maximum=100)
        self.restore_progress.pack(fill="x", pady=(0, 10))

        actions = WrapButtonBar(frame, bg=t["bg_card"], hgap=8, vgap=6)
        actions.pack(fill="x", pady=(0, 2))
        self.btn_run_restore = ttk.Button(
            actions,
            text="Download Segments, Fetch Key & Decrypt",
            command=self._start_restore,
            style="Accent.TButton",
        )
        ttk.Button(actions, text="Open Restore Folder", command=self._open_restore_folder)

    # ------------------------------------------------------------------ View 3: Tracker Bot
    def _build_index_tab(self) -> None:
        t = DARK_THEME
        frame = self.tab_index

        # 3 KPI Summary Cards (Tracked, Gaps, State)
        kpi_row = tk.Frame(frame, bg=t["bg_card"])
        kpi_row.pack(fill="x", pady=(0, 10))
        for col_i in range(3):
            kpi_row.grid_columnconfigure(col_i, weight=1, uniform="bot_kpi")

        t_card, self._lbl_kpi_tracked = self._make_status_tile(kpi_row, "Tracked", "0", t["fg_primary"], center=True)
        t_card.grid(row=0, column=0, sticky="ew", padx=(0, 5))

        g_card, self._lbl_kpi_gaps = self._make_status_tile(kpi_row, "Gaps", "0", t["success"], center=True)
        g_card.grid(row=0, column=1, sticky="ew", padx=5)

        s_card, self._lbl_kpi_state = self._make_status_tile(kpi_row, "State", "DPAPI", t["fg_accent"], center=True)
        s_card.grid(row=0, column=2, sticky="ew", padx=(5, 0))
        attach_tooltip(
            s_card,
            "Tracker state (bot_data/tracker_state.json) is protected with Windows DPAPI encryption.",
        )

        # Advanced-only technical strip
        self._bot_adv_strip = make_card(frame, bg=t["bg_input"], padx=12, pady=8)
        self.var_bot_adv_line = tk.StringVar(
            value="Tracker: DisbottTrackerBot • Intent: Message Content • State: bot_data/tracker_state.json"
        )
        tk.Label(
            self._bot_adv_strip,
            textvariable=self.var_bot_adv_line,
            bg=t["bg_input"],
            fg=t["fg_secondary"],
            font=("Consolas", 8),
            anchor="w",
        ).pack(fill="x")

        # Clean Bot Control & Slash-free Actions
        self._bot_actions_wrap = WrapButtonBar(frame, bg=t["bg_card"], hgap=6, vgap=6)
        self._bot_actions_wrap.pack(fill="x", pady=(0, 8))
        self.btn_bot_toggle = ttk.Button(
            self._bot_actions_wrap,
            text="Start Tracker Bot",
            command=self._toggle_bot,
            style="Success.TButton",
        )
        self.btn_bot_scan = ttk.Button(
            self._bot_actions_wrap,
            text="Scan",
            command=self._scan_discord_channel_ui,
        )
        self.btn_bot_status = ttk.Button(
            self._bot_actions_wrap,
            text="Status",
            command=self._status_tracker_ui,
        )
        self.btn_bot_export = ttk.Button(
            self._bot_actions_wrap,
            text="Export Index",
            command=self._export_tracker_index_ui,
            style="Accent.TButton",
        )
        attach_tooltip(
            self.btn_bot_scan,
            "Scan the configured Discord Forum channel and threads for previously uploaded .staging.json and .7z.NNN chunks.",
        )
        attach_tooltip(
            self.btn_bot_status,
            "Evaluate uploaded chunks, missing gaps, and duplicate warnings from tracker_state.json.",
        )
        attach_tooltip(
            self.btn_bot_export,
            "Export a verified .index.json manifest into bot_data/indexes/ and load it for inspection or restore.",
        )

        # Index & Locations Management
        idx_tools = WrapButtonBar(frame, bg=t["bg_card"], hgap=6, vgap=6)
        idx_tools.pack(fill="x", pady=(0, 8))
        ttk.Button(idx_tools, text="Import .index.json...", command=self._import_index_dialog)
        ttk.Button(idx_tools, text="Load Latest Bot Index", command=self._load_latest_bot_index_to_tab2)
        ttk.Button(idx_tools, text="Inspect Live Tracker", command=self._inspect_live_tracker_ui)
        ttk.Button(idx_tools, text="Open Selected Message", command=self._open_selected_chunk_url)
        ttk.Button(idx_tools, text="Send to Retrieve →", command=self._send_index_to_restore, style="Success.TButton")
        ttk.Button(idx_tools, text="Verify & Clear Staging", command=self._cleanup_staging_action)

        self.var_index_summary = tk.StringVar(value="Import a <archive>.index.json or run Scan / Inspect Live Tracker.")
        summary_card = make_card(frame, bg=t["bg_input"], padx=12, pady=8)
        summary_card.pack(fill="x", pady=(0, 8))
        idx_lbl = ttk.Label(summary_card, textvariable=self.var_index_summary, style="Banner.TLabel")
        idx_lbl.pack(anchor="w", fill="x")
        bind_auto_wrap(idx_lbl, summary_card, pad=24)

        tree_card = make_card(
            frame,
            "Tracked Chunk Segments",
            "Double-click any row to open in Discord",
            bg=t["bg_input"],
            padx=14,
            pady=12,
        )
        tree_card.pack(fill="both", expand=True, pady=(0, 8))

        cols = ("part", "filename", "size", "status", "message_url")
        self.index_tree = ttk.Treeview(tree_card, columns=cols, show="headings", height=6)
        self.index_tree.heading("part", text="Part")
        self.index_tree.heading("filename", text="Segment File")
        self.index_tree.heading("size", text="Size")
        self.index_tree.heading("status", text="Status")
        self.index_tree.heading("message_url", text="Discord Message Location")
        self.index_tree.column("part", width=50, anchor="e")
        self.index_tree.column("filename", width=185)
        self.index_tree.column("size", width=85, anchor="e")
        self.index_tree.column("status", width=100)
        self.index_tree.column("message_url", width=310)
        self.index_tree.tag_configure("ok", background="#151923", foreground="#4ade80")
        self.index_tree.tag_configure("missing", background="#23161b", foreground="#f87171")
        self.index_tree.tag_configure("warn", background="#221e14", foreground="#fbbf24")
        attach_treeview(tree_card, self.index_tree)
        self.index_tree.bind("<Double-1>", lambda _e: self._open_selected_chunk_url())

        warn_card = make_card(frame, "Verification Notes", bg=t["bg_input"], padx=10, pady=8)
        warn_card.pack(fill="x")
        self.index_warnings = make_log_console(warn_card, height=3)

    # ------------------------------------------------------------------ View 4: Settings
    def _build_settings_tab(self) -> None:
        t = DARK_THEME
        frame = self.tab_settings

        # Mode-aware security/config summary cards (all editable parameters always shown below!)
        sum_card = make_card(frame, "Security & Runtime Overview", bg=t["bg_input"], padx=14, pady=10)
        sum_card.pack(fill="x", pady=(0, 10))
        self.var_set_bot_summary = tk.StringVar(value="")
        self.var_set_bw_summary = tk.StringVar(value="")
        self.var_set_auth_summary = tk.StringVar(value="")
        self.var_set_chunk_summary = tk.StringVar(value="")

        for label, var, tip_txt in (
            ("Bot Token", self.var_set_bot_summary, "Discord Bot Token is DPAPI-encrypted in config.json on Windows."),
            ("Bitwarden Session", self.var_set_bw_summary, "BW_SESSION is held in memory only and passed via transient subprocess env."),
            ("App Lock (Auth Gate)", self.var_set_auth_summary, "Local app gate uses Argon2id KDF + Windows DPAPI wrapping in auth.json."),
            ("Chunk Size", self.var_set_chunk_summary, "950 MiB (~996 MB) stays safely under Discord Nitro's 1,000,000,000-byte limit."),
        ):
            r = tk.Frame(sum_card, bg=t["bg_input"])
            r.pack(fill="x", pady=2)
            lbl_w = tk.Label(r, text=label, bg=t["bg_input"], fg=t["fg_secondary"], font=("Segoe UI", 9), anchor="w")
            lbl_w.pack(side="left")
            val_w = tk.Label(r, textvariable=var, bg=t["bg_input"], fg=t["fg_accent"], font=("Segoe UI", 9, "bold"), anchor="e")
            val_w.pack(side="right")
            attach_tooltip(r, tip_txt)
            attach_tooltip(val_w, tip_txt)

        cfg_box = make_card(
            frame,
            "Paths, Chunking & Discord Credentials",
            "All parameters available in both modes",
            bg=t["bg_input"],
            padx=14,
            pady=12,
        )
        cfg_box.pack(fill="x", pady=(0, 10))

        self.var_7z = tk.StringVar(value=self.config_obj.sevenzip_path)
        self.var_bw = tk.StringVar(value=self.config_obj.bw_path)
        self.var_staging_dir = tk.StringVar(value=self.config_obj.staging_dir)
        self.var_restore_dir = tk.StringVar(value=self.config_obj.restore_dir)
        self.var_chunk_mb = tk.StringVar(value=str(self.config_obj.chunk_size_mb))
        self.var_password_length = tk.StringVar(value=str(self.config_obj.password_length))
        self.var_bw_item_format = tk.StringVar(value=self.config_obj.bitwarden_item_format)
        self.var_bw_format_preview = tk.StringVar(value="")
        self.var_channel_url = tk.StringVar(value=self.config_obj.resolved_discord_url())
        self.var_link_status = tk.StringVar(value="")
        self.var_guild_id = tk.StringVar(value=self.config_obj.discord_guild_id)
        self.var_channel_id = tk.StringVar(value=self.config_obj.discord_channel_id)
        self.var_bot_token = tk.StringVar(value=self.config_obj.discord_bot_token)
        self.var_idle_minutes = tk.StringVar(value=str(self.config_obj.idle_lock_minutes))
        self.var_lock_minimize = tk.BooleanVar(value=self.config_obj.lock_on_minimize)
        self.var_lock_session = tk.BooleanVar(value=self.config_obj.lock_on_session_lock)

        link_row = tk.Frame(cfg_box, bg=t["bg_input"])
        link_row.pack(fill="x", pady=(2, 4))
        ttk.Label(link_row, text="Discord Forum Link:", width=22, style="SubCard.TLabel").pack(side="left")
        self.entry_channel_url = ttk.Entry(link_row, textvariable=self.var_channel_url)
        self.entry_channel_url.pack(side="left", fill="x", expand=True)
        ttk.Button(link_row, text="Verify Forum", command=self._verify_forum_link_ui).pack(side="left", padx=(6, 0))
        self.entry_channel_url.bind("<FocusOut>", lambda _e: self._on_channel_url_changed(save=False))
        self.entry_channel_url.bind("<KeyRelease>", lambda _e: self._on_channel_url_changed(save=False))
        self.entry_channel_url.bind("<<Paste>>", lambda _e: self.after_idle(lambda: self._on_channel_url_changed(save=False)))

        link_hint = ttk.Label(cfg_box, textvariable=self.var_link_status, style="SubCardMuted.TLabel")
        link_hint.pack(fill="x", pady=(0, 6))
        bind_auto_wrap(link_hint, cfg_box, pad=28)
        self._on_channel_url_changed(save=False)

        fields = [
            ("7z.exe Path (optional):", self.var_7z, False, "browse_7z"),
            ("bw.exe Path (optional):", self.var_bw, False, "browse_bw"),
            ("Staging Directory:", self.var_staging_dir, False, "browse_dir_staging"),
            ("Restore Directory:", self.var_restore_dir, False, "browse_dir_restore"),
            ("Chunk Size (MB):", self.var_chunk_mb, False, "safe_chunk"),
            ("Password Length:", self.var_password_length, False, "pw_len_hint"),
            ("Bitwarden Entry Format:", self.var_bw_item_format, False, "bw_format"),
            ("Discord Guild ID:", self.var_guild_id, False, None),
            ("Discord Channel ID:", self.var_channel_id, False, "paste_url"),
            ("Discord Bot Token:", self.var_bot_token, True, None),
        ]
        for label, var, secret, helper_kind in fields:
            row = tk.Frame(cfg_box, bg=t["bg_input"])
            row.pack(fill="x", pady=3)
            ttk.Label(row, text=label, width=22, style="SubCard.TLabel").pack(side="left")
            entry = ttk.Entry(row, textvariable=var, show="•" if secret else "")
            entry.pack(side="left", fill="x", expand=True)
            entry.bind("<FocusOut>", lambda _e: self._save_settings(silent=True))
            entry.bind("<Return>", lambda _e: self._save_settings(silent=True))
            if helper_kind == "browse_7z":
                ttk.Button(row, text="Browse...", command=lambda: self._browse_exe(self.var_7z, "7z.exe")).pack(side="left", padx=(6, 0))
            elif helper_kind == "browse_bw":
                ttk.Button(row, text="Browse...", command=lambda: self._browse_exe(self.var_bw, "bw.exe")).pack(side="left", padx=(6, 0))
            elif helper_kind == "browse_dir_staging":
                ttk.Button(row, text="Browse...", command=lambda: self._browse_folder(self.var_staging_dir)).pack(side="left", padx=(6, 0))
            elif helper_kind == "browse_dir_restore":
                ttk.Button(row, text="Browse...", command=lambda: self._browse_folder(self.var_restore_dir)).pack(side="left", padx=(6, 0))
            elif helper_kind == "safe_chunk":
                reset_btn = ttk.Button(
                    row,
                    text="Reset to 950 MB",
                    command=lambda: (self.var_chunk_mb.set("950"), self._save_settings(silent=True)),
                )
                reset_btn.pack(side="left", padx=(6, 0))
                attach_tooltip(reset_btn, "Reset chunk size to 950 MiB (~996 MB), safely under Discord Nitro's 1 GB limit.")
            elif helper_kind == "pw_len_hint":
                attach_tooltip(entry, "Generated Bitwarden archive password length (12-128 characters, default 32).")
            elif helper_kind == "bw_format":
                reset_fmt_btn = ttk.Button(
                    row,
                    text="Reset Default",
                    command=lambda: (
                        self.var_bw_item_format.set(DEFAULT_BITWARDEN_ITEM_FORMAT),
                        self._update_bw_format_preview(),
                        self._save_settings(silent=True),
                    ),
                )
                reset_fmt_btn.pack(side="left", padx=(6, 0))
                attach_tooltip(
                    reset_fmt_btn,
                    f"Reset Bitwarden entry name format to: {DEFAULT_BITWARDEN_ITEM_FORMAT}",
                )
                entry.bind("<KeyRelease>", lambda _e: self._update_bw_format_preview())
                placeholders_summary = ", ".join(f"{tok} ({desc})" for tok, desc in BITWARDEN_FORMAT_PLACEHOLDERS)
                attach_tooltip(entry, f"Available placeholders: {placeholders_summary}")

                fmt_info = ttk.Label(
                    cfg_box,
                    textvariable=self.var_bw_format_preview,
                    style="SubCardMuted.TLabel",
                )
                fmt_info.pack(fill="x", pady=(0, 4))
                bind_auto_wrap(fmt_info, cfg_box, pad=28)
                self._update_bw_format_preview()
            elif helper_kind == "paste_url":
                ttk.Button(row, text="Paste Channel Link...", command=self._paste_channel_link_ui).pack(side="left", padx=(6, 0))

        sec_row = WrapButtonBar(cfg_box, bg=t["bg_input"], hgap=12, vgap=4)
        sec_row.pack(fill="x", pady=(8, 0))
        idle_box = tk.Frame(sec_row, bg=t["bg_input"])
        ttk.Label(idle_box, text="Idle Auto-Lock (min):", style="SubCardMuted.TLabel").pack(side="left", padx=(0, 6))
        ttk.Entry(idle_box, textvariable=self.var_idle_minutes, width=6).pack(side="left")
        ttk.Checkbutton(
            sec_row,
            text="Private Title Mode",
            variable=self.var_private_title,
            style="SubCard.TCheckbutton",
        )
        ttk.Checkbutton(sec_row, text="Lock on minimize", variable=self.var_lock_minimize, style="SubCard.TCheckbutton")
        ttk.Checkbutton(sec_row, text="Lock on Windows session lock", variable=self.var_lock_session, style="SubCard.TCheckbutton")
        ttk.Button(sec_row, text="Change App Password...", command=self._change_app_password_ui)

        helpers = WrapButtonBar(cfg_box, bg=t["bg_input"], hgap=6, vgap=6)
        helpers.pack(fill="x", pady=(10, 0))
        self.btn_discover_discord = ttk.Button(
            helpers,
            text="Discover Servers & Channels",
            command=self._discover_discord_ui,
        )
        ttk.Button(helpers, text="Copy / Open Bot Invite Link", command=self._generate_bot_invite_ui)
        ttk.Button(helpers, text="Bot & IDs Setup Guide", command=self._show_bot_setup_guide)

        btns = WrapButtonBar(frame, bg=t["bg_card"], hgap=6, vgap=6)
        btns.pack(fill="x", pady=(0, 2))
        ttk.Button(btns, text="Save Settings", command=self._save_settings, style="Accent.TButton")
        ttk.Button(btns, text="Run Pre-Flight Checks", command=self._run_preflight_ui)
        ttk.Button(btns, text="Unlock Bitwarden Vault", command=self._unlock_bw_ui)
        ttk.Button(btns, text="Sync Bitwarden", command=self._sync_bw_ui)

    # ------------------------------------------------------------------ Mode & Telemetry Refreshers
    def _is_bw_session_active(self) -> bool:
        if self.bw_client is not None and bool(self.bw_client.session_key):
            return True
        return bool(os.environ.get("BW_SESSION", "").strip())

    def _refresh_telemetry_health(self) -> None:
        t = DARK_THEME
        if not self._unlocked:
            return
        bw_active = self._is_bw_session_active()
        has_7z = self.config_obj.resolve_sevenzip() is not None
        is_adv = self.ui_mode == "advanced"

        if hasattr(self, "btn_qa_bw"):
            self.btn_qa_bw.configure(text="BW: Unlocked" if bw_active else "BW: Locked")
        if hasattr(self, "_lbl_tel_bw"):
            self._lbl_tel_bw.configure(
                text="UNLOCKED" if bw_active else "LOCKED",
                fg=t["success"] if bw_active else t["warning"],
            )
        if hasattr(self, "_lbl_tel_env"):
            self._lbl_tel_env.configure(
                text="READY" if has_7z else "7Z MISSING",
                fg=t["success"] if has_7z else t["warning"],
            )

        self._refresh_backup_mode_labels()
        self._refresh_settings_mode_labels()
        if hasattr(self, "_tip_tel_env"):
            if is_adv:
                self._tip_tel_env.set_text(
                    f"7-Zip: {'Found' if has_7z else 'Not found'} (-t7z -mhe=on) • Auth: Argon2id + DPAPI auth.json."
                )
            else:
                self._tip_tel_env.set_text("Local 7-Zip encryption engine and Argon2id app lock status.")

    def _refresh_backup_mode_labels(self) -> None:
        if not self._unlocked or not hasattr(self, "var_backup_forum_summary"):
            return
        is_adv = self.ui_mode == "advanced"
        cid = self.config_obj.discord_channel_id
        gid = self.config_obj.discord_guild_id
        details = parse_discord_url_details(self.config_obj.resolved_discord_url())
        thread_id = details[2] if details else None

        if cid:
            if is_adv:
                extra = f", thread={thread_id}" if thread_id else ""
                self.var_backup_forum_summary.set(f"#{cid} (guild={gid or '@me'}{extra})")
            else:
                self.var_backup_forum_summary.set(f"Forum #{cid}")
        else:
            self.var_backup_forum_summary.set("Not configured")

        bridge = f"127.0.0.1:{self._upload_port}" if self._upload_port else "Idle"
        bw_txt = "Active (env)" if self._is_bw_session_active() else "Locked"
        priv_txt = "Private" if self.var_private_title.get() else "Standard"
        self.var_backup_adv_flags.set(f"7z Flags: -t7z -mhe=on -v{self.config_obj.chunk_size_mb}m")
        self.var_backup_adv_bridge.set(f"Bridge: {bridge}")
        self.var_backup_adv_bw.set(f"BW_SESSION: {bw_txt} ({priv_txt})")

    def _refresh_settings_mode_labels(self) -> None:
        if not self._unlocked or not hasattr(self, "var_set_bot_summary"):
            return
        is_adv = self.ui_mode == "advanced"
        has_token = bool((self.var_bot_token.get() if hasattr(self, "var_bot_token") else self.config_obj.discord_bot_token).strip())
        bw_active = self._is_bw_session_active()
        try:
            idle_mins = max(1, int(self.var_idle_minutes.get().strip() or self.config_obj.idle_lock_minutes))
        except Exception:
            idle_mins = self.config_obj.idle_lock_minutes
        try:
            chunk_mb = max(1, int(self.var_chunk_mb.get().strip() or self.config_obj.chunk_size_mb))
        except Exception:
            chunk_mb = self.config_obj.chunk_size_mb

        if is_adv:
            self.var_set_bot_summary.set("DPAPI Encrypted (config.json)" if has_token else "Not Configured")
            self.var_set_bw_summary.set("BW_SESSION Active (env)" if bw_active else "Locked")
            self.var_set_auth_summary.set(f"Argon2id + DPAPI ({idle_mins}m idle)")
            self.var_set_chunk_summary.set(f"{chunk_mb} MiB ({chunk_mb * 1024 * 1024:,} B)")
        else:
            self.var_set_bot_summary.set("Configured" if has_token else "Not Configured")
            self.var_set_bw_summary.set("Unlocked" if bw_active else "Locked")
            self.var_set_auth_summary.set(f"Enabled ({idle_mins}m idle)")
            self.var_set_chunk_summary.set(f"{chunk_mb} MiB")

    def _refresh_bot_kpis(self) -> None:
        t = DARK_THEME
        if not self._unlocked or not hasattr(self, "_lbl_kpi_tracked"):
            return
        state_file = self.config_obj.resolved_bot_data_dir() / "tracker_state.json"
        tracked_chunks = 0
        total_gaps = 0
        if state_file.is_file():
            try:
                store = ArchiveTrackerStore(state_file)
                for key, entry in store.archives.items():
                    tracked_chunks += len(entry.recorded_chunks)
                    ev = store.evaluate(key)
                    if ev is not None:
                        total_gaps += len(ev.missing_indices)
            except Exception:
                pass
        self._lbl_kpi_tracked.configure(text=str(tracked_chunks))
        self._lbl_kpi_gaps.configure(
            text=str(total_gaps),
            fg=t["success"] if total_gaps == 0 else t["warning"],
        )
        is_adv = self.ui_mode == "advanced"
        self._lbl_kpi_state.configure(text="DPAPI" if is_adv else "Protected")
        if hasattr(self, "var_bot_adv_line"):
            cid = self.config_obj.discord_channel_id or "unset"
            self.var_bot_adv_line.set(
                f"Tracker: DisbottTrackerBot • Intent: Message Content • State: {state_file.name} • Channel: {cid}"
            )

    # ------------------------------------------------------------------ Helpers & Logging
    def _pump_ui_queue(self) -> None:
        """Drain callbacks scheduled from background worker threads on the Tkinter main thread.

        The reschedule lives in ``finally`` so one failing callback can never stop UI updates for
        good, and each tick has an item/time budget so a burst of log lines cannot freeze the window.
        """
        if self._closing:
            return
        processed = 0
        backlog = False
        deadline = time.perf_counter() + _PUMP_TIME_BUDGET_S
        try:
            while True:
                if processed >= _PUMP_MAX_ITEMS or time.perf_counter() >= deadline:
                    backlog = not self._ui_queue.empty()
                    break
                try:
                    fn = self._ui_queue.get_nowait()
                except queue.Empty:
                    break
                processed += 1
                try:
                    fn()
                except tk.TclError:
                    pass
                except Exception:
                    _LOG.exception("UI callback failed; continuing to pump the UI queue.")
        finally:
            if not self._closing:
                if backlog:
                    delay = 1  # yield to Tk for redraw/input, then keep draining
                elif processed:
                    delay = _PUMP_ACTIVE_MS
                else:
                    delay = _PUMP_IDLE_MS
                try:
                    self._pump_after_id = self.after(delay, self._pump_ui_queue)
                except tk.TclError:
                    self._pump_after_id = None

    def _safe_after(self, fn: Callable[[], None]) -> None:
        """Execute UI updates safely on the main thread from any background worker."""
        if self._closing:
            return
        if threading.get_ident() == self._main_thread_id:
            try:
                fn()
            except tk.TclError:
                pass
        else:
            self._ui_queue.put(fn)

    def _classify_log_tag(self, message: str) -> tuple[str, ...]:
        lower = message.lower()
        if "[pass]" in lower or "complete" in lower or "verified" in lower or "saved settings" in lower:
            return ("ok",)
        if "[fail]" in lower or "error" in lower or "err_" in lower:
            return ("err",)
        if "warning" in lower or "note:" in lower:
            return ("warn",)
        if message.startswith("[Bot]") or "[bot]" in lower:
            return ("bot",)
        return ()

    def _append_log(
        self,
        widget: tk.Text,
        message: str,
        *,
        verbose: bool = False,
        verbose_msg: str | None = None,
    ) -> None:
        def _write() -> None:
            if hasattr(self, "index_warnings") and widget is self.index_warnings:
                tag = self._classify_log_tag(message)
                widget.configure(state="normal")
                widget.insert("end", message + "\n", tag)
                _trim_text_lines(widget)
                widget.see("end")
                widget.configure(state="disabled")
                return

            ts = datetime.now().strftime("%H:%M:%S")
            tag = self._classify_log_tag(message)
            simple_line = f"[{ts}] {message}"
            adv_line = f"[{ts}] {verbose_msg or message}"
            self._log_entries.append((simple_line, tag, adv_line, verbose))
            if len(self._log_entries) > _MAX_LOG_LINES + 200:
                del self._log_entries[: len(self._log_entries) - _MAX_LOG_LINES]

            is_adv = self.ui_mode == "advanced"
            if verbose and not is_adv:
                return
            line = adv_line if is_adv else simple_line
            target = self.telemetry_log if hasattr(self, "telemetry_log") else widget
            target.configure(state="normal")
            target.insert("end", line + "\n", tag)
            _trim_text_lines(target)
            target.see("end")
            target.configure(state="disabled")

        self._safe_after(_write)

    def _rerender_telemetry_log(self) -> None:
        if not hasattr(self, "telemetry_log"):
            return
        is_adv = self.ui_mode == "advanced"
        w = self.telemetry_log
        w.configure(state="normal")
        w.delete("1.0", "end")
        for simple_line, tag, adv_line, verbose in self._log_entries:
            if verbose and not is_adv:
                continue
            w.insert("end", (adv_line if is_adv else simple_line) + "\n", tag)
        w.see("end")
        w.configure(state="disabled")

    # ------------------------------------------------------------------ Quick Actions
    def _open_discord_web_ui(self) -> None:
        if self.browser_runner.is_running:
            messagebox.showinfo(
                "Browser Already Open",
                "The Playwright Discord Web window is already open.",
            )
            return
        configured = self.config_obj.resolved_discord_url()
        target = "https://discord.com/app"
        if configured:
            try:
                target = validate_discord_channel_url(configured)
            except DisbottError:
                target = "https://discord.com/app"
        self._append_log(
            self.telemetry_log,
            "Opening Discord Web in Playwright browser window...",
            verbose_msg=f"Opening Playwright Discord Web URL: {target}",
        )

        def _worker() -> None:
            try:
                self.browser_runner.open_interactive_session(
                    target,
                    status_cb=lambda m: self._append_log(self.telemetry_log, m),
                )
            except DisbottError as exc:
                code, report = exc.code, exc.format_report()
                self._append_log(self.telemetry_log, report)
                self._safe_after(lambda c=code, r=report: messagebox.showerror(c, r))
            except Exception as exc:
                msg = str(exc)
                self._append_log(self.telemetry_log, f"Failed to open Discord Web window: {msg}")
                self._safe_after(lambda m=msg: messagebox.showerror("Browser Error", m))

        threading.Thread(target=_worker, daemon=True).start()

    def _quick_bw_action_ui(self) -> None:
        if self._is_bw_session_active():
            t = DARK_THEME
            win = tk.Toplevel(self)
            win.title("Bitwarden CLI Session")
            win.geometry(self._dialog_geometry(400, 175))
            win.resizable(False, False)
            win.transient(self)
            win.grab_set()
            apply_dark_titlebar(win)

            body = ttk.Frame(win, padding=16)
            body.pack(fill="both", expand=True)
            ttk.Label(
                body,
                text="Bitwarden CLI session (BW_SESSION) is currently unlocked for this Disbott session.",
                style="Card.TLabel",
                wraplength=self._px(360),
            ).pack(anchor="w", pady=(0, 14))

            bar = tk.Frame(body, bg=t["bg_app"])
            bar.pack(fill="x", side="bottom")

            def _clear_bw() -> None:
                if self.bw_client is not None:
                    self.bw_client.session_key = None
                    self.bw_client = None
                os.environ.pop("BW_SESSION", None)
                self._refresh_telemetry_health()
                self._append_log(self.telemetry_log, "Cleared in-memory Bitwarden session key.")
                win.destroy()

            def _sync_bw() -> None:
                win.destroy()
                self._sync_bw_ui()

            ttk.Button(bar, text="Sync Vault", command=_sync_bw, style="Accent.TButton").pack(side="left")
            ttk.Button(bar, text="Clear Session", command=_clear_bw).pack(side="left", padx=8)
            ttk.Button(bar, text="Close", command=win.destroy).pack(side="right")
            return

        self._unlock_bw_ui()

    # ------------------------------------------------------------------ Bitwarden Modal
    def _prompt_bw_session_key(self) -> str | None:
        """Show a masked modal instructing the user to unlock via Bitwarden CLI and paste BW_SESSION."""
        t = DARK_THEME
        win = tk.Toplevel(self)
        win.title("Unlock Bitwarden Vault via CLI")
        win.geometry(self._dialog_geometry(480, 235))
        win.resizable(False, False)
        win.transient(self)
        win.grab_set()
        apply_dark_titlebar(win)

        var_session = tk.StringVar()
        result: dict[str, str | None] = {"value": None}

        body = ttk.Frame(win, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(
            body,
            text=(
                "Bitwarden vault is locked. Disbott never asks for or stores your "
                "Bitwarden Master Password.\n\n"
                "Please unlock your vault in PowerShell / Terminal using the Bitwarden CLI:\n"
                "    bw unlock --raw\n\n"
                "Then paste the BW_SESSION key below:"
            ),
            style="Card.TLabel",
            wraplength=self._px(440),
        ).pack(anchor="w", pady=(0, 10))
        entry = ttk.Entry(body, textvariable=var_session, show="•")
        entry.pack(fill="x", pady=(0, 12))

        def _ok(_e: tk.Event[tk.Misc] | None = None) -> None:
            result["value"] = var_session.get()
            var_session.set("")
            win.destroy()

        def _cancel(_e: tk.Event[tk.Misc] | None = None) -> None:
            result["value"] = None
            var_session.set("")
            win.destroy()

        def _copy_cmd() -> None:
            self.clipboard_clear()
            self.clipboard_append("bw unlock --raw")
            self.update()

        entry.bind("<Return>", _ok)
        win.bind("<Escape>", _cancel)
        win.protocol("WM_DELETE_WINDOW", _cancel)

        bar = tk.Frame(body, bg=t["bg_app"])
        bar.pack(fill="x")
        ttk.Button(bar, text="Copy CLI Command", command=_copy_cmd).pack(side="left")
        ttk.Button(bar, text="Verify Session", command=_ok, style="Accent.TButton").pack(side="right")
        ttk.Button(bar, text="Cancel", command=_cancel).pack(side="right", padx=(0, 8))

        try:
            entry.focus_set()
        except tk.TclError:
            pass
        self.wait_window(win)
        var_session.set("")
        return result["value"]

    def _ensure_bw_unlocked_ui(self) -> BitwardenClient | None:
        bw = self.bw_client or BitwardenClient(self.config_obj.resolve_bitwarden())
        st = bw.status()
        if st.status == "unauthenticated":
            messagebox.showerror(
                "Bitwarden Not Logged In",
                "Bitwarden CLI is not logged in.\nPlease run 'bw login' in PowerShell first.",
            )
            return None
        if st.status == "locked":
            session_key = self._prompt_bw_session_key()
            if not session_key:
                return None
            try:
                bw.set_session_key(session_key)
            finally:
                session_key = ""
        self.bw_client = bw
        self._refresh_telemetry_health()
        return bw

    # ------------------------------------------------------------------ Stage / Backup Actions
    def _pick_source_file(self) -> None:
        chosen = filedialog.askopenfilename(title="Select File to Encrypt & Stage")
        if chosen:
            self._set_source(Path(chosen))

    def _pick_source_folder(self) -> None:
        chosen = filedialog.askdirectory(title="Select Folder to Encrypt & Stage")
        if chosen:
            self._set_source(Path(chosen))

    def _set_source(self, path: Path) -> None:
        self.var_src_path.set(str(path))
        current_arc = self.var_arc_name.get().strip()
        if not current_arc or current_arc == self._last_auto_arc_name:
            suggested = (path.stem if path.is_file() else path.name).replace(" ", "_")
            self.var_arc_name.set(suggested)
            self._last_auto_arc_name = suggested
        sz = compute_directory_size(path)
        self.var_src_info.set(f"Detected size: {format_bytes(sz)}")
        self.var_backup_progress_title.set(f"Ready: {self.var_arc_name.get().strip() or path.name}")
        self.var_backup_progress_detail.set(
            f"Size: {format_bytes(sz)} • {self.config_obj.chunk_size_mb} MiB volumes"
        )

    def _open_staging_folder(self) -> None:
        target = (
            Path(self.last_staging_manifest.staging_dir)
            if self.last_staging_manifest
            else self.config_obj.resolved_staging_dir()
        )
        target.mkdir(parents=True, exist_ok=True)
        if target.is_dir():
            os.startfile(str(target))  # type: ignore[attr-defined]

    def _populate_stage_tree(self, manifest: StagingManifest) -> None:
        self.stage_tree.delete(*self.stage_tree.get_children())
        for idx, ch in enumerate(manifest.chunks):
            tag = "even" if idx % 2 == 0 else "odd"
            self.stage_tree.insert(
                "",
                "end",
                values=(ch.index, ch.filename, format_bytes(ch.size), ch.sha256),
                tags=(tag,),
            )

    def _set_stage_progress(self, pct: int | float) -> None:
        val = max(0, min(100, int(pct)))
        self.stage_progress.configure(value=val)
        if hasattr(self, "var_backup_progress_pct"):
            self.var_backup_progress_pct.set(f"{val}%")

    def _start_staging(self) -> None:
        if self._stage_cancel is not None:
            self._cancel_staging()
            return
        raw_src = self.var_src_path.get().strip()
        src = Path(raw_src) if raw_src else None
        if src is None or not src.exists():
            messagebox.showwarning("Missing Source", "Please choose an existing file or folder first.")
            return
        if not self._save_settings(silent=False):
            return
        try:
            bw = self._ensure_bw_unlocked_ui()
        except DisbottError as exc:
            messagebox.showerror(exc.code, exc.format_report())
            return
        if bw is None:
            return

        cancel_event = threading.Event()
        self._stage_cancel = cancel_event
        self.btn_run_stage.configure(state="normal", text="Cancel Staging", style="Danger.TButton")
        self._set_stage_progress(0)
        arc_name = self.var_arc_name.get().strip() or None
        use_private_title = bool(self.var_private_title.get())
        self.var_backup_progress_title.set("Encrypting & Staging...")
        self.var_backup_progress_detail.set(
            f"Exec: 7z a -t7z -mhe=on -v{self.config_obj.chunk_size_mb}m (stdin password)"
            if self.ui_mode == "advanced"
            else "Encrypting and verifying archive volumes..."
        )
        self._append_log(
            self.telemetry_log,
            f"Staging started: {src.name}",
            verbose_msg=f"Exec: 7z a -t7z -mhe=on -v{self.config_obj.chunk_size_mb}m (password via stdin)",
        )

        def _worker() -> None:
            try:
                manifest, manifest_path = prepare_and_stage(
                    src,
                    self.config_obj,
                    archive_name=arc_name,
                    private_title_mode=use_private_title,
                    bw_client=bw,
                    status_cb=lambda m: self._append_log(self.telemetry_log, m),
                    progress_cb=lambda p: self._safe_after(lambda val=p: self._set_stage_progress(val)),
                    cancel_event=cancel_event,
                )

                def _populate(m: StagingManifest = manifest, mp: Path = manifest_path) -> None:
                    self.last_staging_manifest = m
                    self.last_staging_manifest_path = mp
                    self._populate_stage_tree(m)
                    self._refresh_upload_button_state()
                    self._set_stage_progress(100)
                    self.var_backup_progress_title.set(f"Staged: {m.archive_filename} ({m.total_chunks} chunk(s))")
                    self.var_backup_progress_detail.set(
                        f"7z t verified • SHA-256 computed • Manifest: {mp.name}"
                        if self.ui_mode == "advanced"
                        else "Verified and ready for Discord Web upload."
                    )
                    messagebox.showinfo(
                        "Staging Complete",
                        f"Created {m.total_chunks} encrypted chunk(s) in:\n{m.staging_dir}\n\n"
                        f"Click 'Start Automated Upload' to paste & send them in Discord Web, "
                        f"or upload the .7z.NNN chunks and '{mp.name}' manually.",
                    )

                self._safe_after(_populate)
            except OperationCancelledError:
                self._append_log(
                    self.telemetry_log, "Staging cancelled. Partial files and the Bitwarden entry were removed."
                )

                def _show_cancelled() -> None:
                    self._set_stage_progress(0)
                    self.var_backup_progress_title.set("Staging cancelled")
                    self.var_backup_progress_detail.set("Nothing was kept. Start again when ready.")

                self._safe_after(_show_cancelled)
            except DisbottError as exc:
                code, report = exc.code, exc.format_report()
                self._append_log(self.telemetry_log, report)
                self._safe_after(lambda c=code, r=report: messagebox.showerror(c, r))
            except Exception as exc:
                err_msg = str(exc)
                self._append_log(self.telemetry_log, f"Unexpected error: {err_msg}")
                self._safe_after(lambda m=err_msg: messagebox.showerror("Error", m))
            finally:

                def _reset_stage_button() -> None:
                    self._stage_cancel = None
                    self.btn_run_stage.configure(
                        state="normal", text="Encrypt & Stage (with Bitwarden)", style="Accent.TButton"
                    )

                self._safe_after(_reset_stage_button)

        self._stage_thread = threading.Thread(target=_worker, name="disbott-tk-stage", daemon=True)
        self._stage_thread.start()

    def _cancel_staging(self) -> None:
        ev = self._stage_cancel
        if ev is None or ev.is_set():
            return
        ev.set()
        self.btn_run_stage.configure(state="disabled", text="Cancelling...")
        self.var_backup_progress_title.set("Cancelling staging...")
        self._append_log(self.telemetry_log, "Cancelling staging...")

    # ------------------------------------------------------------------ Tracker Bot & Index Actions
    def _scan_discord_channel_ui(self) -> None:
        token = (self.var_bot_token.get() if hasattr(self, "var_bot_token") else self.config_obj.discord_bot_token).strip()
        cid = (self.var_channel_id.get() if hasattr(self, "var_channel_id") else self.config_obj.discord_channel_id).strip()
        gid = (self.var_guild_id.get() if hasattr(self, "var_guild_id") else self.config_obj.discord_guild_id).strip()
        if not token or not cid:
            messagebox.showwarning(
                "Missing Bot Config",
                "Configure both Discord Forum Link (Channel ID) and Bot Token in Settings first.",
            )
            return

        self.btn_bot_scan.configure(state="disabled")
        self._append_log(
            self.telemetry_log,
            "[Bot] Scanning Discord channel history for chunks...",
            verbose_msg=f"[Bot] REST scan started on channel={cid}, guild={gid or 'auto'}",
        )

        def _worker() -> None:
            try:
                res = scan_discord_channel(
                    token,
                    cid,
                    gid,
                    bot_runner=self.bot_runner,
                    state_file=self.config_obj.resolved_bot_data_dir() / "tracker_state.json",
                    status_cb=lambda m: self._append_log(self.telemetry_log, m),
                )
                scanned_msgs, touched, indexes, conflicts = res.scanned_messages, res.touched, res.indexes, res.conflicts

                def _done() -> None:
                    self._refresh_bot_kpis()
                    for name in conflicts:
                        self._append_log(
                            self.telemetry_log,
                            f"[Bot] Warning: '{name}' on Discord is a different backup than the one tracked under that name; skipped its manifest.",
                        )
                    if touched:
                        first_key = sorted(touched)[0]
                        idx = indexes.get(first_key)
                        if idx is not None:
                            self.loaded_index = idx
                            self.loaded_index_path = None
                            self._render_index_manifest(idx)
                        self._append_log(
                            self.telemetry_log,
                            f"[Bot] Scan complete: {scanned_msgs} message(s), updated {len(touched)} archive(s).",
                        )
                    else:
                        self._append_log(
                            self.telemetry_log,
                            f"[Bot] Scan complete: {scanned_msgs} message(s), no .7z.NNN chunks found.",
                        )

                self._safe_after(_done)
            except DisbottError as exc:
                self._append_log(self.telemetry_log, f"[Bot] Scan error: {exc.message}")
                self._safe_after(lambda r=exc.format_report(), c=exc.code: messagebox.showerror(c, r))
            finally:
                self._safe_after(lambda: self.btn_bot_scan.configure(state="normal"))

        threading.Thread(target=_worker, daemon=True).start()

    def _status_tracker_ui(self) -> None:
        self._refresh_bot_kpis()
        state_file = self.config_obj.resolved_bot_data_dir() / "tracker_state.json"
        if not state_file.is_file():
            self._append_log(self.telemetry_log, "[Bot] Status: No tracked archives recorded yet.")
            return
        store = ArchiveTrackerStore(state_file)
        if not store.archives:
            self._append_log(self.telemetry_log, "[Bot] Status: tracker_state.json contains 0 archives.")
            return
        for key in sorted(store.archives):
            ev = store.evaluate(key)
            if ev is None:
                continue
            total = ev.expected_total if ev.expected_total is not None else "?"
            state_word = "COMPLETE" if ev.is_complete else f"INCOMPLETE ({len(ev.missing_indices)} gap(s))"
            self._append_log(
                self.telemetry_log,
                f"[Bot] {ev.archive_name}.7z: {ev.uploaded_count}/{total} chunks — {state_word}",
                verbose_msg=f"[Bot] {ev.archive_name}.7z: {ev.uploaded_count}/{total} ({state_word}, missing={ev.missing_indices}, dups={len(ev.duplicate_warnings)})",
            )
        self._inspect_live_tracker_ui()

    def _export_tracker_index_ui(self) -> None:
        state_file = self.config_obj.resolved_bot_data_dir() / "tracker_state.json"
        if not state_file.is_file():
            messagebox.showinfo("No Tracker State", "No tracked archives exist yet. Upload chunks or run Scan first.")
            return
        store = ArchiveTrackerStore(state_file)
        if not store.archives:
            messagebox.showinfo("No Tracked Archives", "Tracker state contains no archives to export.")
            return

        key: str
        if self.loaded_index is not None and self.loaded_index.archive_name.lower() in store.archives:
            key = self.loaded_index.archive_name.lower()
        elif len(store.archives) == 1:
            key = next(iter(store.archives))
        else:
            names = [entry.archive_name for entry in store.archives.values()]
            chosen = simpledialog.askstring(
                "Export Archive Index",
                "Tracked archives:\n" + "\n".join(f"• {n}" for n in names) + "\n\nEnter archive name to export:",
                initialvalue=names[0],
                parent=self,
            )
            if not chosen:
                return
            key = chosen.strip().lower()

        indexes_dir = self.config_obj.resolved_bot_data_dir() / "indexes"
        out_path = store.export_index_file(key, indexes_dir)
        if out_path is None:
            messagebox.showwarning("Not Found", f"No tracked archive named '{key}'.")
            return
        self._load_index_into_ui(out_path)
        self._refresh_bot_kpis()
        self._append_log(
            self.telemetry_log,
            f"Exported index: {out_path.name}",
            verbose_msg=f"Exported index manifest to {out_path}",
        )

    def _import_index_dialog(self) -> None:
        chosen = filedialog.askopenfilename(
            title="Select Exported Discord Index File",
            filetypes=[("Disbott Index JSON", "*.index.json;*.json"), ("All Files", "*.*")],
        )
        if not chosen:
            return
        self._load_index_into_ui(Path(chosen))

    def _load_index_into_ui(self, path: Path) -> None:
        try:
            index = IndexManifest.load(path)
        except DisbottError as exc:
            messagebox.showerror(exc.code, exc.format_report())
            return

        self.loaded_index = index
        self.loaded_index_path = path
        self.var_restore_index.set(str(path))
        self._update_restore_preview(index)
        self._render_index_manifest(index)

    def _render_index_manifest(self, index: IndexManifest) -> None:
        """Render an IndexManifest into the Tracker Bot tree and verification summary."""
        self.index_tree.delete(*self.index_tree.get_children())
        present = {c.index: c for c in index.chunks}
        total = index.total_chunks or (max(present.keys()) if present else 0)
        for i in range(1, total + 1):
            chunk = present.get(i)
            if chunk is not None:
                row_tag = "ok" if str(chunk.status).upper() in {"VERIFIED", "OK", "UPLOADED"} else "warn"
                self.index_tree.insert(
                    "",
                    "end",
                    values=(f"{i:03d}", chunk.filename, format_bytes(chunk.size), chunk.status, chunk.message_url),
                    tags=(row_tag,),
                )
            else:
                self.index_tree.insert(
                    "",
                    "end",
                    values=(f"{i:03d}", f"{index.archive_filename}.{i:03d}", "-", "MISSING", "(Not uploaded yet)"),
                    tags=("missing",),
                )

        ok, problems = verify_staging_against_index(index, self.config_obj.resolved_staging_dir())
        status_txt = "COMPLETE & VERIFIED" if ok else f"INCOMPLETE ({len(problems)} issue(s))"
        self.var_index_summary.set(
            f"Archive: {index.archive_filename} | Chunks: {len(index.chunks)}/{total} | Status: {status_txt}"
        )
        self.index_warnings.configure(state="normal")
        self.index_warnings.delete("1.0", "end")
        if problems:
            self.index_warnings.insert("end", "\n".join(f"• {p}" for p in problems), ("warn",))
        else:
            self.index_warnings.insert(
                "end",
                "All chunks verified on Discord. Double-click any row to open in Discord.",
                ("ok",),
            )
        self.index_warnings.configure(state="disabled")
        self._refresh_bot_kpis()

    def _find_latest_bot_index(self) -> Path | None:
        indexes_dir = self.config_obj.resolved_bot_data_dir() / "indexes"
        if not indexes_dir.exists():
            return None
        candidates = sorted(
            indexes_dir.glob("*.index.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        return candidates[0] if candidates else None

    def _load_latest_bot_index_to_tab2(self) -> None:
        latest = self._find_latest_bot_index()
        if latest is None:
            messagebox.showinfo(
                "No Exported Index Found",
                f"No *.index.json files found yet in:\n{self.config_obj.resolved_bot_data_dir() / 'indexes'}\n\n"
                "Use 'Inspect Live Tracker', 'Scan', or 'Export Index' first.",
            )
            return
        self._load_index_into_ui(latest)

    def _inspect_live_tracker_ui(self) -> None:
        state_file = self.config_obj.resolved_bot_data_dir() / "tracker_state.json"
        if not state_file.is_file():
            messagebox.showinfo(
                "No Tracker State",
                "The Discord Tracker Bot has not recorded any uploads yet.",
            )
            return
        store = ArchiveTrackerStore(state_file)
        if not store.archives:
            messagebox.showinfo("No Tracked Archives", "Tracker state exists but contains no archives yet.")
            return

        if len(store.archives) == 1:
            key = next(iter(store.archives))
        else:
            names = [entry.archive_name for entry in store.archives.values()]
            chosen = simpledialog.askstring(
                "Choose Tracked Archive",
                "Tracked archives:\n" + "\n".join(f"• {n}" for n in names) + "\n\nEnter archive name:",
                initialvalue=names[0],
                parent=self,
            )
            if not chosen:
                return
            key = chosen.strip().lower()

        index = store.build_index_manifest(key)
        if index is None:
            messagebox.showwarning("Not Found", f"No tracked archive named '{key}'.")
            return
        self.loaded_index = index
        self.loaded_index_path = None
        self._render_index_manifest(index)

    def _send_index_to_restore(self) -> None:
        if self.loaded_index_path is None or not self.loaded_index_path.is_file():
            latest = self._find_latest_bot_index()
            if latest is None:
                messagebox.showinfo(
                    "Exported Index Needed",
                    "Import or export a complete .index.json file first (e.g. click 'Export Index').",
                )
                return
            self._load_index_into_ui(latest)
        else:
            self.var_restore_index.set(str(self.loaded_index_path))
            if self.loaded_index is not None:
                self._update_restore_preview(self.loaded_index)
        self.notebook.select(self.tab_restore)

    def _open_selected_chunk_url(self) -> None:
        sel = self.index_tree.selection()
        if not sel:
            return
        vals = self.index_tree.item(sel[0], "values")
        if len(vals) >= 5:
            url = str(vals[4])
            try:
                webbrowser.open(validate_discord_permalink_url(url))
            except DisbottError:
                if url.startswith("http"):
                    messagebox.showwarning("Blocked Untrusted URL", f"Refusing to open non-Discord URL:\n{url}")

    def _cleanup_staging_action(self) -> None:
        if self.loaded_index is None:
            messagebox.showinfo("No Index Loaded", "Import a .index.json file first.")
            return
        try:
            removed = cleanup_verified_staging(self.loaded_index, self.config_obj.resolved_staging_dir())
            if (
                self.last_staging_manifest is not None
                and Path(self.last_staging_manifest.staging_dir) == removed
            ):
                self.last_staging_manifest = None
                self.last_staging_manifest_path = None
                self.stage_tree.delete(*self.stage_tree.get_children())
            self._render_index_manifest(self.loaded_index)
            messagebox.showinfo("Staging Cleaned", f"Verified 100% completeness and removed:\n{removed}")
        except DisbottError as exc:
            messagebox.showerror(exc.code, exc.format_report())

    # ------------------------------------------------------------------ Retrieve Actions
    def _update_restore_preview(self, index: IndexManifest) -> None:
        total_bytes = sum(c.size for c in index.chunks)
        total_cnt = index.total_chunks or len(index.chunks)
        status_lbl = "COMPLETE" if index.verified_complete else "INCOMPLETE"
        is_adv = self.ui_mode == "advanced"
        if is_adv:
            bw_ref = f"bw_item={index.bitwarden_item_id or index.bitwarden_item_name}"
            self.var_restore_preview.set(
                f"{index.archive_filename} ({status_lbl}) • {len(index.chunks)}/{total_cnt} chunks • "
                f"{format_bytes(total_bytes)} • {bw_ref}"
            )
        else:
            self.var_restore_preview.set(
                f"Archive: {index.archive_filename} ({status_lbl}) | "
                f"Chunks: {len(index.chunks)}/{total_cnt} ({format_bytes(total_bytes)}) | "
                f"Bitwarden Key: {index.bitwarden_item_name}"
            )

        if hasattr(self, "restore_tree"):
            self.restore_tree.delete(*self.restore_tree.get_children())
            present = {c.index: c for c in index.chunks}
            for i in range(1, total_cnt + 1):
                chunk = present.get(i)
                if chunk is not None:
                    if is_adv:
                        hash_short = (chunk.sha256[:12] + "...") if chunk.sha256 else "unhashed"
                        st_txt = f"SHA-256 {hash_short} • {format_bytes(chunk.size)}"
                    else:
                        st_txt = "Ready"
                    self.restore_tree.insert(
                        "",
                        "end",
                        values=(f"{i:03d}", chunk.filename, format_bytes(chunk.size), st_txt),
                        tags=("ok",),
                    )
                else:
                    self.restore_tree.insert(
                        "",
                        "end",
                        values=(f"{i:03d}", f"{index.archive_filename}.{i:03d}", "-", "MISSING"),
                        tags=("missing",),
                    )

    def _pick_restore_index(self) -> None:
        chosen = filedialog.askopenfilename(
            title="Select .index.json",
            initialdir=str(self.config_obj.resolved_bot_data_dir() / "indexes"),
            filetypes=[("Disbott Index JSON", "*.index.json;*.json"), ("All Files", "*.*")],
        )
        if chosen:
            p = Path(chosen)
            self.var_restore_index.set(str(p))
            try:
                idx = IndexManifest.load(p)
                self.loaded_index = idx
                self.loaded_index_path = p
                self._update_restore_preview(idx)
            except DisbottError as exc:
                self.var_restore_preview.set(f"Invalid index file: {exc.message}")

    def _load_latest_bot_index_to_restore(self) -> None:
        latest = self._find_latest_bot_index()
        if latest is None:
            messagebox.showinfo(
                "No Exported Index Found",
                f"No *.index.json files found in:\n{self.config_obj.resolved_bot_data_dir() / 'indexes'}",
            )
            return
        self.var_restore_index.set(str(latest))
        try:
            idx = IndexManifest.load(latest)
            self.loaded_index = idx
            self.loaded_index_path = latest
            self._update_restore_preview(idx)
        except DisbottError as exc:
            messagebox.showerror(exc.code, exc.format_report())

    def _pick_restore_output(self) -> None:
        chosen = filedialog.askdirectory(title="Select Extraction Output Folder")
        if chosen:
            self.var_restore_out.set(chosen)

    def _open_restore_folder(self) -> None:
        target = Path(self.var_restore_out.get().strip() or self.config_obj.resolved_restore_dir())
        target.mkdir(parents=True, exist_ok=True)
        if target.is_dir():
            os.startfile(str(target))  # type: ignore[attr-defined]

    def _start_restore(self) -> None:
        if self._restore_cancel is not None:
            self._cancel_restore()
            return
        idx_path = Path(self.var_restore_index.get().strip())
        if not idx_path.is_file():
            messagebox.showwarning("Missing Index File", "Select a valid .index.json file first.")
            return
        try:
            bw = self._ensure_bw_unlocked_ui()
        except DisbottError as exc:
            messagebox.showerror(exc.code, exc.format_report())
            return
        if bw is None:
            return

        out_text = self.var_restore_out.get().strip()
        out_dir = Path(out_text) if out_text else None
        cancel_event = threading.Event()
        self._restore_cancel = cancel_event
        self.btn_run_restore.configure(state="normal", text="Cancel Restore", style="Danger.TButton")
        self.restore_progress["value"] = 0

        def _worker() -> None:
            try:
                final_dir = retrieve_and_restore(
                    idx_path,
                    self.config_obj,
                    output_dir=out_dir,
                    bw_client=bw,
                    status_cb=lambda m: self._append_log(self.telemetry_log, m),
                    overall_progress_cb=lambda _ph, pct, _lbl: self._safe_after(
                        lambda val=pct: self.restore_progress.configure(value=int(val))
                    ),
                    cancel_event=cancel_event,
                )
                self._safe_after(lambda: self.restore_progress.configure(value=100))
                self._safe_after(
                    lambda d=final_dir: messagebox.showinfo(
                        "Restore Complete", f"Archive decrypted and restored to:\n{d}"
                    ),
                )
            except OperationCancelledError:
                self._append_log(
                    self.telemetry_log, "Restore cancelled. Downloaded chunks are kept, so starting again resumes."
                )
            except DisbottError as exc:
                code, report = exc.code, exc.format_report()
                self._append_log(self.telemetry_log, report)
                self._safe_after(lambda c=code, r=report: messagebox.showerror(c, r))
            except Exception as exc:
                err_msg = str(exc)
                self._append_log(self.telemetry_log, f"Unexpected error: {err_msg}")
                self._safe_after(lambda m=err_msg: messagebox.showerror("Error", m))
            finally:

                def _reset_restore_button() -> None:
                    self._restore_cancel = None
                    self.btn_run_restore.configure(
                        state="normal", text="Download Segments, Fetch Key & Decrypt", style="Accent.TButton"
                    )

                self._safe_after(_reset_restore_button)

        self._restore_thread = threading.Thread(target=_worker, name="disbott-tk-restore", daemon=True)
        self._restore_thread.start()

    def _cancel_restore(self) -> None:
        ev = self._restore_cancel
        if ev is None or ev.is_set():
            return
        ev.set()
        self.btn_run_restore.configure(state="disabled", text="Cancelling...")
        self._append_log(self.telemetry_log, "Cancelling restore...")

    # ------------------------------------------------------------------ Settings & Bot
    def _on_channel_url_changed(self, *, save: bool = False) -> None:
        raw = self.var_channel_url.get().strip()
        if not raw:
            self.var_link_status.set("Paste a Discord Forum link (e.g. https://discord.com/channels/<guild>/<forum_id>).")
            return
        details = parse_discord_url_details(raw)
        if details is None:
            self.var_link_status.set("Invalid link format. Expected https://discord.com/channels/<guild_id>/<forum_id>")
            return
        guild_id, channel_id, thread_id = details
        if guild_id:
            self.var_guild_id.set(guild_id)
        self.var_channel_id.set(channel_id)
        if thread_id:
            self.var_link_status.set(f"Parsed Forum ID={channel_id}, Thread ID={thread_id} (Guild={guild_id or 'DM'})")
        else:
            self.var_link_status.set(f"Parsed Guild ID={guild_id or 'DM'}, Forum Channel ID={channel_id}")
        if save:
            self._save_settings()

    def _verify_forum_link_ui(self) -> None:
        self._on_channel_url_changed(save=True)
        token = self.var_bot_token.get().strip()
        cid = self.var_channel_id.get().strip()
        if not token or not cid:
            messagebox.showwarning("Missing Credentials", "Enter both a Discord Forum Link and Bot Token first.")
            return

        def _worker() -> None:
            try:
                dc = DiscordRestClient(token)
                ch = dc.verify_forum_channel_access(cid)
                ch_type = ch.get("type")
                cname = ch.get("name", cid)
                if ch_type is not None and int(ch_type) not in (15, 16):
                    msg = f"Channel #{cname} (type={ch_type}) is NOT a Forum channel (type 15/16 required)."
                    self._safe_after(lambda m=msg: self.var_link_status.set(m))
                    self._append_log(self.telemetry_log, f"[FAIL] {msg}")
                else:
                    msg = f"Verified Forum #{cname} (ID={ch.get('id', cid)})"
                    self._safe_after(lambda m=msg: self.var_link_status.set(m))
                    self._append_log(self.telemetry_log, f"[PASS] {msg}")
            except DisbottError as exc:
                self._safe_after(lambda m=exc.message: self.var_link_status.set(m))
                self._append_log(self.telemetry_log, exc.format_report())

        threading.Thread(target=_worker, daemon=True).start()

    def _change_app_password_ui(self) -> None:
        t = DARK_THEME
        win = tk.Toplevel(self)
        win.title("Change Disbott App Password")
        win.geometry(self._dialog_geometry(440, 240))
        win.resizable(False, False)
        win.transient(self)
        win.grab_set()
        apply_dark_titlebar(win)

        v_cur = tk.StringVar()
        v_new = tk.StringVar()
        v_cfm = tk.StringVar()
        v_err = tk.StringVar()
        body = ttk.Frame(win, padding=16)
        body.pack(fill="both", expand=True)

        for lbl, var in (("Current Password:", v_cur), ("New Password:", v_new), ("Confirm New:", v_cfm)):
            r = tk.Frame(body, bg=t["bg_app"])
            r.pack(fill="x", pady=4)
            ttk.Label(r, text=lbl, width=18, style="Card.TLabel").pack(side="left")
            ttk.Entry(r, textvariable=var, show="•").pack(side="left", fill="x", expand=True)

        tk.Label(body, textvariable=v_err, bg=t["bg_app"], fg=t["danger"], font=("Segoe UI", 8, "bold")).pack(fill="x", pady=4)

        def _apply() -> None:
            try:
                if v_new.get() != v_cfm.get():
                    v_err.set("New passwords do not match.")
                    return
                self.auth_manager.change_password(v_cur.get(), v_new.get())
                self._append_log(self.telemetry_log, "App password updated.")
                win.destroy()
            except DisbottError as exc:
                v_err.set(exc.message)
            finally:
                v_cur.set("")
                v_new.set("")
                v_cfm.set("")

        bar = tk.Frame(body, bg=t["bg_app"])
        bar.pack(fill="x", pady=(8, 0))
        ttk.Button(bar, text="Update Password", command=_apply, style="Accent.TButton").pack(side="right")
        ttk.Button(bar, text="Cancel", command=win.destroy).pack(side="right", padx=(0, 8))

    def _update_bw_format_preview(self) -> None:
        if not hasattr(self, "var_bw_format_preview"):
            return
        preview = format_bitwarden_item_name(
            self.var_bw_item_format.get(),
            original_name="example.pdf",
            encrypted_name="example.7z",
            archive_name="example",
            size_bytes=125 * 1024 * 1024,
        )
        tokens = ", ".join(tok for tok, _desc in BITWARDEN_FORMAT_PLACEHOLDERS)
        self.var_bw_format_preview.set(
            f"Placeholders: {tokens}\nPreview: {preview}"
        )

    def _save_settings(self, *, silent: bool = False) -> bool:
        try:
            chunk_mb = int(self.var_chunk_mb.get().strip() or "950")
            if chunk_mb < 1 or chunk_mb > 1000:
                raise ValueError("Chunk size must be between 1 and 1000 MB.")
        except ValueError as exc:
            if not silent:
                messagebox.showerror("Invalid Chunk Size", str(exc))
            return False

        try:
            pw_len = int(self.var_password_length.get().strip() or "32")
            if pw_len < 12 or pw_len > 128:
                raise ValueError("Password length must be between 12 and 128 characters.")
        except ValueError as exc:
            if not silent:
                messagebox.showerror("Invalid Password Length", str(exc))
            return False

        try:
            idle_mins = max(1, int(self.var_idle_minutes.get().strip() or "15"))
        except ValueError:
            if not silent:
                messagebox.showerror("Invalid Idle Timeout", "Idle Auto-Lock (min) must be a positive integer.")
            return False

        self._on_channel_url_changed(save=False)
        self.config_obj.sevenzip_path = self.var_7z.get().strip()
        self.config_obj.bw_path = self.var_bw.get().strip()
        self.config_obj.staging_dir = self.var_staging_dir.get().strip() or "staging"
        self.config_obj.restore_dir = self.var_restore_dir.get().strip() or "restore"
        self.config_obj.chunk_size_mb = chunk_mb
        self.config_obj.password_length = pw_len
        bw_fmt = self.var_bw_item_format.get().strip() or DEFAULT_BITWARDEN_ITEM_FORMAT
        self.var_bw_item_format.set(bw_fmt)
        self.config_obj.bitwarden_item_format = bw_fmt
        self._update_bw_format_preview()
        self.config_obj.discord_channel_url = self.var_channel_url.get().strip()
        self.config_obj.discord_guild_id = self.var_guild_id.get().strip()
        self.config_obj.discord_channel_id = self.var_channel_id.get().strip()
        self.config_obj.discord_bot_token = self.var_bot_token.get().strip()
        if hasattr(self, "var_private_title"):
            self.config_obj.private_title_mode = bool(self.var_private_title.get())
        self.config_obj.ui_mode = self.ui_mode
        self.config_obj.idle_lock_minutes = idle_mins
        self.config_obj.lock_on_minimize = bool(self.var_lock_minimize.get())
        self.config_obj.lock_on_session_lock = bool(self.var_lock_session.get())

        rec = self.auth_manager.load_record()
        if rec is not None:
            rec.idle_lock_minutes = idle_mins
            rec.lock_on_minimize = self.config_obj.lock_on_minimize
            rec.lock_on_session_lock = self.config_obj.lock_on_session_lock
            self.auth_manager.save_record(rec)

        saved = self.config_obj.save()
        if hasattr(self, "var_src_info") and not self.var_src_path.get().strip():
            self.var_src_info.set(
                f"Select a file or folder up to 40 GB to encrypt & split into {chunk_mb} MB chunks."
            )
        self._refresh_telemetry_health()
        self._refresh_bot_kpis()
        self._refresh_upload_button_state()
        if not silent:
            self._append_log(
                self.telemetry_log,
                "Saved settings.",
                verbose_msg=f"Saved settings to {saved} (Bot token DPAPI-protected).",
            )
            if chunk_mb > 950:
                self._append_log(
                    self.telemetry_log,
                    f"Note: {chunk_mb} MiB exceeds 1,000,000,000 decimal bytes. Lower to 950 MiB if Discord rejects uploads.",
                )
        return True

    def _run_preflight_ui(self) -> None:
        self._save_settings()
        self._append_log(self.telemetry_log, "--- Running Pre-Flight Checks ---")
        results = run_preflight_checks(
            self.config_obj,
            bw_client=self.bw_client,
            require_discord=bool(self.config_obj.discord_bot_token),
        )
        for r in results:
            prefix = "PASS" if r.passed else "FAIL"
            line = f"[{prefix}] {r.name}: {r.summary}"
            if r.remediation:
                line += f" | Remediation: {r.remediation}"
            self._append_log(self.telemetry_log, line)

    def _unlock_bw_ui(self) -> None:
        try:
            bw = self._ensure_bw_unlocked_ui()
            if bw is not None:
                self._append_log(
                    self.telemetry_log,
                    "Bitwarden vault unlocked for this session.",
                    verbose_msg="Bitwarden CLI BW_SESSION verified and held in memory.",
                )
        except DisbottError as exc:
            self._append_log(self.telemetry_log, exc.format_report())
            messagebox.showerror(exc.code, exc.format_report())

    def _sync_bw_ui(self) -> None:
        try:
            bw = self._ensure_bw_unlocked_ui()
            if bw is not None:
                bw.sync()
                self._append_log(self.telemetry_log, "Bitwarden vault synced with server.")
        except DisbottError as exc:
            self._append_log(self.telemetry_log, exc.format_report())
            messagebox.showerror(exc.code, exc.format_report())

    def _browse_exe(self, target_var: tk.StringVar, exe_label: str) -> None:
        chosen = filedialog.askopenfilename(
            title=f"Locate {exe_label}",
            filetypes=[("Executables", "*.exe;*.cmd;*.bat"), ("All Files", "*.*")],
        )
        if chosen:
            target_var.set(chosen)

    def _browse_folder(self, target_var: tk.StringVar) -> None:
        chosen = filedialog.askdirectory(title="Select Directory")
        if chosen:
            target_var.set(chosen)

    def _paste_channel_link_ui(self) -> None:
        url = simpledialog.askstring(
            "Paste Discord Channel Link",
            "In Discord, right-click your target channel -> 'Copy Link' and paste it here:\n"
            "(e.g. https://discord.com/channels/123456789012345678/987654321098765432)",
            parent=self,
        )
        if not url:
            return
        details = parse_discord_url_details(url)
        if details is None:
            messagebox.showerror(
                "Invalid Discord Link",
                "Could not extract Guild ID and Channel ID.\n"
                "Expected format: https://discord.com/channels/<guild_id>/<channel_id>",
            )
            return
        guild_id, channel_id, thread_id = details
        self.var_channel_url.set(url.strip())
        if guild_id:
            self.var_guild_id.set(guild_id)
        self.var_channel_id.set(channel_id)
        self._save_settings()
        self._append_log(
            self.telemetry_log,
            f"Extracted Discord channel {channel_id}",
            verbose_msg=(
                f"Extracted from Discord link -> Guild ID: {guild_id or '(DM)'}, Channel ID: {channel_id}"
                + (f", Thread ID: {thread_id}" if thread_id else "")
            ),
        )

    def _generate_bot_invite_ui(self) -> None:
        token = self.var_bot_token.get().strip()
        if not token:
            messagebox.showwarning("Missing Bot Token", "Paste your Discord Bot Token first.")
            return

        def _worker() -> None:
            try:
                dc = DiscordRestClient(token)
                info = dc.discover_servers_and_channels()
                url = info["invite_url"]
                bot_name = info["bot_username"]
                if not url:
                    raise DisbottError("Discord did not return an Application ID for this token.")

                def _show() -> None:
                    self.clipboard_clear()
                    self.clipboard_append(url)
                    self.update()
                    self._append_log(self.telemetry_log, f"Bot Invite URL for {bot_name} copied.")
                    if messagebox.askyesno(
                        "Bot Invite Link Copied",
                        f"Bot verified as: {bot_name}\n\n"
                        "The OAuth2 invite URL (with View, Send, Embed, Attach, History + Slash Commands) "
                        "has been copied to your clipboard.\n\nOpen it in your browser now to add the bot to your server?",
                    ):
                        webbrowser.open(url)

                self._safe_after(_show)
            except DisbottError as exc:
                code, report = exc.code, exc.format_report()
                self._append_log(self.telemetry_log, report)
                self._safe_after(lambda c=code, r=report: messagebox.showerror(c, r))

        threading.Thread(target=_worker, daemon=True).start()

    def _discover_discord_ui(self) -> None:
        token = self.var_bot_token.get().strip()
        if not token:
            messagebox.showwarning(
                "Missing Bot Token",
                "Enter your Discord Bot Token first (or click 'Bot & IDs Setup Guide' for instructions).",
            )
            return
        if hasattr(self, "btn_discover_discord") and self.btn_discover_discord.winfo_exists():
            self.btn_discover_discord.configure(state="disabled", text="Discovering...")
        self._append_log(self.telemetry_log, "Discovering Discord servers and Forum channels...")

        def _restore_btn() -> None:
            if hasattr(self, "btn_discover_discord"):
                try:
                    if self.btn_discover_discord.winfo_exists():
                        self.btn_discover_discord.configure(state="normal", text="Discover Servers & Channels")
                except tk.TclError:
                    pass

        def _worker() -> None:
            try:
                dc = DiscordRestClient(token)
                info = dc.discover_servers_and_channels(forum_only=True)
                self._safe_after(lambda d=info: self._show_channel_picker_dialog(d))
            except DisbottError as exc:
                code, report = exc.code, exc.format_report()
                self._append_log(self.telemetry_log, report)
                self._safe_after(lambda c=code, r=report: messagebox.showerror(c, r))
            except Exception as exc:
                msg = str(exc)
                self._append_log(self.telemetry_log, f"Discord discovery failed: {msg}")
                self._safe_after(lambda m=msg: messagebox.showerror("Discovery Failed", m))
            finally:
                self._safe_after(_restore_btn)

        threading.Thread(target=_worker, daemon=True).start()

    def _show_channel_picker_dialog(self, info: dict) -> None:
        t = DARK_THEME
        win = tk.Toplevel(self)
        win.title(f"Select Server & Forum Channel — {info['bot_username']}")
        win.geometry(self._dialog_geometry(780, 460))
        win.transient(self)
        win.grab_set()
        apply_dark_titlebar(win)

        body = ttk.Frame(win, padding=14)
        body.pack(fill="both", expand=True)

        ttk.Label(
            body,
            text=f"Bot: {info['bot_username']} (App ID: {info['application_id']}) — Double-click a Forum channel or select & click Use.",
            style="PageSub.TLabel",
        ).pack(anchor="w", pady=(0, 10))

        cols = ("guild", "guild_id", "channel", "channel_id")
        tree = ttk.Treeview(body, columns=cols, show="headings")
        tree.heading("guild", text="Server (Guild)")
        tree.heading("guild_id", text="Guild ID")
        tree.heading("channel", text="Forum Channel")
        tree.heading("channel_id", text="Channel ID")
        tree.column("guild", width=180)
        tree.column("guild_id", width=155)
        tree.column("channel", width=220)
        tree.column("channel_id", width=155)
        attach_treeview(body, tree)

        row_count = 0
        for g in info.get("guilds", []):
            for ch in g.get("channels", []):
                prefix = "[Forum] #" if ch.get("kind") == "forum" else "#"
                lbl = f"{ch['category']} / {prefix}{ch['name']}" if ch.get("category") else f"{prefix}{ch['name']}"
                tree.insert("", "end", values=(g["name"], g["id"], lbl, ch["id"]))
                row_count += 1

        if row_count == 0:
            tk.Label(
                body,
                text="No accessible Forum channels found. Create a Forum channel (or invite the bot) and retry.",
                bg=t["bg_app"],
                fg=t["danger"],
                font=("Segoe UI", 9, "bold"),
            ).pack(anchor="w", pady=(8, 0))

        def _use_selected() -> None:
            sel = tree.selection()
            if not sel:
                return
            vals = tree.item(sel[0], "values")
            self.var_guild_id.set(str(vals[1]))
            self.var_channel_id.set(str(vals[3]))
            self.var_channel_url.set(f"https://discord.com/channels/{vals[1]}/{vals[3]}")
            self._save_settings()
            self._append_log(
                self.telemetry_log,
                f"Selected {vals[0]} -> {vals[2]}",
                verbose_msg=f"Selected {vals[0]} -> {vals[2]} (Guild={vals[1]}, Channel={vals[3]})",
            )
            win.destroy()

        tree.bind("<Double-1>", lambda _e: _use_selected())

        bar = ttk.Frame(body)
        bar.pack(fill="x", pady=(10, 0))
        ttk.Button(bar, text="Use Selected Channel", command=_use_selected, style="Accent.TButton").pack(side="left")
        if info.get("invite_url"):
            ttk.Button(
                bar,
                text="Open Bot Invite Link",
                command=lambda u=info["invite_url"]: webbrowser.open(u),
            ).pack(side="left", padx=8)
        ttk.Button(bar, text="Close", command=win.destroy).pack(side="right")

    def _show_guide_dialog(self, title: str, body_text: str, *, portal_btn: bool = False) -> None:
        t = DARK_THEME
        win = tk.Toplevel(self)
        win.title(title)
        win.geometry(self._dialog_geometry(780, 540))
        win.transient(self)
        apply_dark_titlebar(win)

        wrap = ttk.Frame(win, padding=14)
        wrap.pack(fill="both", expand=True)

        txt_box = tk.Frame(
            wrap,
            bg=t["log_bg"],
            highlightbackground=t["border"],
            highlightthickness=1,
        )
        txt_box.pack(fill="both", expand=True)

        txt = tk.Text(
            txt_box,
            wrap="word",
            padx=14,
            pady=12,
            font=("Consolas", 10),
            bg=t["log_bg"],
            fg=t["log_fg"],
            insertbackground=t["fg_primary"],
            selectbackground=t["accent"],
            relief="flat",
            bd=0,
            highlightthickness=0,
        )
        sb = ttk.Scrollbar(txt_box, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)
        txt.insert("1.0", body_text.strip())
        txt.configure(state="disabled")

        bar = ttk.Frame(wrap)
        bar.pack(fill="x", pady=(10, 0))
        if portal_btn:
            ttk.Button(
                bar,
                text="Open Discord Developer Portal",
                command=lambda: webbrowser.open(DISCORD_DEV_PORTAL_URL),
                style="Accent.TButton",
            ).pack(side="left")
        ttk.Button(
            bar,
            text="Copy Guide Text",
            command=lambda: (self.clipboard_clear(), self.clipboard_append(body_text.strip()), self.update()),
        ).pack(side="left", padx=6)
        ttk.Button(bar, text="Close", command=win.destroy).pack(side="right")

    def _show_bot_setup_guide(self) -> None:
        self._show_guide_dialog("Bot Setup, IDs & Bitwarden Guide", BOT_SETUP_GUIDE, portal_btn=True)

    def _show_paste_guide(self) -> None:
        self._show_guide_dialog("Discord Web Console Auto-Paste Guide", CONSOLE_PASTE_GUIDE)

    # ------------------------------------------------------------------ Upload Bridge & Bot Lifecycle
    def _schedule_clipboard_clear(self, expected_text: str, delay_ms: int = 60000) -> None:
        self._last_copied_script = expected_text
        if self._clip_after_id is not None:
            try:
                self.after_cancel(self._clip_after_id)
            except tk.TclError:
                pass
            self._clip_after_id = None

        def _clear() -> None:
            self._clip_after_id = None
            try:
                if self.clipboard_get() == expected_text:
                    self.clipboard_clear()
                    self.update()
            except tk.TclError:
                pass

        try:
            self._clip_after_id = self.after(delay_ms, _clear)
        except tk.TclError:
            self._clip_after_id = None

    def _copy_active_paste_script(self) -> None:
        if self.upload_server is None:
            manifest, manifest_path = self._resolve_upload_manifest_ui()
            if manifest is None or manifest_path is None:
                return
            server = LocalUploadServer(
                manifest,
                manifest_path,
                bot_data_dir=self.config_obj.resolved_bot_data_dir(),
                skip_uploaded=bool(self.var_skip_uploaded.get()),
                status_cb=lambda m: self._append_log(self.telemetry_log, m),
                progress_cb=lambda p: self._safe_after(lambda val=p: self._set_stage_progress(val)),
            )
            try:
                port = server.start()
            except DisbottError as exc:
                messagebox.showerror(exc.code, exc.format_report())
                return
            self.upload_server = server
            self._upload_port = port
            self._refresh_telemetry_health()
            self.btn_auto_upload.configure(text="Stop Upload", style="Danger.TButton")

            def _wait_manual() -> None:
                server.done_event.wait()
                self._safe_after(lambda: self._stop_upload_server() if self.upload_server is server else None)

            threading.Thread(target=_wait_manual, daemon=True).start()
        try:
            delay_ms = max(200, int(self.var_paste_delay.get().strip() or "1500"))
        except ValueError:
            delay_ms = 1500
        script = self.upload_server.build_paste_script(delay_ms=delay_ms)
        self.clipboard_clear()
        self.clipboard_append(script)
        self.update()
        self._schedule_clipboard_clear(script, delay_ms=60000)
        self._append_log(
            self.telemetry_log,
            "Copied Console paste JS script to clipboard (auto-clears in 60s).",
            verbose_msg=f"Copied Console JS bridge script (127.0.0.1:{self._upload_port}, delay={delay_ms}ms).",
        )

    def _on_bot_state_change(self, new_state: str) -> None:
        t = DARK_THEME

        def _apply() -> None:
            if not self._unlocked or not hasattr(self, "btn_bot_toggle") or not self.btn_bot_toggle.winfo_exists():
                return
            if new_state == "STARTING":
                self.btn_bot_toggle.configure(text="Starting Bot...", state="disabled", style="TButton")
                self._lbl_bot_dot.configure(fg=t["warning"])
                self._lbl_bot_status.configure(text="Starting...", fg=t["warning"])
            elif new_state == "RUNNING":
                self.btn_bot_toggle.configure(text="Stop Tracker Bot", state="normal", style="Danger.TButton")
                self._lbl_bot_dot.configure(fg=t["success"])
                self._lbl_bot_status.configure(text="Bot Online", fg=t["success"])
            elif new_state == "STOPPING":
                self.btn_bot_toggle.configure(text="Stopping Bot...", state="disabled", style="TButton")
                self._lbl_bot_dot.configure(fg=t["warning"])
                self._lbl_bot_status.configure(text="Stopping...", fg=t["warning"])
            else:
                self.btn_bot_toggle.configure(text="Start Tracker Bot", state="normal", style="Success.TButton")
                self._lbl_bot_dot.configure(fg=t["fg_muted"])
                self._lbl_bot_status.configure(text="Bot Offline", fg=t["fg_secondary"])
                if self.bot_runner.last_error:
                    messagebox.showerror("Tracker Bot Error", self.bot_runner.last_error)

        self._safe_after(_apply)

    def _toggle_bot(self) -> None:
        if self.bot_runner.is_active:
            self._on_bot_state_change("STOPPING")
            self._append_log(self.telemetry_log, "[Bot] Closing Discord gateway connection...")

            def _stop_worker() -> None:
                stopped = self.bot_runner.stop(
                    timeout=8.0,
                    status_cb=lambda m: self._append_log(self.telemetry_log, m),
                    state_cb=self._on_bot_state_change,
                )
                if not stopped:
                    self._append_log(self.telemetry_log, "[Bot] Warning: gateway close timed out.")
                    self._on_bot_state_change("STOPPED")

            threading.Thread(target=_stop_worker, daemon=True).start()
            return

        self._save_settings()
        if not self.config_obj.discord_bot_token:
            messagebox.showwarning("Missing Bot Token", "Enter a Discord Bot Token first.")
            return

        try:
            self.bot_runner.start(
                self.config_obj,
                status_cb=lambda m: self._append_log(self.telemetry_log, m),
                state_cb=self._on_bot_state_change,
            )
            self._append_log(self.telemetry_log, "[Bot] Connecting to Discord gateway...")
        except DisbottError as exc:
            self._append_log(self.telemetry_log, exc.format_report())
            messagebox.showerror(exc.code, exc.format_report())

    def _has_staged_archive(self) -> bool:
        if self.last_staging_manifest is not None and self.last_staging_manifest_path is not None:
            if self.last_staging_manifest_path.is_file():
                return True
        return bool(discover_staging_manifests(self.config_obj.resolved_staging_dir()))

    def _refresh_upload_button_state(self) -> None:
        if not hasattr(self, "btn_auto_upload"):
            return
        try:
            if not self.btn_auto_upload.winfo_exists():
                return
        except tk.TclError:
            return
        active = self.upload_server is not None or self.browser_runner.is_running
        self.btn_auto_upload.configure(state="normal" if (active or self._has_staged_archive()) else "disabled")

    def _stop_upload_server(self) -> None:
        self.browser_runner.stop()
        if self.upload_server is not None:
            self.upload_server.stop()
            self.upload_server = None
        self._upload_port = None
        if hasattr(self, "btn_auto_upload"):
            try:
                if self.btn_auto_upload.winfo_exists():
                    self.btn_auto_upload.configure(text="Start Automated Upload", style="Success.TButton")
            except tk.TclError:
                pass
        self._refresh_upload_button_state()
        self._refresh_telemetry_health()

    def _resolve_upload_manifest_ui(self) -> tuple[StagingManifest | None, Path | None]:
        manifest = self.last_staging_manifest
        manifest_path = self.last_staging_manifest_path
        if manifest is None or manifest_path is None or not manifest_path.is_file():
            discovered = discover_staging_manifests(self.config_obj.resolved_staging_dir())
            if len(discovered) == 1:
                cand_m, cand_p = discovered[0]
                if messagebox.askyesno(
                    "Use Existing Staging Archive?",
                    f"Found staged archive:\n{cand_m.archive_filename} ({cand_m.total_chunks} chunk(s))\n\n"
                    "Upload this archive to Discord Forum?",
                ):
                    manifest, manifest_path = cand_m, cand_p

            if manifest is None or manifest_path is None:
                chosen = filedialog.askopenfilename(
                    title="Select Staging Manifest (.staging.json)",
                    initialdir=str(self.config_obj.resolved_staging_dir()),
                    filetypes=[("Disbott Staging JSON", "*.staging.json;*.json"), ("All Files", "*.*")],
                )
                if not chosen:
                    return None, None
                try:
                    manifest, manifest_path = resolve_staging_manifest(Path(chosen))
                except DisbottError as exc:
                    messagebox.showerror(exc.code, exc.format_report())
                    return None, None

            self.last_staging_manifest = manifest
            self.last_staging_manifest_path = manifest_path
            self._populate_stage_tree(manifest)
        return manifest, manifest_path

    def _prompt_discord_login_ui(self, message: str) -> bool:
        """Pause cleanly and prompt user on the GUI main thread when Discord Web needs sign-in."""
        ev = threading.Event()
        res = {"ok": True}

        def _ask() -> None:
            res["ok"] = messagebox.askokcancel(
                "Discord Web Sign-In Required",
                f"{message}\n\nClick OK to keep waiting while you sign into Discord in the browser window, "
                "or Cancel to abort the upload.",
                parent=self,
            )
            ev.set()

        self._safe_after(_ask)
        ev.wait()
        return res["ok"]

    def _toggle_auto_upload(self) -> None:
        if self.upload_server is not None or self.browser_runner.is_running:
            self._stop_upload_server()
            self._append_log(self.telemetry_log, "Stopped automated Discord upload.")
            return

        if not self._has_staged_archive():
            messagebox.showwarning(
                "Nothing Staged",
                "No staged archive found. Run 'Encrypt & Stage (with Bitwarden)' first.",
            )
            self._refresh_upload_button_state()
            return

        target_url = self.config_obj.resolved_discord_url()
        if not target_url:
            messagebox.showwarning(
                "Missing Discord Forum Link",
                "Paste your Discord Forum Link in Settings first.",
            )
            self.notebook.select(self.tab_settings)
            return
        try:
            safe_url = validate_discord_channel_url(target_url)
        except DisbottError as exc:
            messagebox.showerror(exc.code, exc.format_report())
            return

        manifest, manifest_path = self._resolve_upload_manifest_ui()
        if manifest is None or manifest_path is None:
            return

        try:
            delay_ms = max(200, int(self.var_paste_delay.get().strip() or "1500"))
        except ValueError:
            messagebox.showerror("Invalid Delay", "Paste Delay (ms) must be a positive integer.")
            return

        if self.config_obj.discord_bot_token and self.config_obj.discord_channel_id and not self.bot_runner.is_active:
            try:
                self.bot_runner.start(
                    self.config_obj,
                    status_cb=lambda m: self._append_log(self.telemetry_log, m),
                    state_cb=lambda s: self._safe_after(lambda st=s: self._on_bot_state_changed(st)),
                )
            except Exception as exc:
                self._append_log(self.telemetry_log, f"[Bot] Auto-start warning: {exc}")

        try:
            server = LocalUploadServer(
                manifest,
                manifest_path,
                bot_data_dir=self.config_obj.resolved_bot_data_dir(),
                skip_uploaded=bool(self.var_skip_uploaded.get()),
                status_cb=lambda m: self._append_log(self.telemetry_log, m),
                progress_cb=lambda p: self._safe_after(lambda val=p: self._set_stage_progress(val)),
                bot_active_fn=lambda: self.bot_runner.state == "RUNNING",
            )
            port = server.start()
        except DisbottError as exc:
            messagebox.showerror(exc.code, exc.format_report())
            return

        self.upload_server = server
        self._upload_port = port
        self._set_stage_progress(0)
        self.var_backup_progress_title.set(f"Uploading: {manifest.archive_filename}")
        self.var_backup_progress_detail.set(
            f"LocalUploadServer 127.0.0.1:{port} • Playwright Forum upload"
            if self.ui_mode == "advanced"
            else "Uploading chunks via Discord Web..."
        )
        self.btn_auto_upload.configure(text="Stop Upload", style="Danger.TButton")
        self._refresh_telemetry_health()
        self._append_log(
            self.telemetry_log,
            f"Starting automated Discord Web upload for {manifest.archive_filename}...",
            verbose_msg=f"LocalUploadServer listening on 127.0.0.1:{port} -> {safe_url}",
        )

        def _worker() -> None:
            err: str | None = None
            try:
                if (
                    server.skip_uploaded
                    and self.config_obj.discord_bot_token
                    and self.config_obj.discord_channel_id
                ):
                    self._append_log(self.telemetry_log, "Checking live Discord server for already-uploaded files...")
                    try:
                        sync_res = sync_archive_with_discord(
                            manifest,
                            token=self.config_obj.discord_bot_token,
                            channel_id=self.config_obj.discord_channel_id,
                            guild_id=self.config_obj.discord_guild_id,
                            bot_runner=self.bot_runner,
                            state_file=self.config_obj.resolved_bot_data_dir() / "tracker_state.json",
                            status_cb=lambda m: self._append_log(self.telemetry_log, m),
                        )
                        server.staging_live_override = sync_res.staging_live
                        self._append_log(
                            self.telemetry_log,
                            f"Live Discord check: {len(sync_res.confirmed_filenames)}/{manifest.total_chunks} chunk(s) already live on server.",
                        )
                    except Exception as exc:
                        self._append_log(self.telemetry_log, f"Live Discord check warning (using local tracker): {exc}")
                self.browser_runner.run_upload(
                    server,
                    safe_url,
                    delay_ms=delay_ms,
                    status_cb=lambda m: self._append_log(self.telemetry_log, m),
                    login_prompt_cb=self._prompt_discord_login_ui,
                )
                err = server.error_message
            except DisbottError as exc:
                err = exc.format_report()
                self._append_log(self.telemetry_log, err)
            except Exception as exc:
                err = str(exc)
                self._append_log(self.telemetry_log, f"Browser upload failed: {err}")

            def _finish() -> None:
                if self.upload_server is server:
                    self._stop_upload_server()
                if not err:
                    self.var_backup_progress_title.set(f"Upload complete: {manifest.archive_filename}")
                    self.var_backup_progress_detail.set("All chunks transmitted to Discord.")
                else:
                    messagebox.showerror("Automated Upload Error", err)

            self._safe_after(_finish)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_close(self) -> None:
        if self._unlocked:
            try:
                self._save_settings(silent=True)
            except Exception:
                pass
        self._closing = True
        for aid in (self._pump_after_id, self._sec_after_id, self._clip_after_id):
            if aid is not None:
                try:
                    self.after_cancel(aid)
                except tk.TclError:
                    pass
        self._pump_after_id = None
        self._sec_after_id = None
        self._clip_after_id = None
        self._stop_upload_server()
        self._cancel_jobs_for_shutdown()
        if self.bot_runner.is_active:
            self.bot_runner.stop(timeout=5.0)
        # Cancel every other pending after() (debounces, tooltips, resize) so none fires into the
        # destroyed interpreter and prints "invalid command name ...<lambda>" background errors.
        try:
            for aid in self.tk.splitlist(self.tk.call("after", "info")):
                try:
                    self.after_cancel(aid)
                except tk.TclError:
                    pass
        except tk.TclError:
            pass
        self.destroy()

    def _cancel_jobs_for_shutdown(self, timeout: float = 15.0) -> None:
        """Cancel staging/restore on close so 7z.exe is killed (not orphaned) and staging rolls back."""
        jobs = [(self._stage_cancel, self._stage_thread), (self._restore_cancel, self._restore_thread)]
        for ev, _t in jobs:
            if ev is not None:
                ev.set()
        deadline = time.monotonic() + timeout
        for ev, t in jobs:
            if ev is not None and t is not None and t.is_alive():
                t.join(timeout=max(0.0, deadline - time.monotonic()))


def launch_gui() -> None:
    app = DisbottApp(Path.cwd())
    app.deiconify()
    app.lift()
    app.focus_force()
    app.mainloop()
