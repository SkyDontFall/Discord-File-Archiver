"""Windows Desktop GUI for Disbott using modern dark-mode tkinter/ttk."""

from __future__ import annotations

import ctypes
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
from .bitwarden import BitwardenClient
from .bot.runner import BotRunner
from .bot.tracker import ArchiveTrackerStore
from .browser_runner import BrowserUploadRunner
from .config import AppConfig
from .discord_api import (
    DiscordRestClient,
    parse_discord_channel_url,
    parse_discord_url_details,
    validate_discord_channel_url,
)
from .exceptions import DisbottError
from .guides import BOT_SETUP_GUIDE, CONSOLE_PASTE_GUIDE, DISCORD_DEV_PORTAL_URL
from .hashing import compute_directory_size, format_bytes
from .logging_utils import configure_logging
from .models import IndexManifest, StagingManifest
from .preflight import run_preflight_checks
from .retrieval import retrieve_and_restore
from .staging import cleanup_verified_staging, prepare_and_stage, verify_staging_against_index
from .theme import (
    DARK_THEME,
    ScrollableFrame,
    WrapButtonBar,
    apply_dark_titlebar,
    attach_treeview,
    bind_auto_wrap,
    configure_dark_styles,
    enable_high_dpi,
    make_card,
    make_log_console,
)
from .uploader import LocalUploadServer, discover_staging_manifests, resolve_staging_manifest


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


class DisbottApp(tk.Tk):
    """Main Tkinter desktop window coordinating auth gate, staging, tracking, retrieval, and upload."""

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
        self._last_auto_arc_name: str = ""
        self._ui_queue: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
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
        self._nav_items: dict[tk.Widget, tuple[tk.Frame, tk.Frame, tk.Label, tk.Label]] = {}
        self._active_tab: tk.Widget | None = None

        self.title("Disbott — 7-Zip + Bitwarden + Discord Archive Manager")
        self.geometry("1100x760")
        self.minsize(640, 480)
        self._sidebar_collapsed = False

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
            padx=26,
            pady=22,
        )
        card.place(relx=0.5, rely=0.5, anchor="center", relwidth=0.52)

        is_setup = not self.auth_manager.is_configured()
        var_pw = tk.StringVar()
        var_pw2 = tk.StringVar()
        var_idle = tk.StringVar(value="15")
        var_status = tk.StringVar(value=notice)

        if is_setup:
            ttk.Label(
                card,
                text=(
                    "Create a local app password (>= 10 chars, mixing letters with digits or symbols). "
                    "Your dashboard, credentials, and automations stay locked until unlocked."
                ),
                style="CardMuted.TLabel",
                wraplength=460,
            ).pack(fill="x", pady=(0, 12))
        else:
            rem = self.auth_manager.remaining_lockout_seconds()
            if rem > 0 and not notice:
                var_status.set(f"Too many failed attempts. Try again in {rem}s.")
            ttk.Label(
                card,
                text="Enter your Disbott app password to unlock the vault dashboard.",
                style="CardMuted.TLabel",
                wraplength=460,
            ).pack(fill="x", pady=(0, 12))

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
            wraplength=460,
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

        # Clear any pending clipboard console script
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
        self._nav_items.clear()
        self._active_tab = None
        self._build_auth_screen(notice=reason)

    def _build_ui(self) -> None:
        t = DARK_THEME
        shell = tk.Frame(self, bg=t["bg_app"])
        shell.pack(fill="both", expand=True)
        self._dashboard_shell = shell

        # ---- Left Sidebar ----
        sidebar = tk.Frame(shell, bg=t["bg_sidebar"], width=220)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)
        self._sidebar = sidebar

        # Subtle vertical divider on the right of sidebar
        tk.Frame(shell, bg=t["border"], width=1).pack(side="left", fill="y")

        # Brand Header
        brand = tk.Frame(sidebar, bg=t["bg_sidebar"], padx=16, pady=18)
        brand.pack(fill="x")
        title_row = tk.Frame(brand, bg=t["bg_sidebar"])
        title_row.pack(fill="x")
        tk.Label(
            title_row,
            text="◆",
            bg=t["bg_sidebar"],
            fg=t["accent"],
            font=("Segoe UI", 15, "bold"),
        ).pack(side="left", padx=(0, 8))
        self._brand_title = tk.Label(
            title_row,
            text="DISBOTT",
            bg=t["bg_sidebar"],
            fg=t["fg_primary"],
            font=("Segoe UI", 14, "bold"),
        )
        self._brand_title.pack(side="left")
        self._brand_sub = tk.Label(
            brand,
            text="Zero-Trust Discord Vault",
            bg=t["bg_sidebar"],
            fg=t["fg_secondary"],
            font=("Segoe UI", 8),
            anchor="w",
        )
        self._brand_sub.pack(fill="x", pady=(3, 0))

        tk.Frame(sidebar, bg=t["border"], height=1).pack(fill="x", padx=16, pady=(0, 12))

        # Content Stage (vertically scrollable so shrinking never clips controls)
        self._content_host = ScrollableFrame(shell, bg=t["bg_app"])
        self._content_host.pack(side="left", fill="both", expand=True, padx=(18, 10), pady=16)

        self.tab_stage = ttk.Frame(self._content_host.body)
        self.tab_index = ttk.Frame(self._content_host.body)
        self.tab_restore = ttk.Frame(self._content_host.body)
        self.tab_settings = ttk.Frame(self._content_host.body)

        nav_specs = [
            (self.tab_stage, "1", "Encrypt & Stage"),
            (self.tab_index, "2", "Index & Locations"),
            (self.tab_restore, "3", "Retrieve & Decrypt"),
            (self.tab_settings, "4", "Settings & Bot"),
        ]
        nav_wrap = tk.Frame(sidebar, bg=t["bg_sidebar"], padx=10)
        nav_wrap.pack(fill="x")

        for tab_frame, badge, label in nav_specs:
            self._add_nav_button(nav_wrap, tab_frame, badge, label)

        # Bottom Live Status Card & Manual Lock Button in Sidebar
        lock_wrap = tk.Frame(sidebar, bg=t["bg_sidebar"], padx=12)
        lock_wrap.pack(side="bottom", fill="x", pady=(0, 12))
        self.btn_lock_app = ttk.Button(
            lock_wrap,
            text="🔒 Lock Disbott",
            command=lambda: self.lock_app("Locked manually."),
        )
        self.btn_lock_app.pack(fill="x")

        status_card = tk.Frame(
            sidebar,
            bg=t["bg_card"],
            highlightbackground=t["border"],
            highlightthickness=1,
            padx=12,
            pady=10,
        )
        status_card.pack(side="bottom", fill="x", padx=12, pady=(0, 8))

        self._status_title = tk.Label(
            status_card,
            text="LIVE STATUS",
            bg=t["bg_card"],
            fg=t["fg_muted"],
            font=("Segoe UI", 8, "bold"),
            anchor="w",
        )
        self._status_title.pack(fill="x", pady=(0, 6))

        bot_row = tk.Frame(status_card, bg=t["bg_card"])
        bot_row.pack(fill="x", pady=2)
        self._lbl_bot_dot = tk.Label(bot_row, text="●", bg=t["bg_card"], fg=t["fg_muted"], font=("Segoe UI", 9))
        self._lbl_bot_dot.pack(side="left", padx=(0, 6))
        self._lbl_bot_status = tk.Label(
            bot_row,
            text="Tracker Bot: Offline",
            bg=t["bg_card"],
            fg=t["fg_secondary"],
            font=("Segoe UI", 8, "bold"),
            anchor="w",
        )
        self._lbl_bot_status.pack(side="left", fill="x")

        srv_row = tk.Frame(status_card, bg=t["bg_card"])
        srv_row.pack(fill="x", pady=2)
        self._lbl_srv_dot = tk.Label(srv_row, text="●", bg=t["bg_card"], fg=t["fg_muted"], font=("Segoe UI", 9))
        self._lbl_srv_dot.pack(side="left", padx=(0, 6))
        self._lbl_srv_status = tk.Label(
            srv_row,
            text="Paste Bridge: Idle",
            bg=t["bg_card"],
            fg=t["fg_secondary"],
            font=("Segoe UI", 8),
            anchor="w",
        )
        self._lbl_srv_status.pack(side="left", fill="x")

        self.notebook = _NavRouter(self._select_tab)

        self._build_stage_tab()
        self._build_index_tab()
        self._build_restore_tab()
        self._build_settings_tab()
        self._select_tab(self.tab_stage)
        if self.bot_runner.is_active:
            self._on_bot_state_change(self.bot_runner.state)
        self.bind("<Configure>", self._on_window_resize, add="+")

    def _add_nav_button(self, parent: tk.Frame, tab_frame: tk.Widget, badge: str, label: str) -> None:
        t = DARK_THEME
        row = tk.Frame(parent, bg=t["bg_sidebar"], cursor="hand2")
        row.pack(fill="x", pady=3)

        indicator = tk.Frame(row, bg=t["bg_sidebar"], width=3)
        indicator.pack(side="left", fill="y")

        inner = tk.Frame(row, bg=t["bg_sidebar"], padx=10, pady=9)
        inner.pack(side="left", fill="both", expand=True)

        badge_lbl = tk.Label(
            inner,
            text=badge,
            bg=t["bg_header"],
            fg=t["fg_secondary"],
            font=("Segoe UI", 8, "bold"),
            width=2,
            pady=1,
        )
        badge_lbl.pack(side="left", padx=(0, 10))

        text_lbl = tk.Label(
            inner,
            text=label,
            bg=t["bg_sidebar"],
            fg=t["fg_secondary"],
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        text_lbl.pack(side="left", fill="x", expand=True)

        self._nav_items[tab_frame] = (row, indicator, badge_lbl, text_lbl)

        def _click(_e: tk.Event[tk.Misc]) -> None:
            self._select_tab(tab_frame)

        def _enter(_e: tk.Event[tk.Misc]) -> None:
            if self._active_tab is not tab_frame:
                inner.configure(bg=t["bg_hover"])
                text_lbl.configure(bg=t["bg_hover"], fg=t["fg_primary"])

        def _leave(_e: tk.Event[tk.Misc]) -> None:
            if self._active_tab is not tab_frame:
                inner.configure(bg=t["bg_sidebar"])
                text_lbl.configure(bg=t["bg_sidebar"], fg=t["fg_secondary"])

        for w in (row, indicator, inner, badge_lbl, text_lbl):
            w.bind("<Button-1>", _click)
            w.bind("<Enter>", _enter)
            w.bind("<Leave>", _leave)

    def _on_window_resize(self, event: tk.Event[tk.Misc]) -> None:
        if event.widget is not self or event.width <= 1:
            return
        should_collapse = event.width < 780
        if should_collapse == self._sidebar_collapsed:
            return
        self._sidebar_collapsed = should_collapse
        if should_collapse:
            self._sidebar.configure(width=66)
            self._brand_title.pack_forget()
            self._brand_sub.pack_forget()
            self._status_title.pack_forget()
            self._lbl_bot_status.pack_forget()
            self._lbl_srv_status.pack_forget()
            for _tab, (_row, _ind, _badge, text_lbl) in self._nav_items.items():
                text_lbl.pack_forget()
        else:
            self._sidebar.configure(width=220)
            self._brand_title.pack(side="left")
            self._brand_sub.pack(fill="x", pady=(3, 0))
            self._status_title.pack(fill="x", pady=(0, 6))
            self._lbl_bot_status.pack(side="left", fill="x")
            self._lbl_srv_status.pack(side="left", fill="x")
            for _tab, (_row, _ind, _badge, text_lbl) in self._nav_items.items():
                text_lbl.pack(side="left", fill="x", expand=True)

    def _select_tab(self, tab_frame: tk.Widget) -> None:
        t = DARK_THEME
        if self._active_tab is not None:
            self._active_tab.pack_forget()
        self._active_tab = tab_frame
        tab_frame.pack(fill="both", expand=True, padx=(0, 8))
        self._content_host.scroll_to_top()
        self._content_host.refresh()

        for tab, (row, indicator, badge_lbl, text_lbl) in self._nav_items.items():
            inner = text_lbl.master
            assert isinstance(inner, tk.Frame)
            if tab is tab_frame:
                indicator.configure(bg=t["accent"])
                inner.configure(bg=t["bg_active_nav"])
                badge_lbl.configure(bg=t["accent"], fg="#ffffff")
                text_lbl.configure(bg=t["bg_active_nav"], fg=t["fg_primary"])
            else:
                indicator.configure(bg=t["bg_sidebar"])
                inner.configure(bg=t["bg_sidebar"])
                badge_lbl.configure(bg=t["bg_header"], fg=t["fg_secondary"])
                text_lbl.configure(bg=t["bg_sidebar"], fg=t["fg_secondary"])

    def _make_page_header(self, parent: ttk.Frame, title: str, subtitle: str) -> None:
        hdr = ttk.Frame(parent)
        hdr.pack(fill="x", pady=(0, 12))
        ttk.Label(hdr, text=title, style="PageTitle.TLabel").pack(anchor="w")
        sub_lbl = ttk.Label(hdr, text=subtitle, style="PageSub.TLabel")
        sub_lbl.pack(anchor="w", fill="x", pady=(2, 0))
        bind_auto_wrap(sub_lbl, hdr, pad=8)

    # ------------------------------------------------------------------ Tab 1: Encrypt & Stage
    def _build_stage_tab(self) -> None:
        t = DARK_THEME
        frame = self.tab_stage
        self._make_page_header(
            frame,
            "Encrypt & Stage",
            "1. Encrypt & split with Bitwarden + 7-Zip   ->   2. Start Tracker Bot   ->   3. Auto-Upload in Discord Web",
        )

        form = make_card(frame, "Source Selection & Archive Settings")
        form.pack(fill="x", pady=(0, 10))

        self.var_src_path = tk.StringVar()
        self.var_arc_name = tk.StringVar()
        self.var_src_info = tk.StringVar(
            value=f"Select a file or folder up to 40 GB to encrypt & split into {self.config_obj.chunk_size_mb} MB staging chunks."
        )
        self.var_skip_uploaded = tk.BooleanVar(value=True)
        self.var_private_title = tk.BooleanVar(value=self.config_obj.private_title_mode)
        self.var_paste_delay = tk.StringVar(value="1500")

        row0 = tk.Frame(form, bg=t["bg_card"])
        row0.pack(fill="x", pady=4)
        ttk.Label(row0, text="Source Path:", width=15, style="Card.TLabel").pack(side="left")
        ttk.Entry(row0, textvariable=self.var_src_path).pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(row0, text="File...", command=self._pick_source_file).pack(side="left", padx=(0, 4))
        ttk.Button(row0, text="Folder...", command=self._pick_source_folder).pack(side="left")

        row1 = tk.Frame(form, bg=t["bg_card"])
        row1.pack(fill="x", pady=4)
        ttk.Label(row1, text="Archive Name:", width=15, style="Card.TLabel").pack(side="left")
        ttk.Entry(row1, textvariable=self.var_arc_name).pack(side="left", fill="x", expand=True)

        info_lbl = ttk.Label(form, textvariable=self.var_src_info, style="CardMuted.TLabel")
        info_lbl.pack(fill="x", pady=(2, 4))
        bind_auto_wrap(info_lbl, form, pad=28)

        opts = WrapButtonBar(form, bg=t["bg_card"], hgap=12, vgap=4)
        opts.pack(fill="x", pady=(4, 0))
        ttk.Checkbutton(
            opts,
            text="Skip chunks already recorded by Tracker Bot (resume)",
            variable=self.var_skip_uploaded,
            style="Card.TCheckbutton",
        )
        ttk.Checkbutton(
            opts,
            text="Private Title Mode (obfuscate Forum title & archive name)",
            variable=self.var_private_title,
            style="Card.TCheckbutton",
        )
        delay_box = tk.Frame(opts, bg=t["bg_card"])
        ttk.Label(delay_box, text="Paste Delay (ms):", style="CardMuted.TLabel").pack(side="left", padx=(0, 6))
        ttk.Entry(delay_box, textvariable=self.var_paste_delay, width=8).pack(side="left")

        actions = WrapButtonBar(frame, bg=t["bg_app"], hgap=6, vgap=6)
        actions.pack(fill="x", pady=(0, 4))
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
        self.btn_copy_script = ttk.Button(
            actions,
            text="Copy Console JS (Fallback)",
            command=self._copy_active_paste_script,
            state="normal",
        )
        self.btn_open_staging = ttk.Button(actions, text="Open Staging Folder", command=self._open_staging_folder)
        ttk.Button(actions, text="Console Paste Guide", command=self._show_paste_guide)

        self.stage_progress = ttk.Progressbar(frame, mode="determinate", maximum=100)
        self.stage_progress.pack(fill="x", pady=(0, 10))

        checklist_box = make_card(frame, "Staged Chunks Ready for Upload", "Ordered .7z.NNN volumes")
        checklist_box.pack(fill="both", expand=True, pady=(0, 10))

        cols = ("idx", "filename", "size", "sha256")
        self.stage_tree = ttk.Treeview(checklist_box, columns=cols, show="headings", height=7)
        self.stage_tree.heading("idx", text="#")
        self.stage_tree.heading("filename", text="Chunk Filename")
        self.stage_tree.heading("size", text="Size")
        self.stage_tree.heading("sha256", text="SHA-256")
        self.stage_tree.column("idx", width=50, anchor="e")
        self.stage_tree.column("filename", width=250)
        self.stage_tree.column("size", width=110, anchor="e")
        self.stage_tree.column("sha256", width=420)
        self.stage_tree.tag_configure("even", background="#151923")
        self.stage_tree.tag_configure("odd", background="#11141c")
        attach_treeview(checklist_box, self.stage_tree)

        log_card = make_card(frame, "Activity Log", padx=10, pady=8)
        log_card.pack(fill="x")
        self.stage_log = make_log_console(log_card, height=6)

    # ------------------------------------------------------------------ Tab 2: Index & Locations
    def _build_index_tab(self) -> None:
        frame = self.tab_index
        self._make_page_header(
            frame,
            "Index & Locations",
            "Inspect tracked Discord chunk permalinks, verify completeness, and safely clean staging.",
        )

        top = WrapButtonBar(frame, bg=DARK_THEME["bg_app"], hgap=6, vgap=6)
        top.pack(fill="x", pady=(0, 4))

        self.var_index_summary = tk.StringVar(value="Import a <archive>.index.json exported by the Discord bot.")
        ttk.Button(top, text="Import .index.json...", command=self._import_index_dialog, style="Accent.TButton")
        ttk.Button(top, text="Load Latest Bot Index", command=self._load_latest_bot_index_to_tab2)
        ttk.Button(top, text="Inspect Live Tracker", command=self._inspect_live_tracker_ui)
        ttk.Button(top, text="Open Selected Message", command=self._open_selected_chunk_url)
        ttk.Button(top, text="Send to Retrieve ->", command=self._send_index_to_restore, style="Success.TButton")
        ttk.Button(top, text="Verify & Clear Staging", command=self._cleanup_staging_action)

        summary_card = make_card(frame, padx=14, pady=9)
        summary_card.pack(fill="x", pady=(0, 10))
        idx_lbl = ttk.Label(summary_card, textvariable=self.var_index_summary, style="Banner.TLabel")
        idx_lbl.pack(anchor="w", fill="x")
        bind_auto_wrap(idx_lbl, summary_card, pad=28)

        tree_card = make_card(frame, "Tracked Chunk Segments", "Double-click any row to open in Discord")
        tree_card.pack(fill="both", expand=True, pady=(0, 10))

        cols = ("part", "filename", "size", "status", "message_url")
        self.index_tree = ttk.Treeview(tree_card, columns=cols, show="headings")
        self.index_tree.heading("part", text="Part")
        self.index_tree.heading("filename", text="Segment File")
        self.index_tree.heading("size", text="Size")
        self.index_tree.heading("status", text="Status")
        self.index_tree.heading("message_url", text="Discord Message Location")
        self.index_tree.column("part", width=55, anchor="e")
        self.index_tree.column("filename", width=210)
        self.index_tree.column("size", width=100, anchor="e")
        self.index_tree.column("status", width=115)
        self.index_tree.column("message_url", width=410)
        self.index_tree.tag_configure("ok", background="#151923", foreground="#4ade80")
        self.index_tree.tag_configure("missing", background="#23161b", foreground="#f87171")
        self.index_tree.tag_configure("warn", background="#221e14", foreground="#fbbf24")
        attach_treeview(tree_card, self.index_tree)
        self.index_tree.bind("<Double-1>", lambda _e: self._open_selected_chunk_url())

        warn_card = make_card(frame, "Verification Notes", padx=10, pady=8)
        warn_card.pack(fill="x")
        self.index_warnings = make_log_console(warn_card, height=5)

    # ------------------------------------------------------------------ Tab 3: Retrieve & Decrypt
    def _build_restore_tab(self) -> None:
        t = DARK_THEME
        frame = self.tab_restore
        self._make_page_header(
            frame,
            "Retrieve & Decrypt",
            "Refresh fresh Discord CDN URLs, download chunks with SHA-256 verification, and decrypt via Bitwarden.",
        )

        form = make_card(frame, "Restore Archive from Discord Index + Bitwarden")
        form.pack(fill="x", pady=(0, 10))

        self.var_restore_index = tk.StringVar()
        self.var_restore_out = tk.StringVar(value=str(self.config_obj.resolved_restore_dir()))
        self.var_restore_preview = tk.StringVar(
            value="Select an exported .index.json file to preview chunk count, size, and Bitwarden lookup."
        )

        r0 = tk.Frame(form, bg=t["bg_card"])
        r0.pack(fill="x", pady=4)
        ttk.Label(r0, text="Index File (.json):", width=17, style="Card.TLabel").pack(side="left")
        ttk.Entry(r0, textvariable=self.var_restore_index).pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(r0, text="Browse...", command=self._pick_restore_index).pack(side="left", padx=(0, 4))
        ttk.Button(r0, text="Load Latest", command=self._load_latest_bot_index_to_restore).pack(side="left")

        r1 = tk.Frame(form, bg=t["bg_card"])
        r1.pack(fill="x", pady=4)
        ttk.Label(r1, text="Output Folder:", width=17, style="Card.TLabel").pack(side="left")
        ttk.Entry(r1, textvariable=self.var_restore_out).pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(r1, text="Browse...", command=self._pick_restore_output).pack(side="left")

        preview_lbl = ttk.Label(form, textvariable=self.var_restore_preview, style="CardAccent.TLabel")
        preview_lbl.pack(anchor="w", fill="x", pady=(8, 0))
        bind_auto_wrap(preview_lbl, form, pad=28)

        actions = WrapButtonBar(frame, bg=t["bg_app"], hgap=8, vgap=6)
        actions.pack(fill="x", pady=(0, 4))
        self.btn_run_restore = ttk.Button(
            actions,
            text="Download Segments, Fetch Key & Decrypt",
            command=self._start_restore,
            style="Accent.TButton",
        )
        ttk.Button(actions, text="Open Restore Folder", command=self._open_restore_folder)

        self.restore_progress = ttk.Progressbar(frame, mode="determinate", maximum=100)
        self.restore_progress.pack(fill="x", pady=(0, 10))

        log_card = make_card(frame, "Restore & Decryption Log", padx=10, pady=8)
        log_card.pack(fill="both", expand=True)
        self.restore_log = make_log_console(log_card, height=12)

    # ------------------------------------------------------------------ Tab 4: Settings & Bot
    def _build_settings_tab(self) -> None:
        t = DARK_THEME
        frame = self.tab_settings
        self._make_page_header(
            frame,
            "Settings & Tracker Bot",
            "Configure 7-Zip / Bitwarden paths, DPAPI-encrypted Bot credentials, and passive Discord tracking.",
        )

        cfg_box = make_card(frame, "Paths, Chunking & Discord Bot Credentials", "Bot Token DPAPI-Encrypted")
        cfg_box.pack(fill="x", pady=(0, 10))

        self.var_7z = tk.StringVar(value=self.config_obj.sevenzip_path)
        self.var_bw = tk.StringVar(value=self.config_obj.bw_path)
        self.var_staging_dir = tk.StringVar(value=self.config_obj.staging_dir)
        self.var_restore_dir = tk.StringVar(value=self.config_obj.restore_dir)
        self.var_chunk_mb = tk.StringVar(value=str(self.config_obj.chunk_size_mb))
        self.var_channel_url = tk.StringVar(value=self.config_obj.resolved_discord_url())
        self.var_link_status = tk.StringVar(value="")
        self.var_guild_id = tk.StringVar(value=self.config_obj.discord_guild_id)
        self.var_channel_id = tk.StringVar(value=self.config_obj.discord_channel_id)
        self.var_bot_token = tk.StringVar(value=self.config_obj.discord_bot_token)
        self.var_idle_minutes = tk.StringVar(value=str(self.config_obj.idle_lock_minutes))
        self.var_lock_minimize = tk.BooleanVar(value=self.config_obj.lock_on_minimize)
        self.var_lock_session = tk.BooleanVar(value=self.config_obj.lock_on_session_lock)

        # Primary Single Discord Forum Link Input at top of Settings
        link_row = tk.Frame(cfg_box, bg=t["bg_card"])
        link_row.pack(fill="x", pady=(2, 4))
        ttk.Label(link_row, text="Discord Forum Link:", width=24, style="Card.TLabel").pack(side="left")
        self.entry_channel_url = ttk.Entry(link_row, textvariable=self.var_channel_url)
        self.entry_channel_url.pack(side="left", fill="x", expand=True)
        ttk.Button(link_row, text="Verify Forum", command=self._verify_forum_link_ui).pack(side="left", padx=(6, 0))
        self.entry_channel_url.bind("<FocusOut>", lambda _e: self._on_channel_url_changed(save=False))
        self.entry_channel_url.bind("<KeyRelease>", lambda _e: self._on_channel_url_changed(save=False))
        self.entry_channel_url.bind("<<Paste>>", lambda _e: self.after_idle(lambda: self._on_channel_url_changed(save=False)))

        link_hint = ttk.Label(cfg_box, textvariable=self.var_link_status, style="CardMuted.TLabel")
        link_hint.pack(fill="x", pady=(0, 6))
        self._on_channel_url_changed(save=False)

        fields = [
            ("7z.exe Path (optional):", self.var_7z, False, "browse_7z"),
            ("bw.exe Path (optional):", self.var_bw, False, "browse_bw"),
            ("Staging Directory:", self.var_staging_dir, False, "browse_dir_staging"),
            ("Restore Directory:", self.var_restore_dir, False, "browse_dir_restore"),
            ("Chunk Size (MB):", self.var_chunk_mb, False, "safe_chunk"),
            ("Discord Guild ID:", self.var_guild_id, False, None),
            ("Discord Channel ID:", self.var_channel_id, False, "paste_url"),
            ("Discord Bot Token:", self.var_bot_token, True, None),
        ]
        for label, var, secret, helper_kind in fields:
            row = tk.Frame(cfg_box, bg=t["bg_card"])
            row.pack(fill="x", pady=3)
            ttk.Label(row, text=label, width=24, style="Card.TLabel").pack(side="left")
            ttk.Entry(row, textvariable=var, show="•" if secret else "").pack(side="left", fill="x", expand=True)
            if helper_kind == "browse_7z":
                ttk.Button(row, text="Browse...", command=lambda: self._browse_exe(self.var_7z, "7z.exe")).pack(side="left", padx=(6, 0))
            elif helper_kind == "browse_bw":
                ttk.Button(row, text="Browse...", command=lambda: self._browse_exe(self.var_bw, "bw.exe")).pack(side="left", padx=(6, 0))
            elif helper_kind == "browse_dir_staging":
                ttk.Button(row, text="Browse...", command=lambda: self._browse_folder(self.var_staging_dir)).pack(side="left", padx=(6, 0))
            elif helper_kind == "browse_dir_restore":
                ttk.Button(row, text="Browse...", command=lambda: self._browse_folder(self.var_restore_dir)).pack(side="left", padx=(6, 0))
            elif helper_kind == "safe_chunk":
                ttk.Button(row, text="950 MB Safe", command=lambda: self.var_chunk_mb.set("950")).pack(side="left", padx=(6, 0))
            elif helper_kind == "paste_url":
                ttk.Button(row, text="Paste Channel Link...", command=self._paste_channel_link_ui).pack(side="left", padx=(6, 0))

        sec_row = WrapButtonBar(cfg_box, bg=t["bg_card"], hgap=12, vgap=4)
        sec_row.pack(fill="x", pady=(8, 0))
        idle_box = tk.Frame(sec_row, bg=t["bg_card"])
        ttk.Label(idle_box, text="Idle Auto-Lock (min):", style="CardMuted.TLabel").pack(side="left", padx=(0, 6))
        ttk.Entry(idle_box, textvariable=self.var_idle_minutes, width=6).pack(side="left")
        ttk.Checkbutton(sec_row, text="Lock on minimize", variable=self.var_lock_minimize, style="Card.TCheckbutton")
        ttk.Checkbutton(sec_row, text="Lock on Windows session lock", variable=self.var_lock_session, style="Card.TCheckbutton")
        ttk.Button(sec_row, text="Change App Password...", command=self._change_app_password_ui)

        helpers = WrapButtonBar(cfg_box, bg=t["bg_card"], hgap=6, vgap=6)
        helpers.pack(fill="x", pady=(10, 0))
        ttk.Button(helpers, text="Discover Servers & Channels", command=self._discover_discord_ui)
        ttk.Button(helpers, text="Copy / Open Bot Invite Link", command=self._generate_bot_invite_ui)
        ttk.Button(helpers, text="Bot & IDs Setup Guide", command=self._show_bot_setup_guide)

        btns = WrapButtonBar(frame, bg=t["bg_app"], hgap=6, vgap=6)
        btns.pack(fill="x", pady=(0, 6))
        ttk.Button(btns, text="Save Settings", command=self._save_settings, style="Accent.TButton")
        ttk.Button(btns, text="Run Pre-Flight Checks", command=self._run_preflight_ui)
        ttk.Button(btns, text="Unlock Bitwarden Vault", command=self._unlock_bw_ui)
        ttk.Button(btns, text="Sync Bitwarden", command=self._sync_bw_ui)
        self.btn_bot_toggle = ttk.Button(
            btns,
            text="Start Tracker Bot",
            command=self._toggle_bot,
            style="Success.TButton",
        )

        log_card = make_card(frame, "Diagnostics & Bot Gateway Log", padx=10, pady=8)
        log_card.pack(fill="both", expand=True)
        self.settings_log = make_log_console(log_card, height=8)

    # ------------------------------------------------------------------ Helpers
    def _pump_ui_queue(self) -> None:
        """Drain callbacks scheduled from background worker threads on the Tkinter main thread."""
        if self._closing:
            return
        while True:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except tk.TclError:
                pass
        try:
            self._pump_after_id = self.after(40, self._pump_ui_queue)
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

    def _append_log(self, widget: tk.Text, message: str) -> None:
        def _write() -> None:
            lower = message.lower()
            tag: tuple[str, ...] = ()
            if "[pass]" in lower or "complete" in lower or "verified" in lower or "saved settings" in lower:
                tag = ("ok",)
            elif "[fail]" in lower or "error" in lower or "err_" in lower:
                tag = ("err",)
            elif "warning" in lower or "note:" in lower:
                tag = ("warn",)
            elif message.startswith("[Bot]") or "[bot]" in lower:
                tag = ("bot",)

            widget.configure(state="normal")
            widget.insert("end", message + "\n", tag)
            widget.see("end")
            widget.configure(state="disabled")

        self._safe_after(_write)

    def _prompt_bw_session_key(self) -> str | None:
        """Show a masked modal instructing the user to unlock via Bitwarden CLI and paste BW_SESSION."""
        t = DARK_THEME
        win = tk.Toplevel(self)
        win.title("Unlock Bitwarden Vault via CLI")
        win.geometry("480x235")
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
            wraplength=440,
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
        return bw

    # ------------------------------------------------------------------ Stage Actions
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

    def _start_staging(self) -> None:
        src = Path(self.var_src_path.get().strip())
        if not str(src) or not src.exists():
            messagebox.showwarning("Missing Source", "Please choose an existing file or folder first.")
            return
        try:
            bw = self._ensure_bw_unlocked_ui()
        except DisbottError as exc:
            messagebox.showerror(exc.code, exc.format_report())
            return
        if bw is None:
            return

        self.btn_run_stage.configure(state="disabled")
        self.stage_progress["value"] = 0
        arc_name = self.var_arc_name.get().strip() or None
        use_private_title = bool(self.var_private_title.get())

        def _worker() -> None:
            try:
                manifest, manifest_path = prepare_and_stage(
                    src,
                    self.config_obj,
                    archive_name=arc_name,
                    private_title_mode=use_private_title,
                    bw_client=bw,
                    status_cb=lambda m: self._append_log(self.stage_log, m),
                    progress_cb=lambda p: self._safe_after(lambda val=p: self.stage_progress.configure(value=val)),
                )

                def _populate(m: StagingManifest = manifest, mp: Path = manifest_path) -> None:
                    self.last_staging_manifest = m
                    self.last_staging_manifest_path = mp
                    self._populate_stage_tree(m)
                    self.stage_progress.configure(value=100)
                    messagebox.showinfo(
                        "Staging Complete",
                        f"Created {m.total_chunks} encrypted chunk(s) in:\n{m.staging_dir}\n\n"
                        f"Click 'Auto-Upload via Discord Paste' to paste & send them in Discord Web, "
                        f"or upload the .7z.NNN chunks and '{mp.name}' manually.",
                    )

                self._safe_after(_populate)
            except DisbottError as exc:
                code, report = exc.code, exc.format_report()
                self._append_log(self.stage_log, report)
                self._safe_after(lambda c=code, r=report: messagebox.showerror(c, r))
            except Exception as exc:
                err_msg = str(exc)
                self._append_log(self.stage_log, f"Unexpected error: {err_msg}")
                self._safe_after(lambda m=err_msg: messagebox.showerror("Error", m))
            finally:
                self._safe_after(lambda: self.btn_run_stage.configure(state="normal"))

        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------------ Index Actions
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
        """Render an IndexManifest into the Tab 2 tree and verification summary."""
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
                "Use 'Inspect Live Tracker' to check partial uploads or run /export in Discord.",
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
                    "Import or export a complete .index.json file first (e.g. via /export in Discord).",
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
            if parse_discord_channel_url(url) is not None:
                webbrowser.open(url)
            elif url.startswith("http"):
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

    # ------------------------------------------------------------------ Restore Actions
    def _update_restore_preview(self, index: IndexManifest) -> None:
        total_bytes = sum(c.size for c in index.chunks)
        total_cnt = index.total_chunks or len(index.chunks)
        status_lbl = "COMPLETE" if index.verified_complete else "INCOMPLETE"
        self.var_restore_preview.set(
            f"Archive: {index.archive_filename} ({status_lbl}) | "
            f"Chunks: {len(index.chunks)}/{total_cnt} ({format_bytes(total_bytes)}) | "
            f"Bitwarden Key: {index.bitwarden_item_name}"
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
                self._update_restore_preview(IndexManifest.load(p))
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
            self._update_restore_preview(IndexManifest.load(latest))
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
        self.btn_run_restore.configure(state="disabled")
        self.restore_progress["value"] = 0

        def _worker() -> None:
            try:
                final_dir = retrieve_and_restore(
                    idx_path,
                    self.config_obj,
                    output_dir=out_dir,
                    bw_client=bw,
                    status_cb=lambda m: self._append_log(self.restore_log, m),
                    chunk_progress_cb=lambda i, total, _fn: self._safe_after(
                        lambda idx=i, tot=total: self.restore_progress.configure(value=int((idx - 1) / max(1, tot) * 70))
                    ),
                    extract_progress_cb=lambda pct: self._safe_after(
                        lambda p=pct: self.restore_progress.configure(value=70 + int(p * 0.3))
                    ),
                )
                self._safe_after(lambda: self.restore_progress.configure(value=100))
                self._safe_after(
                    lambda d=final_dir: messagebox.showinfo(
                        "Restore Complete", f"Archive decrypted and restored to:\n{d}"
                    ),
                )
            except DisbottError as exc:
                code, report = exc.code, exc.format_report()
                self._append_log(self.restore_log, report)
                self._safe_after(lambda c=code, r=report: messagebox.showerror(c, r))
            except Exception as exc:
                err_msg = str(exc)
                self._append_log(self.restore_log, f"Unexpected error: {err_msg}")
                self._safe_after(lambda m=err_msg: messagebox.showerror("Error", m))
            finally:
                self._safe_after(lambda: self.btn_run_restore.configure(state="normal"))

        threading.Thread(target=_worker, daemon=True).start()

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
                    self._append_log(self.settings_log, f"[FAIL] {msg}")
                else:
                    msg = f"Verified Forum #{cname} (ID={ch.get('id', cid)})"
                    self._safe_after(lambda m=msg: self.var_link_status.set(m))
                    self._append_log(self.settings_log, f"[PASS] {msg}")
            except DisbottError as exc:
                self._safe_after(lambda m=exc.message: self.var_link_status.set(m))
                self._append_log(self.settings_log, exc.format_report())

        threading.Thread(target=_worker, daemon=True).start()

    def _change_app_password_ui(self) -> None:
        t = DARK_THEME
        win = tk.Toplevel(self)
        win.title("Change Disbott App Password")
        win.geometry("440x240")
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
                self._append_log(self.settings_log, "App password updated.")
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

    def _save_settings(self) -> None:
        try:
            chunk_mb = int(self.var_chunk_mb.get().strip() or "990")
            if chunk_mb < 1 or chunk_mb > 1000:
                raise ValueError("Chunk size must be between 1 and 1000 MB.")
        except ValueError as exc:
            messagebox.showerror("Invalid Chunk Size", str(exc))
            return

        try:
            idle_mins = max(1, int(self.var_idle_minutes.get().strip() or "15"))
        except ValueError:
            messagebox.showerror("Invalid Idle Timeout", "Idle Auto-Lock (min) must be a positive integer.")
            return

        self._on_channel_url_changed(save=False)
        self.config_obj.sevenzip_path = self.var_7z.get().strip()
        self.config_obj.bw_path = self.var_bw.get().strip()
        self.config_obj.staging_dir = self.var_staging_dir.get().strip() or "staging"
        self.config_obj.restore_dir = self.var_restore_dir.get().strip() or "restore"
        self.config_obj.chunk_size_mb = chunk_mb
        self.config_obj.discord_channel_url = self.var_channel_url.get().strip()
        self.config_obj.discord_guild_id = self.var_guild_id.get().strip()
        self.config_obj.discord_channel_id = self.var_channel_id.get().strip()
        self.config_obj.discord_bot_token = self.var_bot_token.get().strip()
        if hasattr(self, "var_private_title"):
            self.config_obj.private_title_mode = bool(self.var_private_title.get())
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
        self._append_log(self.settings_log, f"Saved settings to {saved} (Bot token DPAPI-protected).")
        if chunk_mb > 950:
            self._append_log(
                self.settings_log,
                f"Note: {chunk_mb} MiB exceeds 1,000,000,000 decimal bytes. Lower to 950 MiB if Discord rejects uploads.",
            )

    def _run_preflight_ui(self) -> None:
        self._save_settings()
        self._append_log(self.settings_log, "--- Running Pre-Flight Checks ---")
        results = run_preflight_checks(
            self.config_obj,
            bw_client=self.bw_client,
            require_discord=bool(self.config_obj.discord_bot_token),
        )
        for r in results:
            prefix = "PASS" if r.passed else "FAIL"
            line = f"[{prefix}] {r.name}: {r.summary}"
            if r.remediation:
                line += f"\n       Remediation: {r.remediation}"
            self._append_log(self.settings_log, line)

    def _unlock_bw_ui(self) -> None:
        try:
            bw = self._ensure_bw_unlocked_ui()
            if bw is not None:
                self._append_log(self.settings_log, "Bitwarden vault unlocked for this GUI session.")
        except DisbottError as exc:
            self._append_log(self.settings_log, exc.format_report())
            messagebox.showerror(exc.code, exc.format_report())

    def _sync_bw_ui(self) -> None:
        try:
            bw = self._ensure_bw_unlocked_ui()
            if bw is not None:
                bw.sync()
                self._append_log(self.settings_log, "Bitwarden vault synced with server.")
        except DisbottError as exc:
            self._append_log(self.settings_log, exc.format_report())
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
            self.settings_log,
            f"Extracted from Discord link -> Guild ID: {guild_id or '(DM)'}, Channel ID: {channel_id}"
            + (f", Thread ID: {thread_id}" if thread_id else ""),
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
                    self._append_log(self.settings_log, f"Bot Invite URL for {bot_name} copied: {url}")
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
                self._append_log(self.settings_log, report)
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
        self._append_log(self.settings_log, "Discovering Discord servers and Forum channels...")

        def _worker() -> None:
            try:
                dc = DiscordRestClient(token)
                info = dc.discover_servers_and_channels(forum_only=True)
                self._safe_after(lambda d=info: self._show_channel_picker_dialog(d))
            except DisbottError as exc:
                code, report = exc.code, exc.format_report()
                self._append_log(self.settings_log, report)
                self._safe_after(lambda c=code, r=report: messagebox.showerror(c, r))

        threading.Thread(target=_worker, daemon=True).start()

    def _show_channel_picker_dialog(self, info: dict) -> None:
        t = DARK_THEME
        win = tk.Toplevel(self)
        win.title(f"Select Server & Forum Channel — {info['bot_username']}")
        win.geometry("780x460")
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
                self.settings_log,
                f"Selected {vals[0]} -> {vals[2]} (Guild={vals[1]}, Channel={vals[3]})",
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
        win.geometry("780x540")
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
            try:
                delay_ms = max(200, int(self.var_paste_delay.get().strip() or "1500"))
            except ValueError:
                delay_ms = 1500
            server = LocalUploadServer(
                manifest,
                manifest_path,
                bot_data_dir=self.config_obj.resolved_bot_data_dir(),
                skip_uploaded=bool(self.var_skip_uploaded.get()),
                status_cb=lambda m: self._append_log(self.stage_log, m),
                progress_cb=lambda p: self._safe_after(lambda val=p: self.stage_progress.configure(value=val)),
            )
            port = server.start()
            self.upload_server = server
            self._lbl_srv_dot.configure(fg=DARK_THEME["success"])
            self._lbl_srv_status.configure(text=f"Paste Bridge: :{port}", fg=DARK_THEME["fg_primary"])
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
        self._append_log(self.stage_log, "Copied Console paste JS script to clipboard (auto-clears in 60s).")

    def _on_bot_state_change(self, new_state: str) -> None:
        t = DARK_THEME

        def _apply() -> None:
            if not self._unlocked or not hasattr(self, "btn_bot_toggle") or not self.btn_bot_toggle.winfo_exists():
                return
            if new_state == "STARTING":
                self.btn_bot_toggle.configure(text="Starting Bot...", state="disabled", style="TButton")
                self._lbl_bot_dot.configure(fg=t["warning"])
                self._lbl_bot_status.configure(text="Tracker Bot: Starting...", fg=t["warning"])
            elif new_state == "RUNNING":
                self.btn_bot_toggle.configure(text="Stop Tracker Bot", state="normal", style="Danger.TButton")
                self._lbl_bot_dot.configure(fg=t["success"])
                self._lbl_bot_status.configure(text="Tracker Bot: Online", fg=t["fg_primary"])
            elif new_state == "STOPPING":
                self.btn_bot_toggle.configure(text="Stopping Bot...", state="disabled", style="TButton")
                self._lbl_bot_dot.configure(fg=t["warning"])
                self._lbl_bot_status.configure(text="Tracker Bot: Stopping...", fg=t["warning"])
            else:
                self.btn_bot_toggle.configure(text="Start Tracker Bot", state="normal", style="Success.TButton")
                self._lbl_bot_dot.configure(fg=t["fg_muted"])
                self._lbl_bot_status.configure(text="Tracker Bot: Offline", fg=t["fg_secondary"])
                if self.bot_runner.last_error:
                    messagebox.showerror("Tracker Bot Error", self.bot_runner.last_error)

        self._safe_after(_apply)

    def _toggle_bot(self) -> None:
        if self.bot_runner.is_active:
            self._on_bot_state_change("STOPPING")
            self._append_log(self.settings_log, "[Bot] Closing Discord gateway connection...")

            def _stop_worker() -> None:
                stopped = self.bot_runner.stop(
                    timeout=8.0,
                    status_cb=lambda m: self._append_log(self.settings_log, m),
                    state_cb=self._on_bot_state_change,
                )
                if not stopped:
                    self._append_log(self.settings_log, "[Bot] Warning: gateway close timed out.")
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
                status_cb=lambda m: self._append_log(self.settings_log, m),
                state_cb=self._on_bot_state_change,
            )
            self._append_log(self.settings_log, "[Bot] Connecting to Discord gateway...")
        except DisbottError as exc:
            self._append_log(self.settings_log, exc.format_report())
            messagebox.showerror(exc.code, exc.format_report())

    def _stop_upload_server(self) -> None:
        t = DARK_THEME
        self.browser_runner.stop()
        if self.upload_server is not None:
            self.upload_server.stop()
            self.upload_server = None
        if hasattr(self, "btn_auto_upload"):
            self.btn_auto_upload.configure(text="Start Automated Upload", style="Success.TButton")
        if hasattr(self, "_lbl_srv_dot"):
            self._lbl_srv_dot.configure(fg=t["fg_muted"])
        if hasattr(self, "_lbl_srv_status"):
            self._lbl_srv_status.configure(text="Paste Bridge: Idle", fg=t["fg_secondary"])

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
        t = DARK_THEME
        if self.upload_server is not None or self.browser_runner.is_running:
            self._stop_upload_server()
            self._append_log(self.stage_log, "Stopped automated Discord upload.")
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

        try:
            server = LocalUploadServer(
                manifest,
                manifest_path,
                bot_data_dir=self.config_obj.resolved_bot_data_dir(),
                skip_uploaded=bool(self.var_skip_uploaded.get()),
                status_cb=lambda m: self._append_log(self.stage_log, m),
                progress_cb=lambda p: self._safe_after(lambda val=p: self.stage_progress.configure(value=val)),
            )
            port = server.start()
        except DisbottError as exc:
            messagebox.showerror(exc.code, exc.format_report())
            return

        self.upload_server = server
        self.stage_progress["value"] = 0
        self.btn_auto_upload.configure(text="Stop Upload", style="Danger.TButton")
        self._lbl_srv_dot.configure(fg=t["success"])
        self._lbl_srv_status.configure(text=f"Paste Bridge: :{port}", fg=t["fg_primary"])
        self._append_log(
            self.stage_log,
            f"Starting agent-free Playwright upload to {safe_url} (bridge 127.0.0.1:{port})...",
        )

        def _worker() -> None:
            err: str | None = None
            try:
                self.browser_runner.run_upload(
                    server,
                    safe_url,
                    delay_ms=delay_ms,
                    status_cb=lambda m: self._append_log(self.stage_log, m),
                    login_prompt_cb=self._prompt_discord_login_ui,
                )
                err = server.error_message
            except DisbottError as exc:
                err = exc.format_report()
                self._append_log(self.stage_log, err)
            except Exception as exc:
                err = str(exc)
                self._append_log(self.stage_log, f"Browser upload failed: {err}")

            def _finish() -> None:
                if self.upload_server is server:
                    self._stop_upload_server()
                if err:
                    messagebox.showerror("Automated Upload Error", err)

            self._safe_after(_finish)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_close(self) -> None:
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
        if self.bot_runner.is_active:
            self.bot_runner.stop(timeout=5.0)
        self.destroy()


def launch_gui() -> None:
    app = DisbottApp(Path.cwd())
    app.deiconify()
    app.lift()
    app.focus_force()
    app.mainloop()
