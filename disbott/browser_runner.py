"""Agent-free Playwright browser runner for Discord login verification and automated paste uploads."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable
from urllib.parse import urlparse

from .discord_api import validate_discord_channel_url
from .dpapi import ensure_private_dir
from .exceptions import BrowserUploadError, MissingDependencyError
from .logging_utils import scrub_text
from .uploader import LocalUploadServer

_LOG = logging.getLogger("disbott.browser_runner")
_DISCORD_ORIGIN = "https://discord.com"

_AUTH_MARKERS_JS = """() => {
  const href = String(window.location.href || '');
  const bodyTxt = (document.body && (document.body.innerText || document.body.textContent)) || '';
  const hasLoginForm = Boolean(
    document.querySelector('input[name="email"], input[name="password"]')
  );
  const hasChooseAccount = /choose an account/i.test(bodyTxt);
  const onLoginRoute = href.includes('/login') || href.includes('/register');

  const hasComposer = Boolean(
    document.querySelector('[data-slate-editor="true"][data-slate-node="value"][role="textbox"]:not([aria-label*="Search" i])')
  );
  const hasNewPost = Array.from(document.querySelectorAll('button, [role="button"]')).some((el) => {
    const txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim();
    return /^new post$/i.test(txt);
  });
  const hasUserPanels = Boolean(
    document.querySelector('[aria-label*="User Settings" i], [class*="panels_"], [class*="guilds_"]')
  );

  if (onLoginRoute || hasLoginForm || hasChooseAccount) {
    return { status: 'login_required', href, hasComposer, hasNewPost };
  }
  if (hasComposer || hasNewPost || hasUserPanels) {
    return { status: 'ready', href, hasComposer, hasNewPost };
  }
  return { status: 'loading', href, hasComposer, hasNewPost };
}"""


def _verify_page_origin(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https" or parsed.netloc.lower() != "discord.com":
        raise BrowserUploadError(
            f"Refusing JS injection on untrusted page origin: {url}",
            code="ERR_UNSAFE_URL",
            remediation="Ensure the browser stayed on https://discord.com/channels/...",
        )


def _goto_discord(page: Any, url: str) -> None:
    """Navigate to a Discord Web URL, wrapping network/DNS failures cleanly."""
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
    except Exception as exc:
        detail = scrub_text(str(exc)).splitlines()[0] if str(exc) else "navigation failed"
        raise BrowserUploadError(
            f"Could not open Discord Web ({detail}).",
            code="ERR_DISCORD_UNREACHABLE",
            remediation="Check your internet connection / DNS and try uploading again.",
        ) from exc


def _detect_resume_thread_url(server: LocalUploadServer, default_url: str) -> str:
    """Use existing thread channel ID from tracker_state.json when resuming an upload."""
    if not server.skip_uploaded:
        return default_url
    staging_reg, confirmed, _urls, guild_id, thread_id = server._load_tracker_confirmed()
    if (staging_reg or confirmed) and guild_id and thread_id:
        candidate = f"https://discord.com/channels/{guild_id}/{thread_id}"
        try:
            return validate_discord_channel_url(candidate)
        except Exception:
            return default_url
    return default_url


class BrowserUploadRunner:
    """Runs Discord Web login checks and injects LocalUploadServer's paste script via Playwright."""

    def __init__(
        self,
        profile_dir: Path,
        *,
        playwright_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.profile_dir = profile_dir.resolve()
        self._playwright_factory = playwright_factory
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._running = False

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def stop(self) -> None:
        """Signal the active browser runner loop to abort and close."""
        self._stop_event.set()

    def _get_playwright_factory(self) -> Callable[[], Any]:
        if self._playwright_factory is not None:
            return self._playwright_factory
        try:
            from playwright.sync_api import sync_playwright

            return sync_playwright
        except ImportError as exc:
            raise MissingDependencyError(
                f"Playwright is not installed ({exc}).",
                remediation="Run setup_tools.ps1 or install playwright + 'playwright install chromium'.",
            ) from exc

    def _launch_hardened_context(self, pw: Any, *, upload_port: int | None = None) -> tuple[Any, Any]:
        ensure_private_dir(self.profile_dir)
        child_env = os.environ.copy()
        for key in ("BW_SESSION", "BW_MASTER_PASS", "BW_PASSWORD", "DISBOTT_BOT_TOKEN"):
            child_env.pop(key, None)
        args = [
            "--disable-extensions",
            "--disable-notifications",
            "--block-third-party-cookies",
            "--disable-background-networking",
            "--no-default-browser-check",
        ]
        if upload_port is not None and int(upload_port) > 0:
            # Kept deliberately (audit M4 reviewed it): on Chromium 159 the local-network-access grant
            # alone still fails long /files/ streams and /bot-confirm polls with a "loopback address
            # space" error (see docs/WIKI.md, 2026-12-04 and 2026-12-07). The flag lives only for this
            # browser process, covers only this upload's random port, and every bridge route still
            # requires the per-upload 128-bit token in the X-Disbott-Token header.
            args.append(f"--ip-address-space-overrides=127.0.0.1:{int(upload_port)}=public")
        context = pw.chromium.launch_persistent_context(
            user_data_dir=str(self.profile_dir),
            headless=False,
            permissions=[],
            ignore_https_errors=False,
            env=child_env,
            args=args,
        )

        # Chromium 142+ requires Local Network Access permission for https://discord.com -> http://127.0.0.1:*
        if hasattr(context, "grant_permissions"):
            try:
                context.grant_permissions(["local-network-access"], origin=_DISCORD_ORIGIN)
            except Exception as exc:
                _LOG.warning("Could not pre-grant local-network-access for %s: %s", _DISCORD_ORIGIN, exc)

        # Block unexpected popups/tabs opened by third-party scripts
        def _close_popup(new_page: Any) -> None:
            try:
                if len(context.pages) > 1:
                    new_page.close()
            except Exception:
                pass

        try:
            context.on("page", _close_popup)
        except Exception:
            pass

        page = context.pages[0] if context.pages else context.new_page()
        return context, page

    def verify_discord_session(
        self,
        target_url: str,
        *,
        status_cb: Callable[[str], None] | None = None,
        login_prompt_cb: Callable[[str], bool] | None = None,
        login_timeout_s: float = 300.0,
    ) -> bool:
        """Open the persistent browser profile, check Discord login state, and pause for login if needed."""
        safe_url = validate_discord_channel_url(target_url)
        self._stop_event.clear()
        pw_factory = self._get_playwright_factory()

        def emit(msg: str) -> None:
            _LOG.info(msg)
            if status_cb:
                status_cb(msg)

        with pw_factory() as pw:
            context, page = self._launch_hardened_context(pw)
            try:
                emit(f"Browser: Checking Discord Web session at {safe_url}...")
                _goto_discord(page, safe_url)
                return self._wait_until_logged_in(
                    page,
                    safe_url,
                    emit=emit,
                    login_prompt_cb=login_prompt_cb,
                    login_timeout_s=login_timeout_s,
                )
            finally:
                try:
                    context.close()
                except Exception:
                    pass

    def _wait_until_logged_in(
        self,
        page: Any,
        target_url: str,
        *,
        emit: Callable[[str], None],
        login_prompt_cb: Callable[[str], bool] | None,
        login_timeout_s: float,
    ) -> bool:
        """Wait for Discord SPA hydration; if logged out, pause cleanly until user signs in."""
        prompted = False
        deadline = time.monotonic() + login_timeout_s
        hydration_deadline = time.monotonic() + 15.0

        while not self._stop_event.is_set() and time.monotonic() < deadline:
            try:
                state = page.evaluate(_AUTH_MARKERS_JS) or {}
            except Exception:
                state = {"status": "loading"}

            status = state.get("status", "loading")
            if status == "ready":
                emit("Browser: Discord Web session verified.")
                return True

            if status == "login_required" or (status == "loading" and time.monotonic() >= hydration_deadline):
                if not prompted:
                    prompted = True
                    msg = (
                        "Discord Web is not signed in. Please complete Discord login in the opened "
                        "browser window (the upload will resume automatically once your Forum channel loads)."
                    )
                    emit(msg)
                    if login_prompt_cb is not None:
                        should_continue = login_prompt_cb(msg)
                        if not should_continue:
                            return False
                # If user finished login and is sitting on /app or another route, navigate back to target
                cur = str(getattr(page, "url", "") or "")
                if cur.startswith("https://discord.com/channels/@me"):
                    _goto_discord(page, target_url)
            if hasattr(page, "wait_for_timeout"):
                page.wait_for_timeout(750)
            else:
                time.sleep(0.75)

        if self._stop_event.is_set():
            return False
        raise BrowserUploadError(
            "Timed out waiting for Discord Web login in the browser window.",
            code="ERR_DISCORD_LOGIN_REQUIRED",
            remediation="Sign into Discord inside the opened browser window and click Start Upload again.",
        )

    def run_upload(
        self,
        server: LocalUploadServer,
        target_url: str,
        *,
        delay_ms: int = 1500,
        status_cb: Callable[[str], None] | None = None,
        login_prompt_cb: Callable[[str], bool] | None = None,
        login_timeout_s: float = 300.0,
    ) -> None:
        """Verify Discord login, navigate to target Forum/thread, inject paste JS, and await completion."""
        safe_url = validate_discord_channel_url(target_url)
        with self._lock:
            if self._running:
                raise BrowserUploadError("Browser upload runner is already active.")
            self._running = True
            self._stop_event.clear()

        def emit(msg: str) -> None:
            _LOG.info(msg)
            if status_cb:
                status_cb(msg)

        pw_factory = self._get_playwright_factory()
        try:
            upload_port: int | None = int(server.port)
        except Exception:
            upload_port = None
        try:
            with pw_factory() as pw:
                context, page = self._launch_hardened_context(pw, upload_port=upload_port)
                try:
                    nav_url = _detect_resume_thread_url(server, safe_url)
                    emit(f"Browser: Opening {nav_url}...")
                    _goto_discord(page, nav_url)

                    ok = self._wait_until_logged_in(
                        page,
                        nav_url,
                        emit=emit,
                        login_prompt_cb=login_prompt_cb,
                        login_timeout_s=login_timeout_s,
                    )
                    if not ok:
                        server.stopped_by_user = True
                        server.done_event.set()
                        return

                    current_url = str(getattr(page, "url", "") or nav_url)
                    _verify_page_origin(current_url)

                    # Ensure we're on the target Forum or resume thread URL before injecting script
                    if not current_url.startswith(nav_url):
                        _goto_discord(page, nav_url)
                        _verify_page_origin(str(getattr(page, "url", "") or nav_url))

                    emit("Browser: Injecting sequential paste uploader into Discord Web...")
                    fatal_console_err: str | None = None
                    fatal_seen_at: float | None = None
                    fatal_grace_s = 1.5
                    seen_console: set[str] = set()

                    def _on_console(msg: Any) -> None:
                        nonlocal fatal_console_err, fatal_seen_at, fatal_grace_s
                        try:
                            msg_type = str(getattr(msg, "type", "") or "").lower()
                            raw_text = str(getattr(msg, "text", "") or "")
                        except Exception:
                            return
                        lower = raw_text.lower()
                        if not (
                            "[disbott]" in lower
                            or "loopback" in lower
                            or "local-network" in lower
                            or "127.0.0.1" in lower
                        ):
                            return
                        cleaned = scrub_text(raw_text).replace(server.token, "***REDACTED***")
                        if cleaned not in seen_console:
                            seen_console.add(cleaned)
                            emit(f"Browser console ({msg_type or 'log'}): {cleaned}")
                        if msg_type == "error" and (
                            "[disbott] manifest fetch failed:" in lower
                            or "loopback" in lower
                            or "local-network" in lower
                        ):
                            # Before /manifest succeeds, LNA denial is immediately fatal (1.5s).
                            # Once /manifest succeeded, allow JS polling (/bot-confirm, /status) and
                            # chunk stream retries (/files/) time to recover across transient glitches.
                            post_manifest = bool(getattr(server, "manifest_fetched", False))
                            is_post_manifest_nonfatal = post_manifest and (
                                "/files/" in lower or "/bot-confirm" in lower or "/status" in lower
                            )
                            if fatal_console_err is None or not is_post_manifest_nonfatal:
                                fatal_console_err = cleaned
                                fatal_seen_at = time.monotonic()
                                fatal_grace_s = 30.0 if is_post_manifest_nonfatal else 1.5

                    if hasattr(page, "on"):
                        try:
                            page.on("console", _on_console)
                        except Exception:
                            pass

                    script = server.build_paste_script(delay_ms=delay_ms)
                    # Run the self-contained IIFE asynchronously without blocking Playwright's thread indefinitely
                    page.evaluate("src => { setTimeout(() => (0, eval)(src), 0); }", script)

                    while not server.done_event.is_set():
                        if fatal_seen_at is not None:
                            last_prog = float(getattr(server, "last_progress_at", 0.0) or 0.0)
                            last_contact = float(getattr(server, "last_contact_at", 0.0) or 0.0)
                            if max(last_prog, last_contact) > fatal_seen_at:
                                fatal_console_err = None
                                fatal_seen_at = None
                            elif (time.monotonic() - fatal_seen_at) >= fatal_grace_s:
                                if not server.error_message:
                                    server.error_message = fatal_console_err or "Browser blocked connection to local upload server."
                                server.done_event.set()
                                break
                        if self._stop_event.is_set():
                            try:
                                page.evaluate("() => { if (window.__disbottUploadCleanup) window.__disbottUploadCleanup(); }")
                            except Exception:
                                pass
                            server.stopped_by_user = True
                            server.done_event.set()
                            break
                        try:
                            page.wait_for_timeout(400)
                        except Exception:
                            if not server.done_event.is_set():
                                server.stopped_by_user = True
                                server.done_event.set()
                            break
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass
        finally:
            with self._lock:
                self._running = False

    def open_interactive_session(
        self,
        target_url: str,
        *,
        status_cb: Callable[[str], None] | None = None,
    ) -> None:
        """Open the persistent Playwright Chromium profile at target_url until closed by the user."""
        safe_url = validate_discord_channel_url(target_url)
        with self._lock:
            if self._running:
                raise BrowserUploadError("Browser window is already open.")
            self._running = True
            self._stop_event.clear()

        def emit(msg: str) -> None:
            _LOG.info(msg)
            if status_cb:
                status_cb(msg)

        pw_factory = self._get_playwright_factory()
        try:
            with pw_factory() as pw:
                context, page = self._launch_hardened_context(pw)
                try:
                    emit(f"Browser: Opening Discord Web at {safe_url}...")
                    _goto_discord(page, safe_url)
                    emit("Browser: Discord Web window open. Sign in or inspect your Forum channel, then close the window when done.")
                    while not self._stop_event.is_set():
                        pages = getattr(context, "pages", None)
                        if pages is not None and len(pages) == 0:
                            break
                        if hasattr(page, "is_closed") and page.is_closed():
                            break
                        try:
                            if hasattr(page, "wait_for_timeout"):
                                page.wait_for_timeout(400)
                            else:
                                time.sleep(0.4)
                        except Exception:
                            break
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass
        finally:
            with self._lock:
                self._running = False
            emit("Browser: Discord Web window closed.")
