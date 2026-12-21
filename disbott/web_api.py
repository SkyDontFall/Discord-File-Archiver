"""Python side of the web UI: the object pywebview exposes to JavaScript as ``window.pywebview.api``.

Every public method is callable from the page, so all internal state and helpers are
underscore-prefixed (pywebview only exposes public attributes). Long-running work runs on
daemon threads and reports back through ``emit`` events:

- ``{"type": "state", "state": {...}}``  top-level slices of the app state that changed
- ``{"type": "log", "entry": {...}}``    one activity-log line
- ``{"type": "toast", ...}``             a short notification
- ``{"type": "confirm", ...}``           a yes/no question; the page answers with ``answer()``

Secrets (bot token, BW_SESSION, app password) are accepted from the page but never sent back.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass, replace
from datetime import datetime
import functools
import itertools
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
import traceback
from typing import Any, Callable, Protocol
import webbrowser

from . import clipboard, signatures, vault
from .auth import AppAuthManager, bind_file_to_vault, reset_stored_secrets, stored_secrets_exist
from .bitwarden import BITWARDEN_FORMAT_PLACEHOLDERS, BitwardenClient, format_bitwarden_item_name
from .bot.runner import BotRunner
from .bot.tracker import ArchiveTrackerStore, _normalize_archive_key
from .browser_runner import BrowserUploadRunner
from .config import DEFAULT_BITWARDEN_ITEM_FORMAT, AppConfig, is_trusted_program_location
from .discord_api import (
    DiscordRestClient,
    parse_discord_channel_url,
    parse_discord_url_details,
    validate_discord_channel_url,
    validate_discord_permalink_url,
)
from .dpapi import VaultLockedError
from .exceptions import DisbottError, DiscordNotFoundError, OperationCancelledError
from .guides import BOT_SETUP_GUIDE, CONSOLE_PASTE_GUIDE, DISCORD_DEV_PORTAL_URL
from .hashing import compute_directory_size
from .logging_utils import configure_logging, scrub_text
from .models import IndexManifest, StagingManifest
from .preflight import run_preflight_checks
from .retrieval import retrieve_and_restore
from .scan import scan_discord_channel, sync_archive_with_discord
from .staging import (
    cleanup_verified_staging,
    derive_multi_folder_display_name,
    prepare_and_stage,
    sanitize_archive_name,
)
from .trust import (
    NO_TRUSTED_UPLOADERS_HINT,
    owner_ids_from_application,
    parse_user_ids,
    rest_message_author_id,
    trusted_ids_for_config,
)
from .uploader import LocalUploadServer, discover_staging_manifests, resolve_staging_manifest
from .dpapi import ensure_private_dir

Event = dict[str, Any]
Result = dict[str, Any]

_LOG = logging.getLogger("disbott.web_api")
_SECURITY_TICK_S = 5.0
_CLIPBOARD_CLEAR_S = 60.0
_MAX_PURGE_THREAD_MESSAGES = 5000


class Dialogs(Protocol):
    """Native file dialogs (pywebview in the app, a stub in tests)."""

    def pick_file(self, title: str, file_types: tuple[str, ...] = ()) -> str | None: ...

    def pick_folder(self, title: str) -> str | None: ...

    def pick_folders(self, title: str) -> list[str]: ...


def is_windows_workstation_locked() -> bool:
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


def _ok(**extra: Any) -> Result:
    return {"ok": True, **extra}


def _fail(error: str, **extra: Any) -> Result:
    return {"ok": False, "error": error, **extra}


def _err_text(exc: BaseException) -> str:
    if isinstance(exc, DisbottError):
        return scrub_text(exc.message + (f" {exc.remediation}" if getattr(exc, "remediation", "") else ""))
    return "Something went wrong."


def _log_unexpected(exc: BaseException, where: str) -> str:
    """Log an unexpected exception with its traceback (redacted) and return a short reference.

    The page only gets a generic message plus this reference (audit N5): raw exception text can
    carry local paths or other internals, and the log redactor did not cover the returned value.
    """
    ref = secrets.token_hex(3).upper()
    detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    _LOG.error("Unexpected error in %s (ref %s): %s", where, ref, scrub_text(detail))
    return ref


def _requires_unlock(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Refuse page calls while the app is locked; turn unexpected errors into a failed result."""

    @functools.wraps(fn)
    def wrapper(self: "DisbottWebApi", *args: Any, **kwargs: Any) -> Any:
        if not self._unlocked:
            return _fail("Disbott is locked.", locked=True)
        self._last_activity = time.monotonic()
        try:
            return fn(self, *args, **kwargs)
        except DisbottError as exc:
            self._log(scrub_text(exc.format_report()), level="error")
            return _fail(_err_text(exc))
        except Exception as exc:  # never let a page call raise into the bridge
            ref = _log_unexpected(exc, fn.__name__)
            self._log(f"Unexpected error (ref {ref}); details are in logs/disbott.log.", level="error")
            return _fail(f"Something went wrong (ref {ref}). Details are in logs/disbott.log.")

    return wrapper


@dataclass
class _ChunkView:
    name: str
    size: int
    sha256: str
    state: str = "staged"  # pending | staged | uploading | uploaded | confirmed | failed
    progress: float = 0.0


class DisbottWebApi:
    """Backend for the React UI: owns all app state and exposes guarded methods to the page."""

    def __init__(
        self,
        base_dir: Path,
        *,
        emit: Callable[[Event], None],
        dialogs: Dialogs,
        open_path: Callable[[Path], None] | None = None,
        bot_runner: BotRunner | None = None,
        browser_runner: BrowserUploadRunner | None = None,
        start_security_thread: bool = True,
    ) -> None:
        self._base_dir = base_dir
        self._emit = emit
        self._dialogs = dialogs
        self._open_path = open_path or (lambda p: os.startfile(str(p)))  # type: ignore[attr-defined]
        self._auth = AppAuthManager(base_dir)
        configure_logging(base_dir / "logs")
        self._config = AppConfig.load(base_dir)
        self._bot = bot_runner or BotRunner()
        self._browser = browser_runner or BrowserUploadRunner(base_dir / "browser_profile")
        self._bw: BitwardenClient | None = None
        self._lock = threading.RLock()
        self._unlocked = False
        self._closing = False
        self._notice = ""
        self._last_activity = time.monotonic()
        self._log_ids = itertools.count(1)
        self._confirm_ids = itertools.count(1)
        self._pending_confirms: dict[str, tuple[threading.Event, dict[str, bool]]] = {}
        self._forum_name: str | None = None
        self._paste_delay_ms = 1500
        self._skip_uploaded = True
        self._clipboard_secret = ""
        self._clipboard_timer: threading.Timer | None = None
        self._owner_ids_cache: frozenset[str] = frozenset()

        # Backup pipeline
        self._sources: list[Path] = []
        self._parent_folder: Path | None = None
        self._source_size = 0
        self._archive_name = ""
        self._auto_archive_name = ""
        self._private_title = bool(self._config.private_title_mode)
        self._auto_upload = False
        self._step = "source"  # source | stage | upload | verify
        self._busy = False
        self._stage_progress = 0.0
        self._stage_label = ""
        self._upload_progress = 0.0
        self._manifest: StagingManifest | None = None
        self._manifest_path: Path | None = None
        self._chunks: dict[str, _ChunkView] = {}
        self._server: LocalUploadServer | None = None
        self._upload_thread: threading.Thread | None = None
        self._stage_cancel: threading.Event | None = None
        self._stage_thread: threading.Thread | None = None
        self._verify_progress = 0.0
        self._verify_cancel: threading.Event | None = None
        self._verify_thread: threading.Thread | None = None

        # Restore
        self._index: IndexManifest | None = None
        self._index_path: Path | None = None
        self._restore_dir = ""
        self._restore_progress = 0.0
        self._restore_phase = "idle"  # idle | links | download | extract | done
        self._restore_busy = False
        self._restore_final: str | None = None
        self._restore_label = ""
        self._restore_cancel: threading.Event | None = None
        self._restore_thread: threading.Thread | None = None
        self._scan_reconcile: list[dict[str, Any]] = []

        if start_security_thread:
            threading.Thread(target=self._security_loop, name="disbott-security", daemon=True).start()

    # ================================================================== emit helpers
    def _send(self, event: Event) -> None:
        if self._closing:
            return
        try:
            self._emit(event)
        except Exception:
            pass

    def _push(self, *keys: str) -> None:
        """Send fresh snapshots of the given top-level state slices to the page."""
        if not self._unlocked:
            self._send({"type": "state", "state": self._locked_state()})
            return
        builders = {
            "health": self._health_state,
            "settings": self._settings_state,
            "backup": self._backup_state,
            "archives": self._archives_state,
            "restore": self._restore_state,
            "scanReconcile": lambda: list(self._scan_reconcile),
            "advanced": lambda: self._config.ui_mode == "advanced",
        }
        with self._lock:
            self._send({"type": "state", "state": {k: builders[k]() for k in keys}})

    def _log(self, message: str, *, level: str | None = None, source: str = "app", detail: str | None = None, verbose: bool = False) -> None:
        lower = message.lower()
        if level is None:
            if "[fail]" in lower or "error" in lower or "err_" in lower:
                level = "error"
            elif "warning" in lower or "note:" in lower:
                level = "warn"
            elif "[pass]" in lower or "complete" in lower or "verified" in lower:
                level = "success"
            else:
                level = "info"
        if message.startswith("[Bot]"):
            source = "bot"
            message = message[5:].lstrip()
        entry = {
            "id": next(self._log_ids),
            "time": datetime.now().strftime("%H:%M:%S"),
            "level": level,
            "source": source,
            "message": message,
            "detail": detail,
            "verbose": verbose,
        }
        self._send({"type": "log", "entry": entry})

    def _toast(self, level: str, title: str, description: str = "") -> None:
        self._send({"type": "toast", "level": level, "title": title, "description": description})

    def _ask(self, title: str, message: str, *, confirm_label: str = "OK", cancel_label: str = "Cancel") -> bool:
        """Ask the page a yes/no question from a worker thread and wait for the answer."""
        if self._closing:
            return False
        cid = str(next(self._confirm_ids))
        ev = threading.Event()
        box = {"value": False}
        self._pending_confirms[cid] = (ev, box)
        self._send(
            {
                "type": "confirm",
                "id": cid,
                "title": title,
                "message": message,
                "confirmLabel": confirm_label,
                "cancelLabel": cancel_label,
            }
        )
        while not ev.wait(0.5):
            if self._closing or not self._unlocked:
                break
        self._pending_confirms.pop(cid, None)
        return box["value"]

    def _thread(self, target: Callable[[], None], name: str) -> threading.Thread:
        def run() -> None:
            try:
                target()
            except DisbottError as exc:
                self._log(scrub_text(exc.format_report()), level="error")
                self._toast("error", exc.code, scrub_text(exc.message))
            except Exception as exc:
                ref = _log_unexpected(exc, name)
                self._log(f"Unexpected error (ref {ref}); details are in logs/disbott.log.", level="error")
                self._toast("error", "Something went wrong", f"Ref {ref}. Details are in logs/disbott.log.")

        t = threading.Thread(target=run, name=name, daemon=True)
        t.start()
        return t

    # ================================================================== state snapshots
    def _locked_state(self) -> dict[str, Any]:
        configured = self._auth.is_configured()
        return {
            "locked": True,
            "auth": {
                "configured": configured,
                "notice": self._notice,
                "lockoutSeconds": self._auth.remaining_lockout_seconds() if configured else 0,
                # auth.json is gone but a bot token / tracker state is still stored: setup is refused
                # until those are wiped (audit H2).
                "secretsWithoutPassword": (not configured) and stored_secrets_exist(self._base_dir),
            },
        }

    def _bw_active(self) -> bool:
        if self._bw is not None and self._bw.session_key:
            return True
        return bool(os.environ.get("BW_SESSION", "").strip())

    def _health_state(self) -> dict[str, Any]:
        bot_state = {"RUNNING": "online", "STARTING": "starting", "STOPPING": "stopping"}.get(self._bot.state, "offline")
        if self._config.resolve_bitwarden() is None:
            bw = self._why_unusable(signatures.BITWARDEN)
        else:
            bw = "unlocked" if self._bw_active() else "locked"
        cid = self._config.discord_channel_id
        return {
            "bot": bot_state,
            "botError": self._bot.last_error,
            "bitwarden": bw,
            "sevenZip": (
                "ok" if self._config.resolve_sevenzip() is not None else self._why_unusable(signatures.SEVENZIP)
            ),
            "forum": (f"#{self._forum_name}" if self._forum_name else f"Forum {cid}") if cid else None,
            "uploadPort": self._upload_port(),
            "uploading": self._server is not None or self._browser.is_running,
        }

    def _why_unusable(self, kind: str) -> str:
        trust = self._config.check_program(kind, cached=True)
        return "blocked" if trust is not None and not trust.allowed else "missing"

    def _program_state(self, prefix: str, kind: str) -> dict[str, Any]:
        trust = self._config.check_program(kind, cached=True)
        return {
            f"resolved{prefix[0].upper()}{prefix[1:]}": str(trust.path) if trust else "",
            # Shown for as long as it applies: an unsigned program is a standing risk (audit M2).
            f"{prefix}Note": trust.note if trust else "",
            f"{prefix}Blocked": bool(trust and not trust.allowed),
            f"{prefix}NeedsApproval": bool(trust and trust.needs_approval),
        }

    def _upload_port(self) -> int | None:
        if self._server is None:
            return None
        try:
            return self._server.port
        except RuntimeError:
            return None

    def _settings_state(self) -> dict[str, Any]:
        c = self._config
        return {
            "forumLink": c.discord_channel_url,
            "botTokenSet": bool(c.discord_bot_token),
            "guildId": c.discord_guild_id,
            "channelId": c.discord_channel_id,
            "chunkSizeMb": c.chunk_size_mb,
            "passwordLength": c.password_length,
            "bitwardenItemFormat": c.bitwarden_item_format,
            "bitwardenPlaceholders": [tok for tok, _ in BITWARDEN_FORMAT_PLACEHOLDERS],
            "stagingDir": c.staging_dir,
            "restoreDir": c.restore_dir,
            "pasteDelayMs": self._paste_delay_ms,
            "idleLockMin": c.idle_lock_minutes,
            "lockOnMinimize": c.lock_on_minimize,
            "lockOnSessionLock": c.lock_on_session_lock,
            "skipUploaded": self._skip_uploaded,
            "privateTitleDefault": c.private_title_mode,
            "sevenZipPath": c.sevenzip_path,
            "bitwardenPath": c.bw_path,
            **self._program_state("sevenZip", signatures.SEVENZIP),
            **self._program_state("bitwarden", signatures.BITWARDEN),
            # A configured path outside the standard install folders is ignored (audit M2).
            "sevenZipPathTrusted": (not c.sevenzip_path) or is_trusted_program_location(Path(c.sevenzip_path), c.base_dir),
            "bitwardenPathTrusted": (not c.bw_path) or is_trusted_program_location(Path(c.bw_path), c.base_dir),
            "trustedUploaderIds": list(c.trusted_uploader_ids),
            "trustedUploaderFallback": sorted(self._owner_ids_cache) if not c.trusted_uploader_ids else [],
        }

    def _backup_state(self) -> dict[str, Any]:
        pending: list[dict[str, Any]] = []
        if self._step == "source" and not self._busy:
            try:
                # Drawing the page never deletes anything: only verify_and_clean() does (audit H1).
                for m, p in discover_staging_manifests(self._config.resolved_staging_dir()):
                    pending.append(
                        {
                            "path": str(p),
                            "name": m.archive_name,
                            "originalName": m.original_name,
                            "chunks": m.total_chunks,
                            "sizeBytes": sum(c.size for c in m.chunks),
                            "createdAt": m.created_at,
                        }
                    )
                    if len(pending) >= 5:
                        break
            except Exception:
                pending = []
        m = self._manifest
        subfolders: list[dict[str, Any]] = []
        if self._parent_folder is not None and self._parent_folder.is_dir() and self._step == "source":
            selected_set = {p.resolve() for p in self._sources}
            try:
                children = sorted(
                    (c for c in self._parent_folder.iterdir() if c.is_dir()),
                    key=lambda p: p.name.lower(),
                )[:200]
                subfolders = [
                    {"name": c.name, "path": str(c), "selected": c.resolve() in selected_set}
                    for c in children
                ]
            except Exception:
                subfolders = []
        if len(self._sources) > 1:
            source_path_str: str | None = derive_multi_folder_display_name(self._sources)
            source_kind: str | None = "folder"
        elif len(self._sources) == 1:
            s0 = self._sources[0]
            source_path_str = str(s0)
            source_kind = "folder" if s0.is_dir() else "file"
        else:
            source_path_str = m.original_name if m else None
            source_kind = ("folder" if m.is_directory else "file") if m else None
        return {
            "sourcePath": source_path_str,
            "sourcePaths": [str(p) for p in self._sources],
            "parentFolder": str(self._parent_folder) if self._parent_folder else None,
            "subfolders": subfolders,
            "sourceKind": source_kind,
            "sourceSizeBytes": self._source_size or (m.original_size if m else 0) or 0,
            "archiveName": self._archive_name,
            "privateTitle": self._private_title,
            "autoUpload": self._auto_upload,
            "step": self._step,
            "busy": self._busy,
            "canCancelStaging": self._step == "stage" and self._stage_cancel is not None,
            "cancellingStaging": self._stage_cancel is not None and self._stage_cancel.is_set(),
            "stageProgress": self._stage_progress,
            "stageLabel": self._stage_label,
            "uploadProgress": self._upload_progress,
            "verifying": self._verify_cancel is not None,
            "cancellingVerify": self._verify_cancel is not None and self._verify_cancel.is_set(),
            "verifyProgress": self._verify_progress,
            "chunkSizeMb": self._config.chunk_size_mb,
            "chunks": [
                {"name": c.name, "sizeBytes": c.size, "sha256": c.sha256, "state": c.state, "progress": c.progress}
                for c in self._chunks.values()
            ],
            "stagingDir": m.staging_dir if m else None,
            "archiveFilename": m.archive_filename if m else None,
            "pending": pending,
        }

    def _tracker_store(self) -> ArchiveTrackerStore | None:
        state_file = self._config.resolved_bot_data_dir() / "tracker_state.json"
        if not state_file.is_file():
            return None
        try:
            return ArchiveTrackerStore(state_file)
        except VaultLockedError:
            # A background job finished after the app locked; the tracker needs the app password.
            return None

    def _trusted_ids(self, *, allow_network: bool = True) -> frozenset[str]:
        """Discord user IDs whose uploads count (configured, else the bot application's owner)."""
        configured = parse_user_ids(self._config.trusted_uploader_ids)
        if configured:
            return frozenset(configured)
        if self._owner_ids_cache:
            return self._owner_ids_cache
        if not allow_network:
            return frozenset()
        ids = trusted_ids_for_config(self._config, allow_network=True)
        if ids:
            self._owner_ids_cache = ids
        return ids

    def _archives_state(self) -> list[dict[str, Any]]:
        try:
            store = self._tracker_store()
        except Exception as exc:
            self._log(f"Could not read tracker state: {exc}", level="error")
            return []
        if store is None:
            return []
        out: list[dict[str, Any]] = []
        for key, entry in store.archives.items():
            ev = store.evaluate(key)
            if ev is None:
                continue
            recorded_size = sum(int(r.get("size", 0) or 0) for r in entry.recorded_chunks.values())
            guild = entry.guild_id or "@me"
            thread_url = (
                f"https://discord.com/channels/{guild}/{entry.channel_id}" if entry.channel_id else None
            )
            out.append(
                {
                    "name": entry.archive_name,
                    "originalName": entry.original_name or entry.archive_name,
                    "sourceKind": (
                        "folder"
                        if entry.is_directory is True
                        else ("file" if entry.is_directory is False else None)
                    ),
                    "chunks": ev.uploaded_count,
                    "expectedChunks": ev.expected_total,
                    "missing": len(ev.missing_indices),
                    "sizeBytes": recorded_size or entry.original_size or 0,
                    "originalSizeBytes": entry.original_size,
                    "compressedSizeBytes": recorded_size,
                    "status": "complete" if ev.is_complete else "incomplete",
                    "updatedAt": entry.updated_at,
                    "threadId": entry.channel_id,
                    "threadUrl": thread_url,
                }
            )
        out.sort(key=lambda a: a["updatedAt"] or "", reverse=True)
        return out

    def _restore_state(self) -> dict[str, Any]:
        idx = self._index
        index_view = None
        if idx is not None:
            total = idx.total_chunks or len(idx.chunks)
            present = {c.index for c in idx.chunks}
            index_view = {
                "archiveName": idx.archive_name,
                "archiveFilename": idx.archive_filename,
                "originalName": idx.original_name or idx.archive_name,
                "chunks": len(idx.chunks),
                "totalChunks": total,
                "sizeBytes": sum(c.size for c in idx.chunks),
                "complete": bool(idx.verified_complete),
                "bitwardenItem": idx.bitwarden_item_name,
                "missing": [i for i in range(1, total + 1) if i not in present],
                "threadId": idx.channel_id,
            }
        return {
            "indexPath": str(self._index_path) if self._index_path else None,
            "index": index_view,
            "outputDir": self._restore_dir or str(self._config.resolved_restore_dir()),
            "progress": self._restore_progress,
            "phase": self._restore_phase,
            "busy": self._restore_busy,
            "cancelling": self._restore_cancel is not None and self._restore_cancel.is_set(),
            "done": self._restore_phase == "done",
            "finalDir": self._restore_final,
            "label": self._restore_label,
        }

    # ================================================================== page lifecycle & auth
    def get_state(self) -> dict[str, Any]:
        """Full snapshot; the page calls this on load and after unlocking."""
        if not self._unlocked:
            return self._locked_state()
        with self._lock:
            return {
                "locked": False,
                "auth": {"configured": True, "notice": "", "lockoutSeconds": 0},
                "advanced": self._config.ui_mode == "advanced",
                "health": self._health_state(),
                "settings": self._settings_state(),
                "backup": self._backup_state(),
                "archives": self._archives_state(),
                "restore": self._restore_state(),
                "scanReconcile": list(self._scan_reconcile),
            }

    def heartbeat(self) -> None:
        """Called by the page (throttled) on keyboard/mouse activity, for the idle auto-lock."""
        self._last_activity = time.monotonic()

    def auth_submit(self, password: str, confirm: str | None = None, idle_minutes: int | None = None) -> Result:
        """Create the app password on first run, otherwise unlock with it."""
        try:
            if not self._auth.is_configured():
                if stored_secrets_exist(self._base_dir):
                    return _fail(
                        "auth.json is missing, but a bot token or tracker state is still stored. "
                        "Reset stored secrets to set a new password.",
                        needsReset=True,
                    )
                if password != (confirm or ""):
                    return _fail("Passwords do not match.")
                try:
                    idle = max(1, int(idle_minutes or 15))
                except (TypeError, ValueError):
                    return _fail("Auto-lock minutes must be a positive number.")
                self._auth.setup_password(
                    password,
                    idle_lock_minutes=idle,
                    lock_on_minimize=False,
                    lock_on_session_lock=True,
                )
                cfg = AppConfig.load(self._base_dir)
                cfg.idle_lock_minutes = idle
                cfg.save()
            elif not self._auth.verify_password(password):
                rem = self._auth.remaining_lockout_seconds()
                return _fail(f"Too many failed attempts. Try again in {rem}s." if rem else "Incorrect app password.")
            else:
                self._auth.open_vault(password)
        except DisbottError as exc:
            return _fail(exc.message)
        finally:
            password = confirm = ""
        self._complete_unlock()
        return _ok(state=self.get_state())

    def reset_stored_secrets(self, confirm_text: str) -> Result:
        """Wipe the stored bot token and tracker state when auth.json is missing (lock screen only).

        Without this, deleting auth.json let anyone set a new password and use the old secrets.
        """
        if self._unlocked:
            return _fail("Lock Disbott first.")
        if self._auth.is_configured():
            return _fail("An app password is set; unlock with it instead.")
        if str(confirm_text or "").strip().upper() != "RESET":
            return _fail('Type RESET to confirm.')
        removed = reset_stored_secrets(self._base_dir)
        self._config = AppConfig.load(self._base_dir)
        _LOG.warning("Stored secrets reset from the lock screen: %s", ", ".join(removed) or "nothing")
        self._notice = (
            "Stored secrets were wiped ("
            + (", ".join(removed) or "nothing")
            + "). Set a new app password, then re-enter your bot token and run Scan Discord."
        )
        self._send({"type": "state", "state": self._locked_state()})
        return _ok(state=self._locked_state())

    def _migrate_secrets_to_vault(self) -> None:
        """Re-save files written before the vault existed so they need the app password too."""
        try:
            if self._config.needs_resave and self._config.discord_bot_token:
                self._config.save()
                self._log("Bound the stored bot token to your app password.", detail="config.json re-encrypted.")
        except Exception as exc:
            _LOG.warning("Could not re-encrypt config.json: %s", scrub_text(str(exc)))
        data_dir = self._config.resolved_bot_data_dir()
        files = [data_dir / "private_titles.json", *self._config.resolved_restore_dir().glob("*/*.retrieval_state.json")]
        if not self._bot.is_active:  # the running bot rewrites its own file, already sealed
            files.insert(0, data_dir / "tracker_state.json")
        for path in files:
            try:
                if bind_file_to_vault(path):
                    self._log(f"Bound {path.name} to your app password.")
            except Exception as exc:
                _LOG.warning("Could not re-encrypt %s: %s", path.name, scrub_text(str(exc)))

    def _complete_unlock(self) -> None:
        self._config = AppConfig.load(self._base_dir, on_warning=lambda w: self._log(w, level="warn"))
        rec = self._auth.load_record()
        if rec is not None:
            self._config.idle_lock_minutes = rec.idle_lock_minutes
            self._config.lock_on_minimize = rec.lock_on_minimize
            self._config.lock_on_session_lock = rec.lock_on_session_lock
        configure_logging(self._config.resolved_logs_dir())
        try:
            ensure_private_dir(self._config.resolved_bot_data_dir())
        except Exception as exc:
            _LOG.warning("Could not prepare the bot data folder: %s", exc)
        self._private_title = bool(self._config.private_title_mode)
        self._auto_upload = False
        self._notice = ""
        self._owner_ids_cache = frozenset()
        self._unlocked = True
        self._last_activity = time.monotonic()
        self._migrate_secrets_to_vault()
        self._log("Disbott unlocked.")
        if self._config.discord_bot_token and self._config.discord_channel_id:
            try:
                self._ensure_bot_running(wait_ready_s=0.0)
            except Exception as exc:
                self._log(f"Auto-starting tracker bot failed: {exc}", level="warn", source="bot")

    def lock(self, reason: str = "Locked manually.") -> Result:
        """Stop uploads, forget in-memory secrets and show the lock screen."""
        if not self._unlocked:
            return _ok()
        self._unlocked = False
        self._notice = reason
        self._stop_upload()
        self._clear_clipboard_secret()
        if self._bw is not None:
            self._bw.session_key = None
            self._bw = None
        os.environ.pop("BW_SESSION", None)
        self._config.discord_bot_token = ""
        self._owner_ids_cache = frozenset()
        if self._bot.is_active:
            self._thread(lambda: self._bot.stop(timeout=3.0), "disbott-bot-lock-stop")
        vault.lock()
        try:
            # Reload so the in-memory config carries the sealed token (a save while locked keeps it).
            self._config = AppConfig.load(self._base_dir)
        except Exception as exc:
            _LOG.warning("Could not reload config after locking: %s", scrub_text(str(exc)))
        with self._lock:
            self._reset_backup()
            self._index = None
            self._index_path = None
            self._restore_dir = ""
            self._restore_final = None
            self._restore_phase = "idle"
            self._restore_progress = 0.0
            self._restore_label = ""
            self._scan_reconcile = []
            self._forum_name = None
        for ev, _box in list(self._pending_confirms.values()):
            ev.set()
        self._send({"type": "state", "state": self._locked_state()})
        return _ok()

    def _security_loop(self) -> None:
        while not self._closing:
            time.sleep(_SECURITY_TICK_S)
            if not self._unlocked or self._closing:
                continue
            idle_limit = max(1, int(self._config.idle_lock_minutes)) * 60
            if time.monotonic() - self._last_activity >= idle_limit:
                self.lock("Locked automatically after inactivity.")
            elif self._config.lock_on_session_lock and is_windows_workstation_locked():
                self.lock("Locked automatically on Windows session lock.")

    def _on_minimized(self) -> None:
        if self._unlocked and self._config.lock_on_minimize:
            self.lock("Locked automatically on minimize.")

    def _on_closing(self) -> None:
        if self._unlocked:
            try:
                self._config.save()
            except Exception:
                pass
        self._closing = True
        for ev, _box in list(self._pending_confirms.values()):
            ev.set()
        self._stop_upload()
        self._cancel_jobs_for_shutdown()
        self._clear_clipboard_secret()
        if self._bot.is_active:
            self._bot.stop(timeout=5.0)

    def _cancel_jobs_for_shutdown(self, timeout: float = 15.0) -> None:
        """Cancel staging/restore on window close so 7z.exe is killed (not orphaned) and staging rolls back."""
        jobs = [
            (self._stage_cancel, self._stage_thread),
            (self._restore_cancel, self._restore_thread),
            (self._verify_cancel, self._verify_thread),
        ]
        for ev, _t in jobs:
            if ev is not None:
                ev.set()
        deadline = time.monotonic() + timeout
        for _ev, t in jobs:
            if t is not None and t.is_alive():
                t.join(timeout=max(0.0, deadline - time.monotonic()))

    @_requires_unlock
    def answer(self, confirm_id: str, value: bool) -> Result:
        pending = self._pending_confirms.get(str(confirm_id))
        if pending is not None:
            ev, box = pending
            box["value"] = bool(value)
            ev.set()
        return _ok()

    @_requires_unlock
    def set_advanced(self, advanced: bool) -> Result:
        self._config.ui_mode = "advanced" if advanced else "simplified"
        self._config.save()
        self._push("advanced")
        return _ok()

    # ================================================================== Bitwarden
    def _bw_client(self) -> BitwardenClient:
        if self._bw is None:
            self._bw = BitwardenClient(self._config.require_bitwarden(), verify=functools.partial(self._config.ensure_program_allowed, "bitwarden"))
        return self._bw

    def _bw_ready(self) -> Result | None:
        """None when the vault is unlocked; otherwise a failed result telling the page what to do."""
        bw = self._bw_client()
        st = bw.status()
        if st.status == "unauthenticated":
            return _fail("Bitwarden CLI is not logged in. Run 'bw login' in a terminal first.")
        if st.status == "locked":
            return _fail("Unlock Bitwarden first.", needs="bitwarden")
        return None

    @_requires_unlock
    def bitwarden_unlock(self, session_key: str) -> Result:
        """Verify and keep a BW_SESSION key (from 'bw unlock --raw') in memory only."""
        try:
            self._bw_client().set_session_key(session_key)
        finally:
            session_key = ""
        self._log("Bitwarden vault unlocked for this session.", level="success", detail="BW_SESSION verified and held in memory.")
        self._push("health")
        return _ok()

    @_requires_unlock
    def bitwarden_lock(self) -> Result:
        if self._bw is not None:
            self._bw.session_key = None
            self._bw = None
        os.environ.pop("BW_SESSION", None)
        self._log("Cleared the in-memory Bitwarden session key.")
        self._push("health")
        return _ok()

    @_requires_unlock
    def bitwarden_sync(self) -> Result:
        not_ready = self._bw_ready()
        if not_ready:
            return not_ready
        self._bw_client().sync()
        self._log("Bitwarden vault synced with the server.", level="success")
        return _ok()

    # ================================================================== backup
    def _pick_folders_dialog(self, title: str) -> list[str]:
        fn = getattr(self._dialogs, "pick_folders", None)
        if callable(fn):
            return [str(p) for p in fn(title)]
        single = self._dialogs.pick_folder(title)
        return [single] if single else []

    @_requires_unlock
    def pick_source(self, kind: str) -> Result:
        if self._busy or self._step != "source":
            return _fail("Finish or reset the current backup first.")
        if kind == "add_folder":
            chosen_list = self._pick_folders_dialog("Add folder(s) to back up")
            if not chosen_list:
                return _ok(cancelled=True)
            existing = [p for p in self._sources if p.is_dir()]
            for raw in chosen_list:
                new_path = Path(raw)
                if not new_path.exists() or not new_path.is_dir():
                    return _fail(f"That folder does not exist: {raw}")
                if self._parent_folder is not None and len(existing) == 1 and existing[0].resolve() == self._parent_folder.resolve():
                    if new_path.resolve() != self._parent_folder.resolve():
                        existing = []
                if all(p.resolve() != new_path.resolve() for p in existing):
                    existing.append(new_path)
            return self.set_sources([str(p) for p in existing])
        if kind in ("folder", "folders"):
            chosen_list = self._pick_folders_dialog("Choose folder(s) to back up")
            if not chosen_list:
                return _ok(cancelled=True)
            if len(chosen_list) == 1:
                return self.set_source(chosen_list[0])
            return self.set_sources(chosen_list)
        chosen = self._dialogs.pick_file("Choose a file to back up")
        if not chosen:
            return _ok(cancelled=True)
        return self.set_source(chosen)

    @_requires_unlock
    def set_source(self, path: str) -> Result:
        src = Path(path)
        parent = str(src) if src.exists() and src.is_dir() else None
        return self.set_sources([path], parent_folder=parent)

    @_requires_unlock
    def set_sources(self, paths: list[str], *, parent_folder: str | None = None) -> Result:
        if self._busy or self._step != "source":
            return _fail("Finish or reset the current backup first.")
        if not paths:
            return _fail("Choose at least one file or folder.")
        srcs: list[Path] = []
        for raw in paths:
            p = Path(raw)
            if not str(raw).strip() or not p.exists():
                return _fail(f"That file or folder does not exist: {raw}")
            srcs.append(p)
        if len(srcs) > 1 and any(not p.is_dir() for p in srcs):
            return _fail("Multi-selection only supports folders.")
        self._sources = srcs
        if parent_folder is not None:
            pf = Path(parent_folder)
            self._parent_folder = pf if pf.is_dir() else None
        elif len(srcs) == 1 and srcs[0].is_dir():
            self._parent_folder = srcs[0]
        else:
            parents = {p.parent.resolve() for p in srcs}
            self._parent_folder = srcs[0].parent if len(parents) == 1 and srcs[0].parent.is_dir() else None
        self._source_size = sum(compute_directory_size(p) for p in srcs)
        display_name = derive_multi_folder_display_name(srcs)
        default_stem = srcs[0].stem if (len(srcs) == 1 and srcs[0].is_file()) else display_name
        if not self._archive_name or self._archive_name == self._auto_archive_name:
            self._archive_name = sanitize_archive_name(default_stem)
            self._auto_archive_name = self._archive_name
        if self._private_title:
            self._log(f"Source selected ({len(srcs)} item(s)).", source="stage")
        else:
            self._log(f"Source selected: {display_name}", source="stage", detail=f"Source(s): {', '.join(str(p) for p in srcs)}")
        self._push("backup")
        return _ok()

    @_requires_unlock
    def set_subfolders(self, paths: list[str]) -> Result:
        if self._busy or self._step != "source":
            return _fail("Finish or reset the current backup first.")
        if self._parent_folder is None or not self._parent_folder.is_dir():
            return _fail("Select a parent folder first.")
        if not paths:
            return self.set_sources([str(self._parent_folder)], parent_folder=str(self._parent_folder))
        return self.set_sources(paths, parent_folder=str(self._parent_folder))

    @_requires_unlock
    def set_backup(self, patch: dict[str, Any]) -> Result:
        if self._step != "source" or self._busy:
            return _fail("The archive is already staged.")
        if "archiveName" in patch:
            self._archive_name = str(patch["archiveName"]).strip().replace(" ", "_")
        if "privateTitle" in patch:
            self._private_title = bool(patch["privateTitle"])
        if "autoUpload" in patch:
            self._auto_upload = bool(patch["autoUpload"])
        self._push("backup")
        return _ok()

    @_requires_unlock
    def reset_backup(self) -> Result:
        if self._busy:
            if self._step == "upload":
                self._stop_upload()
                if self._upload_thread is not None and self._upload_thread.is_alive():
                    self._upload_thread.join(timeout=5.0)
                if self._upload_thread is not None and self._upload_thread.is_alive():
                    return _fail("Upload is still stopping; try again in a moment.")
            else:
                return _fail("Wait for the current step to finish first.")
        self._reset_backup()
        self._push("backup", "health")
        return _ok()

    def _reset_backup(self) -> None:
        self._sources = []
        self._parent_folder = None
        self._source_size = 0
        self._archive_name = ""
        self._auto_archive_name = ""
        self._step = "source"
        self._stage_progress = 0.0
        self._stage_label = ""
        self._upload_progress = 0.0
        self._manifest = None
        self._manifest_path = None
        self._chunks = {}

    def _sync_chunk_views_from_confirmed(
        self,
        confirmed_filenames: set[str],
        *,
        reset_missing: bool = True,
    ) -> tuple[int, int]:
        norm_confirmed = {_normalize_archive_key(f) for f in confirmed_filenames}
        confirmed_cnt = 0
        for c in self._chunks.values():
            is_up = (c.name in confirmed_filenames) or (_normalize_archive_key(c.name) in norm_confirmed)
            if is_up:
                c.state, c.progress = "confirmed", 100.0
                confirmed_cnt += 1
            elif reset_missing and c.state != "uploading":
                c.state, c.progress = "staged", 0.0
        total = len(self._chunks)
        total_bytes = sum(max(1, c.size) for c in self._chunks.values())
        confirmed_bytes = sum(max(1, c.size) for c in self._chunks.values() if c.state == "confirmed")
        self._upload_progress = (confirmed_bytes / total_bytes * 100.0) if total_bytes > 0 else 0.0
        return confirmed_cnt, total

    def _load_manifest(self, manifest: StagingManifest, manifest_path: Path) -> None:
        self._manifest = manifest
        self._manifest_path = manifest_path
        self._archive_name = manifest.archive_name
        self._private_title = manifest.private_title
        self._chunks = {c.filename: _ChunkView(c.filename, c.size, c.sha256) for c in manifest.chunks}
        if self._skip_uploaded:
            store = self._tracker_store()
            entry = store.get_archive(manifest.archive_name) if store is not None else None
            if entry is not None and ArchiveTrackerStore.is_same_backup(entry, manifest):
                confirmed = {
                    str(rec["filename"])
                    for rec in entry.recorded_chunks.values()
                    if rec.get("status") == "VERIFIED" and rec.get("filename")
                }
                if confirmed:
                    self._sync_chunk_views_from_confirmed(confirmed, reset_missing=False)

    @_requires_unlock
    def resume_staged(self, manifest_path: str) -> Result:
        """Continue an archive that was staged earlier (e.g. before the app was closed)."""
        if self._busy:
            return _fail("Wait for the current step to finish first.")
        manifest, path = resolve_staging_manifest(Path(manifest_path))
        self._reset_backup()
        self._load_manifest(manifest, path)
        self._step = "upload"
        self._stage_progress = 100.0
        self._log(f"Loaded staged archive {manifest.archive_filename} ({manifest.total_chunks} chunk(s)).", source="stage")
        self._push("backup")
        return _ok()

    @_requires_unlock
    def start_staging(self) -> Result:
        if self._busy or self._step != "source":
            return _fail("A backup is already in progress.")
        srcs = list(self._sources)
        if not srcs or any(not p.exists() for p in srcs):
            return _fail("Choose an existing file or folder first.")
        display_name = derive_multi_folder_display_name(srcs)
        not_ready = self._bw_ready()
        if not_ready:
            return not_ready
        bw = self._bw_client()
        self._config.private_title_mode = self._private_title
        self._config.save()
        self._busy = True
        self._step = "stage"
        self._stage_progress = 0.0
        self._stage_label = "Preparing"
        cancel_event = threading.Event()
        self._stage_cancel = cancel_event
        chunk_mb = self._config.chunk_size_mb
        self._log(
            f"Staging {display_name}…",
            source="stage",
            detail=f"Exec: 7z a -t7z -mhe=on -v{chunk_mb}m (password via stdin)",
        )
        self._push("backup")

        def on_status(msg: str) -> None:
            if msg.startswith("Pre-flight:"):
                self._stage_label = "Checking disk space"
            elif msg.startswith("Hashing: Computing Source SHA-256"):
                self._stage_label = "Calculating source hash"
            elif msg.startswith("Bitwarden:"):
                self._stage_label = "Creating Bitwarden entry"
            elif msg.startswith("7-Zip: Encrypting"):
                self._stage_label = "Encrypting"
            elif msg.startswith("7-Zip: Running integrity test"):
                self._stage_label = "Verifying archive"
            elif msg.startswith("Hashing: Computing SHA-256 checksums for staging chunks"):
                self._stage_label = "Calculating chunk hashes"
            self._log(msg, source="stage")
            self._push("backup")

        def on_progress(pct: int) -> None:
            self._stage_progress = float(max(0, min(100, pct)))
            self._push("backup")

        def work() -> None:
            try:
                manifest, manifest_path = prepare_and_stage(
                    srcs if len(srcs) > 1 else srcs[0],
                    self._config,
                    archive_name=self._archive_name or None,
                    private_title_mode=self._private_title,
                    bw_client=bw,
                    status_cb=on_status,
                    progress_cb=on_progress,
                    cancel_event=cancel_event,
                )
            except BaseException as exc:
                with self._lock:
                    self._busy = False
                    self._step = "source"
                    self._stage_progress = 0.0
                    self._stage_label = ""
                    self._stage_cancel = None
                self._push("backup")
                if isinstance(exc, OperationCancelledError):
                    self._log("Staging cancelled. Partial files and the Bitwarden entry were removed.", level="warn", source="stage")
                    self._toast("info", "Staging cancelled", "Nothing was kept; start again when ready.")
                    return
                raise
            with self._lock:
                self._stage_cancel = None
                self._load_manifest(manifest, manifest_path)
                self._busy = False
                self._step = "upload"
                self._stage_progress = 100.0
                self._stage_label = ""
            self._log(
                f"Staged {manifest.archive_filename}: {manifest.total_chunks} encrypted chunk(s), verified.",
                level="success",
                source="stage",
                detail=f"7z t verified, SHA-256 computed, manifest {manifest_path.name} in {manifest.staging_dir}",
            )
            self._toast("success", "Archive staged", f"{manifest.total_chunks} encrypted chunk(s) ready to upload.")
            self._push("backup")
            if self._auto_upload:
                self.start_upload()

        self._stage_thread = self._thread(work, "disbott-stage")
        return _ok()

    @_requires_unlock
    def cancel_staging(self) -> Result:
        """Stop the running encrypt/verify/hash job; partial files and the Bitwarden entry are rolled back."""
        ev = self._stage_cancel
        if ev is None or self._step != "stage":
            return _fail("No staging job is running.")
        if not ev.is_set():
            ev.set()
            self._stage_label = "Cancelling"
            self._log("Cancelling staging…", source="stage")
        self._push("backup")
        return _ok()

    def _on_upload_event(self, event: str, filename: str, idx: int, total: int) -> None:
        chunk = self._chunks.get(filename)
        if chunk is None:
            return
        state_map = {
            "file_start": ("uploading", 1.0),
            "file_pasted": ("uploading", 2.0),
            "file_uploading": ("uploading", 2.0),
            "file_sent": ("confirmed", 100.0),
        }
        if event in state_map:
            new_state, min_prog = state_map[event]
            chunk.state = new_state
            chunk.progress = 100.0 if new_state == "confirmed" else max(chunk.progress, min_prog)
            self._push("backup")

    def _on_upload_chunk_progress(self, filename: str, pct: float) -> None:
        chunk = self._chunks.get(filename)
        if chunk is None or chunk.state == "confirmed":
            return
        chunk.state = "uploading"
        chunk.progress = max(chunk.progress, min(99.0, max(0.0, float(pct))))
        self._push("backup")

    @_requires_unlock
    def start_upload(self, *, skip_uploaded: bool | None = None) -> Result:
        if self._server is not None or self._browser.is_running:
            return _fail("An upload is already running.")
        if self._verify_cancel is not None:
            return _fail("Wait for the content check to finish, or cancel it first.")
        if self._manifest is None or self._manifest_path is None or not self._manifest_path.is_file():
            return _fail("Nothing is staged. Encrypt a file or folder first.")
        target_url = self._config.resolved_discord_url()
        if not target_url:
            return _fail("Add your Discord forum link in Settings first.", needs="settings")
        safe_url = validate_discord_channel_url(target_url)
        bot_err = self._ensure_bot_running(wait_ready_s=15.0)
        if bot_err:
            return _fail(bot_err, needs="settings")
        manifest, manifest_path = self._manifest, self._manifest_path
        effective_skip = self._skip_uploaded if skip_uploaded is None else bool(skip_uploaded)
        # The manifest staged on this PC decides what the chunks must look like, not one from Discord.
        if self._with_store(lambda st: st.register_local_manifest(manifest)) == "conflict":
            return _fail(
                f"A different backup named '{manifest.archive_name}' was already uploaded. "
                "Encrypt the source again so it gets a unique archive name, then upload that."
            )

        def on_progress(pct: float) -> None:
            self._upload_progress = pct
            self._push("backup")

        server = LocalUploadServer(
            manifest,
            manifest_path,
            bot_data_dir=self._config.resolved_bot_data_dir(),
            skip_uploaded=effective_skip,
            status_cb=lambda m: self._log(m, source="upload"),
            progress_cb=on_progress,
            event_cb=self._on_upload_event,
            chunk_progress_cb=self._on_upload_chunk_progress,
            bot_active_fn=lambda: self._bot.state == "RUNNING",
        )
        port = server.start()
        self._server = server
        self._busy = True
        for c in self._chunks.values():
            if not effective_skip or c.state != "confirmed":
                c.state, c.progress = "staged", 0.0
        total_bytes = sum(max(1, c.size) for c in self._chunks.values())
        confirmed_bytes = sum(max(1, c.size) for c in self._chunks.values() if c.state == "confirmed")
        self._upload_progress = (
            (confirmed_bytes / total_bytes * 100.0) if (effective_skip and total_bytes > 0) else 0.0
        )
        self._log(
            f"Uploading {manifest.archive_filename} through Discord Web…",
            source="upload",
            detail=f"LocalUploadServer on 127.0.0.1:{port} -> {safe_url}",
        )
        self._push("backup", "health")

        def login_prompt(message: str) -> bool:
            return self._ask(
                "Sign in to Discord",
                f"{message}\n\nSign in to Discord in the browser window that opened, then choose Keep waiting.",
                confirm_label="Keep waiting",
                cancel_label="Cancel upload",
            )

        def work() -> None:
            err: str | None = None
            try:
                skip_browser = False
                if effective_skip and self._config.discord_bot_token and self._config.discord_channel_id:
                    self._log("Checking live Discord server for already-uploaded files…", source="upload")
                    try:
                        sync_res = sync_archive_with_discord(
                            manifest,
                            token=self._config.discord_bot_token,
                            channel_id=self._config.discord_channel_id,
                            guild_id=self._config.discord_guild_id,
                            bot_runner=self._bot,
                            state_file=self._config.resolved_bot_data_dir() / "tracker_state.json",
                            status_cb=lambda m: self._log(m, source="upload"),
                            trusted_ids=self._trusted_ids(),
                        )
                        server.staging_live_override = sync_res.staging_live
                        confirmed_cnt, total_cnt = self._sync_chunk_views_from_confirmed(
                            sync_res.confirmed_filenames,
                            reset_missing=True,
                        )
                        remaining_cnt = max(0, total_cnt - confirmed_cnt)
                        msg = (
                            f"Live Discord check: {confirmed_cnt}/{total_cnt} chunk(s) already live on server "
                            f"({remaining_cnt} remaining)."
                        )
                        if sync_res.removed_missing_count:
                            msg += f" Removed {sync_res.removed_missing_count} deleted chunk(s) from tracker."
                        self._log(msg, source="upload")
                        self._push("backup")
                        if sync_res.staging_live and total_cnt > 0 and confirmed_cnt == total_cnt:
                            self._log(
                                "All staged files are already live on Discord — skipping browser upload.",
                                level="success",
                                source="upload",
                            )
                            server.done_event.set()
                            skip_browser = True
                    except Exception as exc:
                        err_txt = scrub_text(str(exc))
                        _LOG.warning("Live Discord check failed (using local tracker): %s", err_txt)
                        self._log(
                            f"Live Discord check failed (using local tracker): {err_txt}",
                            level="warning",
                            source="upload",
                        )

                if not skip_browser and not server.done_event.is_set():
                    self._browser.run_upload(
                        server,
                        safe_url,
                        delay_ms=self._paste_delay_ms,
                        status_cb=lambda m: self._log(m, source="upload"),
                        login_prompt_cb=login_prompt,
                    )
                err = server.error_message
                if server.stopped_by_user and not err:
                    err = "Upload stopped."
            except DisbottError as exc:
                err = scrub_text(exc.message)
                _LOG.error("Upload failed (%s): %s", exc.code, err)
                self._log(scrub_text(exc.format_report()), level="error", source="upload")
            except Exception as exc:
                err = scrub_text(str(exc))
                _LOG.error("Browser upload failed: %s", err)
                self._log(f"Browser upload failed: {err}", level="error", source="upload")
            with self._lock:
                if self._server is server:
                    self._stop_upload()
                self._busy = False
                # The uploader skips chunks the tracker already confirmed, so "no error" means every chunk is on Discord.
                all_sent = not err
                if all_sent:
                    self._step = "verify"
                    self._upload_progress = 100.0
                    for c in self._chunks.values():
                        c.state, c.progress = "confirmed", 100.0
                else:
                    for c in self._chunks.values():
                        if c.state == "uploading":
                            c.state, c.progress = "failed", 0.0
            if err:
                self._toast("error", "Upload did not finish", err)
            elif all_sent:
                self._toast(
                    "success",
                    "Upload complete",
                    "Every chunk was posted. Verify the content on Discord to remove the local files.",
                )
            self._push("backup", "health", "archives")

        self._upload_thread = self._thread(work, "disbott-upload")
        return _ok()

    def _stop_upload(self) -> None:
        self._browser.stop()
        if self._server is not None:
            self._server.stop()
            self._server = None

    @_requires_unlock
    def stop_upload(self) -> Result:
        self._stop_upload()
        self._log("Stopped the Discord upload.", source="upload")
        self._push("backup", "health")
        return _ok()

    @_requires_unlock
    def restart_upload(self) -> Result:
        """Stop any active upload and restart from .staging.json and all .7z chunks."""
        if self._step != "upload" or self._manifest is None:
            return _fail("Nothing is staged to upload.")
        if self._busy or self._server is not None or self._browser.is_running:
            self._stop_upload()
            if self._upload_thread is not None and self._upload_thread.is_alive():
                self._upload_thread.join(timeout=5.0)
            if self._upload_thread is not None and self._upload_thread.is_alive():
                return _fail("Upload is still stopping; try again in a moment.")
        with self._lock:
            self._busy = False
            for c in self._chunks.values():
                c.state = "staged"
                c.progress = 0.0
            self._upload_progress = 0.0
        self._log("Restarting Discord upload from .staging.json…", source="upload")
        self._push("backup", "health")
        return self.start_upload(skip_uploaded=False)

    @_requires_unlock
    def verify_and_clean(self) -> Result:
        """Prove every chunk on Discord matches the local files, then delete the staging folder.

        This downloads the whole backup to hash it (audit H1), so it runs in the background, can be
        cancelled, and only ever starts when the user asks for it.
        """
        m = self._manifest
        if m is None:
            return _fail("Nothing is staged.")
        if self._busy:
            return _fail("Wait for the current step to finish first.")
        if not self._config.discord_bot_token or not self._config.discord_channel_id:
            return _fail("Add your forum link and bot token in Settings first.", needs="settings")
        store = self._tracker_store()
        index = store.build_index_manifest(m.archive_name) if store else None
        if index is None:
            return _fail(
                "The tracker bot hasn't recorded this archive yet. Start the bot (or run Scan Discord) and try again."
            )
        discord = DiscordRestClient(self._config.discord_bot_token)
        forum_id = self._config.discord_channel_id
        staging_root = self._config.resolved_staging_dir()
        # The check can outlast the idle lock, which forgets the vault key and stops the bot. Keep the
        # key so the result can still be saved, sealed as before.
        vault_key = vault.current_key()
        cancel_event = threading.Event()
        self._verify_cancel = cancel_event
        self._verify_progress = 0.0
        self._busy = True
        self._log(
            f"Downloading {m.total_chunks} chunk(s) from Discord to compare them with the local files…",
            source="stage",
        )
        self._push("backup")

        def on_progress(pct: float) -> None:
            if pct - self._verify_progress >= 0.5 or pct >= 100.0:
                self._verify_progress = pct
                self._push("backup")

        def on_proven(hashes: dict[int, str]) -> None:
            try:
                self._with_store(lambda st: st.record_proven_hashes(m.archive_name, hashes), vault_key=vault_key)
            except Exception as exc:  # bookkeeping only: the proof itself already succeeded
                self._log(f"Could not save the verified hashes: {scrub_text(str(exc))}", level="warning", source="stage")

        def work() -> None:
            removed: Path | None = None
            try:
                removed = cleanup_verified_staging(
                    index,
                    staging_root,
                    trusted_ids=self._trusted_ids(),
                    discord=discord,
                    forum_id=forum_id,
                    status_cb=lambda msg: self._log(msg, source="stage"),
                    progress_cb=on_progress,
                    cancel_event=cancel_event,
                    on_proven=on_proven,
                )
            except OperationCancelledError:
                self._log("Verification cancelled. The local files were kept.", level="warn", source="stage")
                self._toast("info", "Verification cancelled", "The local files were kept.")
            finally:
                with self._lock:
                    self._busy = False
                    self._verify_cancel = None
                    self._verify_progress = 0.0
                    if removed is not None and self._manifest is m:
                        self._reset_backup()
                self._push("backup", "archives")
            if removed is not None:
                self._log(
                    f"Every chunk on Discord matches; removed {removed.name}.",
                    level="success",
                    source="stage",
                    detail=f"Removed {removed}",
                )
                self._toast("success", "Backup finished", f"{m.original_name} is safely on Discord.")

        self._verify_thread = self._thread(work, "disbott-verify")
        return _ok()

    @_requires_unlock
    def cancel_verify(self) -> Result:
        """Stop the running content check; the local files stay."""
        ev = self._verify_cancel
        if ev is None:
            return _fail("No verification is running.")
        ev.set()
        self._push("backup")
        return _ok()

    def _with_store(self, fn: Callable[[ArchiveTrackerStore], Any], *, vault_key: bytes | None = None) -> Any:
        """Run ``fn`` on the tracker store: through the bot when it runs (single writer), else directly."""
        via_bot, result = self._bot.call_with_store(fn)
        if via_bot:
            return result
        state_file = self._config.resolved_bot_data_dir() / "tracker_state.json"
        return fn(ArchiveTrackerStore(state_file, vault_key=vault_key))

    @_requires_unlock
    def open_staging_folder(self) -> Result:
        target = Path(self._manifest.staging_dir) if self._manifest else self._config.resolved_staging_dir()
        target.mkdir(parents=True, exist_ok=True)
        self._open_path(target)
        return _ok()

    @_requires_unlock
    def copy_paste_script(self) -> Result:
        """Fallback: copy the DevTools console uploader for the running upload (auto-clears in 60 s).

        Advanced mode only (audit M5): pasting code into a browser console is how account-takeover
        scams work, so the normal path is the automated browser and this stays out of sight.
        """
        if self._config.ui_mode != "advanced":
            return _fail("The console script is an Advanced-mode fallback. Turn on Advanced mode in Settings first.")
        if self._server is None:
            return _fail("Start an upload first; the script is tied to that upload.")
        script = self._server.build_paste_script(delay_ms=self._paste_delay_ms)
        if not clipboard.set_text(script):
            return _fail("Could not open the clipboard.")
        self._clear_clipboard_secret()
        self._clipboard_secret = script
        self._clipboard_timer = threading.Timer(_CLIPBOARD_CLEAR_S, self._clear_clipboard_secret)
        self._clipboard_timer.daemon = True
        self._clipboard_timer.start()
        self._log("Copied the console upload script (clears from the clipboard in 60 s).", source="upload")
        return _ok()

    def _clear_clipboard_secret(self) -> None:
        if self._clipboard_timer is not None:
            self._clipboard_timer.cancel()
            self._clipboard_timer = None
        if self._clipboard_secret:
            try:
                clipboard.clear_if_equals(self._clipboard_secret)
            except Exception:
                pass
            self._clipboard_secret = ""

    @_requires_unlock
    def open_discord_web(self) -> Result:
        if self._browser.is_running:
            return _fail("The Discord Web window is already open.")
        target = "https://discord.com/app"
        configured = self._config.resolved_discord_url()
        if configured:
            try:
                target = validate_discord_channel_url(configured)
            except DisbottError:
                pass
        self._log("Opening Discord Web…", detail=f"Opening Playwright Discord Web URL: {target}")
        self._thread(lambda: self._browser.open_interactive_session(target, status_cb=self._log), "disbott-discord-web")
        return _ok()

    # ================================================================== tracker bot & archives
    def _ensure_bot_running(self, *, wait_ready_s: float = 0.0) -> str | None:
        """Start the Discord Tracker Bot if configured and optionally wait until it is online."""
        if not self._config.discord_bot_token:
            return "Add your Discord bot token in Settings before uploading."
        if not self._config.discord_channel_id and not self._config.resolved_discord_url():
            return "Add your Discord forum link in Settings before uploading."
        if not self._bot.is_active:
            self._bot.start(
                self._config,
                status_cb=lambda m: self._log(m, source="bot"),
                state_cb=self._on_bot_state,
            )
            self._push("health")
        if wait_ready_s <= 0:
            return None
        deadline = time.monotonic() + wait_ready_s
        while time.monotonic() < deadline:
            state = self._bot.state
            if state == "RUNNING":
                return None
            if state == "STOPPED":
                return self._bot.last_error or "Tracker bot stopped unexpectedly."
            time.sleep(0.2)
        return self._bot.last_error or "Tracker bot did not connect to Discord in time."

    def _on_bot_state(self, state: str) -> None:
        self._push("health")
        if state == "RUNNING":
            self._push("archives")
        if state == "STOPPED" and self._bot.last_error:
            self._toast("error", "Tracker bot stopped", self._bot.last_error)

    @_requires_unlock
    def toggle_bot(self) -> Result:
        if self._bot.is_active:
            self._log("Closing the Discord gateway connection…", source="bot")

            def stop() -> None:
                if not self._bot.stop(timeout=8.0, status_cb=self._log, state_cb=self._on_bot_state):
                    self._log("Warning: bot gateway close timed out.", source="bot")
                self._push("health")

            self._thread(stop, "disbott-bot-stop")
            return _ok()
        if not self._config.discord_bot_token:
            return _fail("Add a Discord bot token in Settings first.", needs="settings")
        self._bot.start(self._config, status_cb=self._log, state_cb=self._on_bot_state)
        self._log("Connecting to the Discord gateway…", source="bot")
        self._push("health")
        return _ok()

    @_requires_unlock
    def refresh_archives(self) -> Result:
        self._push("archives")
        return _ok()

    @_requires_unlock
    def scan(self) -> Result:
        token = self._config.discord_bot_token
        cid = self._config.discord_channel_id
        if not token or not cid:
            return _fail("Add your forum link and bot token in Settings first.", needs="settings")
        self._log(
            "Scanning the Discord forum for backups…",
            source="bot",
            detail=f"REST scan of channel={cid}, guild={self._config.discord_guild_id or 'auto'}",
        )

        def work() -> None:
            res = scan_discord_channel(
                token,
                cid,
                self._config.discord_guild_id,
                bot_runner=self._bot,
                state_file=self._config.resolved_bot_data_dir() / "tracker_state.json",
                status_cb=self._log,
                trusted_ids=self._trusted_ids(),
            )
            if res.untrusted_messages:
                self._log(
                    f"Warning: ignored {res.untrusted_messages} message(s) with backup files from users who are not "
                    "trusted uploaders.",
                    source="bot",
                )
            for name in res.conflicts:
                self._log(
                    f"Warning: '{name}' on Discord is a different backup than the one tracked under that name; skipped its manifest.",
                    source="bot",
                )
            self._log(
                f"Scan complete: {res.scanned_messages} message(s), updated {len(res.touched)} archive(s).",
                level="success",
                source="bot",
            )
            self._toast("success", "Scan complete", f"Updated {len(res.touched)} archive(s).")
            self._push("archives")

            if res.missing_thread_archives:
                names = sorted(res.missing_thread_archives)
                bullet_list = "\n".join(f"• {n}" for n in names[:10])
                extra = f"\n…and {len(names) - 10} more" if len(names) > 10 else ""
                confirmed = self._ask(
                    "Deleted Discord post(s) detected",
                    f"The Discord thread/post for these tracked backups no longer exists:\n{bullet_list}{extra}\n\n"
                    "Delete these entries from Disbott's local tracker?",
                    confirm_label="Delete entries",
                    cancel_label="Keep entries",
                )
                if confirmed:
                    def _delete_missing(store: ArchiveTrackerStore) -> int:
                        removed_cnt = 0
                        for n in names:
                            if store.delete_archive(n) is not None:
                                removed_cnt += 1
                        return removed_cnt

                    via_bot, cnt = self._bot.call_with_store(_delete_missing)
                    if not via_bot:
                        st = self._tracker_store()
                        cnt = _delete_missing(st) if st is not None else 0
                    self._log(f"Removed {cnt or 0} deleted-thread archive entry(s) from tracker.", source="bot")
                    self._toast("info", "Tracker cleaned", f"Removed {cnt or 0} missing-thread entry(s).")
                    self._push("archives", "backup")

            if res.partially_deleted:
                items = []
                for item in res.partially_deleted:
                    enriched = dict(item)
                    enriched["hasLocalStaging"] = self._find_local_staging_manifest(str(item["name"])) is not None
                    items.append(enriched)
                self._scan_reconcile = items
                self._push("scanReconcile")
            elif self._scan_reconcile:
                self._scan_reconcile = []
                self._push("scanReconcile")

        self._thread(work, "disbott-scan")
        return _ok()

    def _export_index(self, name: str) -> Path:
        store = self._tracker_store()
        if store is None:
            raise DisbottError("No archives are tracked yet. Upload a backup or run Scan Discord first.")
        out = store.export_index_file(name, self._config.resolved_bot_data_dir() / "indexes")
        if out is None:
            raise DisbottError(f"No tracked archive named '{name}'.")
        return out

    @_requires_unlock
    def export_index(self, name: str) -> Result:
        out = self._export_index(name)
        self._log(f"Exported {out.name}.", level="success", source="bot", detail=f"Exported index manifest to {out}")
        self._toast("success", "Index exported", out.name)
        return _ok(path=str(out))

    @_requires_unlock
    def delete_archive(self, name: str) -> Result:
        if self._busy and self._manifest and self._manifest.archive_name.lower() == name.lower():
            return _fail("Cannot delete an archive while an upload or staging job is active for it.")

        def _delete(store: ArchiveTrackerStore) -> Any:
            return store.delete_archive(name)

        via_bot, removed = self._bot.call_with_store(_delete)
        if not via_bot:
            store = self._tracker_store()
            removed = store.delete_archive(name) if store is not None else None
        if removed is None:
            return _fail(f"No tracked archive named '{name}'.")

        self._push("archives", "backup")
        self._log(
            f"Removed '{removed.archive_name}' from tracker.",
            level="info",
            source="bot",
            detail="Deleted local tracker entry (Discord messages and Bitwarden items are untouched).",
        )
        self._toast("info", "Archive removed from tracker", removed.archive_name)
        return _ok()

    def _find_local_staging_manifest(self, name: str) -> Path | None:
        staging_root = self._config.resolved_staging_dir()
        if not staging_root.is_dir():
            return None
        direct = staging_root / name / f"{name}.staging.json"
        if direct.is_file():
            return direct
        target_norm = re.sub(r"[^a-z0-9._-]+", "", name.lower())
        for child in staging_root.iterdir():
            if not child.is_dir():
                continue
            for cand in child.glob("*.staging.json"):
                stem = cand.name[: -len(".staging.json")]
                if re.sub(r"[^a-z0-9._-]+", "", stem.lower()) == target_norm:
                    return cand
        return None

    def _drop_scan_reconcile(self, name: str) -> None:
        self._scan_reconcile = [item for item in self._scan_reconcile if item.get("name") != name]
        self._push("scanReconcile")

    @_requires_unlock
    def dismiss_scan_reconcile(self, name: str) -> Result:
        self._drop_scan_reconcile(name)
        return _ok()

    @_requires_unlock
    def reupload_missing_archive(self, name: str) -> Result:
        self._drop_scan_reconcile(name)
        manifest_path = self._find_local_staging_manifest(name)
        if manifest_path is None:
            return _fail(
                f"Local staging files for '{name}' were already cleaned up; re-stage the source to re-upload."
            )
        res = self.resume_staged(str(manifest_path))
        if not res.get("ok"):
            return res
        return self.start_upload(skip_uploaded=True)

    @_requires_unlock
    def purge_archive_everywhere(self, name: str) -> Result:
        """Delete an archive's chunk messages and forum post on Discord, then its tracker entry.

        The message and thread IDs come from tracker state, which other forum members could once
        influence (audit H1), so every target is re-checked on Discord before deleting (audit N2):
        a message is deleted only if a trusted uploader posted it, it still holds the recorded file,
        and it sits in a thread of the configured forum; the thread only if it belongs to that forum,
        a trusted uploader started it and nobody else (apart from this bot) has posted in it. A network
        error stops the whole purge. The page is asked to confirm with the real counts.
        """
        self._drop_scan_reconcile(name)
        token = self._config.discord_bot_token
        if not token:
            return _fail("Bot token is not configured.", needs="settings")
        forum_id = str(self._config.discord_channel_id or "")
        if not forum_id:
            return _fail("Add your Discord forum link in Settings first.", needs="settings")

        store = self._tracker_store()
        entry = store.get_archive(name) if store is not None else None
        if entry is None:
            return _fail(f"No tracked archive named '{name}'.")
        trusted = self._trusted_ids()
        if not trusted:
            return _fail(NO_TRUSTED_UPLOADERS_HINT, needs="settings")

        records = [
            dict(rec)
            for rec in entry.recorded_chunks.values()
            if rec.get("channel_id") and rec.get("message_id")
        ]
        thread_id = str(entry.channel_id or "")

        def work() -> None:
            dc = DiscordRestClient(token)
            thread_ok: dict[str, bool] = {}

            def in_forum(cid: str) -> bool:
                if cid not in thread_ok:
                    try:
                        ch = dc.verify_channel_access(cid)
                        thread_ok[cid] = cid != forum_id and str(ch.get("parent_id") or "") == forum_id
                    except DiscordNotFoundError:
                        thread_ok[cid] = False
                return thread_ok[cid]

            to_delete: list[tuple[str, str]] = []
            skipped = 0
            for rec in records:
                cid, mid = str(rec["channel_id"]), str(rec["message_id"])
                if rec.get("author_id") and str(rec["author_id"]) not in trusted:
                    skipped += 1
                    continue
                if not in_forum(cid):
                    skipped += 1
                    continue
                try:
                    msg = dc.get_message(cid, mid)
                except DiscordNotFoundError:
                    continue  # already gone: nothing to delete
                author = rest_message_author_id(msg)
                names = {_normalize_archive_key(str(a.get("filename", ""))) for a in msg.get("attachments", [])}
                if author not in trusted or _normalize_archive_key(str(rec.get("filename", ""))) not in names:
                    skipped += 1
                    continue
                to_delete.append((cid, mid))

            delete_thread = False
            if thread_id and thread_id != forum_id:
                try:
                    th = dc.verify_channel_access(thread_id)
                    delete_thread = (
                        str(th.get("parent_id") or "") == forum_id
                        and str(th.get("owner_id") or "") in trusted
                        and self._only_ours(dc, thread_id, trusted)
                    )
                    if not delete_thread:
                        skipped += 1
                except DiscordNotFoundError:
                    delete_thread = False

            summary = f"{len(to_delete)} file message(s)" + (" and the forum post" if delete_thread else "")
            if skipped:
                summary += f". {skipped} item(s) will be left alone (other people's posts, or outside your forum)"
            if not self._ask(
                "Delete this backup from Discord?",
                f"This deletes {summary}, then removes '{name}' from Disbott's tracker. This cannot be undone.",
                confirm_label="Delete",
                cancel_label="Cancel",
            ):
                self._log(f"Cancelled deleting '{name}' from Discord.", source="bot")
                return

            deleted_msgs = failed = 0
            for cid, mid in to_delete:
                try:
                    if dc.delete_message(cid, mid):
                        deleted_msgs += 1
                except Exception as exc:
                    failed += 1
                    self._log(f"Could not delete message {mid} in {cid}: {scrub_text(str(exc))}", level="warning", source="bot")

            deleted_thread = False
            if delete_thread and not failed:
                try:
                    deleted_thread = dc.delete_channel_or_thread(thread_id)
                except Exception as exc:
                    failed += 1
                    self._log(f"Could not delete thread {thread_id}: {scrub_text(str(exc))}", level="warning", source="bot")

            if failed:
                # Keep the entry: it is the only record of where the remaining files are.
                self._toast("error", "Backup not fully deleted", f"{failed} item(s) could not be deleted. Try again.")
                return

            via_bot, _ = self._bot.call_with_store(lambda st: st.delete_archive(name))
            if not via_bot:
                st = self._tracker_store()
                if st is not None:
                    st.delete_archive(name)

            self._push("archives", "backup")
            self._log(
                f"Deleted '{name}' ({deleted_msgs} file(s), thread={'yes' if deleted_thread else 'skipped'}, "
                f"tracker entry; {skipped} item(s) left alone).",
                level="success",
                source="bot",
            )
            self._toast("info", "Backup deleted", f"Removed '{name}' from Discord and tracker.")

        self._thread(work, "disbott-purge-archive")
        return _ok()

    @staticmethod
    def _only_ours(dc: DiscordRestClient, thread_id: str, trusted: frozenset[str]) -> bool:
        """True when every message in the thread is from a trusted uploader or this bot."""
        bot_id = str(dc.get_bot_user().get("id") or "")
        seen = 0
        for msg in dc.iter_channel_messages(thread_id, max_messages=_MAX_PURGE_THREAD_MESSAGES):
            seen += 1
            if str((msg.get("author") or {}).get("id") or "") != bot_id and rest_message_author_id(msg) not in trusted:
                return False
        return seen < _MAX_PURGE_THREAD_MESSAGES  # too long to check completely: leave it alone

    @_requires_unlock
    def open_thread(self, name: str) -> Result:
        for a in self._archives_state():
            if a["name"] == name and a["threadUrl"]:
                return self.open_external(a["threadUrl"])
        return _fail("This archive has no Discord thread recorded.")

    @_requires_unlock
    def open_external(self, url: str) -> Result:
        """Open a Discord link in the system browser (anything else is refused)."""
        cleaned = str(url or "").strip()
        if cleaned != DISCORD_DEV_PORTAL_URL:
            try:
                cleaned = validate_discord_permalink_url(cleaned)
            except DisbottError:
                return _fail("Refusing to open a non-Discord link.")
        webbrowser.open(cleaned)
        return _ok()

    # ================================================================== restore
    def _set_index(self, index: IndexManifest, path: Path | None) -> None:
        self._index = index
        self._index_path = path
        self._restore_phase = "idle"
        self._restore_progress = 0.0
        self._restore_final = None
        self._restore_label = ""

    @_requires_unlock
    def select_restore(self, name: str) -> Result:
        """Pick a tracked archive for restore (exports its .index.json first)."""
        if self._restore_busy:
            return _fail("A restore is already running.")
        path = self._export_index(name)
        self._set_index(IndexManifest.load(path), path)
        self._log(f"Loaded {path.name} for restore.", source="restore", detail=f"Loaded {path}")
        self._push("restore")
        return _ok()

    @_requires_unlock
    def import_index(self) -> Result:
        if self._restore_busy:
            return _fail("A restore is already running.")
        chosen = self._dialogs.pick_file("Choose an .index.json file", ("Disbott index (*.index.json;*.json)",))
        if not chosen:
            return _ok(cancelled=True)
        path = Path(chosen)
        self._set_index(IndexManifest.load(path), path)
        self._log(f"Loaded {path.name} for restore.", source="restore", detail=f"Loaded {path}")
        self._push("restore")
        return _ok()

    @_requires_unlock
    def latest_index(self) -> Result:
        if self._restore_busy:
            return _fail("A restore is already running.")
        indexes = self._config.resolved_bot_data_dir() / "indexes"
        candidates = sorted(indexes.glob("*.index.json"), key=lambda p: p.stat().st_mtime, reverse=True) if indexes.is_dir() else []
        if not candidates:
            return _fail("No exported index files yet. Pick a backup from Archives instead.")
        self._set_index(IndexManifest.load(candidates[0]), candidates[0])
        self._push("restore")
        return _ok()

    @_requires_unlock
    def pick_restore_dir(self) -> Result:
        chosen = self._dialogs.pick_folder("Choose where to restore files")
        if chosen:
            self._restore_dir = chosen
            self._push("restore")
        return _ok()

    @_requires_unlock
    def set_restore_dir(self, path: str) -> Result:
        self._restore_dir = str(path).strip()
        self._push("restore")
        return _ok()

    @_requires_unlock
    def open_restore_folder(self) -> Result:
        target = Path(self._restore_final or self._restore_dir or self._config.resolved_restore_dir())
        target.mkdir(parents=True, exist_ok=True)
        self._open_path(target)
        return _ok()

    @_requires_unlock
    def start_restore(self) -> Result:
        if self._restore_busy:
            return _fail("A restore is already running.")
        if self._index_path is None or not self._index_path.is_file():
            return _fail("Pick a backup to restore first.")
        not_ready = self._bw_ready()
        if not_ready:
            return not_ready
        bw = self._bw_client()
        idx_path = self._index_path
        out_dir = Path(self._restore_dir) if self._restore_dir else None
        self._restore_busy = True
        self._restore_phase = "links"
        self._restore_progress = 0.0
        self._restore_final = None
        self._restore_label = "Refreshing Discord links"
        cancel_event = threading.Event()
        self._restore_cancel = cancel_event
        self._push("restore")

        def on_overall(phase: str, pct: float, label: str) -> None:
            self._restore_phase = phase  # type: ignore[assignment]
            self._restore_progress = pct
            self._restore_label = "Cancelling" if cancel_event.is_set() else label
            self._push("restore")

        def work() -> None:
            try:
                final_dir = retrieve_and_restore(
                    idx_path,
                    self._config,
                    output_dir=out_dir,
                    bw_client=bw,
                    status_cb=lambda m: self._log(m, source="restore"),
                    overall_progress_cb=on_overall,
                    cancel_event=cancel_event,
                )
            except BaseException as exc:
                self._restore_busy = False
                self._restore_phase = "idle"
                self._restore_label = ""
                self._restore_cancel = None
                self._push("restore")
                if isinstance(exc, OperationCancelledError):
                    self._log(
                        "Restore cancelled. Downloaded chunks are kept, so starting again resumes.",
                        level="warn",
                        source="restore",
                    )
                    self._toast("info", "Restore cancelled", "Downloaded chunks are kept for resuming.")
                    return
                raise
            self._restore_cancel = None
            self._restore_busy = False
            self._restore_phase = "done"
            self._restore_progress = 100.0
            self._restore_final = str(final_dir)
            self._restore_label = ""
            self._log(f"Restored to {final_dir}.", level="success", source="restore")
            self._toast("success", "Restore complete", str(final_dir))
            self._push("restore")

        self._restore_thread = self._thread(work, "disbott-restore")
        return _ok()

    @_requires_unlock
    def cancel_restore(self) -> Result:
        """Stop the running restore at the next checkpoint (kills 7-Zip); downloads stay resumable."""
        ev = self._restore_cancel
        if ev is None or not self._restore_busy:
            return _fail("No restore is running.")
        if not ev.is_set():
            ev.set()
            self._restore_label = "Cancelling"
            self._log("Cancelling restore…", source="restore")
        self._push("restore")
        return _ok()

    # ================================================================== settings
    @_requires_unlock
    def update_settings(self, patch: dict[str, Any]) -> Result:
        """Validate and save a partial settings change (the page saves on every edit)."""
        c = self._config
        errors: list[str] = []

        def as_int(key: str, lo: int, hi: int, label: str) -> int | None:
            try:
                val = int(patch[key])
            except (TypeError, ValueError):
                errors.append(f"{label} must be a whole number.")
                return None
            if not lo <= val <= hi:
                errors.append(f"{label} must be between {lo} and {hi}.")
                return None
            return val

        if "chunkSizeMb" in patch and (v := as_int("chunkSizeMb", 1, 1000, "Chunk size")) is not None:
            c.chunk_size_mb = v
        if "passwordLength" in patch and (v := as_int("passwordLength", 12, 128, "Password length")) is not None:
            c.password_length = v
        if "idleLockMin" in patch and (v := as_int("idleLockMin", 1, 1440, "Auto-lock minutes")) is not None:
            c.idle_lock_minutes = v
        if "pasteDelayMs" in patch and (v := as_int("pasteDelayMs", 200, 60000, "Paste delay")) is not None:
            self._paste_delay_ms = v
        if "bitwardenItemFormat" in patch:
            c.bitwarden_item_format = str(patch["bitwardenItemFormat"]).strip() or DEFAULT_BITWARDEN_ITEM_FORMAT
        for key, attr in (("stagingDir", "staging_dir"), ("restoreDir", "restore_dir")):
            if key in patch:
                setattr(c, attr, str(patch[key]).strip() or ("staging" if key == "stagingDir" else "restore"))
        if "sevenZipPath" in patch or "bitwardenPath" in patch:
            # These binaries receive archive passwords and BW_SESSION: changing them needs the app
            # password again (set_program_path), not a plain settings save (audit M2).
            errors.append("Program paths are changed with your app password (Settings -> Programs).")
        if "trustedUploaderIds" in patch:
            try:
                c.trusted_uploader_ids = parse_user_ids(patch["trustedUploaderIds"])
                self._owner_ids_cache = frozenset()
            except ValueError as exc:
                errors.append(str(exc))
        for key, attr in (("lockOnMinimize", "lock_on_minimize"), ("lockOnSessionLock", "lock_on_session_lock"), ("privateTitleDefault", "private_title_mode")):
            if key in patch:
                setattr(c, attr, bool(patch[key]))
        if "skipUploaded" in patch:
            self._skip_uploaded = bool(patch["skipUploaded"])
        if "forumLink" in patch:
            raw = str(patch["forumLink"]).strip()
            c.discord_channel_url = raw
            if raw:
                details = parse_discord_url_details(raw)
                if details is None:
                    errors.append("That isn't a Discord channel link (https://discord.com/channels/<server>/<forum>).")
                else:
                    guild_id, channel_id, _thread = details
                    if guild_id:
                        c.discord_guild_id = guild_id
                    if channel_id != c.discord_channel_id:
                        self._forum_name = None
                    c.discord_channel_id = channel_id
        for key, attr in (("guildId", "discord_guild_id"), ("channelId", "discord_channel_id")):
            if key in patch:
                setattr(c, attr, str(patch[key]).strip())

        if any(k in patch for k in ("idleLockMin", "lockOnMinimize", "lockOnSessionLock")):
            rec = self._auth.load_record()
            if rec is not None:
                rec.idle_lock_minutes = c.idle_lock_minutes
                rec.lock_on_minimize = c.lock_on_minimize
                rec.lock_on_session_lock = c.lock_on_session_lock
                self._auth.save_record(rec)
        c.save()
        self._push("settings", "health", "backup")
        return _fail(" ".join(errors)) if errors else _ok()

    @_requires_unlock
    def set_program_path(self, kind: str, path: str, password: str, approve: bool = False) -> Result:
        """Change the 7-Zip or Bitwarden CLI path after re-checking the app password (audit M2).

        A program that is not signed by its publisher is refused with ``needsApproval`` unless
        ``approve`` is set, which allows exactly this file. An empty path means automatic detection;
        with ``approve`` it approves the program found that way.
        """
        try:
            attr = {"sevenZipPath": "sevenzip_path", "bitwardenPath": "bw_path"}.get(str(kind))
            if attr is None:
                return _fail("Unknown program setting.")
            if not self._auth.verify_password(str(password or "")):
                rem = self._auth.remaining_lockout_seconds()
                return _fail(f"Too many failed attempts. Try again in {rem}s." if rem else "Incorrect app password.")
            cleaned = str(path or "").strip()
            if cleaned:
                candidate = Path(cleaned)
                if not candidate.is_absolute() or not candidate.is_file():
                    return _fail("Choose the program file itself (a full path to an existing .exe).")
                if not is_trusted_program_location(candidate, self._config.base_dir):
                    return _fail(
                        "That program is not in a standard install folder (Program Files, "
                        "%LOCALAPPDATA%\\Programs, WinGet, npm, or Disbott's tools folder). "
                        "Install it there, or copy it into Disbott's tools folder."
                    )
            program = signatures.SEVENZIP if attr == "sevenzip_path" else signatures.BITWARDEN
            target = Path(cleaned) if cleaned else None
            if target is None and approve:
                target = replace(self._config, **{attr: ""}).find_program(program)
            if target is not None:
                trust = signatures.check_program(program, target, approvals=self._config.approved_programs())
                if trust.needs_approval and approve is True:
                    self._config.approve_program(program, target)
                    self._log(f"Approved {target} although it is not signed by its publisher.", level="warn")
                elif not trust.allowed:
                    return _fail(trust.note, needsApproval=trust.needs_approval)
            setattr(self._config, attr, cleaned)
            if attr == "bw_path":
                self._bw = None
            self._config.save()
        except DisbottError as exc:
            return _fail(exc.message)
        finally:
            password = ""
        label = "7-Zip" if kind == "sevenZipPath" else "Bitwarden CLI"
        self._log(f"{label} path {'set to ' + cleaned if cleaned else 'reset to automatic detection'}.", level="warn" if cleaned else "info")
        self._push("settings", "health")
        return _ok()

    @_requires_unlock
    def detect_trusted_uploader(self) -> Result:
        """Look up the bot application's owner on Discord (the default trusted uploader)."""
        token = self._config.discord_bot_token
        if not token:
            return _fail("Add a bot token first.")
        ids = sorted(owner_ids_from_application(DiscordRestClient(token).get_current_application()))
        if not ids:
            return _fail("Discord did not return an owner for this bot application.")
        self._owner_ids_cache = frozenset(ids)
        self._push("settings")
        return _ok(ids=ids)

    @_requires_unlock
    def set_bot_token(self, token: str) -> Result:
        """Store a new bot token (DPAPI-encrypted in config.json)."""
        cleaned = str(token).strip()
        token = ""
        if not cleaned:
            return _fail("Paste a bot token first.")
        self._config.discord_bot_token = cleaned
        self._config.save()
        self._log("Saved the bot token (encrypted with Windows DPAPI).", level="success")
        self._push("settings")
        return _ok()

    @_requires_unlock
    def verify_forum(self) -> Result:
        token = self._config.discord_bot_token
        cid = self._config.discord_channel_id
        if not token or not cid:
            return _fail("Add both a forum link and a bot token first.")

        def work() -> None:
            ch = DiscordRestClient(token).verify_forum_channel_access(cid)
            ch_type = ch.get("type")
            name = str(ch.get("name", cid))
            if ch_type is not None and int(ch_type) not in (15, 16):
                self._log(f"[FAIL] #{name} is not a Forum channel (type {ch_type}).", level="error")
                self._toast("error", "Not a forum channel", f"#{name} must be a Forum channel.")
                return
            self._forum_name = name
            self._log(f"[PASS] Verified forum #{name}.", level="success", detail=f"Verified Forum #{name} (ID={ch.get('id', cid)})")
            self._toast("success", "Forum verified", f"#{name}")
            self._push("health")

        self._thread(work, "disbott-verify-forum")
        return _ok()

    @_requires_unlock
    def discover_channels(self) -> Result:
        """List the servers and forum channels the bot can see (for the channel picker)."""
        token = self._config.discord_bot_token
        if not token:
            return _fail("Add a bot token first.")
        info = DiscordRestClient(token).discover_servers_and_channels(forum_only=True)
        return _ok(
            botName=info.get("bot_username"),
            inviteUrl=info.get("invite_url"),
            guilds=[
                {
                    "id": str(g["id"]),
                    "name": g["name"],
                    "channels": [
                        {"id": str(ch["id"]), "name": ch["name"], "category": ch.get("category") or ""}
                        for ch in g.get("channels", [])
                    ],
                }
                for g in info.get("guilds", [])
            ],
        )

    @_requires_unlock
    def select_channel(self, guild_id: str, channel_id: str, channel_name: str = "") -> Result:
        res = self.update_settings({"forumLink": f"https://discord.com/channels/{guild_id}/{channel_id}"})
        if res.get("ok"):
            self._forum_name = channel_name or None
            self._log(f"Using forum #{channel_name or channel_id}.", detail=f"Guild={guild_id}, Channel={channel_id}")
            self._push("health")
        return res

    @_requires_unlock
    def bot_invite(self) -> Result:
        token = self._config.discord_bot_token
        if not token:
            return _fail("Add a bot token first.")
        info = DiscordRestClient(token).discover_servers_and_channels()
        url = info.get("invite_url")
        if not url:
            return _fail("Discord did not return an application ID for this token.")
        webbrowser.open(url)
        self._log(f"Opened the invite link for {info.get('bot_username')}.")
        return _ok()

    def get_guide(self, kind: str) -> Result:
        if kind == "paste":
            return _ok(title="Console upload script", text=CONSOLE_PASTE_GUIDE.strip())
        return _ok(title="Bot setup guide", text=BOT_SETUP_GUIDE.strip(), portalUrl=DISCORD_DEV_PORTAL_URL)

    def bitwarden_preview(self, template: str) -> str:
        return format_bitwarden_item_name(
            template,
            original_name="Vacation Videos",
            encrypted_name="Vacation_Videos.7z",
            archive_name="Vacation_Videos",
            size_bytes=3 * 1024**3,
        )

    @_requires_unlock
    def change_password(self, current: str, new: str, confirm: str) -> Result:
        try:
            if new != confirm:
                return _fail("The new passwords don't match.")
            self._auth.change_password(current, new)
        except DisbottError as exc:
            return _fail(exc.message)
        finally:
            current = new = confirm = ""
        self._log("App password updated.", level="success")
        return _ok()

    @_requires_unlock
    def run_preflight(self) -> Result:
        results = run_preflight_checks(
            self._config,
            bw_client=self._bw,
            require_discord=bool(self._config.discord_bot_token),
        )
        for r in results:
            self._log(f"[{'PASS' if r.passed else 'FAIL'}] {r.name}: {r.summary}")
        return _ok(
            results=[
                {"name": r.name, "passed": r.passed, "summary": r.summary, "remediation": r.remediation}
                for r in results
            ]
        )

    @_requires_unlock
    def browse(self, kind: str) -> Result:
        """Native picker for a Settings path; saves it and returns the chosen path."""
        if kind in ("stagingDir", "restoreDir"):
            chosen = self._dialogs.pick_folder("Choose a folder")
        elif kind in ("sevenZipPath", "bitwardenPath"):
            chosen = self._dialogs.pick_file("Locate the program", ("Programs (*.exe;*.cmd;*.bat)",))
            if not chosen:
                return _ok(cancelled=True)
            # Not saved here: the page confirms with the app password via set_program_path().
            return _ok(path=chosen, needsPassword=True)
        else:
            return _fail("Unknown setting.")
        if not chosen:
            return _ok(cancelled=True)
        res = self.update_settings({kind: chosen})
        return {**res, "path": chosen}
