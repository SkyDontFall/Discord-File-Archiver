"""Tests for the Disbott Bento Dashboard UI specification (layout, modes, actions, telemetry, tooltips)."""

from __future__ import annotations

from pathlib import Path
import threading
from tkinter import messagebox
from typing import Any

import pytest

from disbott.bot.tracker import ArchiveTrackerStore
from disbott.config import AppConfig
from disbott.gui import DisbottApp


def _pump(app: DisbottApp) -> None:
    app.update_idletasks()
    app.update()


def test_bento_mode_toggle_persistence_and_settings_parity(tmp_path: Path) -> None:
    app = DisbottApp(base_dir=tmp_path)
    app.geometry("1200x780")
    app.setup_and_unlock("BentoPass!2026")
    _pump(app)

    assert app.ui_mode == "simplified"
    assert app._lbl_logs_title.cget("text") == "Pipeline Logs"
    assert not app._backup_adv_strip.winfo_ismapped()

    # Toggle to Advanced and verify persistence to config.json
    app._set_ui_mode("advanced", persist=True)
    _pump(app)
    assert app.ui_mode == "advanced"
    assert app._lbl_logs_title.cget("text") == "Pipeline Logs (Verbose)"
    assert app._backup_adv_strip.winfo_ismapped()
    assert "-t7z -mhe=on" in app.var_backup_adv_flags.get()
    assert AppConfig.load(tmp_path).ui_mode == "advanced"

    # Both modes expose all the same settings variables/controls
    for attr in (
        "var_7z",
        "var_bw",
        "var_staging_dir",
        "var_restore_dir",
        "var_chunk_mb",
        "var_password_length",
        "var_bw_item_format",
        "var_bw_format_preview",
        "var_channel_url",
        "var_guild_id",
        "var_channel_id",
        "var_bot_token",
        "var_private_title",
        "var_idle_minutes",
        "var_lock_minimize",
        "var_lock_session",
    ):
        assert hasattr(app, attr)

    app._on_close()

    # Re-launch and confirm persisted Advanced mode is restored
    app2 = DisbottApp(base_dir=tmp_path)
    app2.withdraw()
    assert app2.unlock_with_password("BentoPass!2026") is True
    assert app2.ui_mode == "advanced"
    assert app2._lbl_logs_title.cget("text") == "Pipeline Logs (Verbose)"
    app2._on_close()


def test_bento_responsive_grid_locked_heights_and_zero_tab_jump(tmp_path: Path) -> None:
    app = DisbottApp(base_dir=tmp_path)
    app.geometry(app._fit_to_screen(1200, 780))
    _pump(app)
    app.setup_and_unlock("BentoPass!2026")
    _pump(app)

    assert app.minsize() == (app._px(640), app._px(480))

    # Wide layout (>= 1024px scaled): 2/3 left, 1/3 right side-by-side
    left_w = app._left_col.winfo_width()
    tel_w = app._telemetry_panel.winfo_width()
    assert left_w > tel_w * 1.7
    assert abs(app._left_col.winfo_y() - app._telemetry_panel.winfo_y()) <= 2

    # Switch across all 4 tabs; workspace and telemetry heights must not jump
    wide_heights: list[tuple[int, int]] = []
    for tab in (app.tab_stage, app.tab_restore, app.tab_index, app.tab_settings):
        app._select_tab(tab)
        _pump(app)
        wide_heights.append((app._workspace_card.winfo_height(), app._telemetry_panel.winfo_height()))
    assert len(set(wide_heights)) == 1

    # Narrow / Stacked (< 1024px scaled): 1fr top, 268px (scaled) fixed bottom Live Telemetry
    app.geometry(f"{app._px(860)}x{app._px(760)}")
    _pump(app)
    assert app._telemetry_panel.winfo_y() > app._left_col.winfo_y()
    stacked_heights: list[tuple[int, int]] = []
    for tab in (app.tab_stage, app.tab_restore, app.tab_index, app.tab_settings):
        app._select_tab(tab)
        _pump(app)
        stacked_heights.append((app._workspace_card.winfo_height(), app._telemetry_panel.winfo_height()))
    assert len(set(stacked_heights)) == 1
    assert stacked_heights[0][1] == app._px(268)

    # At least 3 log lines visible in Pipeline Logs box
    assert app._logs_box.winfo_height() >= app._px(110)
    assert int(app.telemetry_log.cget("height")) >= 3

    # Minimum 640x480 (scaled) window still keeps >= 3 log lines visible and zero tab jump
    app.geometry(f"{app._px(640)}x{app._px(480)}")
    _pump(app)
    min_heights: list[tuple[int, int]] = []
    for tab in (app.tab_stage, app.tab_restore, app.tab_index, app.tab_settings):
        app._select_tab(tab)
        _pump(app)
        min_heights.append((app._workspace_card.winfo_height(), app._telemetry_panel.winfo_height()))
    assert len(set(min_heights)) == 1
    assert app.telemetry_log.winfo_height() >= app._px(48)

    app._on_close()


def test_bento_expand_logs_quick_actions_and_tooltips(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig(
        base_dir=tmp_path,
        discord_guild_id="111222333",
        discord_channel_id="444555666",
        discord_channel_url="https://discord.com/channels/111222333/444555666",
    )
    cfg.save()

    app = DisbottApp(base_dir=tmp_path)
    app.geometry("1160x780")
    _pump(app)
    app.setup_and_unlock("BentoPass!2026")
    _pump(app)

    # Expand Logs fills #bento-grid (window-level, NOT OS fullscreen)
    assert app.btn_expand_logs.cget("text") == "Expand Logs"
    app._toggle_expand_logs()
    _pump(app)
    assert app.btn_expand_logs.cget("text") == "Back to Dashboard"
    assert not bool(app.attributes("-fullscreen"))
    assert abs(app._logs_box.winfo_width() - app._bento_grid.winfo_width()) <= 2
    assert abs(app._logs_box.winfo_height() - app._bento_grid.winfo_height()) <= 2

    # Back to Dashboard restores Logs inside Telemetry slot
    app._toggle_expand_logs()
    _pump(app)
    assert app.btn_expand_logs.cget("text") == "Expand Logs"
    assert app._logs_box.winfo_width() <= app._telemetry_panel.winfo_width()

    # Quick Action: Open Discord Web opens allowlisted URL in Playwright browser runner
    opened: list[str] = []
    done = threading.Event()

    def _fake_open(url: str, *, status_cb=None) -> None:
        opened.append(url)
        done.set()

    monkeypatch.setattr(app.browser_runner, "open_interactive_session", _fake_open)
    app.btn_qa_discord.invoke()
    assert done.wait(timeout=2.0)
    assert opened == ["https://discord.com/channels/111222333/444555666"]

    # Tooltips attached and show/hide cleanly
    for w in (
        app.btn_mode_simple,
        app.btn_mode_adv,
        app.btn_qa_discord,
        app.btn_qa_bw,
        app.btn_qa_lock,
        app.btn_expand_logs,
        app.btn_bot_scan,
        app.btn_bot_status,
        app.btn_bot_export,
    ):
        tip = getattr(w, "_disbott_tooltip", None)
        assert tip is not None and tip.get_text()
        tip.show()
        tip.hide()

    # Quick Action: Lock App gates the dashboard
    app.btn_qa_lock.invoke()
    assert app._unlocked is False
    assert not hasattr(app, "notebook")
    app._on_close()


def test_bento_tracker_bot_clean_labels_and_scan_status_export(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig(
        base_dir=tmp_path,
        discord_bot_token="FakeBotToken_ABCDEF123456",
        discord_guild_id="111",
        discord_channel_id="222",
        discord_channel_url="https://discord.com/channels/111/222",
    )
    cfg.save()

    app = DisbottApp(base_dir=tmp_path)
    app.withdraw()
    app.setup_and_unlock("BentoPass!2026")

    # Clean labels without leading slashes
    assert app.btn_bot_scan.cget("text") == "Scan"
    assert app.btn_bot_status.cget("text") == "Status"
    assert app.btn_bot_export.cget("text") == "Export Index"

    # Mock REST client for Scan
    monkeypatch.setattr(
        "disbott.gui.DiscordRestClient.verify_channel_access",
        lambda _self, cid: {"id": cid, "type": 15, "guild_id": "111"},
    )
    monkeypatch.setattr(
        "disbott.gui.DiscordRestClient.list_forum_threads",
        lambda _self, _gid, _fid: [{"id": "333"}],
    )
    monkeypatch.setattr(
        "disbott.gui.DiscordRestClient.list_channel_messages",
        lambda _self, _cid, limit=100, before=None: [
            {
                "id": "9001",
                "timestamp": "2026-12-03T12:00:00Z",
                "attachments": [
                    {
                        "filename": "Alpha.7z.001",
                        "size": 2048,
                        "url": "https://cdn.discordapp.com/attachments/333/9001/Alpha.7z.001",
                    }
                ],
            }
        ],
    )
    monkeypatch.setattr(messagebox, "showinfo", lambda *_a, **_kw: None)

    app._scan_discord_channel_ui()
    import time

    deadline = time.time() + 3.0
    while len(app.index_tree.get_children()) == 0 and time.time() < deadline:
        _pump(app)
        time.sleep(0.02)

    assert len(app.index_tree.get_children()) == 1
    assert app._lbl_kpi_tracked.cget("text") == "1"

    # Register total_chunks=1 so Export Index exports a complete index
    store = ArchiveTrackerStore(cfg.resolved_bot_data_dir() / "tracker_state.json")
    store.register_total_chunks("Alpha", 1, guild_id="111", channel_id="333")

    app._status_tracker_ui()
    _pump(app)
    assert app._lbl_kpi_gaps.cget("text") == "0"

    app._export_tracker_index_ui()
    _pump(app)
    exported_file = cfg.resolved_bot_data_dir() / "indexes" / "Alpha.index.json"
    assert exported_file.is_file()
    assert app.var_restore_index.get() == str(exported_file)

    app._on_close()


def test_pipeline_log_panel_is_capped(tmp_path: Path) -> None:
    from disbott.gui import _MAX_LOG_LINES

    app = DisbottApp(base_dir=tmp_path)
    app.withdraw()
    app.setup_and_unlock("BentoPass!2026")
    for i in range(_MAX_LOG_LINES + 500):
        app._append_log(app.telemetry_log, f"line {i}")
    _pump(app)

    panel_lines = int(app.telemetry_log.index("end-1c").split(".")[0])
    assert panel_lines <= _MAX_LOG_LINES
    assert f"line {_MAX_LOG_LINES + 499}" in app.telemetry_log.get("end-2l", "end")
    assert len(app._log_entries) <= _MAX_LOG_LINES + 200
    app._on_close()


def test_settings_auto_save_chunk_size_password_length_and_upload_guard(tmp_path: Path) -> None:
    app = DisbottApp(base_dir=tmp_path)
    app.withdraw()
    app.setup_and_unlock("BentoPass!2026")
    _pump(app)

    # Nothing staged -> Start Automated Upload is disabled
    assert str(app.btn_auto_upload.cget("state")) == "disabled"

    # Change chunk size, password length & Bitwarden entry format in Settings, then switch tabs -> auto-persisted
    app.notebook.select(app.tab_settings)
    app.var_chunk_mb.set("450")
    app.var_password_length.set("48")
    assert "{datetime}" in app.var_bw_format_preview.get()
    assert "{original_name}" in app.var_bw_format_preview.get()
    assert "{encrypted_name}" in app.var_bw_format_preview.get()
    app.var_bw_item_format.set("Backup - {date} - {original_name}")
    app._update_bw_format_preview()
    assert "Preview: Backup - " in app.var_bw_format_preview.get()
    app.notebook.select(app.tab_stage)
    _pump(app)

    assert app.config_obj.chunk_size_mb == 450
    assert app.config_obj.password_length == 48
    assert app.config_obj.bitwarden_item_format == "Backup - {date} - {original_name}"
    assert "450 MB chunks" in app.var_src_info.get()
    assert "-v450m" in app.var_backup_adv_flags.get()
    app._on_close()

    reloaded = AppConfig.load(tmp_path)
    assert reloaded.chunk_size_mb == 450
    assert reloaded.password_length == 48
    assert reloaded.bitwarden_item_format == "Backup - {date} - {original_name}"


def test_ui_queue_pump_survives_callback_errors_and_bounds_each_tick(tmp_path: Path) -> None:
    """A non-Tcl exception in a worker callback must not stop the pump, and floods drain in slices."""
    import disbott.gui as gui_mod

    app = DisbottApp(base_dir=tmp_path)
    app.withdraw()
    try:
        if app._pump_after_id is not None:
            app.after_cancel(app._pump_after_id)
            app._pump_after_id = None

        ran: list[int] = []

        def boom() -> None:
            raise ValueError("simulated UI callback bug")

        app._ui_queue.put(boom)
        app._ui_queue.put(lambda: ran.append(1))
        app._pump_ui_queue()
        assert ran == [1], "callbacks after a failing one must still run"
        assert app._pump_after_id is not None, "pump must reschedule itself after an error"

        app.after_cancel(app._pump_after_id)
        app._pump_after_id = None
        flood = gui_mod._PUMP_MAX_ITEMS * 3
        for i in range(flood):
            app._ui_queue.put(lambda i=i: ran.append(i))
        ran.clear()
        app._pump_ui_queue()
        assert 0 < len(ran) <= gui_mod._PUMP_MAX_ITEMS
        assert not app._ui_queue.empty()
        assert app._pump_after_id is not None
        app.after_cancel(app._pump_after_id)
        app._pump_after_id = None
        while not app._ui_queue.empty():
            app._pump_ui_queue()
            app.after_cancel(app._pump_after_id)
        assert len(ran) == flood
    finally:
        app._on_close()


def test_stage_button_becomes_cancel_and_cancels_the_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """While staging runs the Stage button is a Cancel button; clicking it sets the job's cancel event."""
    import time as _time

    import disbott.gui as gui_mod
    from disbott.exceptions import raise_if_cancelled

    seen: dict[str, threading.Event] = {}
    started = threading.Event()

    def _fake_stage(*_a: Any, cancel_event: threading.Event | None = None, **_k: Any) -> Any:
        assert cancel_event is not None
        seen["ev"] = cancel_event
        started.set()
        cancel_event.wait(5)
        raise_if_cancelled(cancel_event, "Staging")
        raise AssertionError("cancel never requested")

    monkeypatch.setattr(gui_mod, "prepare_and_stage", _fake_stage)
    app = DisbottApp(base_dir=tmp_path)
    app.withdraw()
    try:
        app.setup_and_unlock("BentoPass!2026")
        monkeypatch.setattr(app, "_ensure_bw_unlocked_ui", lambda: object())
        monkeypatch.setattr(app, "_save_settings", lambda silent=False: True)
        src = tmp_path / "doc.txt"
        src.write_text("hello")
        app.var_src_path.set(str(src))

        app._start_staging()
        assert started.wait(5)
        assert app.btn_run_stage.cget("text") == "Cancel Staging"
        assert str(app.btn_run_stage.cget("state")) == "normal"

        app._start_staging()  # second click == Cancel
        assert seen["ev"].is_set()
        assert app.btn_run_stage.cget("text") == "Cancelling..."
        deadline = _time.monotonic() + 5
        while app._stage_cancel is not None and _time.monotonic() < deadline:
            app._pump_ui_queue()
            _pump(app)
            _time.sleep(0.02)
        assert app._stage_cancel is None
        assert app.btn_run_stage.cget("text") == "Encrypt & Stage (with Bitwarden)"
        assert app.var_backup_progress_title.get() == "Staging cancelled"
    finally:
        app._on_close()
