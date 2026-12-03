"""Modern dark-mode theme, Windows DWM dark titlebar, and reusable UI helpers for Disbott."""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from tkinter import ttk
from typing import Callable

DARK_THEME: dict[str, str] = {
    "bg_app": "#0f1117",
    "bg_sidebar": "#141720",
    "bg_card": "#1a1e29",
    "bg_input": "#11141c",
    "bg_header": "#212636",
    "bg_hover": "#272d3f",
    "bg_active_nav": "#22283a",
    "border": "#2a3042",
    "border_focus": "#5865f2",
    "accent": "#5865f2",
    "accent_hover": "#4752c4",
    "success": "#23a55a",
    "success_hover": "#1d8a4b",
    "warning": "#f0b232",
    "danger": "#f23f43",
    "danger_hover": "#d83236",
    "fg_primary": "#f2f3f5",
    "fg_secondary": "#949ba4",
    "fg_muted": "#6d7582",
    "fg_accent": "#8ea1ff",
    "log_bg": "#0c0e14",
    "log_fg": "#d6dae2",
}


def enable_high_dpi() -> None:
    """Enable per-monitor/system DPI awareness on Windows before Tk root creation."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def ui_scale(widget: tk.Misc) -> float:
    """Return the Windows display scale factor (1.0, 1.25, 1.5, ...) for pixel-based layout values.

    Tk scales point-sized fonts with the monitor DPI, but raw pixel values (window geometry,
    paddings, row heights, breakpoints) do not scale. Multiply those by this factor so layouts
    keep their proportions at 125% / 150% / 200% Windows display scaling.
    """
    try:
        dpi = float(widget.winfo_fpixels("1i"))
    except tk.TclError:
        return 1.0
    return max(1.0, round((dpi / 96.0) * 4) / 4)


def scaled(widget: tk.Misc, value: int | float) -> int:
    """Scale a 96-DPI pixel value to the current display scale."""
    return int(round(value * ui_scale(widget)))


def apply_dark_titlebar(window: tk.Misc) -> None:
    """Apply Windows 10/11 immersive dark mode to the native window titlebar."""
    window.configure(bg=DARK_THEME["bg_app"])
    if sys.platform != "win32":
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        if not hwnd:
            hwnd = window.winfo_id()
        value = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (Win11 / Win10)
            res = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd,
                attr,
                ctypes.byref(value),
                ctypes.sizeof(value),
            )
            if res == 0:
                break
    except Exception:
        pass


def configure_dark_styles(root: tk.Tk) -> ttk.Style:
    """Configure a modern dark-mode ttk theme based on 'clam'."""
    t = DARK_THEME
    style = ttk.Style(root)
    style.theme_use("clam")
    sc = ui_scale(root)

    def px(value: int) -> int:
        return int(round(value * sc))

    root.option_add("*Font", ("Segoe UI", 9))
    root.option_add("*TCombobox*Listbox.background", t["bg_input"])
    root.option_add("*TCombobox*Listbox.foreground", t["fg_primary"])
    root.option_add("*TCombobox*Listbox.selectBackground", t["accent"])

    # Frames & Labels
    style.configure("TFrame", background=t["bg_app"])
    style.configure("Sidebar.TFrame", background=t["bg_sidebar"])
    style.configure("Card.TFrame", background=t["bg_card"])
    style.configure("SubCard.TFrame", background=t["bg_input"])

    style.configure("TLabel", background=t["bg_app"], foreground=t["fg_primary"], font=("Segoe UI", 9))
    style.configure("Card.TLabel", background=t["bg_card"], foreground=t["fg_primary"], font=("Segoe UI", 9))
    style.configure("CardMuted.TLabel", background=t["bg_card"], foreground=t["fg_secondary"], font=("Segoe UI", 9))
    style.configure("CardAccent.TLabel", background=t["bg_card"], foreground=t["fg_accent"], font=("Segoe UI", 9, "bold"))
    style.configure("SubCard.TLabel", background=t["bg_input"], foreground=t["fg_primary"], font=("Segoe UI", 9))
    style.configure("SubCardMuted.TLabel", background=t["bg_input"], foreground=t["fg_secondary"], font=("Segoe UI", 9))
    style.configure("SubCardAccent.TLabel", background=t["bg_input"], foreground=t["fg_accent"], font=("Segoe UI", 9, "bold"))
    style.configure("PageTitle.TLabel", background=t["bg_app"], foreground=t["fg_primary"], font=("Segoe UI", 15, "bold"))
    style.configure("PageSub.TLabel", background=t["bg_app"], foreground=t["fg_secondary"], font=("Segoe UI", 9))
    style.configure("CardTitle.TLabel", background=t["bg_card"], foreground=t["fg_primary"], font=("Segoe UI", 10, "bold"))
    style.configure("Banner.TLabel", background=t["bg_input"], foreground=t["fg_accent"], font=("Segoe UI", 9, "bold"))

    # Entries
    style.configure(
        "TEntry",
        fieldbackground=t["bg_input"],
        foreground=t["fg_primary"],
        insertcolor=t["fg_primary"],
        bordercolor=t["border"],
        lightcolor=t["bg_input"],
        darkcolor=t["bg_input"],
        padding=(px(8), px(7)),
        relief="flat",
    )
    style.map(
        "TEntry",
        bordercolor=[("focus", t["border_focus"]), ("!focus", t["border"])],
        lightcolor=[("focus", t["border_focus"]), ("!focus", t["bg_input"])],
        darkcolor=[("focus", t["border_focus"]), ("!focus", t["bg_input"])],
        fieldbackground=[("disabled", t["bg_sidebar"])],
        foreground=[("disabled", t["fg_muted"])],
    )

    # Checkbuttons
    style.configure(
        "Card.TCheckbutton",
        background=t["bg_card"],
        foreground=t["fg_primary"],
        indicatorbackground=t["bg_input"],
        indicatorforeground=t["accent"],
        focuscolor=t["bg_card"],
        indicatorsize=px(13),
        indicatormargin=(0, 0, px(6), 0),
        font=("Segoe UI", 9),
    )
    style.map(
        "Card.TCheckbutton",
        background=[("active", t["bg_card"])],
        indicatorbackground=[("selected", t["accent"]), ("!selected", t["bg_input"])],
        indicatorforeground=[("selected", "#ffffff")],
    )

    style.configure(
        "SubCard.TCheckbutton",
        background=t["bg_input"],
        foreground=t["fg_primary"],
        indicatorbackground=t["bg_card"],
        indicatorforeground=t["accent"],
        focuscolor=t["bg_input"],
        indicatorsize=px(13),
        indicatormargin=(0, 0, px(6), 0),
        font=("Segoe UI", 9),
    )
    style.map(
        "SubCard.TCheckbutton",
        background=[("active", t["bg_input"])],
        indicatorbackground=[("selected", t["accent"]), ("!selected", t["bg_card"])],
        indicatorforeground=[("selected", "#ffffff")],
    )

    # Buttons (Secondary default)
    style.configure(
        "TButton",
        background=t["bg_hover"],
        foreground=t["fg_primary"],
        bordercolor=t["border"],
        lightcolor=t["bg_hover"],
        darkcolor=t["bg_hover"],
        focuscolor=t["border_focus"],
        borderwidth=1,
        relief="flat",
        padding=(px(12), px(6)),
        font=("Segoe UI", 9),
    )
    style.map(
        "TButton",
        background=[("disabled", t["bg_sidebar"]), ("pressed", t["bg_active_nav"]), ("active", "#323950")],
        foreground=[("disabled", t["fg_muted"])],
    )

    style.configure(
        "Compact.TButton",
        background=t["bg_hover"],
        foreground=t["fg_primary"],
        bordercolor=t["border"],
        lightcolor=t["bg_hover"],
        darkcolor=t["bg_hover"],
        focuscolor=t["border_focus"],
        borderwidth=1,
        relief="flat",
        padding=(px(10), px(4)),
        font=("Segoe UI", 9),
    )
    style.map(
        "Compact.TButton",
        background=[("disabled", t["bg_sidebar"]), ("pressed", t["bg_active_nav"]), ("active", "#323950")],
        foreground=[("disabled", t["fg_muted"])],
    )

    # Primary Accent Button (Blurple)
    style.configure(
        "Accent.TButton",
        background=t["accent"],
        foreground="#ffffff",
        bordercolor=t["accent"],
        lightcolor=t["accent"],
        darkcolor=t["accent"],
        borderwidth=1,
        padding=(px(14), px(6)),
        font=("Segoe UI", 9, "bold"),
    )
    style.map(
        "Accent.TButton",
        background=[("disabled", "#2c3259"), ("pressed", "#3c45a5"), ("active", t["accent_hover"])],
        bordercolor=[("disabled", "#2c3259"), ("pressed", "#3c45a5"), ("active", t["accent_hover"])],
        lightcolor=[("disabled", "#2c3259"), ("pressed", "#3c45a5"), ("active", t["accent_hover"])],
        darkcolor=[("disabled", "#2c3259"), ("pressed", "#3c45a5"), ("active", t["accent_hover"])],
        foreground=[("disabled", t["fg_muted"])],
    )

    # Success Button (Green)
    style.configure(
        "Success.TButton",
        background=t["success"],
        foreground="#ffffff",
        bordercolor=t["success"],
        lightcolor=t["success"],
        darkcolor=t["success"],
        borderwidth=1,
        padding=(px(14), px(6)),
        font=("Segoe UI", 9, "bold"),
    )
    style.map(
        "Success.TButton",
        background=[("disabled", "#1b442d"), ("pressed", "#197740"), ("active", t["success_hover"])],
        bordercolor=[("disabled", "#1b442d"), ("pressed", "#197740"), ("active", t["success_hover"])],
        lightcolor=[("disabled", "#1b442d"), ("pressed", "#197740"), ("active", t["success_hover"])],
        darkcolor=[("disabled", "#1b442d"), ("pressed", "#197740"), ("active", t["success_hover"])],
        foreground=[("disabled", t["fg_muted"])],
    )

    # Danger Button (Red)
    style.configure(
        "Danger.TButton",
        background=t["danger"],
        foreground="#ffffff",
        bordercolor=t["danger"],
        lightcolor=t["danger"],
        darkcolor=t["danger"],
        borderwidth=1,
        padding=(px(14), px(6)),
        font=("Segoe UI", 9, "bold"),
    )
    style.map(
        "Danger.TButton",
        background=[("disabled", "#4d1f23"), ("pressed", "#b9282c"), ("active", t["danger_hover"])],
        bordercolor=[("disabled", "#4d1f23"), ("pressed", "#b9282c"), ("active", t["danger_hover"])],
        lightcolor=[("disabled", "#4d1f23"), ("pressed", "#b9282c"), ("active", t["danger_hover"])],
        darkcolor=[("disabled", "#4d1f23"), ("pressed", "#b9282c"), ("active", t["danger_hover"])],
        foreground=[("disabled", t["fg_muted"])],
    )

    # Treeview
    style.configure(
        "Treeview",
        background=t["bg_input"],
        fieldbackground=t["bg_input"],
        foreground=t["fg_primary"],
        bordercolor=t["border"],
        lightcolor=t["border"],
        darkcolor=t["border"],
        rowheight=px(28),
        font=("Segoe UI", 9),
    )
    style.map(
        "Treeview",
        background=[("selected", t["accent"])],
        foreground=[("selected", "#ffffff")],
    )
    style.configure(
        "Treeview.Heading",
        background=t["bg_header"],
        foreground=t["fg_primary"],
        bordercolor=t["border"],
        lightcolor=t["bg_header"],
        darkcolor=t["bg_header"],
        relief="flat",
        padding=(px(8), px(6)),
        font=("Segoe UI", 9, "bold"),
    )
    style.map(
        "Treeview.Heading",
        background=[("active", t["bg_hover"])],
    )

    # Scrollbars: slim arrowless thumb (no dated clam arrows/grip)
    style.layout(
        "Vertical.TScrollbar",
        [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})],
    )
    style.layout(
        "Horizontal.TScrollbar",
        [("Horizontal.Scrollbar.trough", {"sticky": "we", "children": [("Horizontal.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})],
    )
    for orient in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
        style.configure(
            orient,
            background=t["bg_hover"],
            troughcolor=t["bg_card"],
            bordercolor=t["bg_card"],
            lightcolor=t["bg_hover"],
            darkcolor=t["bg_hover"],
            gripcount=0,
            relief="flat",
            borderwidth=0,
            width=px(8),
            arrowsize=px(8),
        )
        style.map(
            orient,
            background=[("pressed", t["accent"]), ("active", "#3a425c")],
            lightcolor=[("pressed", t["accent"]), ("active", "#3a425c")],
            darkcolor=[("pressed", t["accent"]), ("active", "#3a425c")],
        )

    # Progressbar
    style.configure(
        "Horizontal.TProgressbar",
        background=t["accent"],
        troughcolor=t["bg_input"],
        bordercolor=t["border"],
        lightcolor=t["accent"],
        darkcolor=t["accent"],
        thickness=px(6),
    )

    return style


def make_card(
    parent: tk.Misc,
    title: str | None = None,
    subtitle: str | None = None,
    *,
    padx: int = 16,
    pady: int = 14,
    bg: str | None = None,
) -> tk.Frame:
    """Create a dark elevated card container with a subtle 1px border."""
    t = DARK_THEME
    card_bg = bg or t["bg_card"]
    card = tk.Frame(
        parent,
        bg=card_bg,
        highlightbackground=t["border"],
        highlightthickness=1,
        bd=0,
        padx=scaled(parent, padx),
        pady=scaled(parent, pady),
    )
    if title:
        hdr = tk.Frame(card, bg=card_bg)
        hdr.pack(fill="x", pady=(0, scaled(parent, 8)))
        tk.Label(
            hdr,
            text=title,
            bg=card_bg,
            fg=t["fg_primary"],
            font=("Segoe UI", 10, "bold"),
            anchor="w",
        ).pack(side="left")
        if subtitle:
            tk.Label(
                hdr,
                text=subtitle,
                bg=card_bg,
                fg=t["fg_secondary"],
                font=("Segoe UI", 8),
                anchor="e",
            ).pack(side="right")
    return card


class Tooltip:
    """Hover tooltip popup for Tkinter widgets with automatic cleanup and screen clamping."""

    def __init__(
        self,
        widget: tk.Misc,
        text: str | Callable[[], str],
        *,
        delay_ms: int = 350,
    ) -> None:
        self.widget = widget
        self._text = text
        self._delay_ms = delay_ms
        self._after_id: str | None = None
        self._tip_win: tk.Toplevel | None = None

        widget.bind("<Enter>", self._on_enter, add="+")
        widget.bind("<Leave>", self._on_leave, add="+")
        widget.bind("<ButtonPress>", self._on_leave, add="+")
        widget.bind("<Destroy>", self._on_destroy, add="+")

    def get_text(self) -> str:
        return self._text() if callable(self._text) else self._text

    def set_text(self, text: str | Callable[[], str]) -> None:
        self._text = text

    def _on_enter(self, _event: tk.Event[tk.Misc] | None = None) -> None:
        self._cancel()
        try:
            self._after_id = self.widget.after(self._delay_ms, self.show)
        except tk.TclError:
            self._after_id = None

    def _on_leave(self, _event: tk.Event[tk.Misc] | None = None) -> None:
        self._cancel()
        self.hide()

    def _on_destroy(self, _event: tk.Event[tk.Misc] | None = None) -> None:
        self._cancel()
        self.hide()

    def _cancel(self) -> None:
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None

    def show(self) -> None:
        """Display the tooltip near the target widget if mapped."""
        if self._tip_win is not None:
            return
        msg = self.get_text().strip()
        if not msg:
            return
        try:
            if not self.widget.winfo_exists() or not self.widget.winfo_ismapped():
                return
            t = DARK_THEME
            win = tk.Toplevel(self.widget)
            win.wm_overrideredirect(True)
            try:
                win.wm_attributes("-topmost", True)
            except tk.TclError:
                pass
            frame = tk.Frame(
                win,
                bg=t["bg_header"],
                highlightbackground=t["border_focus"],
                highlightthickness=1,
                padx=8,
                pady=5,
            )
            frame.pack()
            tk.Label(
                frame,
                text=msg,
                bg=t["bg_header"],
                fg=t["fg_primary"],
                font=("Segoe UI", 8),
                justify="left",
                wraplength=scaled(self.widget, 300),
            ).pack()

            win.update_idletasks()
            req_w = win.winfo_reqwidth()
            req_h = win.winfo_reqheight()
            screen_w = self.widget.winfo_screenwidth()
            screen_h = self.widget.winfo_screenheight()
            x = self.widget.winfo_rootx()
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
            if x + req_w > screen_w - 8:
                x = max(8, screen_w - req_w - 8)
            if y + req_h > screen_h - 8:
                y = max(8, self.widget.winfo_rooty() - req_h - 6)
            win.wm_geometry(f"+{x}+{y}")
            self._tip_win = win
        except tk.TclError:
            self._tip_win = None

    def hide(self) -> None:
        if self._tip_win is not None:
            try:
                self._tip_win.destroy()
            except tk.TclError:
                pass
            self._tip_win = None


def attach_tooltip(widget: tk.Misc, text: str | Callable[[], str], *, delay_ms: int = 350) -> Tooltip:
    """Attach a dark-themed hover tooltip to a Tkinter widget and return the Tooltip handle."""
    tip = Tooltip(widget, text, delay_ms=delay_ms)
    setattr(widget, "_disbott_tooltip", tip)
    return tip


def make_log_console(parent: tk.Misc, height: int = 7, *, pady: int = 8) -> tk.Text:
    """Create a dark terminal-style log console with scrollbar and semantic tags."""
    t = DARK_THEME
    wrap = tk.Frame(
        parent,
        bg=t["log_bg"],
        highlightbackground=t["border"],
        highlightthickness=1,
        bd=0,
    )
    wrap.pack(fill="both", expand=True)

    txt = tk.Text(
        wrap,
        height=height,
        state="disabled",
        wrap="word",
        bg=t["log_bg"],
        fg=t["log_fg"],
        insertbackground=t["fg_primary"],
        selectbackground=t["accent"],
        selectforeground="#ffffff",
        relief="flat",
        bd=0,
        highlightthickness=0,
        padx=scaled(parent, 10),
        pady=scaled(parent, pady),
        font=("Consolas", 9),
    )
    sb = ttk.Scrollbar(wrap, orient="vertical", command=txt.yview)
    txt.configure(yscrollcommand=sb.set)
    sb.pack(side="right", fill="y")
    txt.pack(side="left", fill="both", expand=True)

    txt.tag_configure("ok", foreground="#4ade80")
    txt.tag_configure("err", foreground="#f87171")
    txt.tag_configure("warn", foreground="#fbbf24")
    txt.tag_configure("bot", foreground="#8ea1ff")
    return txt


def attach_treeview(parent: tk.Misc, tree: ttk.Treeview) -> None:
    """Pack a Treeview with a matching dark vertical scrollbar inside a bordered container."""
    t = DARK_THEME
    box = tk.Frame(
        parent,
        bg=t["bg_input"],
        highlightbackground=t["border"],
        highlightthickness=1,
        bd=0,
    )
    box.pack(fill="both", expand=True)
    sb = ttk.Scrollbar(box, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=sb.set)
    sb.pack(side="right", fill="y")
    tree.pack(in_=box, side="left", fill="both", expand=True)


def bind_auto_wrap(
    label: tk.Misc,
    container: tk.Misc | None = None,
    *,
    pad: int = 24,
    min_width: int = 140,
) -> None:
    """Dynamically update a label's wraplength when its container resizes."""
    target = container or label.master
    if target is None:
        return

    def _on_configure(event: tk.Event[tk.Misc]) -> None:
        if event.width > 1:
            try:
                label.configure(wraplength=max(min_width, event.width - pad))
            except tk.TclError:
                pass

    target.bind("<Configure>", _on_configure, add="+")


class WrapButtonBar(tk.Frame):
    """Flow-layout container that wraps child widgets onto new rows when narrow."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        bg: str | None = None,
        hgap: int = 6,
        vgap: int = 6,
    ) -> None:
        super().__init__(parent, bg=bg or DARK_THEME["bg_app"], bd=0, highlightthickness=0, height=1)
        self.pack_propagate(False)
        self._hgap = hgap
        self._vgap = vgap
        self._last_width = 0
        self._last_count = 0
        self.bind("<Configure>", self._on_configure)
        self.bind("<Map>", lambda _e: self.after_idle(self.reflow))

    def _on_configure(self, event: tk.Event[tk.Misc]) -> None:
        if event.width > 1:
            self.reflow(event.width)

    def reflow(self, width: int | None = None) -> None:
        """Reflow child widgets into wrapped rows based on available width."""
        avail = width if width is not None else self.winfo_width()
        children = self.winfo_children()
        if avail <= 1 or not children:
            return
        if avail == self._last_width and len(children) == self._last_count:
            return
        self._last_width = avail
        self._last_count = len(children)

        # Pass 1: split children into rows that fit the available width.
        rows: list[list[tuple[tk.Misc, int, int]]] = [[]]
        x = 0
        for child in children:
            req_w = max(child.winfo_reqwidth(), 1)
            req_h = max(child.winfo_reqheight(), 1)
            if x > 0 and x + req_w > avail:
                rows.append([])
                x = 0
            rows[-1].append((child, req_w, req_h))
            x += req_w + self._hgap

        # Pass 2: place each row, vertically centring shorter widgets (checkboxes next to entries).
        y = 0
        for row in rows:
            row_h = max(h for _c, _w, h in row)
            x = 0
            for child, req_w, req_h in row:
                child.place(x=x, y=y + (row_h - req_h) // 2)
                x += req_w + self._hgap
            y += row_h + self._vgap
        self.configure(height=max(1, y - self._vgap))


class ScrollableFrame(tk.Frame):
    """Vertically scrollable container that stretches content to match available width."""

    def __init__(self, parent: tk.Misc, *, bg: str | None = None) -> None:
        t = DARK_THEME
        bg_color = bg or t["bg_app"]
        super().__init__(parent, bg=bg_color, bd=0, highlightthickness=0)

        self.canvas = tk.Canvas(self, bg=bg_color, bd=0, highlightthickness=0, width=10, height=10)
        self.scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        self.canvas.pack(side="left", fill="both", expand=True)
        self._scrollbar_shown = False

        self.body = tk.Frame(self.canvas, bg=bg_color, bd=0, highlightthickness=0)
        self._win_id = self.canvas.create_window((0, 0), window=self.body, anchor="nw")

        self.body.bind("<Configure>", self._sync_scrollregion)
        self.canvas.bind("<Configure>", self._sync_canvas_size)
        self.canvas.bind("<Enter>", self._bind_mousewheel)
        self.canvas.bind("<Leave>", self._unbind_mousewheel)

    def _sync_scrollregion(self, _event: tk.Event[tk.Misc] | None = None) -> None:
        try:
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        except tk.TclError:
            pass
        self._update_scrollbar_visibility()

    def _update_scrollbar_visibility(self) -> None:
        """Show the scrollbar only while the content is taller than the viewport."""
        try:
            view_h = self.canvas.winfo_height()
            if view_h <= 1:
                return
            needs = self.body.winfo_reqheight() > view_h + 1
            if needs and not self._scrollbar_shown:
                self.scrollbar.pack(side="right", fill="y", before=self.canvas)
                self._scrollbar_shown = True
            elif not needs and self._scrollbar_shown:
                self.scrollbar.pack_forget()
                self._scrollbar_shown = False
                self.canvas.yview_moveto(0.0)
        except tk.TclError:
            pass

    def _sync_canvas_size(self, event: tk.Event[tk.Misc]) -> None:
        if event.width <= 1 or event.height <= 1:
            return
        try:
            req_h = self.body.winfo_reqheight()
            target_h = max(event.height, req_h)
            self.canvas.itemconfigure(self._win_id, width=event.width, height=target_h)
            self._sync_scrollregion()
        except tk.TclError:
            pass

    def refresh(self) -> None:
        """Recompute inner window size and scrollregion after tab switches."""
        try:
            self.body.update_idletasks()
            w = self.canvas.winfo_width()
            h = self.canvas.winfo_height()
            if w > 1 and h > 1:
                req_h = self.body.winfo_reqheight()
                self.canvas.itemconfigure(self._win_id, width=w, height=max(h, req_h))
            self._sync_scrollregion()
        except tk.TclError:
            pass

    def scroll_to_top(self) -> None:
        """Reset vertical scroll position to the top."""
        try:
            self.canvas.yview_moveto(0.0)
        except tk.TclError:
            pass

    def _on_mousewheel(self, event: tk.Event[tk.Misc]) -> None:
        if isinstance(event.widget, (tk.Text, ttk.Treeview)) or not self._scrollbar_shown:
            return
        delta = getattr(event, "delta", 0)
        if delta:
            self.canvas.yview_scroll(int(-1 * (delta / 120)), "units")

    def _bind_mousewheel(self, _event: tk.Event[tk.Misc]) -> None:
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)

    def _unbind_mousewheel(self, _event: tk.Event[tk.Misc]) -> None:
        self.canvas.unbind_all("<MouseWheel>")

