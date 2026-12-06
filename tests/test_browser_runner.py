"""Unit tests for agent-free Playwright BrowserUploadRunner with mocked Playwright."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from disbott.bot.tracker import ArchiveTrackerStore
from disbott.browser_runner import BrowserUploadRunner, _detect_resume_thread_url, _verify_page_origin
from disbott.exceptions import BrowserUploadError, DiscordAPIError
from disbott.models import StagingChunk, StagingManifest
from disbott.uploader import LocalUploadServer


class _FakePage:
    def __init__(self, states: list[dict[str, Any]], *, url: str = "https://discord.com/channels/111/222") -> None:
        self._states = list(states)
        self.url = url
        self.goto_calls: list[str] = []
        self.evaluated: list[str] = []
        self._handlers: dict[str, list[Any]] = {}

    def on(self, event: str, handler: Any) -> None:
        self._handlers.setdefault(event, []).append(handler)

    def emit_console(self, msg_type: str, text: str) -> None:
        class _Msg:
            def __init__(self, t: str, txt: str) -> None:
                self.type = t
                self.text = txt

        for handler in self._handlers.get("console", []):
            handler(_Msg(msg_type, text))

    def goto(self, url: str, **_kwargs: Any) -> None:
        self.goto_calls.append(url)
        self.url = url

    def evaluate(self, script: str, arg: Any = None) -> Any:
        self.evaluated.append(script)
        if "window.location.href" in script:
            if len(self._states) > 1:
                return self._states.pop(0)
            return self._states[0]
        if arg is not None:
            self.evaluated.append(str(arg))
        return None

    def wait_for_timeout(self, _ms: int) -> None:
        return None


class _FakeContext:
    def __init__(self, page: _FakePage) -> None:
        self.pages = [page]
        self.closed = False
        self.granted_permissions: list[tuple[list[str], str | None]] = []

    def grant_permissions(self, permissions: list[str], origin: str | None = None) -> None:
        self.granted_permissions.append((list(permissions), origin))

    def on(self, _event: str, _handler: Any) -> None:
        return None

    def new_page(self) -> _FakePage:
        return self.pages[0]

    def close(self) -> None:
        self.closed = True


class _FakePlaywrightCM:
    def __init__(self, context: _FakeContext) -> None:
        self.context = context
        self.launch_kwargs: dict[str, Any] = {}
        self.chromium = self

    def __enter__(self) -> "_FakePlaywrightCM":
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def launch_persistent_context(self, **kwargs: Any) -> _FakeContext:
        self.launch_kwargs = kwargs
        return self.context


def test_browser_runner_login_pause_and_resume(tmp_path: Path) -> None:
    page = _FakePage(
        [
            {"status": "login_required", "href": "https://discord.com/login"},
            {"status": "ready", "href": "https://discord.com/channels/111/222"},
        ]
    )
    ctx = _FakeContext(page)
    pw_cm = _FakePlaywrightCM(ctx)
    prompts: list[str] = []

    runner = BrowserUploadRunner(tmp_path / "profile", playwright_factory=lambda: pw_cm)
    ok = runner.verify_discord_session(
        "https://discord.com/channels/111/222",
        login_prompt_cb=lambda msg: (prompts.append(msg) or True),
    )
    assert ok is True
    assert len(prompts) == 1
    assert pw_cm.launch_kwargs["headless"] is False
    assert pw_cm.launch_kwargs["permissions"] == []
    assert ctx.granted_permissions == [(["local-network-access"], "https://discord.com")]
    assert ctx.closed is True


def test_browser_runner_rejects_untrusted_urls_and_origins(tmp_path: Path) -> None:
    runner = BrowserUploadRunner(tmp_path / "profile")
    with pytest.raises(DiscordAPIError):
        runner.verify_discord_session("https://evil.example/channels/1/2")
    with pytest.raises(BrowserUploadError):
        _verify_page_origin("https://evil.example/channels/1/2")


def test_browser_runner_resumes_existing_forum_thread_and_injects_script(tmp_path: Path) -> None:
    job_dir = tmp_path / "staging" / "demo"
    job_dir.mkdir(parents=True)
    c1 = job_dir / "demo.7z.001"
    c1.write_bytes(b"chunk1")
    mp = job_dir / "demo.staging.json"
    manifest = StagingManifest(
        archive_name="demo",
        archive_filename="demo.7z",
        original_name="demo.bin",
        original_size=6,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name="demo.7z",
        bitwarden_item_id="bw-1",
        staging_dir=".",
        chunks=[StagingChunk(1, "demo.7z.001", 6, "a" * 64)],
    )
    manifest.save(mp)

    bot_data = tmp_path / "bot_data"
    store = ArchiveTrackerStore(bot_data / "tracker_state.json")
    store.register_staging_manifest(manifest, guild_id="1575550818197839983", channel_id="1578079999999999999")

    server = LocalUploadServer(manifest, mp, bot_data_dir=bot_data, skip_uploaded=True)
    port = server.start()
    try:
        resume_url = _detect_resume_thread_url(
            server, "https://discord.com/channels/1575550818197839983/1578071565114019974"
        )
        assert resume_url == "https://discord.com/channels/1575550818197839983/1578079999999999999"

        page = _FakePage([{"status": "ready", "href": resume_url}])
        ctx = _FakeContext(page)
        pw_cm = _FakePlaywrightCM(ctx)
        runner = BrowserUploadRunner(tmp_path / "profile", playwright_factory=lambda: pw_cm)
        server.done_event.set()
        runner.run_upload(
            server,
            "https://discord.com/channels/1575550818197839983/1578071565114019974",
        )
        assert page.goto_calls[0] == resume_url
        assert any("ClipboardEvent" in item for item in page.evaluated)
        assert f"--ip-address-space-overrides=127.0.0.1:{port}=public" in pw_cm.launch_kwargs["args"]
    finally:
        server.stop()


def test_browser_runner_open_interactive_session_closes_cleanly(tmp_path: Path) -> None:
    url = "https://discord.com/channels/1575550818197839983/1578071565114019974"
    page = _FakePage([{"status": "ready", "href": url}])
    page.is_closed = lambda: True  # Simulate user closing the window immediately
    ctx = _FakeContext(page)
    pw_cm = _FakePlaywrightCM(ctx)
    runner = BrowserUploadRunner(tmp_path / "profile", playwright_factory=lambda: pw_cm)
    runner.open_interactive_session(url)
    assert page.goto_calls == [url]
    assert ctx.granted_permissions == [(["local-network-access"], "https://discord.com")]
    assert runner.is_running is False


def test_browser_runner_captures_and_scrubs_loopback_console_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_dir = tmp_path / "staging" / "demo"
    job_dir.mkdir(parents=True)
    (job_dir / "demo.7z.001").write_bytes(b"chunk1")
    mp = job_dir / "demo.staging.json"
    manifest = StagingManifest(
        archive_name="demo",
        archive_filename="demo.7z",
        original_name="demo.bin",
        original_size=6,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name="demo.7z",
        bitwarden_item_id="bw-1",
        staging_dir=".",
        chunks=[StagingChunk(1, "demo.7z.001", 6, "a" * 64)],
    )
    manifest.save(mp)

    server = LocalUploadServer(manifest, mp)
    port = server.start()
    try:
        url = "https://discord.com/channels/1575550818197839983/1578071565114019974"
        page = _FakePage([{"status": "ready", "href": url}], url=url)

        def _fake_evaluate(script: str, arg: Any = None) -> Any:
            if "window.location.href" in script:
                return {"status": "ready", "href": url}
            if arg is not None:
                page.emit_console(
                    "error",
                    f"Access to fetch at 'http://127.0.0.1:{port}/manifest?token={server.token}' "
                    "from origin 'https://discord.com' has been blocked by CORS policy: "
                    "Permission was denied for this request to access the `loopback` address space.",
                )
            return None

        page.evaluate = _fake_evaluate  # type: ignore[method-assign]
        now = [100.0]

        def _fake_wait(_ms: int) -> None:
            now[0] += 1.0

        page.wait_for_timeout = _fake_wait  # type: ignore[method-assign]
        monkeypatch.setattr("disbott.browser_runner.time.monotonic", lambda: now[0])

        ctx = _FakeContext(page)
        pw_cm = _FakePlaywrightCM(ctx)
        statuses: list[str] = []
        runner = BrowserUploadRunner(tmp_path / "profile", playwright_factory=lambda: pw_cm)
        runner.run_upload(server, url, status_cb=statuses.append)

        assert server.done_event.is_set()
        assert server.error_message is not None
        assert "loopback" in server.error_message
        assert server.token not in server.error_message
        assert any("Browser console (error):" in s and server.token not in s for s in statuses)
    finally:
        server.stop()


def test_browser_runner_allows_js_retry_after_post_manifest_file_console_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_dir = tmp_path / "staging" / "demo"
    job_dir.mkdir(parents=True)
    (job_dir / "demo.7z.001").write_bytes(b"chunk1")
    mp = job_dir / "demo.staging.json"
    manifest = StagingManifest(
        archive_name="demo",
        archive_filename="demo.7z",
        original_name="demo.bin",
        original_size=6,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name="demo.7z",
        bitwarden_item_id="bw-1",
        staging_dir=".",
        chunks=[StagingChunk(1, "demo.7z.001", 6, "a" * 64)],
    )
    manifest.save(mp)

    server = LocalUploadServer(manifest, mp)
    port = server.start()
    try:
        url = "https://discord.com/channels/1575550818197839983/1578071565114019974"
        page = _FakePage([{"status": "ready", "href": url}], url=url)
        now = [100.0]
        ticks = [0]

        def _fake_evaluate(script: str, arg: Any = None) -> Any:
            if "window.location.href" in script:
                return {"status": "ready", "href": url}
            if arg is not None:
                server.manifest_fetched = True
                page.emit_console(
                    "error",
                    f"Access to fetch at 'http://127.0.0.1:{port}/files/demo.7z.001?token={server.token}' "
                    "from origin 'https://discord.com' has been blocked by CORS policy: "
                    "Permission was denied for this request to access the `loopback` address space.",
                )
            return None

        page.evaluate = _fake_evaluate  # type: ignore[method-assign]

        def _fake_wait(_ms: int) -> None:
            ticks[0] += 1
            now[0] += 1.0
            # At 3s (> 1.5s old grace, < 15s file retry grace), JS retry succeeds and posts progress + done
            if ticks[0] == 3:
                server.last_progress_at = now[0]
            if ticks[0] == 4:
                server.done_event.set()

        page.wait_for_timeout = _fake_wait  # type: ignore[method-assign]
        monkeypatch.setattr("disbott.browser_runner.time.monotonic", lambda: now[0])

        ctx = _FakeContext(page)
        pw_cm = _FakePlaywrightCM(ctx)
        runner = BrowserUploadRunner(tmp_path / "profile", playwright_factory=lambda: pw_cm)
        runner.run_upload(server, url)

        assert server.done_event.is_set()
        assert server.error_message is None
    finally:
        server.stop()


def test_browser_runner_tolerates_transient_bot_confirm_and_status_console_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_dir = tmp_path / "staging" / "demo"
    job_dir.mkdir(parents=True)
    (job_dir / "demo.7z.001").write_bytes(b"chunk1")
    mp = job_dir / "demo.staging.json"
    manifest = StagingManifest(
        archive_name="demo",
        archive_filename="demo.7z",
        original_name="demo.bin",
        original_size=6,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name="demo.7z",
        bitwarden_item_id="bw-1",
        staging_dir=".",
        chunks=[StagingChunk(1, "demo.7z.001", 6, "a" * 64)],
    )
    manifest.save(mp)

    server = LocalUploadServer(manifest, mp)
    port = server.start()
    try:
        url = "https://discord.com/channels/1575550818197839983/1578071565114019974"
        page = _FakePage([{"status": "ready", "href": url}], url=url)
        now = [100.0]
        ticks = [0]

        def _fake_evaluate(script: str, arg: Any = None) -> Any:
            if "window.location.href" in script:
                return {"status": "ready", "href": url}
            if arg is not None:
                server.manifest_fetched = True
                page.emit_console(
                    "error",
                    f"Access to fetch at 'http://127.0.0.1:{port}/bot-confirm?archive=demo&filename=demo.7z.001' "
                    "from origin 'https://discord.com' has been blocked by CORS policy: "
                    "Permission was denied for this request to access the `loopback` address space.",
                )
            return None

        page.evaluate = _fake_evaluate  # type: ignore[method-assign]

        def _fake_wait(_ms: int) -> None:
            ticks[0] += 1
            now[0] += 1.0
            # Wait > 1.5s (would have fatally aborted before), then a subsequent /bot-confirm poll succeeds.
            if ticks[0] == 3:
                server.last_contact_at = now[0]
            if ticks[0] == 4:
                server.done_event.set()

        page.wait_for_timeout = _fake_wait  # type: ignore[method-assign]
        monkeypatch.setattr("disbott.browser_runner.time.monotonic", lambda: now[0])

        ctx = _FakeContext(page)
        pw_cm = _FakePlaywrightCM(ctx)
        runner = BrowserUploadRunner(tmp_path / "profile", playwright_factory=lambda: pw_cm)
        runner.run_upload(server, url)

        assert server.done_event.is_set()
        assert server.error_message is None
    finally:
        server.stop()


def test_browser_runner_wraps_unreachable_discord_navigation_error(tmp_path: Path) -> None:
    job_dir = tmp_path / "staging" / "demo"
    job_dir.mkdir(parents=True)
    (job_dir / "demo.7z.001").write_bytes(b"chunk1")
    mp = job_dir / "demo.staging.json"
    manifest = StagingManifest(
        archive_name="demo",
        archive_filename="demo.7z",
        original_name="demo.bin",
        original_size=6,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name="demo.7z",
        bitwarden_item_id="bw-1",
        staging_dir=".",
        chunks=[StagingChunk(1, "demo.7z.001", 6, "a" * 64)],
    )
    manifest.save(mp)

    server = LocalUploadServer(manifest, mp)
    server.start()
    try:
        url = "https://discord.com/channels/1575550818197839983/1578071565114019974"
        page = _FakePage([{"status": "ready", "href": url}], url=url)

        def _fail_goto(_url: str, **_kw: Any) -> None:
            raise RuntimeError("Page.goto: net::ERR_NAME_NOT_RESOLVED\nCall log:\n  - navigating")

        page.goto = _fail_goto  # type: ignore[method-assign]
        ctx = _FakeContext(page)
        pw_cm = _FakePlaywrightCM(ctx)
        runner = BrowserUploadRunner(tmp_path / "profile", playwright_factory=lambda: pw_cm)
        with pytest.raises(BrowserUploadError) as exc_info:
            runner.run_upload(server, url)
        assert exc_info.value.code == "ERR_DISCORD_UNREACHABLE"
        assert "ERR_NAME_NOT_RESOLVED" in exc_info.value.message
        assert "Call log:" not in exc_info.value.message
        assert runner.is_running is False
    finally:
        server.stop()
