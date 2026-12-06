"""Single-instance lock and graceful asyncio thread runner for DisbottTrackerBot."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
from pathlib import Path
import threading
from typing import TYPE_CHECKING, Any, Callable, TypeVar

from ..config import AppConfig
from ..exceptions import DiscordAuthError, DisbottError
from ..logging_utils import scrub_text

if TYPE_CHECKING:
    from .discord_bot import DisbottTrackerBot

_LOG = logging.getLogger("disbott.bot.runner")
_R = TypeVar("_R")


def is_pid_alive(pid: int) -> bool:
    """Return True if an OS process with `pid` is currently alive."""
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        SYNCHRONIZE = 0x00100000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class BotProcessLock:
    """PID file lock preventing concurrent GUI and CLI tracker bot instances."""

    _local_lock = threading.Lock()
    _active_paths: set[Path] = set()

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path.resolve()
        self._acquired = False

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self._local_lock:
            if self.lock_path in self._active_paths:
                raise DisbottError(
                    f"Another Discord Tracker Bot instance is already running in this process (PID {os.getpid()}).",
                    code="ERR_BOT_ALREADY_RUNNING",
                    remediation="Stop the existing bot instance before starting a new one.",
                )
            if self.lock_path.exists():
                try:
                    existing_pid = int(self.lock_path.read_text(encoding="utf-8").strip())
                except Exception:
                    existing_pid = 0
                if existing_pid and existing_pid != os.getpid() and is_pid_alive(existing_pid):
                    raise DisbottError(
                        f"Another Discord Tracker Bot instance is already running (PID {existing_pid}).",
                        code="ERR_BOT_ALREADY_RUNNING",
                        remediation="Stop the existing bot process before starting a new one.",
                    )
            self.lock_path.write_text(str(os.getpid()), encoding="utf-8")
            self._active_paths.add(self.lock_path)
            self._acquired = True

    def release(self) -> None:
        if not self._acquired:
            return
        with self._local_lock:
            self._active_paths.discard(self.lock_path)
            try:
                if self.lock_path.exists():
                    txt = self.lock_path.read_text(encoding="utf-8").strip()
                    if txt == str(os.getpid()):
                        self.lock_path.unlink(missing_ok=True)
            except Exception:
                pass
            self._acquired = False


class _CallbackLogHandler(logging.Handler):
    """Forwards disbott.bot log lines into the GUI log box."""

    def __init__(self, callback: Callable[[str], None]) -> None:
        super().__init__(level=logging.INFO)
        self.callback = callback
        self.setFormatter(logging.Formatter("[Bot] %(levelname)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.callback(scrub_text(self.format(record)))
        except Exception:
            pass


class BotRunner:
    """Runs DisbottTrackerBot inside a dedicated asyncio daemon thread with graceful close."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = "STOPPED"  # STOPPED | STARTING | RUNNING | STOPPING
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: DisbottTrackerBot | None = None
        self._stop_requested = threading.Event()
        self._pid_lock: BotProcessLock | None = None
        self.last_error: str | None = None

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def is_active(self) -> bool:
        return self.state in ("STARTING", "RUNNING", "STOPPING")

    def call_with_store(self, fn: Callable[[Any], _R], *, timeout: float = 120.0) -> tuple[bool, _R | None]:
        """Run fn(store) on the running bot's event loop under its lock.

        The bot keeps tracker_state.json in memory and rewrites the whole file on every change,
        so other writers must go through it or their updates are overwritten. Returns
        (True, result) when the bot ran it, or (False, None) when no bot is running.
        """
        with self._lock:
            loop = self._loop
            client = self._client
        store = getattr(client, "store", None)
        bot_lock = getattr(client, "_lock", None)
        if loop is None or store is None or bot_lock is None or not loop.is_running():
            return False, None

        async def _job() -> _R:
            async with bot_lock:
                return fn(store)

        future = asyncio.run_coroutine_threadsafe(_job(), loop)
        return True, future.result(timeout=timeout)

    def _set_state(
        self,
        new_state: str,
        state_cb: Callable[[str], None] | None,
    ) -> None:
        with self._lock:
            self._state = new_state
        if state_cb is not None:
            try:
                state_cb(new_state)
            except Exception:
                pass

    def start(
        self,
        config: AppConfig,
        *,
        status_cb: Callable[[str], None] | None = None,
        state_cb: Callable[[str], None] | None = None,
        client_factory: Callable[[AppConfig], DisbottTrackerBot] | None = None,
    ) -> None:
        """Start the Discord Tracker Bot in a background asyncio thread."""
        if not config.discord_bot_token:
            raise DiscordAuthError(
                "Cannot start Discord Tracker Bot without a Bot Token.",
                remediation="Configure your Discord Bot Token in Settings first.",
            )

        with self._lock:
            if self._state in ("STARTING", "RUNNING", "STOPPING"):
                raise DisbottError(
                    f"Bot is already {self._state.lower()}.",
                    code="ERR_BOT_ALREADY_RUNNING",
                )
            self._state = "STARTING"
            self.last_error = None
            self._stop_requested.clear()

        pid_lock = BotProcessLock(config.resolved_bot_data_dir() / "bot.pid")
        try:
            pid_lock.acquire()
        except Exception:
            self._set_state("STOPPED", state_cb)
            raise
        self._pid_lock = pid_lock

        if state_cb is not None:
            state_cb("STARTING")

        def emit_status(msg: str) -> None:
            if status_cb is not None:
                try:
                    status_cb(msg)
                except Exception:
                    pass

        log_handler = _CallbackLogHandler(emit_status)
        bot_logger = logging.getLogger("disbott.bot")
        bot_logger.addHandler(log_handler)

        def _thread_main() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            client: DisbottTrackerBot | None = None

            try:
                import aiohttp
                import discord
                from .discord_bot import DisbottTrackerBot as _BotCls
            except ImportError as exc:
                self.last_error = (
                    f"Missing dependency ({exc}). Launch Disbott using .venv\\Scripts\\python.exe "
                    "or run .\\setup_tools.ps1."
                )
                emit_status(f"[Bot] ERROR: {self.last_error}")
                loop.close()
                bot_logger.removeHandler(log_handler)
                pid_lock.release()
                with self._lock:
                    self._thread = None
                self._set_state("STOPPED", state_cb)
                return

            async def _runner() -> None:
                nonlocal client
                factory = client_factory or (
                    lambda cfg: _BotCls(
                        cfg,
                        on_ready_cb=lambda msg: (
                            self._set_state("RUNNING", state_cb),
                            emit_status(msg),
                        ),
                    )
                )
                backoff_s = 2.0
                while not self._stop_requested.is_set():
                    client = factory(config)
                    with self._lock:
                        self._loop = loop
                        self._client = client

                    if self._stop_requested.is_set():
                        await client.close()
                        return

                    try:
                        async with client:
                            if self._stop_requested.is_set():
                                await client.close()
                                return
                            await client.start(config.discord_bot_token, reconnect=True)
                        return
                    except (discord.LoginFailure, discord.PrivilegedIntentsRequired):
                        raise
                    except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
                        if self._stop_requested.is_set():
                            return
                        self._set_state("STARTING", state_cb)
                        self.last_error = f"Cannot reach Discord ({exc}); retrying..."
                        emit_status(
                            f"[Bot] Network/DNS error connecting to discord.com ({exc}); "
                            f"retrying in {int(backoff_s)}s..."
                        )
                    except discord.HTTPException as exc:
                        if exc.status < 500 or self._stop_requested.is_set():
                            raise
                        self._set_state("STARTING", state_cb)
                        self.last_error = f"Discord API {exc.status}; retrying..."
                        emit_status(
                            f"[Bot] Discord HTTP {exc.status} ({exc}); retrying in {int(backoff_s)}s..."
                        )

                    for _ in range(int(backoff_s * 4)):
                        if self._stop_requested.is_set():
                            return
                        await asyncio.sleep(0.25)
                    backoff_s = min(30.0, backoff_s * 2.0)

            try:
                loop.run_until_complete(_runner())
            except discord.LoginFailure as exc:
                self.last_error = f"Invalid Discord Bot Token: {exc}"
                emit_status(f"[Bot] ERROR: {self.last_error}")
            except discord.PrivilegedIntentsRequired as exc:
                self.last_error = (
                    "Discord rejected connection: Enable 'Message Content Intent' in the "
                    f"Discord Developer Portal ({exc})."
                )
                emit_status(f"[Bot] ERROR: {self.last_error}")
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                self.last_error = str(exc)
                emit_status(f"[Bot] ERROR: {exc}")
                _LOG.exception("Discord Tracker Bot exited with error")
            finally:
                try:
                    if client is not None and not client.is_closed():
                        loop.run_until_complete(client.close())
                except Exception:
                    pass
                try:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    loop.run_until_complete(loop.shutdown_asyncgens())
                except Exception:
                    pass
                loop.close()
                bot_logger.removeHandler(log_handler)
                pid_lock.release()
                with self._lock:
                    self._loop = None
                    self._client = None
                    self._pid_lock = None
                    self._thread = None
                self._set_state("STOPPED", state_cb)

        thread = threading.Thread(target=_thread_main, name="DisbottTrackerBotThread", daemon=True)
        with self._lock:
            self._thread = thread
        thread.start()

    def stop(
        self,
        *,
        timeout: float = 8.0,
        status_cb: Callable[[str], None] | None = None,
        state_cb: Callable[[str], None] | None = None,
    ) -> bool:
        """Gracefully close the Discord gateway connection and wait for thread teardown."""
        with self._lock:
            if self._state == "STOPPED" and self._thread is None:
                return True
            self._stop_requested.set()
            loop = self._loop
            client = self._client
            thread = self._thread
            self._state = "STOPPING"

        if state_cb is not None:
            try:
                state_cb("STOPPING")
            except Exception:
                pass

        if loop is not None and client is not None and not loop.is_closed():
            try:
                fut = asyncio.run_coroutine_threadsafe(client.close(), loop)
                fut.result(timeout=min(timeout, 5.0))
            except Exception as exc:
                _LOG.debug("Graceful client.close() wait returned: %s", exc)
                try:
                    loop.call_soon_threadsafe(loop.stop)
                except Exception:
                    pass

        if thread is not None:
            thread.join(timeout=timeout)
            stopped = not thread.is_alive()
        else:
            stopped = True

        if stopped:
            if self._pid_lock is not None:
                self._pid_lock.release()
            self._set_state("STOPPED", state_cb)
            if status_cb is not None:
                try:
                    status_cb("[Bot] Disconnected cleanly and stopped.")
                except Exception:
                    pass
        return stopped
